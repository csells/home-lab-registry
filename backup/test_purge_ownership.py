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

    def purge(self, thread=THREAD):
        with closing(sqlite3.connect(self.work / "locations.db")) as db:
            job = json.loads(json.dumps(thread_purge.plan(db, self.library, thread)))
            before = self.rows()
            thread_purge.rewrite_histories(self.library, job)
            for _ in range(2):  # an interrupted purge repeats this
                thread_purge.discard(db, job, self.work / "mount")
                publish(self.library, self.work / "locations.db", self.work / "mount", reuse=True, managed=True,
                        purge=thread_purge.survivors_of(job))
        thread_purge.cleanup(self.library, self.work, job["pins"])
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
        job, removed, after = self.purge()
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
        job, removed, after = self.purge()
        gone = {Path(row[1]).name for row in removed}
        self.assertEqual(gone, {"thread.json", "events.json", "fixture.jsonl", "own-run.jsonl"})
        kept = {Path(row[1]).name for row in after}
        self.assertLessEqual({"original.jsonl", "shared-workspace.jsonl"}, kept)
        self.assertEqual((job["stored_sessions"], job["stored_copies"]), (1, 1))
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
        self.purge()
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
        job, removed, after = self.purge()
        self.assertEqual({Path(row[1]).stem for row in removed}, {"thread", "events", "own", "child", "grandchild"})
        self.assertIn("fork", {Path(row[1]).stem for row in after})
        self.assertEqual(job["started_sessions"], 2)

    def test_shared_ownership_stops_before_any_change(self):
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
                with closing(sqlite3.connect(self.work / "locations.db")) as db, self.assertRaises(ValueError):
                    thread_purge.plan(db, self.library, THREAD)

    def test_prompt_history_is_rewritten_and_recoverable_from_either_copy(self):
        def prompt(i, text):
            return line(display=text, sessionId=i)
        history = prompt(T, "private") + prompt(U, "keep") + prompt(U, "mentions " + T)
        self.add("a" * 64, [*self.bb(THREAD, "claude-code", T), *self.bb(OTHER, "codex", V)], history)
        self.publish()
        job, removed, after = self.purge()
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
            job = thread_purge.plan(db, self.library, THREAD)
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

    def test_unresolvable_locations_are_noticed(self):
        needed = [("a" * 64, "/x", "1" * 64, 3), ("b" * 64, "/y", "2" * 64, None)]
        contents = {"a" * 64: {"/x": 3}, "b" * 64: {"/y": 9}, "c" * 64: {"/x": 4}}
        snapshots = [dict(id=sid) for sid in contents]
        self.assertEqual(len(purge_history.resolves(needed, contents, snapshots)), 2)
        replaced = [dict(id="b" * 64), dict(id="c" * 64, tags=["purge-origin:" + "a" * 64])]
        self.assertEqual({r[1] for r in purge_history.resolves(needed, contents, replaced)}, {"/y"})


if __name__ == "__main__":
    unittest.main()
