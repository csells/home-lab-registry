#!/usr/bin/env python3
"""Purge real archived threads from a private copy of the whole archive pipeline.

Run on a disposable guest with Recoll and restic. SUBSET holds `rows.json` and
`objects/<sha256>` exported from the archive, CODEX holds databases reduced to a
few real sessions. Each part builds its own collector staging, encrypted
repository, receiver and search index, so parts can run side by side.

Expected results come from the exported rows, not from the purge planner.
"""
import argparse
from collections import Counter
from contextlib import closing, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "exporters")]

import collect_plan
import index_maintenance
import latest_search
import local_archive
import purge_history
import receive_search_receipt as receiver
import restore_drive
import search_checkpoint
import search_receipt_feed
import thread_purge
from archive_index import REPO, register
from exporters.purge_filter import session_token

ROOT = "/var/lib/agent-conversation-archive/capture/current/"
RULES = dict(file_globs=[".codex/sessions/**/*", ".codex/archived_sessions/**/*", ".claude/projects/**/*", ".claude/history.jsonl",
                         ".pi/agent/sessions/**/*.jsonl", ".bb/plugins/provider-pi/bridge-data/sessions/*.jsonl"],
             sqlite_globs=[".codex/*.sqlite"],
             codex_projection_database=".codex/thread_history_1.sqlite", mac_conversations=True,
             minimum_free_bytes=1024**3)


class Killed(BaseException):
    """Stand in for SIGKILL: no handler in the code under test may catch it."""


def bb_source(folder):
    """Send changed threads from a folder of real BB exports, as the BB exporter does."""
    previous = json.load(sys.stdin)["revisions"]
    import bb_history
    revisions = {t.name: hashlib.sha256(json.dumps(bb_history.manifest_files(t)).encode()).hexdigest()
                 for t in sorted(folder.iterdir())}
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        for thread, pin in revisions.items():
            if previous.get(thread) != pin:
                shutil.copytree(folder / thread, out / thread)
        files = bb_history.manifest_files(out)
        (out / "manifest.json").write_text(json.dumps(dict(
            schema=1, files=files, revisions=revisions, event_pins={
                t: hashlib.sha256((folder / t / "events.json").read_bytes()).hexdigest() for t in revisions}, threads=sum(f["path"].endswith("/thread.json") for f in files))))
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
            for path in sorted(p for p in out.rglob("*") if p.is_file()):
                tar.add(path, arcname=str(path.relative_to(out)), recursive=False)


class Lab:
    def __init__(self, root, subset, codex):
        self.root, self.objects = root, subset / "objects"
        self.data = json.loads((subset / "rows.json").read_bytes())
        self.roles, self.native = self.data["roles"], self.data["native"]
        self.home, self.bb, self.staging = root / "home", root / "bb", root / "cap"
        self.work, self.library = root / "work", root / "library"
        self.current = self.staging / "current"
        for folder in (self.home, self.bb, self.work / "mount", self.work / "config", root / "scratch"):
            folder.mkdir(parents=True)
        (root / "password").write_text(os.urandom(32).hex())
        self.restic = ["restic", "-q", "-r", str(root / "repo"), "--password-file", str(root / "password")]
        subprocess.run([*self.restic, "init"], check=True, stdout=subprocess.DEVNULL)
        for file in codex.glob("*.sqlite"):
            (self.home / ".codex").mkdir(exist_ok=True)
            shutil.copyfile(file, self.home / ".codex" / file.name)
        self.configure()
        self.legacy()
        for generation in (0, 1):
            self.live(generation)
            self.collect()

    def configure(self):
        (self.root / "rules.json").write_text(json.dumps(RULES))
        (self.root / "policy").write_text("[]")
        python = [sys.executable, "-B"]
        scope = dict(scope="qualification", incremental=True)
        self.collector = dict(
            archive_id=REPO, restic_command=self.restic, publish_verification=True, minimum_free_bytes=1024**3,
            purge_policy=str(self.root / "policy"), sources=[
                dict(id="mac-native", kind="native", **scope, command=[
                    *python, str(HERE / "exporters/session_files.py"), "--root", str(self.home), "--config",
                    str(self.root / "rules.json"), "--since", "-"]),
                dict(id="bb-current", kind="bb", **scope, command=[*python, str(HERE / Path(__file__).name),
                                                                  "--bb-source", str(self.bb)])])
        reference = b"{}"
        (self.work / "reference.json").write_bytes(reference)
        (self.work / "profiles.json").write_text(json.dumps({
            "mac-native": dict(kind="native", machine="mac-mini"), "bb-current": dict(kind="bb", machine="mac-mini")}))
        (self.work / "locations.lock").touch()
        for name in ("recoll.conf", "backends", "mimeconf", "mimemap", "mimeview", "ptrans"):
            if (HERE / "recoll" / name).is_file():
                text = (HERE / "recoll" / name).read_text().replace("${ARCHIVE_SNAPSHOT_MOUNT}", str(self.work / "mount"))
                (self.work / "config" / name).write_text(text)
        self.receiver = dict(work=str(self.work), library=str(self.library), capture_root=str(self.current),
                             reference_sha256=hashlib.sha256(reference).hexdigest(),
                             expected_source_ids=["mac-native", "bb-current"], minimum_free_bytes=1024**3)
        (self.root / "receiver.json").write_text(json.dumps(self.receiver))
        peer = self.root / "peer"
        peer.write_text(f"""#!{sys.executable} -B
import json, os, sys
sys.path[:0] = [{str(HERE)!r}]
command = " ".join(sys.argv[1:])
if command.startswith("checkpoint-"):
    from pathlib import Path
    import search_checkpoint as cp
    work = Path({str(self.work)!r})
    if command == "checkpoint-state":
        print(cp.generation(work))
    else:
        cp.export(work, command[18:], sys.stdout.buffer)
else:
    os.environ["SSH_ORIGINAL_COMMAND"] = command
    os.execv(sys.executable, [sys.executable, "-B", {str(HERE / "receive_search_receipt.py")!r}, {str(self.root / "receiver.json")!r}])
""")
        peer.chmod(0o700)
        self.feed = dict(receiver=[str(peer)], after="2000-01-01T00:00:00Z", capture_root=str(self.current),
                         restic_command=self.restic, local_library=True)
        repo = json.loads(subprocess.check_output([*self.restic, "cat", "config"]))["id"]
        self.history = dict(restic_command=self.restic, reader_command=[str(peer)], receiver=[str(peer)],
                            capture_root=str(self.current), scratch=str(self.root / "scratch"),
                            purge_policy=str(self.root / "policy"), repository_id=repo)
        (self.root / "backrest.json").write_text(json.dumps(dict(repos=[dict(
            id=REPO, uri=str(self.root / "repo"), password=(self.root / "password").read_text())])))

    def place(self, row, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        shutil.copyfile(self.objects / row["hash"], target)

    def legacy(self):
        """Real files from the older snapshot layouts seed the library and index."""
        rows = [r for r in self.data["rows"] if not r["member"].startswith(ROOT)]
        tree = self.root / "legacy"
        for row in rows:
            self.place(row, tree / row["member"].lstrip("/"))
        # Different snapshots reused some legacy names. Keep the last bytes placed.
        rows = {(r["path"], r["member"]): r for r in rows}.values()
        output = subprocess.check_output([*self.restic, "backup", "--json", "."], cwd=tree)
        self.legacy_id = json.loads(output.splitlines()[-1])["snapshot_id"]
        mount = self.work / "mount" / self.legacy_id
        shutil.copytree(tree, mount)
        members = [(r["path"], r["member"], receiver.file_digest(mount / r["member"].lstrip("/"))) for r in rows]
        os.umask(0o027)
        register(self.work / "locations.db", self.legacy_id, "0" * 64, "2026-01-01T00:00:00Z", members, mount,
                 proof="capture")
        with redirect_stdout(sys.stderr):
            counts = latest_search.publish_latest(self.work / "locations.db", self.work / "config", self.work / "mount",
                                                  segmented=False)
            local_archive.publish(self.library, self.work / "locations.db", self.work / "mount", managed=True)
        receiver.save(self.work / "drive-index.json", dict(snapshot=self.legacy_id, stamp="2026-01-01T00:00:00+00:00",
                                                           id="0" * 64, publication=counts))

    def live(self, generation):
        """Recreate the source machine, using each file's first or last archived bytes."""
        versions = {}
        for row in sorted(self.data["rows"], key=lambda r: r["stamp"]):
            if row["member"].startswith(ROOT):
                source, name = row["member"][len(ROOT):].split("/", 1)
                if not name.startswith("codex-projection/"):
                    # Codex moves a rollout when it is archived, so its name is the identity.
                    key = Path(name).name if name.startswith(".codex/") else name
                    versions.setdefault((source, key), []).append((row, name))
        for (source, _), rows in versions.items():
            folder = dict([("mac-native", self.home), ("bb-current", self.bb)]).get(source)
            if folder:
                for _, name in rows:
                    (folder / name).unlink(missing_ok=True)
                row, name = rows[-generation]
                self.place(row, folder / name)
        pin, _ = self.data["history"]
        self.place(dict(hash=pin), self.home / ".claude/history.jsonl")

    def collect(self, deliver=True):
        """One scheduled run: capture, encrypt, verify, deliver, index."""
        with redirect_stdout(sys.stderr):
            collect_plan.prepare(self.collector, self.staging)
            output = subprocess.check_output([*self.restic, "backup", "--json", str(self.current)])
            sid = json.loads(output.splitlines()[-1])["snapshot_id"]
            collect_plan.commit(self.collector, self.staging, sid)
            if deliver:
                search_receipt_feed.deliver(self.feed)
        return sid

    def rows(self):
        with closing(sqlite3.connect(self.work / "locations.db")) as db:
            return Counter(db.execute("SELECT path,member,hash,snapshot FROM files"))

    def expected(self, role):
        """Name the thread's files from its known IDs alone."""
        thread = self.roles[role]
        ids = {thread} | {i for _, i in self.native.get(thread, ())}
        mine = {r["hash"] for r in self.data["rows"] if any(i in r["member"] for i in ids)}
        result = Counter()
        for row, n in self.rows().items():
            path, member, pin, _ = row
            view = "-view/" in path and any(p in (self.library / "objects" / pin).read_text(errors="replace")[:600]
                                            for p in mine)
            if any(i in member.split("/") or i in Path(member).name or f"/claude-prompts/{i}/" in member for i in ids) or view:
                result[row] = n
        return result, ids

    def scope(self, thread):
        key = session_token("bb", thread)
        return json.loads(subprocess.check_output([str(self.root / "peer"), "purge-scope-" + key])), key

    def erase(self, thread):
        scope, key = self.scope(thread)
        return purge_history.erase(self.history, scope, key)

    def clean_capture(self, thread):
        """The first erase installs the collector policy. The next scheduled run is then clean."""
        waiting = self.erase(thread)
        assert waiting["encrypted_history"] == "awaiting_clean_capture", waiting
        self.collect()

    def snapshots(self):
        return json.loads(subprocess.check_output([*self.restic, "snapshots", "--json"]))

    def check_library(self, survivors):
        """Every surviving pin reads back and nothing else is left on disk."""
        assert self.rows() == survivors, "library differs from the expected survivors"
        for path, member, pin, _ in survivors:
            out = io.BytesIO()
            local_archive.serve(self.library, dict(op="collection-read", path=path, pin=pin), out)
            assert hashlib.sha256(out.getvalue()).hexdigest() == pin
        held = {p.name for p in (self.library / "objects").glob("?" * 64)}
        wanted = {pin for _, _, pin, _ in survivors} | {
            p["source_pin"] for _, m, _, _ in survivors if (p := thread_purge.location(m))}
        assert held == wanted, "an object is missing or left behind"
        with closing(sqlite3.connect(self.work / "locations.db")) as db:
            indexed = {r[0] for r in db.execute("SELECT local FROM search_files")}
            assert latest_search.recoll_files(self.work / "config") == indexed, "the index holds another file"

    def search(self, text):
        from archive_index import indexed
        return {e["path"] for e in indexed(dict(op="collection-search", query=text), self.work / "locations.db", None,
                                           self.work / "config")["entries"]}

    def residue(self, ids, allowed=()):
        """Restore every snapshot and find the IDs in names or bytes."""
        found = set()
        needles = [i.encode() for i in ids]
        for info in self.snapshots():
            with tempfile.TemporaryDirectory(dir=self.root / "scratch") as tmp:
                subprocess.run([*self.restic, "restore", info["id"], "--target", tmp], check=True, stdout=subprocess.DEVNULL)
                for path in (p for p in Path(tmp).rglob("*") if p.is_file()):
                    name = str(path.relative_to(tmp))
                    if any(i in name for i in ids) or any(n in path.read_bytes() for n in needles):
                        found.add(name)
        return {name for name in found if not any(a in name for a in allowed)}

    def restore(self, checkpoint):
        """Rebuild on an empty root from the encrypted repository alone."""
        root = self.root / ("restored-" + checkpoint[:8])
        root.mkdir()
        gen = next(t[17:] for s in self.snapshots() if s["id"] == checkpoint for t in s["tags"]
                   if t.startswith("index-generation:"))
        with subprocess.Popen([*self.restic, "dump", checkpoint, "/" + search_checkpoint.NAME], stdout=subprocess.PIPE) as p:
            restore_drive.checkpoint(p.stdout, root, generation=gen)
        os.umask(0o027)
        (root / "library").mkdir()
        with patch.object(restore_drive, "CONFIG", self.root / "backrest.json"), \
                tempfile.TemporaryFile(dir=self.root) as tar, redirect_stdout(sys.stderr):
            restore_drive.fetch(restore_drive.missing(root), 64 * 1024**2, tar, scratch=self.root / "scratch")
            tar.seek(0)
            restore_drive.ingest(root, tar)
            restore_drive.finish(root)
            restore_drive.audit(root)
        def manifest(library):
            return sorted((library / "current/manifest.jsonl").read_text().splitlines())
        assert manifest(root / "library") == manifest(self.library), "the restored history differs"
        shutil.rmtree(root)


def purge_library(lab, thread, *, kill=False):
    preview = thread_purge.purge(lab.receiver, thread)
    assert preview["state"] == "preview"
    points = [(thread_purge, "discard"), (local_archive, "publish"), (latest_search, "publish_latest"),
              (index_maintenance, "consolidate"), (thread_purge, "cleanup")] if kill else []
    for module, name in points:
        real = getattr(module, name)

        def stop(*args, **kwargs):
            real(*args, **kwargs)
            raise Killed(name)
        try:
            with patch.object(module, name, stop):
                thread_purge.purge(lab.receiver, thread, preview["digest"])
            raise AssertionError(name + " was not reached")
        except Killed:
            assert thread_purge.purge(lab.receiver, thread)["state"] == "pending"
    result = thread_purge.purge(lab.receiver, thread, preview["digest"])
    assert result["state"] == "purged", result
    assert thread_purge.purge(lab.receiver, thread, preview["digest"])["state"] == "already_purged"
    return preview


def erase_interrupted(lab, thread):
    """Die after every single change to the repository until one run finishes."""
    kills = []
    real = purge_history.run

    def run(command, *args, **kwargs):
        output = real(command, *args, **kwargs)
        if args[0] in ("backup", "forget") or args[0] == "prune" and "prune" not in kills:
            kills.append(args[0])
            raise Killed(args[0])
        return output
    while True:
        try:
            with patch.object(purge_history, "run", run):
                return lab.erase(thread), kills
        except Killed:
            assert len(kills) < 40, "the purge does not converge"


def part_target(lab, report):
    """The requested Pi thread, interrupted everywhere, with a receipt that arrives late."""
    # This capture holds the thread and is still undelivered when the purge runs.
    lab.live(0)
    late = lab.collect(deliver=False)
    held = subprocess.check_output([*lab.restic, "ls", late], text=True)
    before = lab.rows()
    expected, ids = lab.expected("target")
    assert any(i in held for i in ids), "the late capture does not hold the thread"
    report["preview"] = purge_library(lab, lab.roles["target"], kill=True)
    lab.check_library(before - expected)
    report["removed"], report["kept"] = sum(expected.values()), sum((before - expected).values())
    base = latest_search.recoll_files(lab.work / "config")
    with redirect_stdout(sys.stderr):
        search_receipt_feed.deliver(lab.feed)
    after = lab.rows()
    assert any(row[3] == late for row in after), "the late receipt was not applied"
    assert not before - expected - after, "a late receipt lost an observation"
    assert not any(i in row[0] + row[1] for row in after for i in ids), "a late receipt restored the thread"
    # Replaced versions stay hidden in the base until the next merge. The base
    # held only survivors when the purge ended, so it may hold nothing new now.
    with closing(sqlite3.connect(lab.work / "locations.db")) as db:
        db.row_factory = sqlite3.Row
        indexed = {r["local"] for r in db.execute("SELECT local FROM search_files")}
        added = latest_search.segments(db)
    held = latest_search.recoll_files(lab.work / "config", tuple(added))
    assert added and indexed <= held and held - indexed <= base, "the index holds another file"
    lab.clean_capture(lab.roles["target"])
    result, report["kills"] = erase_interrupted(lab, lab.roles["target"])
    report["history"] = result
    assert result["encrypted_history"] == "purged" and not result["unrecoverable"], result
    assert not lab.residue(ids), lab.residue(ids)
    lab.restore(result["recovery_checkpoint"])


def part_later(lab, report):
    """Two captures after a purge, while the source still holds the thread under another name."""
    _, ids = lab.expected("target")
    purge_library(lab, lab.roles["target"])
    lab.clean_capture(lab.roles["target"])
    assert lab.erase(lab.roles["target"])["encrypted_history"] == "purged"
    # The source still has the thread. Move it, and reuse its old name.
    session = next(p for p in lab.home.rglob("*.jsonl") if any(i in p.name for i in ids))
    other = next(p for p in sorted(lab.home.glob(".codex/sessions/**/*.jsonl")))
    moved = session.with_name("moved-away.jsonl")
    session.rename(moved)
    reused = session.with_name("renamed-by-hand.jsonl")
    shutil.copyfile(other, reused)
    lab.collect()
    assert not any("moved-away" in row[1] for row in lab.rows()), "the moved target came back"
    assert any(row[1].endswith("renamed-by-hand.jsonl") for row in lab.rows()), "an unrelated session was dropped"
    lab.collect()
    again = lab.erase(lab.roles["target"])
    assert again["encrypted_history"] == "purged" and not again["replaced"], again
    assert not lab.residue(ids)
    report["history"] = again


def part_codex(lab, report):
    """A Codex thread, whose rows sit in databases shared with other sessions."""
    before = lab.rows()
    expected, ids = lab.expected("codex")
    counts = {name: database_rows(lab.home / ".codex" / name, ids) for name in
              ("state_5.sqlite", "thread_history_1.sqlite")}
    assert all(own for own, _ in counts.values()), "the subset has no rows for the Codex thread"
    purge_library(lab, lab.roles["codex"])
    lab.check_library(before - expected)
    lab.clean_capture(lab.roles["codex"])
    result, report["kills"] = erase_interrupted(lab, lab.roles["codex"])
    assert result["encrypted_history"] == "purged" and not result["unrecoverable"], result
    lab.restore(result["recovery_checkpoint"])
    verify_databases(lab, ids, counts)
    report["codex"] = dict(removed=sum(expected.values()), rows={n: c for n, (c, _) in counts.items()}, history=result)
    report["quoted_by_others"] = len(lab.residue(ids))


def part_prompts(lab, report):
    """A second purge over already rewritten snapshots, and a shared Claude history."""
    before = lab.rows()
    expected, ids = lab.expected("family")
    counts = {name: database_rows(lab.home / ".codex" / name, ids) for name in
              ("state_5.sqlite", "thread_history_1.sqlite")}
    report["family"] = purge_library(lab, lab.roles["family"])
    assert report["family"]["started_sessions"] == len(lab.native[lab.roles["family"]]) - 1 > 0
    lab.check_library(before - expected)
    lab.clean_capture(lab.roles["family"])
    result = lab.erase(lab.roles["family"])
    # This thread is old enough to be in the earlier layout, and must say so.
    assert result["encrypted_history"] == "partial" and result["blocked"] == {"older capture layout": 1}, result
    verify_databases(lab, ids, counts)
    assert not lab.residue(ids, allowed=["var/tmp/"]), "the thread remains in a current capture"
    # A real Claude session from the shared prompt history stands in for the
    # native session of another thread. No BB thread in the archive has one.
    prompts = Counter(m[len(thread_purge.VIRTUAL):].split("/")[0] for _, m, _, _ in lab.rows()
                      if m.startswith(thread_purge.VIRTUAL))
    session = prompts.most_common(1)[0][0]
    thread = lab.roles["shared"]
    before = lab.rows()
    own, mine = lab.expected("shared")
    real = thread_purge.provider_sessions
    with patch.object(thread_purge, "provider_sessions", lambda *a: real(*a) | {("claude-code", session)}):
        preview = purge_library(lab, thread, kill=True)
    assert preview["rewritten_histories"] >= 1
    gone = set(own) | {row for row in before if f"/claude-prompts/{session}/" in row[1] or session in Path(row[1]).name}
    after = lab.rows()
    wanted = {(p, h, s) for p, m, h, s in before if (p, m, h, s) not in gone}
    found = {(p, h, s) for p, _, h, s in after}
    assert found == wanted, (sorted(wanted - found)[:5], sorted(found - wanted)[:5])
    lab.check_library(after)
    lab.clean_capture(thread)
    result, report["second_kills"] = erase_interrupted(lab, thread)
    assert result["encrypted_history"] == "purged" and not result["unrecoverable"], result
    lab.restore(result["recovery_checkpoint"])
    report["prompts"] = dict(removed=len(gone), history=result, residue=sorted(lab.residue(mine | {session})))
    assert not report["prompts"]["residue"]


def part_edges(lab, report):
    """An older layout, a shared attachment and an index exchange interrupted before the purge."""
    before = lab.rows()
    expected, ids = lab.expected("legacy")
    head = json.loads((lab.work / "drive-index.json").read_bytes())["publication"]

    def stop(*args):
        raise Killed("finish_fold")
    try:
        with patch.object(index_maintenance, "finish_fold", stop):
            index_maintenance.consolidate(lab.work, head, 1024**3, "drill")
        raise AssertionError("the exchange was not interrupted")
    except Killed:
        assert (lab.work / "config/xapiandb" / latest_search.FOLDED).exists()
    preview = purge_library(lab, lab.roles["legacy"])
    lab.check_library(before - expected)
    report["legacy"] = {k: preview[k] for k in ("observations", "renderings", "shared_files_kept")}
    assert preview["renderings"] >= 1
    lab.clean_capture(lab.roles["legacy"])
    # A failure to find survivors must stop before anything is forgotten.
    present = {s["id"] for s in lab.snapshots()}
    with patch.object(purge_history, "replacement_ids", lambda snapshots: {}):
        try:
            lab.erase(lab.roles["legacy"])
            raise AssertionError("snapshots were forgotten without a recovery route")
        except ValueError as error:
            assert "strand" in str(error), error
    assert present <= {s["id"] for s in lab.snapshots()}
    result = lab.erase(lab.roles["legacy"])
    assert result["encrypted_history"] == "partial" and "older capture layout" in result["blocked"], result
    report["legacy"]["history"] = result
    # Both threads sent the same attachment. Only one of them goes.
    before = lab.rows()
    expected, _ = lab.expected("target")
    pins = {row[2] for row in expected if "/attachments/" in row[1]}
    shared = pins & {row[2] for row in before - expected}
    assert shared, "the subset has no shared attachment"
    preview = purge_library(lab, lab.roles["target"])
    assert preview["shared_files_kept"] == len(shared), preview
    lab.check_library(before - expected)
    report["shared_attachments"] = len(shared)
    lab.clean_capture(lab.roles["target"])
    assert lab.erase(lab.roles["target"])["replaced"]


def database_rows(path, ids):
    """Count one thread's rows, and hash all others."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        own, others = 0, []
        for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]
            keys = [i for i, c in enumerate(columns) if c.endswith("thread_id") or c == "session_id" or (table, c) == ("threads", "id")]
            for row in db.execute(f'SELECT * FROM "{table}"'):
                if any(row[i] in ids for i in keys):
                    own += 1
                else:
                    others.append(repr((table, row)))
        return own, hashlib.sha256("\n".join(sorted(others)).encode()).hexdigest()


def verify_databases(lab, ids, counts):
    """Every database in every remaining snapshot lost only the thread's rows."""
    seen = 0
    for info in lab.snapshots():
        listing = subprocess.check_output([*lab.restic, "ls", info["id"]], text=True).split()
        for name in listing:
            if name.endswith(".sqlite"):
                with tempfile.TemporaryDirectory(dir=lab.root / "scratch") as tmp:
                    path = Path(tmp) / Path(name).name
                    path.write_bytes(subprocess.check_output([*lab.restic, "dump", info["id"], name]))
                    assert database_rows(path, ids) == (0, counts[path.name][1]), "another session's rows changed"
                    seen += 1
    assert seen, "no database was inspected"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bb-source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("subset", type=Path, nargs="?")
    parser.add_argument("codex", type=Path, nargs="?")
    parser.add_argument("--part", choices=["target", "later", "codex", "prompts", "edges"])
    args = parser.parse_args()
    if args.bb_source:
        return bb_source(args.bb_source)
    os.umask(0o027)
    start = time.monotonic()
    report = {}
    with tempfile.TemporaryDirectory(dir=args.subset.resolve().parent, prefix="purge-drill-") as directory:
        lab = Lab(Path(directory).resolve(), args.subset.resolve(), args.codex.resolve())
        report["setup_seconds"] = round(time.monotonic() - start)
        report["observations"] = sum(lab.rows().values())
        globals()["part_" + args.part](lab, report)
    report["seconds"] = round(time.monotonic() - start)
    print(json.dumps({args.part: report}, indent=1))


if __name__ == "__main__":
    main()
