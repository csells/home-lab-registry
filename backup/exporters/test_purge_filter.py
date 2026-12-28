"""A purge removes one thread's files and rows, and nothing else."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import purge_filter
from purge_filter import OTHER, TARGET, UNRESOLVED, classify, filter_source, observation_token, session_token
import session_files

T, U, ALIAS = (f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-000000000000" for n in "123")
DAY = ".codex/sessions/2026/12/01/"
PHYSICAL = Path("/capture/current/mac")


def rollout(identity, text="hello"):
    return "".join(json.dumps(row) + "\n" for row in (
        dict(type="session_meta", timestamp="2026-12-01T00:00:00Z", payload=dict(id=identity)),
        dict(type="event", text=text)))


def codex_database(path, wal=False):
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
    db.executescript("""
        CREATE TABLE threads(id TEXT PRIMARY KEY, title TEXT, attached_thread_parent_id TEXT);
        CREATE TABLE thread_items(thread_id TEXT, item_id TEXT, item_json TEXT, PRIMARY KEY(thread_id,item_id));
        CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT);
        CREATE TABLE turns(id INTEGER PRIMARY KEY, rollout TEXT);
        CREATE TABLE facts(turn INTEGER REFERENCES turns(id) ON DELETE CASCADE, payload BLOB);
        CREATE TABLE settings(name TEXT, value TEXT);""")
    for number, identity in enumerate((T, U)):
        db.execute("INSERT INTO threads VALUES(?,?,?)", (identity, "title", T if identity == U else None))
        db.executemany("INSERT INTO thread_items VALUES(?,?,?)",
                       [(identity, str(n), f"SECRET-{identity}-{n}" + "x" * 3000) for n in range(20)])
        db.execute("INSERT INTO turns VALUES(?,?)", (number, f"/Users/me/{DAY}rollout-2026-12-01T00-00-00-{identity}.jsonl"))
        db.execute("INSERT INTO facts VALUES(?,?)", (number, identity.encode()))
    db.execute("INSERT INTO facts VALUES(NULL, x'00ff')")
    db.execute("INSERT INTO settings VALUES('note', ?)", ("another session quoted " + T,))
    db.commit()
    return db


class PurgeFilterTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name).resolve() / "mac"
        self.folder.mkdir()
        self.tokens = {session_token(p, T) for p in ("codex", "claude-code", "pi")} | {session_token("bb", "thr_target")}

    def capture(self, contents, **manifest):
        for name, data in contents.items():
            path = self.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if data is not None:
                path.write_bytes(data if isinstance(data, bytes) else data.encode())
        files = [dict(path=n, bytes=(self.folder / n).stat().st_size,
                      sha256=hashlib.sha256((self.folder / n).read_bytes()).hexdigest()) for n in contents]
        data = dict(schema=1, files=files, sqlite_databases=[], coverage={},
                    revisions={f["path"]: f["sha256"] for f in files}, **{})
        for key, value in manifest.items():
            data[key] = {**data[key], **value} if key in ("revisions", "coverage") else value
        (self.folder / "manifest.json").write_text(json.dumps(data))
        return {f["path"]: f["sha256"] for f in files}

    def purge(self, tokens=None):
        changed = filter_source(self.folder, PHYSICAL, "native", tokens or self.tokens)
        session_files.verify(self.folder)
        self.assertFalse(filter_source(self.folder, PHYSICAL, "native", tokens or self.tokens), "not idempotent")
        return changed, json.loads((self.folder / "manifest.json").read_bytes())

    def test_moved_target_is_removed_and_a_reused_name_is_kept(self):
        old = self.capture({DAY + "rollout-renamed.jsonl": rollout(T)})[DAY + "rollout-renamed.jsonl"]
        tokens = self.tokens | {observation_token(PHYSICAL / DAY / "rollout-renamed.jsonl", old)}
        (self.folder / DAY / "rollout-renamed.jsonl").unlink()
        self.capture({DAY + "rollout-moved.jsonl": rollout(T, "later"), DAY + "rollout-renamed.jsonl": rollout(U)})
        changed, data = self.purge(tokens)
        self.assertTrue(changed)
        self.assertEqual([f["path"] for f in data["files"]], [DAY + "rollout-renamed.jsonl"])
        self.assertEqual((self.folder / DAY / "rollout-renamed.jsonl").read_text(), rollout(U))

    def test_unchanged_revision_is_removed_only_for_the_reviewed_bytes(self):
        name = "copies/session.jsonl"
        self.capture({}, revisions={name: "a" * 64})
        self.assertEqual(self.purge(self.tokens | {observation_token(PHYSICAL / name, "b" * 64)})[0], False)
        self.assertEqual(self.purge(self.tokens | {observation_token(PHYSICAL / name, "a" * 64)})[1]["revisions"], {})

    def test_bridge_alias_is_not_a_conflict_but_a_real_disagreement_is(self):
        header = json.dumps(dict(type="session", version=3, cwd="/", id=ALIAS)) + "\n"
        bridge = ".bb/plugins/provider-pi/bridge-data/sessions/pi_{}.jsonl"
        self.capture({bridge.format(T): header})
        self.assertEqual(self.purge()[1]["files"], [])
        # Once the inner ID is known, another BB session's file claiming it is
        # unsettled. So is a Codex file whose name and header disagree.
        names = (bridge.format(U), DAY + f"rollout-2026-12-01T00-00-00-{U}.jsonl",
                 DAY + f"rollout-2026-12-01T00-00-00-{T}.jsonl")
        self.capture(dict(zip(names, (header, rollout(T), rollout(U)))))
        changed, data = self.purge(self.tokens | {session_token("pi", ALIAS)})
        self.assertEqual([f["path"] for f in data["files"]], list(names))
        self.assertEqual(len(data["coverage"]["purge_unresolved"]), 3)

    def test_other_conversations_that_quote_the_thread_stay(self):
        quoted = DAY + f"rollout-2026-12-01T00-00-00-{U}.jsonl"
        self.capture({quoted: rollout(U, f"see thr_target and {T}"), "renamed.jsonl": rollout(U, T)})
        self.assertEqual(self.purge()[0], False)

    def test_unowned_files_are_reported_and_never_guessed(self):
        self.capture({"export.jsonl": rollout(T) + rollout(U), ".aider.chat.history.md": f"about {T}",
                      "plain.md": "nothing here"})
        changed, data = self.purge()
        self.assertEqual(len(data["files"]), 3)
        self.assertEqual(len(data["coverage"]["purge_unresolved"]), 2)

    def test_rendering_follows_its_source(self):
        path = self.folder / "view.md"
        for identity, expected in ((T, TARGET), (U, OTHER)):
            path.write_text(f"# Pi\n\nSource: .bb/pi-bridge-sessions/pi_{identity}.jsonl\nSource SHA-256: {'0' * 64}\n\nhi\n")
            self.assertEqual(classify(self.tokens, "native", "x/view.md", path, "1" * 64, path), expected)

    def test_shared_histories_lose_only_the_threads_lines(self):
        def prompt(i, text="p"):
            return json.dumps(dict(display=text, sessionId=i)) + "\n"
        claude = prompt(U) + prompt(T) + "{broken\n" + prompt(U, T)
        index = json.dumps(dict(id=T, thread_name="x")) + "\n" + json.dumps(dict(id=U, thread_name="y")) + "\n"
        pins = self.capture({".claude/history.jsonl": claude, ".codex/session_index.jsonl": index})
        changed, data = self.purge()
        self.assertEqual((self.folder / ".claude/history.jsonl").read_text(), prompt(U) + "{broken\n" + prompt(U, T))
        self.assertEqual((self.folder / ".codex/session_index.jsonl").read_text(), index.splitlines(True)[1])
        self.assertFalse(set(data["revisions"].values()) & set(pins.values()))

    def test_shared_database_loses_only_the_threads_rows(self):
        for wal in (False, True):
            with self.subTest(wal=wal):
                name = ".codex/state_5.sqlite"
                path = self.folder / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with closing(codex_database(path, wal)) as db:
                    def rows(table, where):
                        return db.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY 1,2").fetchall()
                    keep = {t: rows(t, w) for t, w in (("threads", f"id='{U}'"), ("thread_items", f"thread_id='{U}'"),
                                                       ("turns", "id=1"), ("facts", "turn IS NOT 0"), ("settings", "1"))}
                    copies = {n: (self.folder / (name + n)).read_bytes() for n in ("", "-wal")
                              if (self.folder / (name + n)).exists()}
                for file in path.parent.glob("*"):
                    file.unlink()
                self.assertEqual("-wal" in copies, wal)
                self.capture({name + n: data for n, data in copies.items()}, sqlite_databases=[name])
                changed, data = self.purge()
                self.assertTrue(changed)
                self.assertEqual([f["path"] for f in data["files"]], [name])
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual({t: db.execute(f"SELECT * FROM {t} ORDER BY 1,2").fetchall() for t in keep}, keep)
                self.assertNotIn(f"SECRET-{T}".encode(), path.read_bytes())
                path.unlink()

    def test_sessions_the_thread_started_go_with_it(self):
        def started(identity, parent, field="parent_thread_id"):
            return json.dumps(dict(type="session_meta", payload={"id": identity, field: parent})) + "\n"
        child, grandchild, fork = (f"{n * 8}-0000-4000-8000-000000000000" for n in "567")
        tokens = purge_filter.with_children(self.tokens, [
            (f"{i}.jsonl", self.write(f"{i}.jsonl", text)) for i, text in (
                (grandchild, started(grandchild, child) + started(U, U)), (child, started(child, T)),
                (fork, started(fork, T, "forked_from_id")), (U, started(U, ALIAS)))])
        added = {session_token("codex", i) for i in (child, grandchild)}
        self.assertEqual(tokens - self.tokens, added)
        path = self.folder / "state.sqlite"
        with closing(codex_database(path)) as db, db:
            for parent, own in ((T, child), (child, grandchild), (U, fork)):
                db.execute("INSERT INTO thread_spawn_edges VALUES(?,?)", (parent, own))
                db.execute("INSERT INTO threads VALUES(?,'started',NULL)", (own,))
        self.assertTrue(purge_filter.filter_database(path, self.tokens))
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual({r[0] for r in db.execute("SELECT id FROM threads")}, {U, fork})
            self.assertEqual(db.execute("SELECT * FROM thread_spawn_edges").fetchall(), [(U, fork)])

    def write(self, name, text):
        path = self.folder / name
        path.write_text(text)
        return path

    def test_checking_a_database_leaves_no_file_behind(self):
        path = self.folder / "state.sqlite"
        codex_database(path, wal=True).close()
        self.assertEqual(path.read_bytes()[18:20], b"\2\2")
        before = path.read_bytes()
        self.assertFalse(purge_filter.filter_database(path, {session_token("codex", ALIAS)}))
        self.assertEqual([p.name for p in self.folder.iterdir()], [path.name])
        self.assertEqual(path.read_bytes(), before)

    def test_rewriting_a_database_is_repeatable(self):
        first = self.folder / "a.sqlite"
        codex_database(first).close()
        second = self.folder / "b.sqlite"
        second.write_bytes(first.read_bytes())
        for path in (first, second):
            self.assertTrue(purge_filter.filter_database(path, self.tokens))
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_unfamiliar_database_is_left_whole_and_reported(self):
        for table in ("CREATE TABLE notes(subject TEXT, body TEXT)", "CREATE VIRTUAL TABLE notes USING fts5(subject, body)"):
            with self.subTest(table=table):
                path = self.folder / "x.sqlite"
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute(table)
                    db.execute("INSERT INTO notes VALUES(?, 'body')", (T,))
                    if "VIRTUAL" in table:
                        db.execute("CREATE TABLE threads(id TEXT)")
                        db.execute("INSERT INTO threads VALUES(?)", (T,))
                raw = path.read_bytes()
                self.capture({"x.sqlite": raw}, sqlite_databases=["x.sqlite"])
                changed, data = self.purge()
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(len(data["coverage"]["purge_unresolved"]), 1)
                path.unlink()

    def test_reports_forget_the_thread(self):
        mine, other = (DAY + f"rollout-2026-12-01T00-00-00-{i}.jsonl" for i in (T, U))
        report = dict(members=[mine, other], streams=[mine, other], lost_members=[mine, "lost"], unclassified=[mine],
                      stores={}, nested=[{"deep": [mine]}])
        self.capture({mine: rollout(T), other: rollout(U)}, coverage=dict(
            mac_conversations=report, native_retention=dict(journals={mine: dict(status="gap")})))
        changed, data = self.purge()
        self.assertNotIn(T, json.dumps(data))
        self.assertEqual(data["coverage"]["mac_conversations"]["lost_members"], ["lost"])

    def test_bb_thread_and_only_that_thread(self):
        import bb_history
        ledger = subprocess.check_output([sys.executable, "-c", "from bb_event_ledger import Ledger; import json; print(json.dumps(Ledger().receipt()))"],
                                         cwd=Path(__file__).parent)
        for thread in ("thr_target", "thr_targeted"):
            for leaf, text in (("thread.json", "{}"), ("events.json", "[]"), ("attachments/a", "same bytes")):
                path = self.folder / thread / leaf
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        files = bb_history.manifest_files(self.folder)
        pins = {f["path"]: f["sha256"] for f in files}
        threads = ("thr_target", "thr_targeted")
        data = dict(schema=1, files=files, threads=2, observed_threads=2, missing_attachments=0, association_count=2,
                    revisions={t: "r" for t in threads}, event_ledgers={t: json.loads(ledger) for t in threads},
                    event_pins={t: pins[t + "/events.json"] for t in threads},
                    attachment_ledgers={t: {"attachments/a": pins[t + "/attachments/a"]} for t in threads},
                    attachment_associations={t: ["a"] for t in threads},
                    coverage=dict(event_gaps=[t + " after 5 0123456789ab" for t in threads], missing_threads=list(threads),
                                  missing_assets=[t + "/attachments/b" for t in threads]))
        (self.folder / "manifest.json").write_text(json.dumps(data))
        self.assertTrue(filter_source(self.folder, PHYSICAL, "bb", self.tokens))
        bb_history.verify(self.folder)
        after = json.loads((self.folder / "manifest.json").read_bytes())
        self.assertEqual({Path(f["path"]).parts[0] for f in after["files"]}, {"thr_targeted"})
        self.assertNotRegex(json.dumps(after), r"thr_target\b")
        self.assertEqual([len(after["coverage"][k]) for k in ("event_gaps", "missing_threads", "missing_assets")], [1, 1, 1])


if __name__ == "__main__":
    unittest.main()
