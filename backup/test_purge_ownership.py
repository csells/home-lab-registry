"""Plan and apply a purge against a small published library. Needs no search tools."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from archive_index import register
from exporters.purge_filter import session_token
from local_archive import publish
from prompt_history import rows as prompt_rows
import purge_history
from restore_drive import ingest, originals, replacement_ids
import thread_purge

T, U, V, INNER = (f"{n * 8}-0000-4000-8000-000000000000" for n in "1234")
THREAD, OTHER = "thr_target", "thr_other"
ROOT = "/capture/current/"
STAMP = "2026-12-01T00:00:00Z"


def line(**row):
    return json.dumps(row) + "\n"


def codex(identity, text="x"):
    return line(type="session_meta", payload=dict(id=identity)) + line(type="event", text=text)


def started(identity, parent, field="parent_thread_id"):
    return line(type="session_meta", payload={"id": identity, field: parent}) + line(type="event")


class PurgePlanTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.work, self.library = self.root / "work", self.root / "library"
        (self.work / "mount").mkdir(parents=True)
        read = Path.read_text
        machine = patch.object(Path, "read_text", lambda path, *a, **k: "machine" if str(path) == "/etc/machine-id"
                               else read(path, *a, **k))
        machine.start()
        self.addCleanup(machine.stop)

    def bb(self, thread, provider, *sessions, attachment=None):
        base = f"/mac/bb/2026-12-01/{thread}/current/"
        member = f"{ROOT}bb/{thread}/"
        yield base + "thread.json", member + "thread.json", line(id=thread, providerId=provider)
        yield base + "events.json", member + "events.json", json.dumps(
            [dict(threadId=thread, providerThreadId=s, text="quotes " + T) for s in sessions])
        if attachment:
            yield base + "attachments/" + attachment, member + "attachments/" + attachment, "same bytes"

    def native(self, provider, identity, name, text, member="session.jsonl"):
        return f"/mac/{provider}/2026-12-01/{identity}/current/{member}", ROOT + "mac/" + name, text

    def add(self, sid, entries, history=None):
        base = self.work / "mount" / sid
        members = []
        for path, member, text in entries:
            file = base / member.lstrip("/")
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
            members.append((path, member, hashlib.sha256(text.encode()).hexdigest()))
        if history:
            physical = ROOT + "mac/.claude/history.jsonl"
            file = base / physical.lstrip("/")
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(history)
            members += prompt_rows("mac", {}, base, physical, hashlib.sha256(history.encode()).hexdigest(), audit={})
        register(self.work / "locations.db", sid, "f" * 64, STAMP, members, base, proof="capture")

    def publish(self):
        with closing(sqlite3.connect(self.work / "locations.db")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS search_files(path TEXT PRIMARY KEY,hash TEXT,bytes INTEGER,local TEXT)")
            db.execute("INSERT OR IGNORE INTO search_files SELECT path,hash,bytes,local FROM files")
        publish(self.library, self.work / "locations.db", self.work / "mount", managed=True)

    def rows(self):
        with closing(sqlite3.connect(self.work / "locations.db")) as db:
            return set(db.execute("SELECT path,member,hash,snapshot FROM files"))

    def plan(self, *sessions, kept=(), files=()):
        with closing(sqlite3.connect(self.work / "locations.db")) as db:
            return thread_purge.plan(db, self.library, "bb:" + THREAD, ["bb:" + THREAD, *sessions], kept, files)

    def missing(self, *sessions, **options):
        with self.assertRaises(thread_purge.Incomplete) as caught:
            self.plan(*sessions, **options)
        return caught.exception.missing

    def file(self, name):
        """The archive row of one captured file, as the case tool lists it."""
        row, = {row[:3] for row in self.rows() if row[1].endswith(name)}
        return row

    def purge(self, *sessions, **options):
        job = json.loads(json.dumps(self.plan(*sessions, **options)))
        with closing(sqlite3.connect(self.work / "locations.db")) as db:
            before = self.rows()
            thread_purge.rewrite_histories(self.library, job)
            for _ in range(2):  # an interrupted purge repeats this
                thread_purge.discard(db, job, self.work / "mount")
                publish(self.library, self.work / "locations.db", self.work / "mount", reuse=True, managed=True,
                        purge=thread_purge.survivors_of(job))
        thread_purge.cleanup(self.library, self.work, job["pins"], job["rows"])
        thread_purge.compact(self.work / "locations.db")
        after = self.rows()
        for path, member, pin, _ in after:
            raw = (self.library / "objects" / pin).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), pin)
        return job, before - after, after

    def test_exact_scope_with_alias_rendering_and_shared_attachment(self):
        bridge = ".bb/plugins/provider-pi/bridge-data/sessions/pi_{}.jsonl"
        header = line(type="session", version=3, cwd="/", id=INNER) + line(type="message", text="secret")
        pin = hashlib.sha256(header.encode()).hexdigest()
        view = "# Pi\n\nSource: {}\nSource SHA-256: {}\n\nsecret\n"
        keep = [*self.bb(OTHER, "codex", U, attachment="b"), self.native("codex", U, "u.jsonl", codex(U, THREAD)),
                ("/mac/pi-view/unknown-start/other.md", ROOT + "mac/v2.md", view.format(bridge.format(V), "0" * 64))]
        self.add("a" * 64, keep + [
            *self.bb(THREAD, "pi", "pi_" + T, attachment="a"), self.native("pi", T, bridge.format(T), header),
            self.native("pi", INNER, "copied-elsewhere.jsonl", header + line(more=1), "streams/x/copied.jsonl"),
            ("/mac/pi-view/unknown-start/view.md", ROOT + "mac/v1.md", view.format("moved.jsonl", pin))])
        self.publish()
        self.assertEqual(self.missing(), ["pi:" + T, "pi:" + INNER])
        job, removed, after = self.purge("pi:" + T, "pi:" + INNER)
        self.assertEqual({row[1] for row in after}, {member for _, member, _ in keep})
        self.assertEqual((job["renderings"], job["shared_files_kept"], len(removed)), (1, 1, 6))
        self.assertEqual(len(list((self.library / "objects").glob("?" * 64))), len({row[2] for row in after}))
        self.assertNotIn(THREAD, "".join(row[0] + row[1] for row in after))

    def test_copies_of_other_sessions_in_thread_storage(self):
        store = f".bb/thread-storage/{THREAD}/"
        self.add("a" * 64, [
            *self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", V),
            self.native("codex", U, store + "fixture.jsonl", codex(U), "streams/1/fixture.jsonl"),
            self.native("codex", U, ".codex/original.jsonl", codex(U, "longer")),
            self.native("codex", V, store + "shared-workspace.jsonl", codex(V)),
            self.native("codex", INNER, store + "own-run.jsonl", codex(INNER))])
        self.publish()
        # A folder is not proof. Without a listed file or session these all stay.
        self.assertEqual({Path(row[1]).name for row in self.plan("codex:" + T)["rows"]}, {"thread.json", "events.json"})
        job, removed, after = self.purge("codex:" + T, "codex:" + INNER, files=[self.file("fixture.jsonl")])
        gone = {Path(row[1]).name for row in removed}
        self.assertEqual(gone, {"thread.json", "events.json", "fixture.jsonl", "own-run.jsonl"})
        kept = {Path(row[1]).name for row in after}
        self.assertLessEqual({"original.jsonl", "shared-workspace.jsonl"}, kept)
        # The other copy has different text, so this one was the only copy of its own.
        self.assertEqual((job["copies"], len(job["only_copies"])), (1, 1))
        self.assertNotIn(session_token("codex", U), job["scope"]["tokens"])

    def test_earlier_updates_leave_no_trace_in_the_locator(self):
        self.add("a" * 64, [*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", U)])
        self.publish()
        path = self.work / "locations.db"
        with closing(sqlite3.connect(path)) as db, db:  # an ordinary republication
            db.executemany("INSERT INTO search_files VALUES(?,?,0,'x')", ((f"/old/{T}/{n}", "0") for n in range(500)))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA secure_delete=OFF")  # some distributions turn it on
            db.execute("DELETE FROM search_files WHERE path LIKE '/old/%'")
        self.assertIn(T.encode(), path.read_bytes())
        self.purge("codex:" + T)
        held = b"".join(p.read_bytes() for p in self.work.glob("locations.db*"))
        self.assertNotIn(T.encode(), held)
        self.assertNotIn(THREAD.encode(), held)

    def test_sessions_the_thread_started_go_and_forks_stay(self):
        child, grandchild, fork = (f"{n * 8}-0000-4000-8000-000000000000" for n in "567")
        family = dict(own=(T, codex(T)), child=(child, started(child, T)), fork=(fork, started(fork, T, "forked_from_id")),
                      grandchild=(grandchild, started(grandchild, child)))
        self.add("a" * 64, [*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", U),
                            *(self.native("codex", i, name + ".jsonl", text) for name, (i, text) in family.items())])
        self.publish()
        both = ["codex:" + child, "codex:" + grandchild]
        self.assertEqual(self.missing("codex:" + T), both)
        with self.assertRaisesRegex(ValueError, "decided to keep"):
            self.plan("codex:" + T, kept=both)
        job, removed, after = self.purge("codex:" + T, *both)
        self.assertEqual({Path(row[1]).stem for row in removed}, {"thread", "events", "own", "child", "grandchild"})
        self.assertIn("fork", {Path(row[1]).stem for row in after})

    def test_recorded_threads_and_launches_must_be_listed(self):
        child = "thr_child"
        path, member, _ = next(self.bb(child, "codex", U))
        journal = line(phase="started", hook=dict(source="startup"), observations={},
                       launch=dict(session="claude-code:" + V, inherited=["bb:" + child]))
        self.add("a" * 64, [*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", INNER),
                            (path, member, line(id=child, providerId="codex", parentThreadId=THREAD)),
                            *list(self.bb(child, "codex", U))[1:],
                            self.native("claude-code", V, ".local/share/agent-archive/native-retention/x/hooks.jsonl",
                                        journal, "hooks.jsonl")])
        self.publish()
        self.assertEqual(self.missing("codex:" + T), ["bb:" + child, "claude-code:" + V])
        self.assertEqual(self.missing("codex:" + T, "bb:" + child, kept=["claude-code:" + V]), ["codex:" + U])
        # A launch record can be stale, so a person may keep that session.
        _, removed, after = self.purge("codex:" + T, "bb:" + child, "codex:" + U, kept=["claude-code:" + V])
        self.assertIn("hooks.jsonl", {Path(row[1]).name for row in after})
        self.assertEqual(len(removed), 4)

    def test_only_unique_identifiers_stand_for_a_session(self):
        store = f".bb/thread-storage/{THREAD}/"
        far = "/other/goose/2026-12-01/7/current/7.jsonl", ROOT + "other/7.jsonl", "unrelated"
        self.add("a" * 64, [*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", V), far,
                            self.native("goose", "7", store + "7.jsonl", "mine", "7.jsonl")])
        self.publish()
        with self.assertRaisesRegex(ValueError, "unique"):
            self.plan("codex:" + T, "goose:7")
        job, removed, after = self.purge("codex:" + T, files=[self.file(store + "7.jsonl")])
        self.assertIn(far[1], {row[1] for row in after})
        # The same number later, on any machine, is another conversation.
        self.add("b" * 64, [("/mac/goose/2026-12-09/7/current/7.jsonl", ROOT + "mac/7.jsonl", "a later session")])
        self.assertEqual(sum("goose" in row[0] for row in self.rows()), 2)

    def test_the_longer_copy_of_a_kept_session_is_declared(self):
        full = codex(U) + line(type="event", text="only here")
        self.add("a" * 64, [*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", V),
                            self.native("codex", U, "short.jsonl", codex(U)),
                            self.native("codex", U, "full.jsonl", full, "full.jsonl")])
        self.publish()
        self.assertEqual([m for _, m, _ in self.plan("codex:" + T, files=[self.file("full.jsonl")])["only_copies"]],
                         [ROOT + "mac/full.jsonl"])
        self.assertEqual(self.plan("codex:" + T, files=[self.file("short.jsonl")])["only_copies"], [])

    def test_a_tree_someone_keeps_loses_only_the_thread(self):
        self.add("a" * 64, [*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", U),
                            self.native("codex", T, "t.jsonl", codex(T)), self.native("codex", U, "u.jsonl", codex(U))])
        self.publish()
        kept = (self.library / "current").resolve()
        (kept / ".drive-managed").unlink()
        self.add("b" * 64, [self.native("codex", V, "v.jsonl", codex(V))])
        self.publish()
        pin = self.file("t.jsonl")[2]
        os.link(self.library / "objects" / pin, self.library / "objects/tmpleft")
        job = self.plan("codex:" + T)
        thread_purge.require_removable(self.library, self.work, job)
        os.link(self.library / "objects" / pin, self.root / "elsewhere")
        with self.assertRaisesRegex(ValueError, "outside"):
            thread_purge.require_removable(self.library, self.work, job)
        (self.root / "elsewhere").unlink()
        before = {p for p in kept.rglob("*") if p.is_file()}
        self.purge("codex:" + T)
        gone = {p.name for p in before if not p.exists()}
        self.assertEqual(gone, {"thread.json", "events.json", "session.jsonl"})
        text = (kept / "manifest.jsonl").read_text()
        self.assertNotIn(THREAD, text)
        self.assertIn(OTHER, text)
        self.assertFalse((self.library / "objects" / pin).exists() or (self.library / "objects/tmpleft").exists())

    def test_shared_ownership_stops_before_any_change(self):
        listed = dict(claimed=["codex:" + U], taken_over=["codex:" + U])
        cases = dict(
            resumed=[*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", T)],
            disagreeing=[*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", U),
                         self.native("codex", T, "t.jsonl", codex(U))],
            claimed=[*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", U),
                     self.native("codex", U, "u.jsonl", codex(T))],
            taken_over=[*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", U),
                        self.native("codex", U, "u.jsonl", started(U, T))])
        for number, (name, entries) in enumerate(cases.items()):
            with self.subTest(name):
                self.work = self.root / name
                self.library = self.root / (name + "-library")
                (self.work / "mount").mkdir(parents=True)
                self.add(str(number) * 64, entries)
                self.publish()
                with self.assertRaises(ValueError) as caught:
                    self.plan("codex:" + T, *listed.get(name, ()))
                self.assertNotIsInstance(caught.exception, thread_purge.Incomplete)

    def test_prompt_history_is_rewritten_and_recoverable_from_either_copy(self):
        def prompt(i, text):
            return line(display=text, sessionId=i)
        history = prompt(T, "private") + prompt(U, "keep") + prompt(U, "mentions " + T)
        self.add("a" * 64, [*self.bb(THREAD, "claude-code", T), *self.bb(OTHER, "codex", V)], history)
        self.publish()
        job, removed, after = self.purge("claude-code:" + T)
        (old, new), = job["scope"]["histories"].items()
        self.assertEqual({row[0].split("/")[2] for row in after}, {"bb", "claude-code"})
        self.assertNotIn(b"private", b"".join(p.read_bytes() for p in (self.library / "objects").glob("?" * 64)))
        self.assertFalse((self.library / "objects" / old).exists())
        wanted = {row[2] for row in originals(self.work)}
        self.assertIn(new, wanted)
        # A replayed receipt cannot bring the longer history back.
        self.add("a" * 64, [], history)
        self.assertEqual(self.rows(), after)
        # Restore before and after the matching snapshot has been rewritten.
        import io
        import tarfile
        kept = history.split("\n", 1)[1]
        for raw in (history, kept, prompt(U, "wrong")):
            shutil_target = self.library / "objects" / new
            shutil_target.unlink(missing_ok=True)
            packed = io.BytesIO()
            with tarfile.open(fileobj=packed, mode="w") as tar:
                info = tarfile.TarInfo(new)
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw.encode()))
            packed.seek(0)
            if raw == prompt(U, "wrong"):
                with self.assertRaises(ValueError):
                    ingest(self.root, packed)
            else:
                ingest(self.root, packed)
                self.assertEqual(shutil_target.read_text(), kept)

    def test_any_unplanned_difference_rolls_back(self):
        self.add("a" * 64, [*self.bb(THREAD, "codex", T), *self.bb(OTHER, "codex", U)])
        self.publish()
        before = self.rows()
        with closing(sqlite3.connect(self.work / "locations.db")) as db:
            job = self.plan("codex:" + T)
            for rows in (job["rows"][:-1], job["rows"] + [("/mac/x/y/z", "/m", "0" * 64, "a" * 64)]):
                with self.assertRaises(ValueError):
                    thread_purge.discard(db, dict(job, rows=rows), self.work / "mount")
                self.assertEqual(self.rows(), before)
                self.assertEqual(thread_purge.exclusions(db), set())


class ReplacementTests(unittest.TestCase):
    def test_two_generations_resolve_during_an_interrupted_second_purge(self):
        a, b, c, d = (n * 64 for n in "abcd")
        def snapshot(sid, *origins):
            return dict(id=sid, tags=["purge-origin:" + o for o in origins])
        self.assertEqual(replacement_ids([snapshot(b, a)]), {a: b})
        self.assertEqual(replacement_ids([snapshot(b, a), snapshot(c, a, b)]), {a: b})
        self.assertEqual(replacement_ids([snapshot(c, a, b)]), {a: c, b: c})
        with self.assertRaises(ValueError):
            replacement_ids([snapshot(b, a), snapshot(d, a)])

    def test_a_backup_that_only_reports_a_removed_file_is_rewritten(self):
        def name(identity):
            return f".codex/sessions/rollout-2026-01-01T00-00-00-{identity}.jsonl"
        physical = Path("/capture/current")
        for field, value, expected in (
                ("coverage", dict(mac_conversations=dict(lost_members=[name(T), name(U)])), purge_history.TARGET),
                ("deferred", [name(T)], purge_history.TARGET),
                ("coverage", dict(mac_conversations=dict(lost_members=[name(U)]), selectors={"x": 1}), purge_history.OTHER)):
            with self.subTest(field, expected=expected), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                (folder / "mac").mkdir()
                manifest = folder / "mac/manifest.json"
                manifest.write_text(json.dumps({"files": [], "revisions": {}, field: value}))
                (folder / "capture.json").write_text(json.dumps(dict(schema=1, archive=purge_history.REPO, sources=dict(
                    mac=dict(kind="native", sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())))))
                tokens = {session_token("codex", T)}
                with patch.object(purge_history, "run", lambda command, verb, sid, path: (
                        folder / Path(path).relative_to(physical)).read_bytes()):
                    self.assertEqual(purge_history.inspect([], "sid", physical, tokens, folder, {}), expected)
                self.assertEqual(purge_history.filter_capture(folder, physical, tokens), expected == purge_history.TARGET)
                self.assertNotIn(T, manifest.read_text())

    def test_unresolvable_locations_are_noticed(self):
        needed = [("a" * 64, "/x", "1" * 64, 3), ("b" * 64, "/y", "2" * 64, None)]
        contents = {"a" * 64: {"/x": 3}, "b" * 64: {"/y": 9}, "c" * 64: {"/x": 4}}
        snapshots = [dict(id=sid) for sid in contents]
        self.assertEqual(len(purge_history.resolves(needed, contents, snapshots)), 2)
        replaced = [dict(id="b" * 64), dict(id="c" * 64, tags=["purge-origin:" + "a" * 64])]
        self.assertEqual({r[1] for r in purge_history.resolves(needed, contents, replaced)}, {"/y"})


if __name__ == "__main__":
    unittest.main()
