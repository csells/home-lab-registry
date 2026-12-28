"""Which session started which, recorded at capture and read back from the files."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import bb_history
import bb_legacy
import native_watermarks
import retain_native
import session_links

A, B, C = (f"{n}" * 8 + "-0000-7000-8000-000000000000" for n in "abc")
SCHEMA = """
    CREATE TABLE threads(id,project_id,provider_id,title,created_at,updated_at,environment_id,
                         archived_at,deleted_at,visibility%s);
    CREATE TABLE environments(id,path);
    CREATE TABLE events(id,sequence,type,data,created_at,scope_kind,turn_id,environment_id,
                        provider_thread_id,item_id,item_kind,parent_tool_call_id,thread_id);
    CREATE TABLE project_attachments(id,stored_path,original_name,size_bytes,ready_at,
                                     deletion_claimed_at,project_id);
    CREATE TABLE project_attachment_threads(thread_id,attachment_id);
    CREATE TABLE retained_event_outputs(event_id,value);
"""
LINKS = ",parent_thread_id,lifecycle_owner_thread_id,source_thread_id,origin_kind"


class SessionLinkTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def write(self, name, *rows):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def found(self, path):
        return {(link["child"], link["relation"], link["parent"], link["evidence"])
                for link in session_links.links(path)}

    def database(self, columns, *rows):
        path = self.root / "bb.db"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA % columns)
            for identity, *links in rows:
                values = (identity, "p", "codex", "t", 1, 1, None, None, None, "visible", *links)
                db.execute(f"INSERT INTO threads VALUES({','.join('?' * len(values))})", values)
            db.commit()
        return path

    def export(self, database, name, prior=None):
        output = self.root / name
        prior = prior or {"revisions": {}}
        bb_legacy.export(database, output, [], prior["revisions"], set(), prior)
        return output, json.loads((output / "manifest.json").read_bytes())

    def test_bb_export_keeps_every_link(self):
        database = self.database(LINKS, ("thr_top", None, None, None, None),
                                 ("thr_child", "thr_top", None, None, None),
                                 ("thr_hidden", None, "thr_top", "thr_child", "fork"))
        output, manifest = self.export(database, "first")
        thread = json.loads((output / "thr_hidden/thread.json").read_bytes())["thread"]
        self.assertEqual({k: thread[k] for k in ("parentThreadId", "lifecycleOwnerThreadId", "sourceThreadId", "originKind")},
                         dict(parentThreadId=None, lifecycleOwnerThreadId="thr_top", sourceThreadId="thr_child",
                              originKind="fork"))
        self.assertEqual(self.found(output / "thr_child/thread.json"),
                         {("bb:thr_child", "started-by", "bb:thr_top", "bb-parent")})
        self.assertEqual(self.found(output / "thr_hidden/thread.json"),
                         {("bb:thr_hidden", "started-by", "bb:thr_top", "bb-lifecycle-owner"),
                          ("bb:thr_hidden", "copied-from", "bb:thr_child", "bb-source")})
        self.assertEqual(self.found(output / "thr_top/thread.json"), set())
        # A changed link alone must reach the archive.
        with closing(sqlite3.connect(database)) as db:
            db.execute("UPDATE threads SET parent_thread_id=NULL WHERE id='thr_child'")
            db.commit()
        output, _ = self.export(database, "second", manifest)
        self.assertEqual([p.parent.name for p in output.glob("*/thread.json")], ["thr_child"])

    def test_threads_captured_without_links_are_sent_again(self):
        database = self.database("", ("thr_child",))
        output, before = self.export(database, "old")
        # An older BB has nothing to say, which differs from saying there is no parent.
        self.assertNotIn("parentThreadId", json.loads((output / "thr_child/thread.json").read_bytes())["thread"])
        with closing(sqlite3.connect(database)) as db:
            for column in LINKS.strip(",").split(","):
                db.execute(f"ALTER TABLE threads ADD COLUMN {column}")
            db.commit()
        output, _ = self.export(database, "new", before)
        self.assertIsNone(json.loads((output / "thr_child/thread.json").read_bytes())["thread"]["parentThreadId"])

    def test_native_api_revision_covers_every_link(self):
        database = self.database(LINKS, ("thr_child", None, None, None, None))
        revisions = {bb_history.thread_inventory(database, "thr_child")[3]}
        for column in LINKS.strip(",").split(","):
            with closing(sqlite3.connect(database)) as db:
                db.execute(f"UPDATE threads SET {column}='x'")
                db.commit()
            revisions.add(bb_history.thread_inventory(database, "thr_child")[3])
        self.assertEqual(len(revisions), 5)

    def test_links_the_providers_write_themselves(self):
        meta = dict(type="session_meta", payload=dict(id=B, parent_thread_id=A, forked_from_id=C))
        self.assertEqual(self.found(self.write("rollout.jsonl", {"type": "other"}, meta)),
                         {("codex:" + B, "started-by", "codex:" + A, "codex-header"),
                          ("codex:" + B, "copied-from", "codex:" + C, "codex-header")})
        fork = dict(type="user", sessionId=B, forkedFrom=dict(sessionId=A, messageUuid=C))
        self.assertEqual(self.found(self.write("claude.jsonl", fork, fork)),
                         {("claude-code:" + B, "copied-from", "claude-code:" + A, "claude-header")})
        pi = dict(type="session", version=3, cwd="/x", id=B, parentSession=f"/s/2026-01-01T00-00-00_{A}.jsonl")
        self.assertEqual(self.found(self.write("pi.jsonl", pi)),
                         {("pi:" + B, "copied-from", "pi:" + A, "pi-header")})
        goose = self.write("session.json", dict(session=dict(id="2", parent_session_id="1"), message_count=0))
        self.assertEqual(self.found(goose), {("goose:2", "started-by", "goose:1", "goose-session")})

    def test_text_that_only_quotes_a_link_is_not_one(self):
        quoted = json.dumps(dict(type="session_meta", payload=dict(id=B, parent_thread_id=A)))
        path = self.write("quote.jsonl", dict(type="user", sessionId=C, message=quoted),
                          dict(type="assistant", sessionId=C, message=dict(forkedFrom=dict(sessionId=A))))
        self.assertEqual(self.found(path), set())
        for rows in ([], [[]], [dict(type="session_meta", payload=dict(id=B, parent_thread_id=7))],
                     [dict(type="session_meta", payload=dict(id=B, parent_thread_id=B))]):
            self.assertEqual(self.found(self.write("odd.jsonl", *rows)), set())

    def start(self, agent, identity, source="startup", **environment):
        spool = self.root / "native-retention"
        event = dict(session_id=identity, hook_event_name="SessionStart", source=source)
        with patch.dict("os.environ", environment, clear=True):
            retain_native.run(agent, [self.root], spool, event)
        return spool / agent / identity / "hooks.jsonl"

    def test_launched_sessions_record_who_started_them(self):
        shell = self.root / "env.sh"
        shell.write_text("export KEEP=1\n")
        secret = dict(BB_THREAD_TOKEN="hidden", CLAUDE_CODE_MESSAGING_TOKEN="hidden")
        top = self.start("claude-code", A, BB_THREAD_ID="thr_top", CLAUDE_CODE_SESSION_ID=A,
                         CLAUDE_ENV_FILE=str(shell), **secret)
        self.assertNotIn("hidden", top.read_text())
        self.assertEqual(self.found(top), {("claude-code:" + A, "ran-in", "bb:thr_top", "launch-environment")})
        # Shells the session opens carry its identity to whatever they start.
        self.assertEqual(shell.read_text().splitlines(),
                         ["export KEEP=1", f"export AGENT_ARCHIVE_SESSION=claude-code:{A}"])
        nested = self.start("claude-code", B, BB_THREAD_ID="thr_top", CLAUDE_CODE_SESSION_ID=B,
                            AGENT_ARCHIVE_SESSION="claude-code:" + A)
        self.assertIn(("claude-code:" + B, "started-by", "claude-code:" + A, "launch-environment"), self.found(nested))
        codex = self.start("codex", C, CODEX_THREAD_ID=B, CLAUDE_CODE_SESSION_ID=A)
        self.assertEqual(self.found(codex),
                         {("codex:" + C, "started-by", "codex:" + B, "launch-environment"),
                          ("codex:" + C, "started-by", "claude-code:" + A, "launch-environment")})
        moved = self.root / "archive/hooks.jsonl"
        moved.parent.mkdir()
        moved.write_bytes(codex.read_bytes())
        self.assertEqual(self.found(moved), self.found(codex))
        digest = hashlib.sha256(codex.read_bytes()).hexdigest()
        self.assertEqual(native_watermarks.inspect_journal(codex, digest, None)[0], "continuous")

    def test_resuming_elsewhere_does_not_change_the_parent(self):
        self.start("codex", C, CODEX_THREAD_ID=A)
        path = self.start("codex", C, source="resume", CODEX_THREAD_ID=B, BB_THREAD_ID="thr_later")
        self.assertEqual(self.found(path), {
            ("codex:" + C, "started-by", "codex:" + A, "launch-environment"),
            ("codex:" + C, "resumed-by", "codex:" + B, "launch-environment"),
            ("codex:" + C, "resumed-by", "bb:thr_later", "launch-environment")})

    def test_a_bad_environment_never_stops_retention(self):
        transcript = self.write("live.jsonl", {})
        spool = self.root / "native-retention"
        event = dict(session_id=A, hook_event_name="SessionStart", source="startup", transcript_path=str(transcript))
        with patch.dict("os.environ", dict(BB_THREAD_ID="x\ny; rm", CODEX_THREAD_ID="",
                                           CLAUDE_ENV_FILE=str(self.root / "none/env")), clear=True):
            retain_native.run("claude-code", [self.root], spool, event)
        folder = spool / "claude-code" / A
        self.assertTrue((folder / "latest.jsonl").exists())
        self.assertEqual(self.found(folder / "hooks.jsonl"), set())

    def test_a_folder_is_reported_with_the_nearest_parent(self):
        self.start("claude-code", A, BB_THREAD_ID="thr_top")
        self.start("codex", B, BB_THREAD_ID="thr_top", CLAUDE_CODE_SESSION_ID=A)
        self.start("codex", C, BB_THREAD_ID="thr_top", CLAUDE_CODE_SESSION_ID=A, CODEX_THREAD_ID=B)
        report = session_links.scan([self.root])
        self.assertEqual(report["nearest"], {"codex:" + B: ["claude-code:" + A], "codex:" + C: ["codex:" + B],
                                             "claude-code:" + A: ["bb:thr_top"]})
        self.assertEqual(session_links.below(report["links"], "bb:thr_top"),
                         {"claude-code:" + A, "codex:" + B, "codex:" + C})
        self.assertEqual(session_links.below(report["links"], "codex:" + B), {"codex:" + C})


if __name__ == "__main__":
    unittest.main()
