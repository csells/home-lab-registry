"""Read-only staged library checks and private-copy drills on real Codex exports."""
import json
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from codex_source_check import page, verify_index
from exporters import purge_filter
from thread_purge import recorded_links
from datetime import UTC, datetime


@unittest.skipUnless(os.getenv("SESSION_EXPORT_REVIEW") and os.getenv("SESSION_EXPORT_SOURCE"),
                     "needs an isolated Codex library and its frozen source")
class ExportReview(unittest.TestCase):
    def setUp(self):
        self.work = Path(os.environ["SESSION_EXPORT_REVIEW"]).resolve(strict=True)
        self.source = Path(os.environ["SESSION_EXPORT_SOURCE"]).resolve(strict=True)
        self.db = sqlite3.connect((self.work / "locations.db").as_uri() + "?mode=ro", uri=True)
        self.addCleanup(self.db.close)
        self.machine, = {r[0].split("/")[1] for r in self.db.execute("SELECT path FROM files")}

    def hits(self, **filters):
        return page(self.work, dict(op="collection-search", path="/", query="mime:*", **filters))

    def test_native_fields_and_conjunctions(self):
        self.assertEqual(verify_index(self.source, self.work, self.machine)["conjunctions"], 10)

    def test_graph_and_removal_agree(self):
        from codex_source_check import store
        with store(self.source, "state") as source:
            expected = set(source.execute("SELECT child_thread_id,parent_thread_id FROM thread_spawn_edges"))
            expected = {tuple(row) for row in expected}
        rows = self.db.execute("SELECT rowid,path,member,hash,snapshot FROM files")
        links = recorded_links(rows, self.work / "library/objects")
        actual = {(row["child"][6:], row["parent"][6:]) for row in links if row["evidence"] == "codex-spawn-edge"}
        self.assertTrue(expected == actual and expected)
        child, parent = next(iter(expected))
        self.assertTrue(self.hits(session_id=child, parent_thread_id=parent)["total"])
        self.assertTrue(self.hits(session_id=parent, child_thread_id=child)["total"])
        self.assertFalse(self.hits(session_id=child, child_thread_id=parent)["total"])

    def test_turns_and_retained_pins(self):
        turns = set()
        for path in (self.source / ".codex").rglob("rollout-*.jsonl"):
            with path.open("rb") as stream:
                for row in map(json.loads, stream):
                    if row.get("type") == "turn_context":
                        payload = row["payload"]
                        turns.add((payload["turn_id"], payload["model"], payload.get("effort", payload.get("reasoning_effort"))))
        self.assertTrue(turns and turns == set(self.db.execute("SELECT turn_id,model,effort FROM turn_settings")))
        turn, model, effort = next(t for t in turns if t[2])
        self.assertTrue(self.hits(turn_id=turn, turn_model=model, turn_effort=effort)["total"])
        self.assertFalse(self.hits(turn_id=turn, turn_model=model, turn_effort="!no-match!")["total"])
        path, pin = self.db.execute("SELECT path,hash FROM search_versions WHERE path LIKE '%/session-index.jsonl' LIMIT 1").fetchone()
        identity = path.split("/")[4]
        for history in (False, True):
            result = self.hits(session_id=identity, history=history)
            self.assertEqual(any(r["pin"] == pin for r in result["entries"]), history)


@unittest.skipUnless(os.getenv("SESSION_ROLLOUT_DELTA") and shutil.which("restic"),
                     "needs a private real multi-session rollout delta and restic")
class RolloutDrill(unittest.TestCase):
    def test_positive_scan_releases_lock_and_preserves_other_sessions(self):
        from purge_history import inventory, mentioned, run
        from purge_scan import Probe
        from exporters.session_files import verify
        source = Path(os.environ["SESSION_ROLLOUT_DELTA"]).resolve(strict=True)
        verify(source)
        manifest = json.loads((source / "manifest.json").read_bytes())
        self.assertTrue(all("/streams/" in r["path"] for r in manifest["files"]))
        owner = purge_filter.path_identity(manifest["files"][0]["path"])
        tokens = {purge_filter.session_token(*owner)}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            password = root / "secret"
            password.write_text(os.urandom(32).hex())
            cmd = ["restic", "-q", "--no-cache", "--repo", str(root / "repo"), "--password-file", str(password)]
            run(cmd, "init")
            copy = root / "test"
            shutil.copytree(source, copy)
            run(cmd, "backup", str(copy / "codex-projection"))
            old, = inventory(cmd)
            self.assertTrue(mentioned(cmd, old, Probe(tokens)))
            self.assertFalse(run(cmd, "list", "locks").strip())
            self.assertTrue(purge_filter.filter_source(copy, copy, "native", tokens))
            verify(copy)
            after = json.loads((copy / "manifest.json").read_bytes())
            expected = {k: v for k, v in manifest["revisions"].items() if purge_filter.path_identity(k) != owner}
            self.assertTrue(after["revisions"] == expected and 0 < len(after["files"]) < len(manifest["files"]))
            run(cmd, "backup", str(copy / "codex-projection"))
            new, = inventory(cmd).keys() - {old}
            self.assertFalse(mentioned(cmd, new, Probe(tokens)))
            run(cmd, "forget", old)
            run(cmd, "prune", "--max-unused", "0")
            run(cmd, "check", "--read-data")
            self.assertTrue(set(inventory(cmd)) == {new})


@unittest.skipUnless(os.getenv("SESSION_EXPORT_REVIEW"), "needs staged real rollouts")
class SessionGates(unittest.TestCase):
    def setUp(self):
        self.work = Path(os.environ["SESSION_EXPORT_REVIEW"]).resolve(strict=True)
        self.db = sqlite3.connect((self.work / "locations.db").as_uri() + "?mode=ro", uri=True)
        self.addCleanup(self.db.close)

    def test_text_must_belong_to_filtered_turn(self):
        import re
        from collections import defaultdict
        words = defaultdict(set)
        for path, local in self.db.execute("SELECT path,local FROM search_files WHERE path LIKE '%/streams/%'"):
            active = None
            with open(local, "rb") as stream:
                for row in map(json.loads, stream):
                    data = row["payload"]
                    if row["type"] == "turn_context":
                        active = data["turn_id"]
                    elif data.get("type") in ("task_complete", "task_started", "turn_aborted"):
                        active = None
                    elif active and row["type"] == "response_item" and data.get("type") == "message":
                        for item in data["content"]:
                            words[path, active].update(re.findall(r"\b[a-z]{6,}\b", item.get("text", "").lower()))
        examples = 0
        for (path, turn), values in words.items():
            other = next((key for key in words if key[0] == path and key[1] != turn), None)
            if not other or not values - words[other]:
                continue
            query = max(sorted(values - words[other]), key=len)
            def hits(t):
                return page(self.work, dict(op="collection-search", path="/", query=query, turn_id=t))
            result = hits(turn)
            self.assertGreater(result["total"], 0)
            self.assertEqual(hits(other[1])["total"], 0)
            self.assertTrue(all(r.get("turn_id") == turn and r["turn_offset"] >= 0 for r in result["entries"]))
            examples += 1
            if examples == 3:
                break
        self.assertEqual(examples, 3)

    def test_settings_cover_items_before_the_context_record(self):
        # A native task can emit messages before its turn_context. Only one
        # unambiguous setting within the same stream may supply missing fields.
        prelude = self.db.execute("""SELECT e.turn_id, e.offset, t.model, t.effort FROM turn_events e
            JOIN turn_settings t USING(source,turn_id)
            WHERE e.offset<t.offset AND t.model IS NOT NULL AND t.effort IS NOT NULL LIMIT 1""").fetchone()
        self.assertTrue(prelude)
        turn, offset, model, effort = prelude
        hits = page(self.work, dict(op="collection-search", path="/", query="mime:*",
                                    turn_id=turn, turn_model=model, turn_effort=effort))
        self.assertTrue(any(r.get("turn_offset") == offset for r in hits["entries"]))

    def test_every_retained_revision_has_a_reverse_lookup(self):
        from thread_purge import identity
        expected = {(path, member, pin, sid, ":".join(identity(path))) for path, member, pin, sid in
                    self.db.execute("SELECT path,member,hash,snapshot FROM files")}
        self.assertTrue(expected and expected == set(self.db.execute(
            "SELECT path,member,hash,snapshot,owner FROM session_objects")))

    def test_indexed_preview_and_late_replay(self):
        from archive_index import register
        from thread_purge import discard, plan
        from unittest.mock import patch
        # All mutations, including rejecting a late replay, are on a disposable locator.
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "test.db"
            trial = sqlite3.connect(target)
            try:
                self.db.backup(trial)
                library = self.work / "library"
                owner = trial.execute("""SELECT owner FROM session_objects s JOIN turn_events e ON s.path=e.source
                    GROUP BY owner ORDER BY count(*) DESC LIMIT 1""").fetchone()[0]
                with patch("thread_purge.object_file", side_effect=AssertionError("payload read")):
                    job = plan(trial, library, owner, [owner])
                trial.execute("BEGIN")
                trial.execute("ALTER TABLE session_objects RENAME TO disabled")
                full = plan(trial, library, owner, [owner])
                trial.rollback()
                self.assertTrue(full == job)
                before = set(trial.execute("SELECT owner,hash FROM session_objects WHERE owner<>?", (owner,)))
                affected = set(r[0] for r in job["rows"])
                discard(trial, job, self.work / "mount")
                discard(trial, job, self.work / "mount")
                for table in ("turn_ranges", "turn_events", "turn_settings"):
                    self.assertFalse(affected.intersection(r[0] for r in trial.execute(f"SELECT source FROM {table}")))
                self.assertFalse(trial.execute("SELECT rowid FROM turn_terms EXCEPT SELECT id FROM turn_events").fetchall())
                for path, member, pin, sid in job["rows"]:
                    manifest, stamp = trial.execute("SELECT manifest,stamp FROM publications WHERE snapshot=?", (sid,)).fetchone()
                    register(target, sid, manifest, stamp, [(path, member, pin)], (self.work / "mount" / sid).resolve(),
                             proof="capture")
                self.assertFalse(affected.intersection(r[0] for r in trial.execute("SELECT path FROM files")))
                self.assertTrue(before and before == set(trial.execute("SELECT owner,hash FROM session_objects")))
            finally:
                trial.close()


@unittest.skipUnless(os.getenv("SESSION_ROLLOUT_DELTA") and os.getenv("SESSION_EXPORT_SOURCE"),
                     "needs a verified previous checkpoint and real Codex stores")
class TransportDrill(unittest.TestCase):
    def test_idle_transport_and_retry(self):
        import subprocess
        import sys
        tools = Path(__file__).parent / "exporters"
        source = Path(os.environ["SESSION_EXPORT_SOURCE"]).resolve(strict=True)
        with tempfile.TemporaryDirectory() as scratch:
            base = Path(scratch)
            def store(stem):
                match, = (source / ".codex").glob(stem + "_*.sqlite")
                return str(match.relative_to(source))
            rules = dict(codex_sessions=dict(state=store("state"), history=store("thread_history"), goals=store("goals")),
                         file_globs=[".codex/*.jsonl", ".codex/sessions/**/rollout-*.jsonl"])
            config = base / "rules.json"
            config.write_text(json.dumps(rules))
            argv = [sys.executable, "-B", str(tools / "session_files.py"), "--root", str(source),
                    "--config", str(config), "--since", "-"]
            previous = (Path(os.environ["SESSION_ROLLOUT_DELTA"]) / "manifest.json").read_bytes()
            sys.path.insert(0, str(tools))
            try:
                import collect_plan
                def collect(name, prior):
                    folder = base / name
                    folder.mkdir()
                    stats = collect_plan.collect_one(dict(id="native", kind="native", command=argv,
                                                         incremental=True, session_delta=True), folder, prior)
                    raw = (folder / "native/manifest.json").read_bytes()
                    return raw, stats
                initial, _ = collect("first", previous)
                idle, stats = collect("idle", initial)
                retry, again = collect("retry", initial)
                self.assertTrue(idle == retry)
                self.assertEqual(stats["payload_bytes"], 0)
                self.assertLess(stats["transfer_bytes"], len(initial) // 10)
                self.assertTrue(json.loads(idle)["revisions"] == json.loads(previous)["revisions"])
                self.assertEqual(again["transfer_bytes"], stats["transfer_bytes"])
                self.assertLess(stats["checkpoint_bytes"], len(initial) // 2)
                import session_delta
                base_manifest = json.loads(previous)
                delta = session_delta.encode(json.loads(initial), base_manifest)
                with self.assertRaisesRegex(ValueError, "checkpoint"):
                    session_delta.decode(delta, json.loads(initial))
                delta = session_delta.encode(json.loads(initial), base_manifest)
                delta["coverage"].pop("codex_groups")
                with self.assertRaisesRegex(ValueError, "reconstruction"):
                    session_delta.decode(delta, base_manifest)
                print("Idle transfer", stats["transfer_bytes"], "checkpoint", stats["checkpoint_bytes"],
                      "reads", stats["read_chars"])
            finally:
                sys.path.remove(str(tools))


@unittest.skipUnless(os.getenv("SESSION_EXPORT_REVIEW"), "needs staged native rollouts")
class RangeDrill(unittest.TestCase):
    def test_context_crosses_capture_boundary_and_rewrite_retires_tail(self):
        from latest_search import publish_fields, search_members
        import hashlib
        work = Path(os.environ["SESSION_EXPORT_REVIEW"])
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            path, member, local = db.execute("""SELECT f.path,f.member,s.local FROM files f
                JOIN search_files s USING(path,hash) JOIN turn_settings t ON t.source=f.path
                GROUP BY f.path ORDER BY count(*) DESC LIMIT 1""").fetchone()
        content = Path(local).read_bytes()
        lines = content.splitlines(keepends=True)
        cut = next(i for i, line in enumerate(lines) if json.loads(line)["type"] == "turn_context")
        split = sum(map(len, lines[:cut + 1]))
        with tempfile.TemporaryDirectory() as folder, closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE search_files(path TEXT PRIMARY KEY)")
            paths = {}
            def part(start, end, stamp):
                raw = content[start:end]
                pin = hashlib.sha256(raw).hexdigest()
                paths[pin] = Path(folder) / pin
                paths[pin].write_bytes(raw)
                leaf = f"-{start:016x}-{end:016x}.jsonl"
                return dict(path=path[:-40]+leaf, member=member[:-40]+leaf, stamp=stamp,
                            snapshot=pin, hash=pin, bytes=len(raw))
            first = part(0, split, 1)
            last = part(split, len(content), 2)
            publish_fields(db, [first], paths)
            publish_fields(db, [first, last], paths)
            expected = json.loads(lines[cut])["payload"]
            self.assertTrue(db.execute("SELECT 1 FROM turn_events WHERE source=? AND model=? AND turn_id=?",
                                       (last["path"], expected["model"], expected["turn_id"])).fetchone())
            full = part(0, len(content), 3)
            current = list(search_members([first, last, full]))
            self.assertTrue(current == [full])
            self.assertEqual(len(list(search_members([full, part(0, 0, 4)]))), 0)
            self.assertTrue(list(search_members([first, last, part(split, split, 3)])) == [first])


@unittest.skipUnless(os.getenv("SESSION_ROLLOUT_DELTA"), "needs verified real session ranges")
class SessionLifecycle(unittest.TestCase):
    def test_removal_survives_cold_rebuild(self):
        """Use only disposable copies. The original receipt and objects stay read-only."""
        import hashlib
        import time
        from io import BytesIO
        from archive_index import indexed
        from latest_search import publish_latest
        from local_archive import publish, serve
        from receive_search_receipt import register_sources, save
        from thread_purge import purge
        import searchable_text

        source = Path(os.environ["SESSION_ROLLOUT_DELTA"]).resolve(strict=True)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            (work / "locations.lock").touch()
            conf = work / "config"
            mount = work / "mount"
            dbpath = work / "locations.db"
            library = work / "library"
            shutil.copytree(Path(__file__).parent / "recoll", conf)
            searchable_text.configure(conf, (conf / "recoll.conf").read_bytes().replace(
                b"${ARCHIVE_SNAPSHOT_MOUNT}", bytes(mount)))
            def deliver():
                raw = (source / "manifest.json").read_bytes()
                pin = hashlib.sha256(raw).hexdigest()
                cap = dict(sources={"native": dict(kind="native", sha256=pin)})
                dest = mount / pin / "sessions"
                shutil.copytree(source, dest / "native")
                register_sources(work, dest, Path("/sessions"), cap, pin, pin,
                                 datetime.fromtimestamp(source.stat().st_mtime, UTC).isoformat(),
                                 {"native": dict(machine=os.uname().nodename, kind="native")}, {})
                stats = publish_latest(dbpath, conf, mount)
                publish(library, dbpath, mount, reuse=True, managed=True)
                save(work / "drive-index.json", dict(snapshot=pin, publication=stats))
                shutil.rmtree(dest)

            deliver()
            with closing(sqlite3.connect(dbpath)) as db:
                owners = dict(db.execute("SELECT owner,hash FROM session_objects"))
                owner = db.execute("""SELECT owner FROM session_objects JOIN turn_events ON source=path
                                      GROUP BY owner ORDER BY count(*) DESC LIMIT 1""").fetchone()[0]
                survivor, kept = next((k, v) for k, v in owners.items() if k != owner)
            config = dict(work=str(work), library=str(library))
            request = dict(root=owner, sessions=[owner])
            preview = purge(config, request)
            self.assertEqual(preview["state"], "preview")
            with self.assertRaisesRegex(ValueError, "scope changed"):
                purge(config, dict(request, apply=hashlib.sha256(preview["digest"].encode()).hexdigest()))
            approved = dict(request, apply=preview["digest"])
            start = time.monotonic()
            self.assertEqual(purge(config, approved)["state"], "purged")
            self.assertEqual(purge(config, approved)["state"], "already_purged")
            print("Disposable removal seconds", round(time.monotonic() - start, 3))
            self.assertFalse((library / "objects" / owners[owner]).exists())
            deliver()
            publish_latest(dbpath, conf, mount, objects=library / "objects", segmented=True, rebuild=True)
            for key in (owner, survivor):
                hits = indexed(dict(op="collection-search", query="mime:*", session_id=key.split(":")[1]),
                               dbpath, None, conf)
                if key == owner:
                    self.assertFalse(hits["total"])
                else:
                    output = BytesIO()
                    serve(library, dict(op="collection-read", path=hits["entries"][0]["path"], pin=kept), output)
                    self.assertTrue(hashlib.sha256(output.getvalue()).hexdigest() == kept)
            self.assertFalse((library / "objects" / owners[owner]).exists())
