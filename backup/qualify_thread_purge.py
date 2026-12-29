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
import archive_alert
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
        rules = RULES.copy()
        if not (self.home / rules["codex_projection_database"]).exists():
            rules.pop("codex_projection_database")
        (self.root / "rules.json").write_text(json.dumps(rules))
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
                            capture_root=str(self.current), scratch=str(self.root / "scratch"), search_older_layouts=True,
                            purge_policy=str(self.root / "policy"), repository_id=repo)
        (self.root / "backrest.json").write_text(json.dumps(dict(repos=[dict(
            id=REPO, uri=str(self.root / "repo"), password=(self.root / "password").read_text())])))

    def place(self, row, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        shutil.copyfile(self.objects / row["hash"], target)

    def legacy(self):
        """Real files under their real names, one backup for each older backup that held them."""
        groups = {}
        for row in self.data["rows"]:
            if not row["member"].startswith(ROOT):
                groups.setdefault(row["snapshot"], []).append(row)
        self.legacy_ids = []
        for original, rows in sorted(groups.items()):
            tree = self.root / "legacy" / original
            for row in rows:
                self.place(row, tree / row["member"].lstrip("/"))
            self.seal(tree)
            sid = self.save(tree)
            self.legacy_ids.append(sid)
            mount = self.work / "mount" / sid
            shutil.copytree(tree, mount)
            members = [(r["path"], r["member"], receiver.file_digest(mount / r["member"].lstrip("/"))) for r in rows]
            os.umask(0o027)
            register(self.work / "locations.db", sid, "0" * 64, "2026-01-01T00:00:00Z", members, mount, proof="capture")
        with redirect_stdout(sys.stderr):
            counts = latest_search.publish_latest(self.work / "locations.db", self.work / "config", self.work / "mount",
                                                  segmented=False)
            local_archive.publish(self.library, self.work / "locations.db", self.work / "mount", managed=True)
        receiver.save(self.work / "drive-index.json", dict(snapshot=self.legacy_ids[-1], stamp="2026-01-01T00:00:00+00:00",
                                                           id="0" * 64, publication=counts))

    def save(self, tree, *tags):
        output = subprocess.check_output([*self.restic, "backup", "--json", *(a for t in tags for a in ("--tag", t)), "."],
                                         cwd=tree)
        return json.loads(output.splitlines()[-1])["snapshot_id"]

    def seal(self, tree):
        """Write the manifests the first collector left in its temporary folders."""
        import bb_history
        for capture in tree.glob("var/tmp/*/capture"):
            pins = {}
            for source in sorted(p for p in capture.iterdir() if p.is_dir()):
                files = bb_history.manifest_files(source)
                bb = source.name.startswith("bb-")
                manifest = dict(schema=1, files=files, revisions={
                    f["path"].split("/")[0] if bb else f["path"]: f["sha256"] for f in files})
                manifest.update(dict(threads=sum(f["path"].endswith("/thread.json") for f in files)) if bb
                                else dict(sqlite_databases=[], coverage={}, deferred=[]))
                (source / "manifest.json").write_text(json.dumps(manifest))
                pins[source.name] = dict(kind="bb" if bb else "native", scope=None,
                                         sha256=receiver.file_digest(source / "manifest.json"))
            if "combined" in str(capture):  # the others had no receipt over their sources
                (capture / "capture.json").write_text(json.dumps(dict(schema=1, archive=REPO, sources=pins)))

    def older_forms(self, thread):
        """Backups the library never indexed: a session tree, an index checkpoint, a search index and loose copies."""
        from exporters import session_tree
        root = self.root / "forms"
        generation = root / "tree" / ROOT.strip("/")
        generation.mkdir(parents=True)
        catalog, texts = {}, []
        for row in self.data["rows"]:
            _, machine, agent, _, name, *rest = row["path"].split("/")
            if agent.endswith("-view") or not rest and "." not in name:
                continue
            identity, member = (name, "/".join(rest[1:] if rest[0] == "current" else rest[2:])) if rest else (
                Path(name).stem, "session" + Path(name).suffix)
            session_tree.add(generation / "agent-sessions", catalog, machine, agent, identity, "2026-01-01", member,
                             self.objects / row["hash"], row["hash"])
            texts.append((row["member"], (self.objects / row["hash"]).read_text(errors="replace")[:20000]))
        (generation / "session-catalog.json").write_text(json.dumps(catalog))
        (generation / "session-coverage.json").write_text(json.dumps(dict(mac=dict(other_files=[m for m, _ in texts]))))
        (generation / "capture.json").write_text(json.dumps(dict(
            schema=1, archive=REPO, sources={}, session_catalog_sha256=session_tree.digest(generation / "session-catalog.json"),
            session_coverage_sha256=session_tree.digest(generation / "session-coverage.json"))))
        forms = dict(tree=self.save(root / "tree"))

        (root / "checkpoint").mkdir()
        with tarfile.open(root / "checkpoint" / search_checkpoint.NAME, "w") as tar:
            sums = []
            for path in [self.work / "locations.db", *search_checkpoint.members(self.work)]:
                name = str(path.relative_to(self.work))
                sums.append(f"{receiver.file_digest(path)}  {name}\n")
                tar.add(path, arcname=name)
            info = tarfile.TarInfo("SHA256SUMS")
            info.size = len("".join(sums))
            tar.addfile(info, io.BytesIO("".join(sums).encode()))
        forms["checkpoint"] = self.save(root / "checkpoint", search_checkpoint.TAG)

        index = root / "index/srv/work"
        (index / "index").mkdir(parents=True)
        with closing(sqlite3.connect(index / "index/agent_search.db")) as db, db:
            db.execute("CREATE TABLE conversations(source_path TEXT, body TEXT)")
            db.executemany("INSERT INTO conversations VALUES(?,?)", texts)
        (index / "indexed-snapshots.json").write_text(json.dumps(self.legacy_ids))
        forms["index"] = self.save(root / "index")

        loose = root / "loose/var/tmp/agent-provider-audit.Drill/payload"
        others = [r for r in self.data["rows"] if "/bb/" in r["path"] and thread not in r["path"]][:4]
        for row in [*others, *(r for r in self.data["rows"] if thread in r["path"])]:
            self.place(row, loose / "evidence" / Path(row["member"]).parent.name / Path(row["member"]).name)
        storage = loose / "mac/.bb/thread-storage" / thread
        storage.mkdir(parents=True)
        (storage / "notes.md").write_text("Notes the thread kept.\n")
        files = sorted(p for p in loose.rglob("*") if p.is_file())
        (loose / "SHA256SUMS").write_text("".join(f"{receiver.file_digest(p)}  {p.relative_to(loose)}\n" for p in files))
        (loose / "files.txt").write_text("".join(f"payload/{p.relative_to(loose)}\n" for p in files))
        forms["loose"] = self.save(root / "loose")
        self.kept_loose = {str(p.relative_to(root / "loose")): receiver.file_digest(p) for p in files if thread not in str(p)}
        assert self.kept_loose and len(self.kept_loose) < len(files)
        return forms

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
        if self.data.get("history"):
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

    def request(self, thread, apply=None, extra=()):
        """The approved list, written down from the thread's known IDs."""
        sessions = {"bb:" + thread, *(f"{agent}:{i}" for agent, i in self.native.get(thread, ())), *extra}
        for row in self.data["rows"]:
            # Pi records an ID of its own inside the file that BB named.
            if any(a == "pi" and f"pi_{i}.jsonl" in row["member"] for a, i in self.native.get(thread, ())):
                with (self.objects / row["hash"]).open() as stream:
                    sessions.add("pi:" + json.loads(stream.readline())["id"])
        return dict(root="bb:" + thread, sessions=sorted(s for s in sessions if s != "pi:" + thread), apply=apply)

    def scope(self, thread):
        key = session_token("bb", thread)
        return json.loads(subprocess.check_output([str(self.root / "peer"), "purge-scope-" + key])), key

    def erase(self, thread):
        scope, key = self.scope(thread)
        return purge_history.erase(self.history, scope, key)

    def clean_capture(self, thread):
        """Exercise the scheduled collector racing ahead of the history worker."""
        scope, key = self.scope(thread)
        purge_history.install(self.history, scope, key)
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


def purge_library(lab, thread, *, kill=False, extra=()):
    known = lab.request(thread, extra=extra)
    for name in known["sessions"][:3] if len(known["sessions"]) > 1 else ():
        # Leaving out any recorded session must stop the purge and name it.
        if name != known["root"]:
            short = dict(known, sessions=[s for s in known["sessions"] if s != name])
            found = thread_purge.purge(lab.receiver, short)
            assert found["state"] == "incomplete" and name in found["missing"] or name in extra, found["state"]
    preview = thread_purge.purge(lab.receiver, known)
    assert preview["state"] == "preview", preview.get("missing", preview["state"])
    points = [(thread_purge, "discard"), (local_archive, "publish"), (latest_search, "publish_latest"),
              (index_maintenance, "consolidate"), (thread_purge, "cleanup")] if kill else []
    for module, name in points:
        real = getattr(module, name)

        def stop(*args, **kwargs):
            real(*args, **kwargs)
            raise Killed(name)
        try:
            with patch.object(module, name, stop):
                thread_purge.purge(lab.receiver, dict(known, apply=preview["digest"]))
            raise AssertionError(name + " was not reached")
        except Killed:
            assert thread_purge.purge(lab.receiver, known)["state"] == "pending"
    result = thread_purge.purge(lab.receiver, dict(known, apply=preview["digest"]))
    assert result["state"] == "purged", result
    assert thread_purge.purge(lab.receiver, dict(known, apply=preview["digest"]))["state"] == "already_purged"
    return {k: v for k, v in preview.items() if k not in ("scope", "digest")}


def erase_interrupted(lab, thread, backups=40):
    """Die after every change to the repository, up to BACKUPS of one kind, until one run finishes."""
    kills = []
    real = purge_history.run

    def run(command, *args, **kwargs):
        output = real(command, *args, **kwargs)
        if args[0] in ("backup", "forget") and kills.count(args[0]) < backups or args[0] == "prune" and "prune" not in kills:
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
    # Dropping that capture now would lose whatever else only it holds.
    before_erase = {s["id"] for s in lab.snapshots()}
    assert lab.erase(lab.roles["target"])["encrypted_history"] == "awaiting_delivery"
    assert before_erase == {s["id"] for s in lab.snapshots()}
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


def part_family(lab, report):
    """A Codex thread and its children, old enough to be in backups of an earlier layout."""
    before = lab.rows()
    expected, ids = lab.expected("family")
    counts = {name: database_rows(lab.home / ".codex" / name, ids) for name in
              ("state_5.sqlite", "thread_history_1.sqlite")}
    report["family"] = purge_library(lab, lab.roles["family"])
    assert report["family"]["sessions"] == len(lab.native[lab.roles["family"]]) + 1 > 2
    lab.check_library(before - expected)
    lab.clean_capture(lab.roles["family"])
    result = lab.erase(lab.roles["family"])
    # This thread is old enough to be in backups of an earlier layout.
    assert result["encrypted_history"] == "purged" and result["older_replaced"] >= 1, result
    verify_databases(lab, ids, counts)
    assert not lab.residue(ids), lab.residue(ids)


def part_prompts(lab, report):
    """A second purge over already rewritten snapshots, and a shared Claude history."""
    purge_library(lab, lab.roles["target"])
    lab.clean_capture(lab.roles["target"])
    assert lab.erase(lab.roles["target"])["replaced"]
    # A real Claude session from the shared prompt history stands in for the
    # native session of another thread. No BB thread in the archive has one.
    prompts = Counter(m[len(thread_purge.VIRTUAL):].split("/")[0] for _, m, _, _ in lab.rows()
                      if m.startswith(thread_purge.VIRTUAL))
    session = prompts.most_common(1)[0][0]
    thread = lab.roles["shared"]
    before = lab.rows()
    own, mine = lab.expected("shared")
    preview = purge_library(lab, thread, kill=True, extra=["claude-code:" + session])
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


def part_older(lab, report):
    """Backups in every older form, and an index exchange interrupted before the purge."""
    forms = lab.older_forms(lab.roles["legacy"])
    before = lab.rows()
    expected, ids = lab.expected("legacy")
    older = [s for s in lab.legacy_ids if any(row[3] == s for row in expected)]
    stored = {s: purge_history.stored(lab.restic, s) for s in (*lab.legacy_ids, *forms.values())}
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
    result, report["kills"] = erase_interrupted(lab, lab.roles["legacy"], backups=2)
    assert result["encrypted_history"] == "purged" and not result["unrecoverable"], result
    report["legacy"]["history"] = result
    report["quotes"] = sorted(lab.residue(ids))
    assert not [n for n in report["quotes"] if any(i in n for i in ids)], report["quotes"]
    # Every backup lost this thread's files and nothing else.
    moved = restore_drive.replacement_ids(lab.snapshots())
    assert {forms["tree"], forms["loose"], *older} <= moved.keys(), "an older backup was not rewritten"
    present = {s["id"] for s in lab.snapshots()}
    assert not {forms["checkpoint"], forms["index"]} & present, "a derived copy still holds the thread"
    mine = {row[2] for row in expected}
    for sid in {*lab.legacy_ids, forms["tree"], forms["loose"]}:
        after = purge_history.stored(lab.restic, moved.get(sid, sid))
        lost = {n: pin for n, pin in stored[sid].items() if after.get(n) != pin}
        notes = {n for n in lost if n in after and Path(n).name in (
            "manifest.json", "capture.json", "session-catalog.json", "session-coverage.json", "files.txt", "SHA256SUMS")}
        assert after.keys() <= stored[sid].keys(), "a rewrite added files"
        stray = {n for n in lost.keys() - notes if lost[n] not in mine and not any(i in n for i in ids)}
        assert not stray, f"another session's files changed: {sorted(stray)[:5]}"
    after = purge_history.stored(lab.restic, moved[forms["loose"]])
    assert all(after.get("/" + n) == pin for n, pin in lab.kept_loose.items())
    lab.restore(result["recovery_checkpoint"])


def part_edges(lab, report):
    """Two threads sent the same attachment. Only one of them goes."""
    purge_library(lab, lab.roles["legacy"])
    lab.clean_capture(lab.roles["legacy"])
    assert lab.erase(lab.roles["legacy"])["encrypted_history"] == "purged"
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


def part_batch(lab, report):
    """Two real reviews sharing captures, a cold restart and a fresh machine restore."""
    history = lab.history
    history["delivery_lock"] = str(lab.root / "delivery.lock")
    history["index_checkpoints"] = True
    requests, ids = [], set()
    survivors = lab.rows()
    search_checkpoint.save(history)
    for role in ("target", "second"):
        thread = lab.roles[role]
        expected, mine = lab.expected(role)
        assert expected
        survivors -= expected
        ids.update(mine)
        purge_library(lab, thread)
        scope, _ = lab.scope(thread)
        request = dict(root="bb:" + thread, apply=scope["digest"])
        requests.append(request)
        assert purge_history.submit(history, request)["encrypted_history"] == "queued"
        # A positive streaming scan must release its restic lock before
        # subsequent repository operations require exclusive access.
        assert purge_history.mentioned(lab.restic, purge_history.committed(history), set(scope["tokens"]))
        assert not purge_history.run(lab.restic, "list", "locks").strip()
    try:
        purge_history.submit(history, dict(requests[0], apply=requests[1]["apply"]))
        raise AssertionError("The controller accepted another review's digest")
    except ValueError:
        pass
    with purge_history.exclusive(purge_history.queue_path(history).with_suffix(".worker")):
        try:
            purge_history.drain(history)
            raise AssertionError("Two workers entered the same repository")
        except BlockingIOError:
            pass
    # Verify a multi-directory restore against original manifest digests.
    for snapshot in lab.snapshots():
        sid = snapshot["id"]
        paths = purge_history.files(lab.restic, sid)
        group = []
        for source in ("mac-native", "bb-current"):
            directory = lab.current / source
            manifest = str(directory / "manifest.json")
            if manifest in paths:
                data = json.loads(purge_history.run(lab.restic, "dump", sid, manifest))
                group.extend((str(directory), r["path"], False, ((r["path"], r["sha256"]),))
                             for r in data["files"] if lab.roles["keep"] in r["path"] or r["path"].endswith(".jsonl"))
        if len({item[0] for item in group}) == 2:
            with purge_history.restore_batch(lab.restic, sid, lab.root / "scratch", group) as root:
                assert sum(path.is_file() for path in root.rglob("*")) == len(group)
            report["batch_files"] = len(group)
            break
    assert "batch_files" in report
    lab.check_library(survivors)
    original = purge_history.files
    inspected = []

    def track(command, sid):
        # Acquiring both nonblocking proves discovery is not holding the writers.
        with purge_history.exclusive(Path(history["delivery_lock"]), wait=False), \
                purge_history.exclusive(lab.staging / "prepare.lock", wait=False):
            inspected.append(sid)
            return original(command, sid)

    current = purge_history.committed(history)
    initial = {s["id"]: s for s in lab.snapshots()}
    report.update(snapshots_before=len(initial), survivors=sum(survivors.values()))
    real = purge_history.replace_capture
    written = []

    def interrupt(*args):
        written.append(real(*args))
        raise Killed()

    try:
        with patch.object(purge_history, "replace_capture", interrupt), patch.object(purge_history, "files", track):
            purge_history.drain(history)
        raise AssertionError("Worker waited for another capture")
    except Killed:
        assert len(written) == 1
    assert inspected[0] == current and purge_history.committed(history) == current
    assert initial.keys() <= {s["id"] for s in lab.snapshots()}
    result = purge_history.drain(history)
    assert result["encrypted_history"] == "purged" and not result["unrecoverable"], result["encrypted_history"]
    assert result["reused"] and result["replaced"] == 2
    assert written[0] in {row["id"] for row in lab.snapshots()}
    for request in requests:
        assert purge_history.submit(history, request) == result
    assert purge_history.drain(history) is None
    assert not lab.residue(ids), "Removed session still recoverable"
    lab.restore(result["recovery_checkpoint"])
    check_rollover(lab, current, initial, survivors)
    report.update(replaced=result["replaced"], reused=result["reused"], restored=True, resumed=True)


def check_rollover(lab, current, initial, survivors):
    from datetime import datetime

    replacement = purge_history.committed(lab.history)
    snapshots = {s["id"]: s for s in lab.snapshots()}
    assert current not in snapshots and replacement in snapshots
    assert restore_drive.replacement_ids(snapshots.values())[current] == replacement
    assert int(datetime.fromisoformat(initial[current]["time"]).timestamp()) == int(
        datetime.fromisoformat(snapshots[replacement]["time"]).timestamp())
    prefix = str(lab.current)
    assert {prefix + k: v for k, v in purge_history.file_set(lab.current).items()} == purge_history.stored(
        lab.restic, replacement)
    with redirect_stdout(sys.stderr):
        assert collect_plan.read_checkpoint(lab.collector, lab.staging).keys() == {"mac-native", "bb-current"}
    feed = lab.root / "feed.json"
    feed.write_text(json.dumps(lab.feed))
    assert not archive_alert.delivery_problems(feed, lab.staging)
    lab.check_library(survivors)
    # Neither an unrelated receipt nor a missing one proves this generation.
    proof = lab.staging / ("purge-delivery-" + replacement)
    hidden = proof.with_suffix(".held")
    proof.rename(hidden)
    try:
        assert "index" in archive_alert.delivery_problems(feed, lab.staging)
        if not any("archive-verified:" + REPO in (s.get("tags") or []) for s in snapshots.values()):
            try:
                search_receipt_feed.deliver(lab.feed)
                raise AssertionError("Missing verification went unnoticed")
            except ValueError as exc:
                assert "No verified Drive receipts" in str(exc)
    finally:
        hidden.rename(proof)
    with redirect_stdout(sys.stderr):
        search_receipt_feed.deliver(lab.feed)
    lab.check_library(survivors)
    lab.collect()
    assert not archive_alert.delivery_problems(feed, lab.staging)
    lab.check_library(survivors)


def part_rollover(lab, report):
    """Delay delivery, interrupt both sides of the pointer write, then purge again."""
    lab.live(0)
    original = lab.collect(deliver=False)
    first, second = lab.roles["target"], lab.roles["second"]
    purge_library(lab, first)
    before = {s["id"] for s in lab.snapshots()}
    assert lab.erase(first)["encrypted_history"] == "awaiting_delivery"
    assert {s["id"] for s in lab.snapshots()} == before
    with redirect_stdout(sys.stderr):
        search_receipt_feed.deliver(lab.feed)
    report["late_delivery"] = True
    survivors = lab.rows()
    assert any(sid == original for _, _, _, sid in survivors)
    publish = purge_history.publish_text
    for switched in (False, True):
        def stop(path, text):
            assert path == lab.staging / "committed-snapshot"
            if switched:
                publish(path, text)
            raise Killed()
        try:
            with patch.object(purge_history, "publish_text", stop):
                lab.erase(first)
            raise AssertionError("Expected a baseline switch")
        except Killed:
            assert (purge_history.committed(lab.history) != original) == switched
            assert before <= {s["id"] for s in lab.snapshots()}
            assert collect_plan.read_checkpoint(lab.collector, lab.staging)
    result = lab.erase(first)
    assert result["encrypted_history"] == "purged" and not result["unrecoverable"]
    lab.check_library(survivors)
    report["switch_interruptions"] = 2
    initial = {s["id"]: s for s in lab.snapshots()}
    current = purge_history.committed(lab.history)
    assert original not in initial and current in initial
    gone, ids = lab.expected("second")
    assert gone
    purge_library(lab, second)
    result = lab.erase(second)
    assert result["encrypted_history"] == "purged" and not result["unrecoverable"]
    assert not lab.residue(ids | lab.expected("target")[1])
    lab.restore(result["recovery_checkpoint"])
    check_rollover(lab, current, initial, survivors - gone)
    report.update(repeated=True, restored=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bb-source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("subset", type=Path, nargs="?")
    parser.add_argument("codex", type=Path, nargs="?")
    parser.add_argument("--part", choices=["batch", "rollover", "target", "later", "codex", "family", "prompts", "older", "edges"])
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
