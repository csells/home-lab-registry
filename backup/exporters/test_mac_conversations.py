import fcntl
import io
import os
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from contextlib import closing, contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import archive_alert
import bb_legacy
import goose_sessions
import collect_plan
import mac_conversations
import session_files
import session_tree


class CaptureTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()

    def test_release_links_without_an_agent_root(self):
        app = self.root / ".local/share/application"
        release = app / "releases/installed"
        release.mkdir(parents=True)
        current, alias = app / "current", app / "alias"
        current.symlink_to(release)
        alias.symlink_to(current)
        def issues():
            return set(mac_conversations.inventory(self.root, {})[2])
        self.assertFalse(issues())
        expected = {str(p.relative_to(self.root)) for p in (alias, current)}
        (release / "agent").mkdir()
        self.assertEqual(issues(), expected)
        (release / "agent").rmdir()
        (release / "agent").symlink_to(self.root / "outside")
        self.assertEqual(issues(), expected)
        current.unlink()
        current.symlink_to(self.root)
        self.assertEqual(issues(), expected)
        current.unlink()
        current.symlink_to(alias)
        self.assertEqual(issues(), expected)

    def test_deferred_aggregate_migrates_only_after_positive_delivery(self):
        home = self.root / "home"
        name = session_tree.CLAUDE_HISTORY
        history = home / name
        sibling = home / ".claude/projects/p/00000000-0000-4000-8000-000000000001.jsonl"
        sibling.parent.mkdir(parents=True)
        raw = b'{"display":"example","sessionId":"00000000-0000-4000-8000-000000000001"}\n'
        history.write_bytes(raw)
        rules = dict(file_globs=[name, ".claude/projects/*/*.jsonl"])
        head = session_files.capture(home, self.root / "legacy", rules)
        rules["mac_conversations"] = True
        read = session_files.read_exact
        for step, state in enumerate(("busy", "busy", "missing", "missing", "busy",
                                      "send", "quiet", "busy", "send")):
            out = self.root / str(step)
            out.mkdir()
            sibling.write_text(json.dumps(dict(step=step)))
            if state == "missing":
                history.unlink(missing_ok=True)
            else:
                history.write_bytes(raw)
            attempts = []

            def unstable(path, *args, **kwargs):
                if state == "busy" and path == history:
                    attempts.append(path)
                    raise session_files.Changed("busy aggregate")
                return read(path, *args, **kwargs)

            with patch.object(session_files, "read_exact", unstable), patch.object(session_files.time, "sleep"):
                head = session_files.capture(home, out, rules, head["revisions"], retry=head["deferred"],
                                             prior_mac=head["coverage"].get("mac_conversations"))
            self.assertEqual(len(attempts), 3 if state == "busy" else 0)
            self.assertEqual((out / sibling.relative_to(home)).read_bytes(), sibling.read_bytes())
            unresolved = state in ("busy", "missing")
            report = head["coverage"]["mac_conversations"]
            self.assertEqual(head["deferred"], [name] if unresolved else [])
            self.assertEqual(report["unclassified"], [name] if unresolved else [])
            self.assertEqual("claude_history" in report, not unresolved)
            self.assertEqual((out / name).exists(), state == "send")
            if state == "send":
                self.assertEqual((out / name).read_bytes(), raw)
                self.assertEqual(report["claude_history"]["valid"], 1)
            (out / "manifest.json").write_text(json.dumps(head))
            session_files.verify(out)

    def test_aggregate_census_migration_unchanged_mixed_loss_and_recovery(self):
        home = self.root / "home"
        name = session_tree.CLAUDE_HISTORY
        history = home / name
        history.parent.mkdir(parents=True)
        other = home / ".codex/history.jsonl"
        other.parent.mkdir()
        valid = b'{"type":"user","display":"example","sessionId":"00000000-0000-4000-8000-000000000003"}\n'
        history.write_bytes(valid)
        other.write_bytes(valid)
        (home / ".codex/session_index.jsonl").write_bytes(valid)
        rules = dict(file_globs=[name, ".codex/history.jsonl", ".codex/session_index.jsonl"])
        legacy = session_files.capture(home, self.root / "old", rules)
        rules["mac_conversations"] = True

        def observe(prior, stage, gap, copied):
            dest = self.root / stage
            dest.mkdir()
            current = session_files.capture(home, dest, rules, prior["revisions"],
                                            prior_mac=prior["coverage"].get("mac_conversations"))
            report = current["coverage"]["mac_conversations"]
            self.assertEqual((dest / name).exists(), copied)
            self.assertEqual(name in report["unclassified"], gap)
            self.assertIn(".codex/history.jsonl", report["unclassified"])
            self.assertIn(".codex/session_index.jsonl", report["unclassified"])
            self.assertFalse(report["streams"])
            (dest / "manifest.json").write_text(json.dumps(current))
            session_files.verify(dest)
            return current

        head = observe(legacy, "migration", False, True)
        head = observe(head, "unchanged", False, False)
        history.write_bytes(valid + b"broken\n")
        head = observe(head, "mixed", True, True)
        audit = head["coverage"]["mac_conversations"]["claude_history"]
        self.assertEqual((audit["valid"], audit["invalid"]), (1, 1))
        head = observe(head, "still-mixed", True, False)
        history.write_bytes(valid)
        head = observe(head, "recovered", False, True)
        history.unlink()
        head = observe(head, "missing", True, False)
        head = observe(head, "still-missing", True, False)
        history.write_bytes(b"")
        head = observe(head, "empty", True, True)
        history.write_bytes(valid)
        head = observe(head, "returned", False, True)
        head["coverage"]["mac_conversations"]["claude_history"]["valid"] += 1
        (self.root / "returned/manifest.json").write_text(json.dumps(head))
        with self.assertRaisesRegex(ValueError, "Claude history census"):
            session_files.verify(self.root / "returned")

    def test_bounded_inventory_and_unknowns(self):
        root = self.root
        enrolled = ["Library/Application Support/Block/goose/sessions",
                    ".local/share/new/profiles/child/data/sessions",
                    ".local/share/new/native/alternate/data/sessions",
                    "custom/live/data/sessions"]
        excluded = ["unrelated/data/sessions", ".local/share/warp/native/demo/data/sessions",
                    ".local/share/staging/native/demo/data/sessions", ".bb/thread-storage/x/data/sessions"]
        for folder in enrolled + excluded:
            (root / folder).mkdir(parents=True)
            (root / folder / "sessions.db").touch()
        link = root / ".local/share/new/native/symlink"
        link.symlink_to(root / "unrelated")
        other = root / enrolled[0] / "future.sqlite"
        other.touch()
        stores, _, issues, _, skipped, _ = mac_conversations.inventory(root, {"goose_path_roots": ["custom/live"]})
        self.assertEqual(stores, {Path(p) / "sessions.db" for p in enrolled})
        self.assertCountEqual(issues, [str(p.relative_to(root)) for p in (other, link)])
        self.assertEqual(skipped, [f".local/share/{name}/native/demo/data/sessions/sessions.db"
                                   for name in ("staging", "warp")])
        for invalid in ("..", "/", ".ssh", ".local/share/warp", ".local/share/*"):
            with self.assertRaises(ValueError):
                mac_conversations.inventory(root, {"goose_path_roots": [invalid]})

    def test_profile_added_then_lost_remains_visible(self):
        rules = {"mac_conversations": True}
        source = dict(id="native", required_coverage=["mac_conversations"])
        capture = session_files.capture(self.root, self.root / "first", rules)
        self.assertTrue(session_files.coverage_problems(source, capture))
        profile = self.root / ".codex/profiles/new/sessions"
        profile.mkdir(parents=True)
        name = "rollout-2026-01-01T01-01-01-00000000-0000-4000-8000-000000000001.jsonl"
        (profile / name).write_text("{}")
        (profile.parent / "auth.json").write_text("excluded")
        store = self.root / ".local/share/new/native/user/data/sessions/sessions.db"
        store.parent.mkdir(parents=True)
        with closing(sqlite3.connect(store)) as db:
            db.executescript("CREATE TABLE sessions(id); CREATE TABLE messages(id,session_id);")
        rules["expected_mac"] = dict(profiles=[".codex/profiles/new"],
                                     stores={str(store.relative_to(self.root)): [store.stat().st_dev, store.stat().st_ino]})
        (self.root / "second").mkdir()
        capture = session_files.capture(self.root, self.root / "second", rules)
        self.assertFalse(session_files.coverage_problems(source, capture))
        self.assertEqual(len(capture["files"]), 1)
        (profile / name).unlink()
        for step in ("third", "fourth"):
            (self.root / step).mkdir()
            capture = session_files.capture(self.root, self.root / step, rules,
                                            prior_mac=capture["coverage"]["mac_conversations"])
            self.assertTrue(session_files.coverage_problems(source, capture))

    def test_preflight_independent_of_first_discovery_and_durable_deferrals(self):
        profile = self.root / ".pi/agent/sessions"
        profile.mkdir(parents=True)
        live = profile / "00000000-0000-4000-8000-000000000001.jsonl"
        live.write_text("{}")
        absent = ".local/share/other/native/operator/data/sessions/sessions.db"
        expected = dict(profiles=[".pi/agent"], stores={absent: [1, 2]})
        rules = dict(mac_conversations=True, expected_mac=expected)
        vanished = str(live.relative_to(self.root)).replace("1.jsonl", "2.jsonl")
        prior = None
        retry = [vanished]
        for step in range(3):
            if step == 2:
                (self.root / vanished).write_text("{}")
            seen = session_files.capture(self.root, self.root / str(step), rules, retry=retry, prior_mac=prior)
            prior = seen["coverage"]["mac_conversations"]
            retry = seen["deferred"]
            self.assertEqual(retry, [vanished] if step < 2 else [])
            self.assertTrue(prior["preflight"])
            self.assertEqual(prior["missing"], [absent])
            self.assertTrue(session_files.coverage_problems(dict(id="native"), seen))

    def test_bb_thread_and_event_continuity_without_successful_revision(self):
        dbpath = self.root / "source.db"
        with closing(sqlite3.connect(dbpath)) as db:
            db.executescript("""
                CREATE TABLE threads(id,project_id,provider_id,title,created_at,updated_at,environment_id,
                                     archived_at,deleted_at,visibility);
                CREATE TABLE environments(id,path);
                CREATE TABLE events(id,sequence,type,data,created_at,scope_kind,turn_id,environment_id,
                                    provider_thread_id,item_id,item_kind,parent_tool_call_id,thread_id);
                CREATE TABLE project_attachments(id,stored_path,original_name,size_bytes,ready_at,
                                                 deletion_claimed_at,project_id);
                CREATE TABLE project_attachment_threads(thread_id,attachment_id);
                INSERT INTO threads VALUES ('thr_x','p','a','x',1,1,NULL,NULL,NULL,'hidden'),
                                           ('thr_y','p','a','y',1,1,NULL,NULL,NULL,'visible');
                INSERT INTO events VALUES ('ev',1,'event','{}',1,'thread',NULL,NULL,NULL,NULL,NULL,NULL,'thr_y');
                INSERT INTO project_attachments VALUES ('asset','file','x',3,1,NULL,'p');
                INSERT INTO project_attachment_threads VALUES ('thr_x','asset');
            """)
            prior = dict(revisions={})
            for step in range(3):
                output = self.root / str(step)
                bb_legacy.export(dbpath, output, [self.root], prior["revisions"], set(), prior)
                prior = json.loads((output / "manifest.json").read_bytes())
                self.assertNotIn("thr_x", prior["revisions"])
                if step:
                    self.assertEqual(prior["coverage"]["missing_threads"], ["thr_x"])
                    self.assertRegex(prior["coverage"]["event_gaps"][0], r"^thr_y after 1 [0-9a-f]{12}$")
                    self.assertEqual(prior["coverage"]["missing_assets"], ["thr_x/asset"])
                    self.assertTrue(session_files.coverage_problems(dict(id="server"), prior))
                else:
                    db.executescript("""DELETE FROM threads WHERE id='thr_x';
                                        UPDATE events SET data='[1]';
                                        INSERT INTO events VALUES
                                        ('new',2,'event','{}',2,'thread',NULL,NULL,NULL,NULL,NULL,NULL,'thr_y');""")

    def test_bb_census_includes_dangling_rows_and_wrong_project(self):
        dbpath = self.root / "bb.db"
        with closing(sqlite3.connect(dbpath)) as db:
            db.executescript("""
                CREATE TABLE threads(id,project_id,provider_id,title,created_at,updated_at,environment_id,
                                     archived_at,deleted_at,visibility);
                CREATE TABLE environments(id,path);
                CREATE TABLE events(id,sequence,type,data,created_at,scope_kind,turn_id,environment_id,
                                    provider_thread_id,item_id,item_kind,parent_tool_call_id,thread_id);
                CREATE TABLE project_attachments(id,stored_path,original_name,size_bytes,ready_at,
                                                 deletion_claimed_at,project_id);
                CREATE TABLE project_attachment_threads(thread_id,attachment_id);
                INSERT INTO threads VALUES('thr_x','proj','a','x',1,1,NULL,NULL,NULL,'visible');
                INSERT INTO project_attachments VALUES ('foreign','data','other',3,1,NULL,'other');
                INSERT INTO project_attachment_threads VALUES
                    ('thr_x','absent'),('thr_x','foreign'),('thr_gone','foreign');
            """)
            for project in ("proj", "other"):
                (self.root / project).mkdir()
                (self.root / project / "data").write_bytes(b"abc")
            output = self.root / "first"
            bb_legacy.export(dbpath, output, [self.root], {}, set())
            manifest = output / "manifest.json"
            first = json.loads(manifest.read_bytes())
            self.assertEqual(first["association_count"], 3)
            self.assertEqual(first["missing_attachments"], 3)
            self.assertEqual(first["coverage"]["missing_assets"],
                             ["thr_gone/foreign", "thr_x/absent", "thr_x/foreign"])
            self.assertFalse((output / "thr_x/attachments").exists())
            self.assertNotIn("thr_x", first["revisions"])
            manifest.write_text(json.dumps(dict(first, association_count=2)))
            with self.assertRaisesRegex(ValueError, "attachment associations"):
                bb_legacy.bb_history.verify(output)
            db.executescript("""
                UPDATE project_attachments SET project_id='proj';
                INSERT INTO project_attachments VALUES('absent','data','other',3,1,NULL,'proj');
                DELETE FROM project_attachment_threads WHERE thread_id='thr_gone';
            """)
            restored = self.root / "restored"
            bb_legacy.export(dbpath, restored, [self.root], first["revisions"], set(), first)
            repaired = json.loads((restored / "manifest.json").read_bytes())
            self.assertEqual(repaired["missing_attachments"], 0)
            self.assertEqual(repaired["coverage"]["missing_assets"], ["thr_gone/foreign"])
            self.assertEqual(len(repaired["attachment_ledgers"]["thr_x"]), 2)

    def test_legacy_only_unchanged_file_remains_unclassified(self):
        name = "legacy.jsonl"
        (self.root / name).write_text("{}")
        policy = dict(file_globs=[name])
        first = session_files.capture(self.root, self.root / "first", policy)
        policy["mac_conversations"] = True
        prior = None
        for step in ("unchanged", "gone"):
            capture = session_files.capture(self.root, self.root / step, policy, first["revisions"], prior_mac=prior)
            prior = capture["coverage"]["mac_conversations"]
            self.assertEqual(prior["unclassified"], [name])
            self.assertFalse(capture["files"])
            (self.root / name).unlink(missing_ok=True)

    def test_unchanged_renamed_transcript_is_identified_on_migration(self):
        name = "evidence/turn-01/transcript.jsonl"
        (self.root / name).parent.mkdir(parents=True)
        (self.root / name).write_text(json.dumps(dict(
            type="system", subtype="init", session_id="00000000-0000-4000-8000-000000000001")) + "\n")
        policy = dict(file_globs=[name])
        head = session_files.capture(self.root, self.root / "legacy", policy)
        policy["mac_conversations"] = True
        prior = None
        for step in ("first", "second"):
            (self.root / step).mkdir()
            head = session_files.capture(self.root, self.root / step, policy, head["revisions"], prior_mac=prior)
            prior = head["coverage"]["mac_conversations"]
            self.assertFalse(head["files"])
            self.assertEqual((prior["streams"], prior["unclassified"]), ([name], []))

    def test_project_names_never_hide_sessions_and_credentials_are_reported(self):
        layout = ".claude/profiles/new/projects"
        uid = "00000000-0000-4000-8000-000000000001"
        for project in ("-x-test", "warp", "-x-staging", "-x-auth-service", "secrets"):
            folder = self.root / layout / project
            folder.mkdir(parents=True)
            (folder / (uid + ".jsonl")).write_text("{}")
            (folder / "credentials.json").write_text("excluded")
        policy = dict(mac_conversations=True, file_globs=[layout + "/**/*"])
        manifest = session_files.capture(self.root, self.root / "out", policy)
        kept = sorted(f"{layout}/{p}/{uid}.jsonl" for p in ("-x-test", "warp", "-x-staging", "-x-auth-service"))
        self.assertEqual(sorted(manifest["revisions"]), kept)
        blocked = [f"{layout}/{p}/credentials.json" for p in ("-x-auth-service", "-x-staging", "-x-test", "warp")]
        self.assertEqual(manifest["coverage"]["protected_files"], sorted([*blocked, layout + "/secrets"]))
        self.assertIn("protected_files 5", " ".join(session_files.coverage_problems(dict(id="n"), manifest)))
        policy["reviewed"] = dict(protected_files=[layout + "/*/credentials.json", layout + "/secrets"])
        (self.root / "again").mkdir()
        manifest = session_files.capture(self.root, self.root / "again", policy)
        self.assertNotIn("protected", " ".join(session_files.coverage_problems(dict(id="n"), manifest)))
        # The same names are found without any selector.
        (self.root / "scan").mkdir()
        manifest = session_files.capture(self.root, self.root / "scan", dict(mac_conversations=True))
        self.assertEqual(sorted(manifest["revisions"]), kept)
        policy["file_globs"] = ["**/*.jsonl"]
        with self.assertRaises(ValueError):
            session_files.capture(self.root, self.root / "unused", policy)

    def test_unselected_transcripts_and_linked_profiles_are_reported(self):
        names = [".codex/sessions/2026/rollout-x.jsonl.zst", ".gemini/tmp/w/chats/session-a.jsonl",
                 ".copilot/session-state/flat.jsonl", ".local/share/goose/sessions/20250101.jsonl"]
        quiet = [".gemini/tmp/w/logs.json", ".codex/sessions/note.txt", ".claude/projects/p/sessions-index.json",
                 ".gemini/oauth_creds.json", ".bb/plugins/spork/bridge-data/config.toml"]
        for name in names + quiet:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("{}")
        elsewhere = self.root / "elsewhere"
        (elsewhere / "sessions").mkdir(parents=True)
        link = self.root / ".codex/profiles/work"
        link.parent.mkdir()
        link.symlink_to(elsewhere)
        report = session_files.capture(self.root, self.root / "out",
                                       dict(mac_conversations=True))["coverage"]["mac_conversations"]
        self.assertEqual(report["unmatched"], sorted(names))
        self.assertEqual(report["issues"], [".codex/profiles/work"])
        for name in ("oauth_creds.json", "google_accounts.json", "api_key.json", "id_ed25519", ".netrc",
                     "cookies.sqlite", ".env.local", "server.pem"):
            self.assertTrue(mac_conversations.secret(name), name)
        for name in ("auth.toml", "auth-profiles.json", "auth.json.bak", ".credentials.json.backup", ".git-credentials",
                     "access_token", ".credentials.json.tmp.1234", "auth.json.tmp", "auth.json~", "auth.json.1",
                     "credentials.json.20261201", "cookies.sqlite-wal", "my_github_token.txt", "id_ed25519_work", "secrets.env", "tokens.txt", "passwords.csv", "Cookies"):
            self.assertTrue(mac_conversations.secret(name), name)
        for name in ("-Users-x-token-service", "auth.md", "token-usage.txt", "backup", "-Users-x-my-secrets", "authors.json"):
            self.assertFalse(mac_conversations.secret(name), name)

    def test_transcript_that_loses_its_first_record_is_unclassified(self):
        name = "evidence/run.jsonl"
        (self.root / name).parent.mkdir()
        record = json.dumps(dict(type="thread.started", thread_id="00000000-0000-4000-8000-000000000001"))
        head, prior = {}, None
        for step, content in enumerate((record, record, "", "{}", record)):
            (self.root / name).write_text(content)
            (self.root / str(step)).mkdir()
            head = session_files.capture(self.root, self.root / str(step), dict(mac_conversations=True, file_globs=[name]),
                                         head.get("revisions"), prior_mac=prior)
            prior = head["coverage"]["mac_conversations"]
            found = content == record
            self.assertEqual((prior["streams"], prior["unclassified"]), ([name], []) if found else ([], [name]))

    def test_every_warning_carries_marks_and_counts_are_accepted(self):
        def marks(**manifest):
            manifest = {"coverage": {}, **manifest}
            return {m for p in session_files.coverage_problems(dict(id="n"), manifest) for m in p.marks}
        self.assertEqual(len(marks(coverage=dict(orphan_events=3))), 1)
        one, two = marks(deferred=["a"]), marks(deferred=["a", "b"])
        self.assertTrue(one < two)
        closed = [dict(agent="codex", root=r, status="inaccessible") for r in ("x", "y")]
        self.assertEqual(len(marks(coverage=dict(agent_profiles=closed))), 2)
        self.assertNotEqual(marks(missing_attachments=1), marks(missing_attachments=2))

    def test_long_names_are_classified_in_linear_time(self):
        # An ambiguous suffix pattern once took minutes on names like this.
        for middle in ("_a" * 60, "_" * 200, ".1" * 90):
            start = time.monotonic()
            self.assertFalse(mac_conversations.secret(f"notes_new{middle} (1).txt"))
            self.assertLess(time.monotonic() - start, 1)

    def test_archived_codex_thread_is_not_lost(self):
        def leaf(number):
            return f"rollout-2026-01-01T00-00-00-00000000-0000-4000-8000-00000000000{number}.jsonl"
        folder, archive = self.root / ".codex/sessions/2026/01/01", self.root / ".codex/archived_sessions"
        folder.mkdir(parents=True)
        archive.mkdir()
        for number in (1, 2, 3):
            (folder / leaf(number)).write_text("{}")
        rules, head = dict(mac_conversations=True), {}
        def scan(step):
            nonlocal head
            (self.root / step).mkdir()
            head = session_files.capture(self.root, self.root / step, rules, head.get("revisions"),
                                         prior_mac=head.get("coverage", {}).get("mac_conversations"))
            return head["coverage"]["mac_conversations"]["lost_members"]
        self.assertEqual(scan("a"), [])
        (folder / leaf(1)).rename(archive / leaf(1))
        self.assertEqual(scan("b"), [])
        self.assertIn(f".codex/archived_sessions/{leaf(1)}", [f["path"] for f in head["files"]])
        (folder / leaf(2)).unlink()
        self.assertEqual(scan("c"), [f".codex/sessions/2026/01/01/{leaf(2)}"])
        (archive / leaf(1)).unlink()
        self.assertEqual(len(scan("d")), 2)

    def test_bb_housekeeping_is_not_a_loss(self):
        from bb_event_ledger import Ledger
        def item(kind, **fields):
            return {"item": {"type": kind, **fields}}
        def ledger(rows, previous=None):
            result = Ledger(previous)
            for seq, (kind, data) in rows:
                result.add(str(seq), seq, kind, data)
            return result
        rows = list(enumerate([
            ("item/completed", item("agentMessage", text="hello")), ("item/agentMessage/delta", {"delta": "hel"}),
            ("thread/tokenUsage/updated", {"total": 1}), ("item/started", item("fileChange", diff="x")),
            ("item/backgroundTask/progress", {}), ("item/completed", item("commandExecution", output="long")),
            ("provider.env-resolved", {"entries": [{"value": "x"}]}), ("turn/completed", {"status": "ok"})], 1))
        first = ledger(rows).receipt()
        self.assertEqual((first["events"], first["durable"]["events"]), (8, 5))
        pruned = [(1, rows[0][1]), (4, ("item/started", item("fileChange"))),
                  (6, ("item/completed", item("commandExecution"))), (7, ("provider.env-resolved", {"entries": []})),
                  (8, rows[7][1]), (9, ("turn/started", {}))]
        self.assertTrue(ledger(pruned, first).continuous)
        edited = [(1, ("item/completed", item("agentMessage", text="bye"))), *pruned[1:]]
        status = [*pruned[:4], (8, ("turn/completed", {"status": "failed"}))]
        for lost in (edited, status, pruned[1:], [*pruned[:2], *pruned[3:]], pruned[:3], []):
            self.assertFalse(ledger(lost, first).continuous, lost)
        # A receipt from before this distinction cannot show a loss.
        self.assertTrue(ledger(pruned, dict(events=3, sha256="x")).continuous)

    def test_reviewed_bb_deletion_does_not_hide_the_next(self):
        def problems(threads, assets, **reviewed):
            source = dict(id="bb", require_thread_census=True, expected_threads=["one", "two", "live"], reviewed=reviewed)
            manifest = dict(event_ledgers={"live": 1}, event_pins={"live": 1}, attachment_associations={},
                            coverage=dict(missing_threads=threads, missing_assets=assets))
            return session_files.coverage_problems(source, manifest)
        self.assertEqual(problems(["one", "two"], ["one/x"], missing_threads=["one", "two"]), [])
        self.assertEqual(len(problems(["one", "two"], ["one/x"], missing_threads=["one"])), 2)
        self.assertEqual(len(problems(["one"], ["live/x"], missing_threads=["one", "two"])), 1)
        with self.assertRaises(ValueError):
            problems([], [], orphan_events=["1"])

    def test_wildcard_does_not_accept_a_loss(self):
        report = dict(lost_members=[".claude/a.jsonl", ".claude/[1].jsonl"],
                      reviewed=mac_conversations.validate_reviewed(
                          dict(lost_members=[".claude/*", ".claude/[1].jsonl"])))
        self.assertEqual(mac_conversations.outstanding(report)["lost_members"], [".claude/a.jsonl"])

    def test_reviewed_losses_clear_without_hiding_the_next(self):
        folder = self.root / ".claude/projects/p"
        folder.mkdir(parents=True)
        files = [folder / f"00000000-0000-4000-8000-00000000000{n}.jsonl" for n in range(3)]
        for file in files:
            file.write_text("{}")
        (folder / "memory").mkdir()
        (folder / "memory/MEMORY.md").write_text("note")
        store = ".local/share/goose/sessions/sessions.db"
        (self.root / store).parent.mkdir(parents=True)

        def database():
            (self.root / store).unlink(missing_ok=True)
            with closing(sqlite3.connect(self.root / store)) as db:
                db.executescript("CREATE TABLE sessions(id); CREATE TABLE messages(id,session_id);")
            st = (self.root / store).stat()
            return [st.st_dev, st.st_ino]

        rules = dict(mac_conversations=True, file_globs=[".claude/projects/**/*"],
                     expected_mac=dict(profiles=[".claude"], stores={store: database()}),
                     reviewed=dict(unclassified=[".claude/projects/*/memory/*.md"]))
        prior, seen = None, {}

        def scan(step):
            nonlocal prior, seen
            (self.root / step).mkdir()
            seen = session_files.capture(self.root, self.root / step, rules, seen.get("revisions"), prior_mac=prior)
            prior = seen["coverage"]["mac_conversations"]
            return session_files.coverage_problems(dict(id="n"), seen)

        self.assertEqual(scan("first"), [])
        self.assertIn(".claude/projects/p/memory/MEMORY.md", prior["unclassified"])
        files[0].unlink()
        first, = scan("lost")
        self.assertIn("(lost_members 1)", first)
        self.assertNotIn("projects", first)
        rules["reviewed"]["lost_members"] = [str(files[0].relative_to(self.root))]
        self.assertEqual(scan("reviewed"), [])
        files[1].unlink()
        self.assertIn("(lost_members 1)", scan("next")[0])
        self.assertFalse(set(first.marks) & set(scan("still")[0].marks))
        rules["reviewed"]["lost_members"].append(str(files[1].relative_to(self.root)))
        # Keep the first inode occupied so that the replacement cannot reuse it.
        (self.root / store).rename(self.root / "retired.db")
        pin = database()
        self.assertIn("issues 1", scan("replaced")[0])
        rules["expected_mac"]["stores"][store] = pin
        self.assertEqual(scan("enrolled"), [])
        for reviewed in (dict(unclassified=["**/*"]), dict(unclassified=["*.json*"]),
                         dict(unclassified=["*l"]), dict(other=[])):
            with self.assertRaises(ValueError):
                mac_conversations.validate_reviewed(reviewed)

    def test_each_new_gap_sends_one_alert(self):
        from argparse import Namespace
        args = Namespace(staging=self.root, delivery=None, state=self.root / "incident", local=False, config="c",
                         max_age_hours=30, recipient="reader@example.invalid", test=True)
        sent = []

        @contextmanager
        def transport(args):
            yield "sender@example.invalid", sent.append

        def probe(*marks, error="n has unresolved conversation discovery gaps (x 1) "):
            text = error + " ".join("#" + m * 12 for m in marks)
            ok = json.dumps(dict(status="ok", groups={}, retained=0, excluded=0))
            result = subprocess.CompletedProcess([], 1 if text else 0, ok, text)
            with patch.object(archive_alert.subprocess, "run", return_value=result), redirect_stdout(io.StringIO()):
                archive_alert.run(args, transport=transport)
            return len(sent)

        self.assertEqual(probe("a"), 1)
        self.assertEqual(probe("a"), 1)
        self.assertEqual(probe("a", "b"), 2)
        self.assertEqual(probe(error="outside the 30-hour freshness window"), 3)
        # A stale check did not establish that either warning cleared.
        self.assertEqual(probe("a", "b"), 3)
        self.assertEqual(probe("b"), 3)
        self.assertEqual(probe("a", "b"), 4)
        self.assertEqual(probe(error=""), 4)
        self.assertFalse(args.state.exists())
        self.assertEqual(probe("b"), 5)

    def test_typed_goose_sidecars_only(self):
        (self.root / "attachments").mkdir()
        (self.root / "outside").write_text("excluded")
        (self.root / "attachments/alias").symlink_to(self.root / "outside")
        (self.root / "attachments/secret.json").write_text("excluded")
        for name in ("outside", "../outside", "attachments/../outside", "attachments/secret.json",
                     "attachments/alias", "attachments/missing"):
            self.assertFalse(goose_sessions.copy_asset(self.root, {"path": name}, self.root / "out", set(), 0))
            self.assertFalse((self.root / "out").exists())

    def test_verify_wal_without_changing_members(self):
        with closing(sqlite3.connect(self.root / "file.db")) as db:
            db.executescript("PRAGMA journal_mode=WAL; CREATE TABLE t(a); INSERT INTO t VALUES(2);")
            folder = self.root / "out"
            folder.mkdir()
            manifest = session_files.capture(self.root, folder, {"sqlite": ["file.db"]})
            (folder / "manifest.json").write_text(json.dumps(manifest))
            self.assertIn("file.db-wal", manifest["revisions"])
            session_files.verify(folder, scratch=self.root)
            session_files.verify(folder, scratch=self.root)

    def test_reject_late_failure_and_unsafe_or_short_stream(self):
        archive = self.root / "payload.tar"
        command = ["sh", "-c", 'cat "$1"; exit "$2"', "private-argument", str(archive), "0"]
        for i, (name, code, error) in enumerate([
                ("valid", "9", subprocess.CalledProcessError), ("../escape", "0", ValueError),
                ("truncated", "0", tarfile.TarError), ("duplicate", "0", ValueError)]):
            with tarfile.open(archive, "w") as out:
                entry = tarfile.TarInfo(name)
                entry.size = 1024
                out.addfile(entry, io.BytesIO(bytes(entry.size)))
                if name == "duplicate":
                    out.addfile(entry, io.BytesIO(bytes(entry.size)))
            if name == "truncated":
                archive.write_bytes(archive.read_bytes()[:600])
            source = dict(id=f"source{i}", kind="native", command=command[:-1] + [code])
            with self.assertRaises(error) as failure:
                collect_plan.collect_one(source, self.root, None)
            self.assertNotIn("private-argument", str(failure.exception))
        self.assertFalse((self.root / "escape").exists())

    def test_silent_delta_omission(self):
        for kind, evidence in (("bb", {"event_ledgers": {}}),
                               ("native", {"coverage": {"mac_conversations": {}}})):
            manifest = dict(evidence, revisions={"session": "new"}, files=[])
            for previous in (None, b'{"revisions":{"session":"old"}}'):
                with self.assertRaisesRegex(ValueError, "lacks a payload"):
                    collect_plan.verify_delta(manifest, previous, kind)
            collect_plan.verify_delta(manifest, b'{"revisions":{"session":"new"}}', kind)

    def test_active_work_does_not_replace_committed_protection(self):
        active = self.root / "active-attempt"
        pointer = self.root / "committed-snapshot"
        cfg = dict(archive_id="archive", restic_command=["restic"], sources=[])
        receipt = b'{"schema":1,"archive":"archive","sources":{}}'
        with (self.root / "prepare.lock").open("w") as lock:
            for state in ("working", "upload"):
                active.write_text(state)
                fcntl.flock(lock, fcntl.LOCK_EX if state == "working" else fcntl.LOCK_UN)
                pointer.unlink(missing_ok=True)
                with self.assertRaises(FileNotFoundError):
                    collect_plan.check(cfg, self.root, 24)
                pointer.write_text("a" * 64)
                with (patch.object(collect_plan, "snapshot_file", return_value=receipt),
                      patch.object(subprocess, "check_output") as cat):
                    now = datetime.now(timezone.utc)
                    cat.return_value = json.dumps(dict(time=(now - timedelta(hours=25)).isoformat()))
                    with self.assertRaisesRegex(RuntimeError, "freshness window"):
                        collect_plan.check(cfg, self.root, 24)
                    cat.return_value = json.dumps(dict(time=now.isoformat()))
                    with redirect_stdout(io.StringIO()) as out:
                        collect_plan.check(cfg, self.root, 24)
                    self.assertIn("in progress", out.getvalue())
            os.utime(active, (1, 1))
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                collect_plan.check(cfg, self.root, 24)
            active.write_text("working")
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                collect_plan.check(cfg, self.root, 24)

    def test_active_probe_reports_delivery_and_preserves_prior_incident(self):
        from argparse import Namespace
        incident = self.root / "incident"
        args = Namespace(staging=self.root, delivery=self.root / "delivery", state=incident, local=False,
                         recipient="reader@example.invalid", test=True)
        prior = dict(status="failed", recipient=args.recipient, accepted=True)
        incident.write_text(json.dumps(prior))
        sent = []

        @contextmanager
        def transport(args):
            yield "sender@example.invalid", sent.append

        with (patch.object(archive_alert, "probe_status", return_value="active"),
              patch.object(archive_alert, "delivery_problems", return_value=set()) as delivery):
            self.assertEqual(archive_alert.run(args, transport=transport), 0)
            self.assertEqual(json.loads(incident.read_bytes()), prior)
            delivery.return_value = {"index"}
            self.assertEqual(archive_alert.run(args, transport=transport), 1)
            self.assertEqual(len(sent), 1)
            self.assertIn("index", sent[0]["Subject"])
            self.assertEqual(set(json.loads(incident.read_bytes())["active"]), {"failed", "index"})

    def test_timeout(self):
        argv = [sys.executable, "-c", "import time; time.sleep(10)"]
        with self.assertRaises(subprocess.TimeoutExpired):
            with collect_plan.capture_stream(argv, self.root, None, 0, "source", timeout=.1) as reader:
                reader.read(1)

    def test_profile_layouts_have_primary_streams(self):
        uid = "00000000-0000-4000-8000-000000000001"
        for name in (f".bb/plugins/spork/bridge-data/spork_{uid}.json", ".bb/pi-bridge-sessions/thr_x.jsonl",
                     f".bb/pi-bridge-sessions/pi_{uid}.jsonl", f".claude/profiles/a/projects/x/{uid}.jsonl", f".pi/profiles/a/agent/sessions/{uid}.jsonl",
                     ".gemini/profiles/a/tmp/w/chats/session-now.json", f".continue/profiles/a/sessions/{uid}.json",
                     ".copilot/profiles/a/session-state/id/events.jsonl"):
            agent, identity, _, leaf = session_tree.identify(session_tree.matchers({}, "native"), name, "unknown")
            self.assertTrue(session_tree.primary_stream(agent, identity, leaf))


if __name__ == "__main__":
    unittest.main()
