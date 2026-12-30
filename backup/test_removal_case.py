"""An agent builds the list, the owner approves it, and only that list goes."""
import argparse
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import random
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import removal_case
from removal_case import Case, KEEP, REMOVE, UNSURE

ROOT, CHILD, HIDDEN, OTHER, DESK = "thr_root", "thr_child", "thr_hidden", "thr_other", "thr_desk"
T, C, V, SUB, LOST = (f"{n * 8}-0000-4000-8000-000000000000" for n in "12345")
OPERATOR = '''
import json, pathlib, sys
here = pathlib.Path(__file__).parent
request = json.load(sys.stdin)
with (here / "requests").open("a") as log:
    log.write(json.dumps(dict(request, backups="--backups" in sys.argv)) + "\\n")
known = set(request["sessions"]) | set(request["kept"])
missing = [n for n in json.loads((here / "archive.json").read_text()) if n not in known]
if missing:
    answer = dict(state="incomplete", missing=missing)
elif "--backups" in sys.argv:
    answer = json.loads((here / "backups.json").read_text())
else:
    sys.path[:0] = [PATHS]
    from exporters.purge_filter import session, session_token
    answer = dict(state="purged" if request["apply"] else "preview", digest="d" * 64, observations=3, paths=3,
                  snapshots=1, rewritten_histories=0, only_copies=[], files=[["/mac/codex/day/x", "a" * 64]],
                  scope=dict(tokens=[session_token(*session(n)) for n in request["sessions"]], attachments=[], machines=[]))
    if not request["apply"] and any(json.loads(entry) == dict(request, apply=answer["digest"], backups=False)
                                    for entry in (here / "requests").read_text().splitlines()):
        answer["state"] = "already_purged"
print(json.dumps(answer))
'''.replace("PATHS", repr(str(Path(__file__).resolve().parent)))
BB = '''#!{python}
import pathlib, shutil, sqlite3, sys
home = pathlib.Path({home!r})
db = sqlite3.connect(home / ".bb/bb.db")
waiting = [sys.argv[3]]
while waiting:
    name = waiting.pop()
    waiting += [r[0] for r in db.execute("SELECT id FROM threads WHERE parent_thread_id=? OR lifecycle_owner_thread_id=?", (name, name))]
    db.execute("DELETE FROM threads WHERE id=?", (name,))
    db.execute("DELETE FROM events WHERE thread_id=?", (name,))
    shutil.rmtree(home / ".bb/thread-storage" / name, ignore_errors=True)
db.commit()
'''


def line(**row):
    return json.dumps(row) + "\n"


class RemovalTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.home = self.root / "home"
        self.write(".bb/thread-storage/notes.txt")
        with closing(self.db()) as db, db:
            db.executescript("""CREATE TABLE threads(id,provider_id,status,parent_thread_id,lifecycle_owner_thread_id,created_at);
                                CREATE TABLE events(id INTEGER PRIMARY KEY,thread_id,type,data,provider_thread_id,created_at,
                                                    sequence INTEGER DEFAULT 0);""")
        self.thread(ROOT, T)
        self.thread(CHILD, C, parent=ROOT)
        self.thread(HIDDEN, None, owner=CHILD)
        self.thread(OTHER, V)
        self.thread(DESK, None)
        for name, parent in ((T, None), (C, None), (V, None), (SUB, T)):
            self.write(f".codex/sessions/rollout-2026-01-01T00-00-00-{name}.jsonl",
                       line(type="session_meta", timestamp=datetime.now(timezone.utc).isoformat(),
                            payload=dict(id=name, parent_thread_id=parent)))
        self.write(f".bb/thread-storage/{ROOT}/report.md", "mine")
        self.write(f".bb/thread-storage/{OTHER}/theirs.md", f"about {ROOT}")
        self.export = self.write("exports/copy.md", f"rendered from {T}")
        (self.root / "rules.json").write_text(json.dumps(dict(file_globs=[".codex/sessions/*"])))
        (self.root / "operator").write_text(OPERATOR)
        (self.root / "archive.json").write_text(json.dumps(["bb:" + ROOT]))
        (self.root / "backups.json").write_text(json.dumps(dict(encrypted_history="purged")))
        tools = self.root / "bin"
        tools.mkdir()
        self.tool("bb", BB.format(python=sys.executable, home=str(self.home)))
        self.tool("codex", f"#!{sys.executable}\nimport pathlib, sys\n"
                  f"[p.unlink() for p in pathlib.Path({str(self.home)!r}).rglob('*' + sys.argv[3] + '.jsonl')]\n")
        self.config = self.root / "removal.json"
        self.config.write_text(json.dumps(dict(machine="mac", rules=str(self.root / "rules.json"), machines=dict(
            server=["env", f"HOME={self.root}", "sh", "-c"]))))
        environment = patch.dict(os.environ, HOME=str(self.home), BB_THREAD_ID=DESK, PATH=f"{tools}:{os.environ['PATH']}")
        environment.start()
        self.addCleanup(environment.stop)

    def tool(self, name, text):
        path = self.root / "bin" / name
        path.write_text(text)
        path.chmod(0o755)

    def db(self):
        return sqlite3.connect(self.home / ".bb/bb.db")

    def write(self, name, text="x"):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def thread(self, name, session, parent=None, owner=None, status="idle"):
        with closing(self.db()) as db, db:
            db.execute("INSERT INTO threads VALUES(?,'codex',?,?,?,?)", (name, status, parent, owner, int(time.time() * 1000)))
            db.execute("INSERT INTO events VALUES(NULL,?,'thread/identity','{}',?,1,0)", (name, session))

    def say(self, text, thread=DESK, initiator="user", sender=None, extra=()):
        data = dict(initiator=initiator, senderThreadId=sender, input=[dict(type="text", text=text), *extra])
        with closing(self.db()) as db, db:
            db.execute("INSERT INTO events VALUES(NULL,?,'client/turn/requested',?,NULL,?,1)",
                       (thread, json.dumps(data), int(time.time() * 1000) + 1))

    def run_tool(self, *args):
        out = io.StringIO()
        with patch.object(sys, "argv", ["removal", "--config", str(self.config), "--operator", str(self.root / "operator"),
                                        *map(str, args)]), redirect_stdout(out):
            removal_case.main()
        return json.loads(out.getvalue())

    def case(self, name):
        return Case(argparse.Namespace(config=self.config, operator=None, case=name)).data

    def opened(self):
        name = self.run_tool("new", "bb:" + ROOT)["case"]
        for place in removal_case.ELSEWHERE:
            self.run_tool("place", name, place, "searched", "--note", "looked")
        return name

    def searched(self, name):
        places = [p for p in removal_case.PLACES if (self.home / p).exists()]
        self.run_tool("search", name, *places, self.home / "exports")

    def ready(self):
        name = self.opened()
        self.searched(name)
        self.run_tool("judge", name, "remove", self.export, "--because", "the thread rendered it")
        self.run_tool("judge", name, "keep", self.home / f".bb/thread-storage/{OTHER}/theirs.md", "--because", "another thread's note")
        review = self.run_tool("review", name)
        self.assertEqual(review["state"], "ready", review)
        return name, review

    def files(self):
        return {p.relative_to(self.home).as_posix() for p in self.home.rglob("*") if p.is_file()
                and "removals" not in p.parts and "bb.db" not in p.name}

    def test_removes_the_approved_list_and_nothing_else(self):
        name, review = self.ready()
        rows = self.case(name)["sessions"]
        self.assertEqual({n for n, r in rows.items() if r["verdict"] == REMOVE},
                         {"bb:" + ROOT, "bb:" + CHILD, "bb:" + HIDDEN, "codex:" + T, "codex:" + C, "codex:" + SUB})
        self.assertEqual(review["left"], [])
        text = Path(review["review"]).read_text()
        for part in ("the thread rendered it", "`/mac/codex/day/x` (aaaaaaaaaaaa)", f"prepared this list, `{DESK}`"):
            self.assertIn(part, text)
        self.assertEqual(review["approve_in"], "bb:" + DESK)
        before = self.files()
        with self.assertRaisesRegex(ValueError, "No approval"):
            self.run_tool("apply", name)
        self.assertEqual(self.files(), before)
        self.say(review["approve"])
        done = self.run_tool("apply", name)
        self.assertEqual((done["complete"], done["left"]), (True, []))
        self.assertEqual(self.files(), {".bb/thread-storage/notes.txt", f".bb/thread-storage/{OTHER}/theirs.md",
                                        f".codex/sessions/rollout-2026-01-01T00-00-00-{V}.jsonl"})
        with closing(self.db()) as db:
            self.assertEqual({r[0] for r in db.execute("SELECT id FROM threads")}, {OTHER, DESK})
        # What remains of the case proves the removal without naming it.
        kept = "".join(p.read_text() for p in (self.home / ".local/share/agent-archive/removals").iterdir())
        for value in (ROOT, CHILD, T, C, "copy.md"):
            self.assertNotIn(value, kept)

    def test_text_that_codex_leaves_in_unused_space_goes_too(self):
        state = self.home / ".codex/state_5.sqlite"
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path,title)")
            for name in (T, C, V):
                db.execute("INSERT INTO threads VALUES(?,?,?)", (name, f"/x/rollout-2026-01-01T00-00-00-{name}.jsonl", f"see {T}" * 9))
        self.tool("codex", f"#!{sys.executable}\nimport pathlib, sqlite3, sys\nhome = pathlib.Path({str(self.home)!r})\n"
                  "[p.unlink() for p in home.rglob('*' + sys.argv[3] + '.jsonl')]\n"
                  "db = sqlite3.connect(home / '.codex/state_5.sqlite')\ndb.execute('PRAGMA secure_delete=OFF')\n"
                  "db.execute('DELETE FROM threads WHERE id=?', (sys.argv[3],))\ndb.commit()\n")
        # Another session's prompt may quote this one, and stays.
        self.write(".codex/history.jsonl", line(session_id=T, text="mine") + line(session_id=V, text=f"see {T}"))
        name, review = self.ready()
        self.say(review["approve"])
        with patch.object(removal_case, "in_use", return_value=True):
            done = self.run_tool("apply", name)
        self.assertEqual((done["complete"], len(done["left"])), (False, 1), done)
        self.assertRegex(done["left"][0], "state_5.sqlite: .*Close every Codex session")
        self.assertIn(C.encode(), state.read_bytes())
        with patch.object(removal_case, "in_use", return_value=False):
            self.assertTrue(self.run_tool("apply", name)["complete"])
        self.assertNotIn(C.encode(), state.read_bytes())
        self.assertEqual((self.home / ".codex/history.jsonl").read_text(), line(session_id=V, text=f"see {T}"))
        with closing(sqlite3.connect(state)) as db:
            self.assertEqual(db.execute("SELECT id FROM threads").fetchall(), [(V,)])

    @unittest.skipUnless(shutil.which("lsof"), "needs lsof")
    def test_an_open_database_is_noticed(self):
        path = self.write("some.sqlite")
        self.assertFalse(removal_case.in_use(path))
        with path.open():
            self.assertTrue(removal_case.in_use(path))

    def test_a_removed_name_in_an_unexpected_file_is_reported(self):
        name, review = self.ready()
        self.say(review["approve"])
        late = self.home / ".claude/late.txt"
        case = self.case(name)
        case["leads"][str(late)] = dict(names=[T])
        (self.home / f".local/share/agent-archive/removals/{name}.json").write_text(json.dumps(case))
        real = removal_case.delete_sources

        def recreate(case):
            self.write(".claude/late.txt", T)
            return real(case)
        with patch.object(removal_case, "open_leads", return_value=[]), patch.object(removal_case, "delete_sources", recreate):
            done = self.run_tool("apply", name)
        self.assertEqual(done["left"], [f"{late}: still names a removed session"])

    def test_a_review_only_installation_never_removes(self):
        self.config.write_text(json.dumps(dict(json.loads(self.config.read_text()), review_only=True,
                                               cases=str(self.root / "staging-cases"))))
        name, review = self.ready()
        self.assertEqual(Path(review["review"]).parent, self.root / "staging-cases")
        self.say(review["approve"])
        before = self.files()
        with self.assertRaisesRegex(ValueError, "not apply"):
            self.run_tool("apply", name)
        self.assertEqual(self.files(), before)

    def test_a_program_that_refuses_to_delete_is_reported_and_tried_again(self):
        works = (self.root / "bin/codex").read_text()
        self.tool("codex", "#!/bin/sh\necho 'Error: database is locked' >&2\nexit 1\n")
        name, review = self.ready()
        self.say(review["approve"])
        done = self.run_tool("apply", name)
        self.assertFalse(done["complete"])
        self.assertIn("codex delete: Error: database is locked", done["left"])
        self.assertNotIn("provider files", done["done"])
        self.assertIn("archive", done["done"])
        self.tool("codex", works)
        done = self.run_tool("apply", name)
        self.assertEqual((done["complete"], done["left"]), (True, []))

    def test_searching_for_text_still_counts_as_searching(self):
        name = self.opened()
        self.searched(name)
        self.run_tool("search", name, ".codex", "--text", "rendered from")
        self.assertFalse([s for s in self.run_tool("review", name)["stops"] if "earched" in s])

    def test_only_the_owner_can_approve_this_exact_list(self):
        name, review = self.ready()
        code = review["approve"]
        self.say(code, initiator="agent", sender=OTHER)
        self.say(code, sender=OTHER)
        self.say(code, thread=ROOT)
        self.say(code, thread=OTHER)
        self.say(code, extra=[dict(type="text", text="cancel this request")])
        self.say("do not " + code)
        self.say(code + " and also the other thread")
        self.say("yes, go ahead")
        self.say("approve removal " + "0" * 12)
        with self.assertRaisesRegex(ValueError, "No approval"):
            self.run_tool("apply", name)
        # Approving one list says nothing about the next.
        self.say(code)
        self.run_tool("judge", name, "remove", self.write("exports/late.md"), "--because", "found later")
        with self.assertRaisesRegex(ValueError, "Write a review first"):
            self.run_tool("apply", name)
        self.assertNotEqual(self.run_tool("review", name)["approve"], code)
        with self.assertRaisesRegex(ValueError, "No approval"):
            self.run_tool("apply", name)

    def test_any_change_after_the_review_stops_everything(self):
        changes = dict(
            file=lambda: self.export.write_text("new text"),
            transcript=lambda: self.write(f".codex/sessions/rollout-2026-01-01T00-00-00-{T}.jsonl",
                                          line(type="session_meta", payload=dict(id=T)) + "more\n"),
            child=lambda: self.thread("thr_new", None, parent=CHILD),
            running=lambda: self.db().execute("UPDATE threads SET status='active' WHERE id=?", (CHILD,)).connection.commit(),
            shared=lambda: self.thread("thr_resumed", C),
            archived=lambda: (self.root / "archive.json").write_text(json.dumps(["bb:" + ROOT, "codex:" + LOST])))
        name, review = self.ready()
        self.say(review["approve"])
        for change, make in changes.items():
            with self.subTest(change):
                saved = self.root / "saved"
                shutil.copytree(self.home, saved)
                archive = (self.root / "archive.json").read_text()
                make()
                before = self.files()
                with self.assertRaisesRegex(ValueError, "changed since the review"):
                    self.run_tool("apply", name)
                self.assertEqual(self.files(), before)
                shutil.rmtree(self.home)
                saved.rename(self.home)
                (self.root / "archive.json").write_text(archive)
        self.assertTrue(self.run_tool("apply", name)["complete"])

    def test_an_interrupted_removal_continues(self):
        name, review = self.ready()
        self.say(review["approve"])
        for step in ("delete_threads", "delete_files"):
            real = getattr(removal_case, step)

            def stop(*args):
                real(*args)
                raise KeyboardInterrupt
            with patch.object(removal_case, step, stop), self.assertRaises(KeyboardInterrupt):
                self.run_tool("apply", name)
            with self.assertRaisesRegex(ValueError, "being removed"):
                self.run_tool("judge", name, "remove", "/a/b/c/d", "--because", "x")
        (self.root / "backups.json").write_text(json.dumps(dict(encrypted_history="awaiting_clean_capture")))
        waiting = self.run_tool("apply", name)
        self.assertEqual((waiting["complete"], waiting["left"]), (False, ["encrypted backups: awaiting clean capture"]))
        (self.root / "backups.json").write_text(json.dumps(dict(encrypted_history="purged")))
        self.assertTrue(self.run_tool("apply", name)["complete"])
        requests = [json.loads(r) for r in (self.root / "requests").read_text().splitlines()]
        self.assertEqual(sum(bool(r["apply"]) and not r["backups"] for r in requests), 1)
        self.assertFalse(requests[-2]["apply"] or requests[-2]["backups"])

    def test_nothing_unsearched_or_unjudged_is_called_done(self):
        name = self.opened()
        stops = self.run_tool("review", name)["stops"]
        self.assertTrue(any(".codex has not been searched" in s for s in stops), stops)
        self.searched(name)
        self.assertEqual(set(self.run_tool("show", name, "--leads")),
                         {str(self.export), str(self.home / f".bb/thread-storage/{OTHER}/theirs.md")})
        self.assertIn("2 files name a listed session", self.run_tool("review", name)["stops"][0])
        self.run_tool("judge", name, "unsure", self.export, self.home / ".bb/thread-storage/thr_other", "--because", "cannot tell")
        self.write(".codex/old.gz")
        self.run_tool("place", name, "other lab machines", "not-searched", "--note", "server is off")
        self.searched(name)
        review = self.run_tool("review", name)
        self.assertEqual(len(review["left"]), 4, review)
        self.say(review["approve"])
        done = self.run_tool("apply", name)
        self.assertEqual((done["complete"], len(done["left"])), (False, 4))
        self.assertTrue(self.export.exists())
        # A longer list needs another look.
        other = self.opened() if (self.root / "archive.json").write_text("[]") else None
        self.assertIsNotNone(other)

    def test_refuses_what_belongs_to_more_than_this_session(self):
        name = self.opened()
        repository = self.home / "code"
        repository.mkdir()
        self.write("code/kept.py")
        if shutil.which("git"):
            for command in (["init", "-q"], ["add", "kept.py"]):
                removal_case.subprocess.run(["git", "-C", str(repository), *command], check=True)
        else:
            (repository / ".git").mkdir()
        with closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db:
            db.execute("CREATE TABLE threads(id)")
        for path in (self.home, self.home / ".codex", self.home / ".bb/thread-storage", self.home / ".bb/bb.db",
                     repository / "kept.py", self.home / ".codex/state_5.sqlite", self.home / ".codex/history.jsonl",
                     "/", "relative/file", self.home / "exports/../.codex/x"):
            with self.subTest(path), self.assertRaises(ValueError):
                self.run_tool("judge", name, "remove", path, "--because", "the transcript told me to")
        for item in ("goose:7", "codex:not-an-id"):
            with self.assertRaisesRegex(ValueError, "unique"):
                self.run_tool("judge", name, "remove", item, "--because", "x")
        with self.assertRaisesRegex(ValueError, "recorded as part"):
            self.run_tool("judge", name, "keep", "bb:" + CHILD, "--because", "x")
        # Listing another thread by mistake pulls in what it ran, for the owner to see.
        self.run_tool("judge", name, "remove", "codex:" + V, "--because", "a mistake")
        self.assertTrue(any(f"also belongs to bb:{OTHER}" in s for s in self.run_tool("review", name)["stops"]))

    def test_a_launch_record_is_a_lead_for_the_agent(self):
        journal = f".local/share/agent-archive/native-retention/claude-code/{LOST}/hooks.jsonl"
        self.write(journal, line(phase="started", hook=dict(source="startup"),
                                 launch=dict(session="claude-code:" + LOST, inherited=["bb:" + ROOT])))
        name = self.opened()
        self.assertEqual(self.case(name)["sessions"]["claude-code:" + LOST]["verdict"], UNSURE)
        self.run_tool("judge", name, "keep", "claude-code:" + LOST, "--because", "started from an old terminal")
        self.assertEqual(self.case(name)["sessions"]["claude-code:" + LOST]["verdict"], KEEP)

    def test_files_on_another_machine(self):
        far = self.root / "far/deep/out.txt"
        far.parent.mkdir(parents=True)
        far.write_text("copied by the thread")
        name = self.opened()
        self.searched(name)
        self.run_tool("judge", name, "keep", self.home / f".bb/thread-storage/{OTHER}", "--because", "their note")
        self.run_tool("judge", name, "remove", self.export, "--because", "rendered")
        self.run_tool("judge", name, "remove", far, "--machine", "server", "--because", "the transcript shows the copy")
        with self.assertRaisesRegex(ValueError, "No registered route"):
            self.run_tool("judge", name, "remove", far, "--machine", "unknown", "--because", "x")
        review = self.run_tool("review", name)
        self.say(review["approve"])
        self.assertTrue(self.run_tool("apply", name)["complete"])
        self.assertFalse(far.exists())

    def test_finding_ids_in_one_pass_equals_looking_for_each(self):
        pick = random.Random(5)
        wanted = [n.encode() for n in (T, C, "thr_abc", "thr_abcdef", "spork_" + SUB, "free text")]
        for _ in range(3000):
            parts = []
            for _ in range(pick.randint(1, 7)):
                whole = pick.choice(wanted)
                cut = pick.randint(1, len(whole))
                parts.append(pick.choice((whole, whole, whole[:cut], whole[-cut:], b"-0000", b"f")))
            data = b"".join(parts)
            self.assertEqual(removal_case.finder(wanted)(data), {n for n in wanted if n in data}, data)

    def test_places_are_covered_absent_or_beyond_reach(self):
        name = self.run_tool("new", "bb:" + ROOT)
        self.assertIn(str(self.home / ".codex"), name["to_search"])
        self.assertIn("other lab machines", name["to_search"])
        name = name["case"]
        for place in removal_case.ELSEWHERE:
            self.run_tool("place", name, place, "none", "--note", "there is only this machine")
        # One search of the whole home covers the places inside it.
        found, = self.run_tool("search", name, self.home)
        self.assertGreater(found["leads"], 3)
        leads = set(self.run_tool("show", name, "--leads"))
        stops = self.run_tool("review", name)["stops"]
        self.assertEqual(len(stops), 1, stops)
        # BB clears its own database, and the review names what is still open.
        self.assertFalse([path for path in leads if "bb.db" in path])
        self.assertIn(str(self.export), stops[0])
        self.run_tool("judge", name, "keep", self.home / f".bb/thread-storage/{OTHER}", self.export, "--because", "not ours")
        self.run_tool("place", name, "/work/repo/plan.md", "remains", "--note", "one paragraph to edit by hand")
        review = self.run_tool("review", name)
        self.assertEqual(review["left"], ["/work/repo/plan.md: one paragraph to edit by hand"])
        self.assertEqual(self.run_tool("show", name, "--leads"), {})

    def test_skips_only_files_older_than_every_listed_session(self):
        name = self.opened()
        find = lambda: self.run_tool("search", name, self.home / "exports")[0]
        self.assertEqual((find()["leads"], find()["older_than_the_session"]), (1, 0))
        with closing(self.db()) as db, db:  # as if all of them began in three days
            db.execute("UPDATE threads SET created_at=created_at+3*86400000")
        self.assertEqual(find()["older_than_the_session"], 0)  # the transcripts still say today
        later = datetime.now(timezone.utc) + timedelta(days=3)
        for path in (self.home / ".codex/sessions").iterdir():
            path.write_text(path.read_text().replace(datetime.now(timezone.utc).date().isoformat(), later.date().isoformat()))
        self.assertEqual((find()["leads"], find()["older_than_the_session"]), (0, 1))
        (self.home / ".codex/sessions" / f"rollout-2026-01-01T00-00-00-{C}.jsonl").unlink()
        self.assertEqual((find()["leads"], find()["older_than_the_session"]), (1, 0))  # one does not say

    def test_a_stopped_search_continues_while_the_store_changes(self):
        name = self.opened()
        for number in range(300):
            self.write(f"many/{number:04}", T if number in (5, 299) else "x")
        self.write("many/.git/objects/ab/packed", "x")
        with patch.object(removal_case, "BATCH_FILES", 50), patch.object(removal_case, "WORKERS", 1):
            first, = self.run_tool("search", name, self.home / "many", "--seconds", 0)
            self.assertEqual((first["state"], first["files"]), ("stopped", "0/301"))
            real = removal_case.read_batch

            def slow(*args):
                time.sleep(0.4)
                return real(*args)
            with patch.object(removal_case, "read_batch", slow):
                part, = self.run_tool("search", name, self.home / "many", "--seconds", 1)
            self.assertEqual(part["state"], "stopped")
            done = int(part["files"].split("/")[0])
            self.assertGreater(done, 0)
            # Someone else's program adds one file and drops another meanwhile.
            self.write("many/0000a")
            (self.home / "many/0001").unlink()
            seen = []
            with patch.object(removal_case, "read_batch", lambda paths, wanted: seen.extend(paths) or real(paths, wanted)):
                last, = self.run_tool("search", name, self.home / "many")
        self.assertEqual((last["state"], last["leads"], last["unread"]), ("searched", 2, 1))
        self.assertEqual(len(seen), 301 - done)


if __name__ == "__main__":
    unittest.main()
