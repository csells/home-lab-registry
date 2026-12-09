import json
from pathlib import Path
import tempfile
import unittest

from session_tree import add, digest, verify


class SessionRetention(unittest.TestCase):
    def test_backfilled_session_dates_move_bytes_and_stay_stable(self):
        from session_tree import date_sessions
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agent-sessions"
            root.mkdir()
            source = Path(tmp) / "input"
            catalog = {}
            for agent, member, content, day in [
                ("claude-code", "session.jsonl", b'{"sessionId":"session.jsonl","type":"user","parentUuid":null,"timestamp":"2026-10-03T01:00:00Z"}\n', "2026-10-03"),
                ("claude-code", "prompt-history.jsonl", b'{"timestamp":1791075600000}\n', "unknown-start"),
                ("codex", "projection.jsonl", b'{"table":"thread_turns","row":{"started_at":1791075600}}\n', "unknown-start"),
                ("codex", "session-index.jsonl", b'{"updated_at":"2026-12-07T23:59:59Z"}\n', "unknown-start"),
                ("codex", "rollout.jsonl", b'{"type":"session_meta","timestamp":"2026-12-07","payload":{"id":"rollout.jsonl","timestamp":"2026-10-03T23:59:00-02:00"}}\n', "2026-10-04"),
                ("pi", "session.jsonl", b'{"type":"session","id":"session.jsonl","timestamp":"2026-10-04"}\n', "2026-10-04"),
                ("bb", "thread.json", b'{"thread":{"createdAt":1791075600000}}', "2026-10-04"),
                ("goose", "session.json", b'{"session":{"created_at":"2026-10-04","updated_at":"2026-12-07"}}', "2026-10-04"),
                ("vscode-chat", "session.json", b'{"creationDate":1791075600000}', "2026-10-04"),
            ]:
                source.unlink(missing_ok=True)
                source.write_bytes(content)
                add(root, catalog, "machine", agent, member, "2026-12-07", member, source, digest(source))
                date_sessions(root, catalog)
                item = catalog["/".join(("machine", agent, member))]
                self.assertEqual(item["date"], day)
                self.assertEqual((root / "machine" / agent / day / item["single"]).read_bytes(), content)
            date_sessions(root, catalog)
            self.assertFalse(any(root.glob("machine/*/2026-12-07")))

    def test_rebucket_keeps_history_and_recovers_a_missing_date(self):
        from session_tree import catalog_files, date_sessions
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agent-sessions"
            root.mkdir()
            source = Path(tmp) / "input"
            catalog = {}
            for payload, expected in [
                (b'{"type":"user","parentUuid":"missing","timestamp":"2026-12-05"}\n', "unknown-start"),
                (b'{"sessionId":"session","type":"user","parentUuid":null,"timestamp":"2026-10-03"}\n', "2026-10-03"),
                (b'{"type":"system","subtype":"compact_boundary","timestamp":"2026-12-08"}\n', "2026-10-03"),
                (b'{"sessionId":"session","type":"user","parentUuid":null,"timestamp":"2026-09-20"}\n', "2026-09-20"),
            ]:
                source.unlink(missing_ok=True)
                source.write_bytes(payload)
                add(root, catalog, "machine", "claude-code", "session", "2026-12-07",
                    "session.jsonl", source, digest(source))
                date_sessions(root, catalog)
                self.assertEqual(catalog["machine/claude-code/session"]["date"], expected)
            files = catalog_files(catalog, root)
            self.assertEqual(len(files), 4)
            self.assertTrue(all(digest(path) == total for path, total in files.items()))

    def test_append_rewrite_replay_and_deletion(self):
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp).resolve()
            root = stage / "agent-sessions"
            root.mkdir()
            ledger = {}
            source = stage / "source"
            def observe(data, day="2026-12-01"):
                source.unlink(missing_ok=True)
                source.write_bytes(data)
                add(root, ledger, "machine", "agent", "id", day, "raw.jsonl", source, digest(source))
            base = root / "machine/agent/2026-12-01"
            observe(b"A\n")
            observe(b"A\nB\n", "2026-12-04")
            self.assertEqual((base / "id.jsonl").read_bytes(), b"A\nB\n")
            observe(b"summary\nC\n")
            observe(b"summary\nC\n")
            observe(b"D\n")
            source.unlink()
            self.assertEqual((base / "id/current/raw.jsonl").read_bytes(), b"D\n")
            self.assertEqual({p.read_bytes() for p in (base / "id/versions").rglob("raw.jsonl")},
                             {b"A\nB\n", b"summary\nC\n"})
            self.assertFalse((base / "id.jsonl").exists())
            catalog = stage / "session-catalog.json"
            catalog.write_text(json.dumps(ledger))
            verify(stage, digest(catalog))


class ReplayRetention(unittest.TestCase):
    def test_restart_rejects_changed_plan_and_failed_capture_keeps_pointer(self):
        from replay_sessions import replay
        import hashlib

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            manifest = base / "manifest.json"
            data = b"original turn"
            checksum = hashlib.sha256(data).hexdigest()
            obj = base / "objects" / checksum[:2] / checksum
            obj.parent.mkdir(parents=True)
            obj.write_bytes(data)
            manifest.write_text(json.dumps({"files": [{"path": "thr_a/transcript.md",
                                                       "sha256": checksum, "bytes": len(data)}]}))
            source = {"machine": "host", "id": "bb", "kind": "bb", "manifest": str(manifest),
                      "sha256": digest(manifest)}
            first = {"snapshot": "a" * 64, "time": "2026-12-01T12:00:00Z", "sources": [source]}
            output = base / "replay"
            replay([first], obj.parents[1], output)
            replay([first], obj.parents[1], output)
            with self.assertRaises(ValueError):
                replay([dict(first, sources=[dict(source, machine="other")])], obj.parents[1], output)
            second = dict(first, snapshot="b" * 64, sources=[dict(source, sha256="0" * 64)])
            with self.assertRaises(ValueError):
                replay([first, second], obj.parents[1], output)
            self.assertEqual((output / "current").resolve().name, first["snapshot"])

    def test_finished_legacy_replay_migrates_without_touching_pinned_generation(self):
        from replay_sessions import replay
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            output = base / "replay"
            sid = "a" * 64
            plan = [{"snapshot": sid, "time": "2026-12-07T12:00:00Z", "sources": []}]
            old = output / sid
            root = old / "agent-sessions"
            root.mkdir(parents=True)
            src = base / "input"
            src.write_bytes(b'{"updated_at":"2026-11-01"}\n')
            catalog = {}
            add(root, catalog, "machine", "codex", "id", "2026-12-07", "session-index.jsonl", src, digest(src))
            cat = old / "session-catalog.json"
            cat.write_text(json.dumps(catalog))
            old_pin = digest(cat)
            (old / "history.json").write_text(json.dumps([{
                "snapshot": sid, "format": 2, "catalog_sha256": old_pin,
                "plan_sha256": hashlib.sha256(json.dumps(plan[0], sort_keys=True).encode()).hexdigest()}]))
            (old / "provenance.jsonl").touch()
            (output / "current").symlink_to(sid)
            replay(plan, base, output)
            replay(plan, base, output)
            verify(old, old_pin)
            self.assertTrue((output / "current/agent-sessions/machine/codex/unknown-start/id.jsonl").is_file())

    def test_renamed_stream_keeps_header_identity(self):
        from session_tree import identify_stream
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "renamed.jsonl"
            identity = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            p.write_text(json.dumps({"type": "session", "id": identity, "version": 3, "cwd": "/",
                                     "timestamp": "2026-01-02T00:00:00Z"}) + "\n")
            self.assertEqual(identify_stream(p.name, p, "2026-12-01")[:3],
                             ("pi", identity, "2026-01-02"))


class MultiSessionHistory(unittest.TestCase):
    def test_prompt_only_record_survives_rewrite_with_exact_line_bytes(self):
        from session_tree import add_prompt_history
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "agent-sessions"
            root.mkdir()
            catalog = {}
            source = base / "history.jsonl"
            sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            line = ('{"sessionId": "' + sid + '", "display": "first prompt"}\r\n').encode()
            for data in (line, line.replace(b"first", b"second")):
                source.write_bytes(b'invalid row\n' + data)
                matched = add_prompt_history(root, catalog, "host", source.name, source,
                                             "2026-12-01", digest(source))
                self.assertEqual(len(matched), 1)
            old, = root.rglob("versions/*/prompt-history.jsonl")
            self.assertEqual(old.read_bytes(), line)
            self.assertEqual(next(root.rglob("current/prompt-history.jsonl")).read_bytes(),
                             line.replace(b"first", b"second"))

class ArchiveIdentityConflict(unittest.TestCase):
    def test_file_and_directory_collision_leaves_first_transcript_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            catalog = {}
            root = base / "agent-sessions"
            source = base / "input"
            source.write_bytes(b"first transcript")
            add(root, catalog, "m", "a", "same", "2026-12-01", "transcript.md", source, digest(source))
            source.unlink()
            source.write_bytes(b"another identity")
            with self.assertRaises((FileExistsError, NotADirectoryError, ValueError)):
                add(root, catalog, "m", "a", "same.md", "2026-12-01", "streams/part", source, digest(source))
            self.assertEqual((root / "m/a/2026-12-01/same.md").read_bytes(), b"first transcript")


class IndexFormat(unittest.TestCase):
    def test_changed_reader_or_catalog_invalidates_derived_index(self):
        from index_session_tree import INDEX_FORMAT, reusable
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index").mkdir()
            (root / "index/agent_search.db").touch()
            receipt = root / "coverage.json"
            receipt.write_text(json.dumps({"catalog_sha256": "old"}))
            self.assertFalse(reusable(root, "old"))
            receipt.write_text(json.dumps({"catalog_sha256": "old", "index_format": INDEX_FORMAT}))
            self.assertFalse(reusable(root, "new"))
            self.assertFalse(reusable(root, "old"))
            layout = root / "index/index/format"
            layout.mkdir(parents=True)
            (layout / "lexical-generation-manifest.json").touch()
            (layout / "MANIFEST").touch()
            self.assertTrue(reusable(root, "old"))


class ProfileDiscovery(unittest.TestCase):
    def test_city_override_requires_an_enrolled_profile(self):
        from session_files import discover
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "known").mkdir()
            (root / "new").mkdir()
            (root / "new/private.jsonl").write_text("private")
            (root / "city.toml").write_text('[daemon]\nobserve_paths = ["~/known", "~/new"]\n')
            rules = {"gas_city_configs": ["city.toml"], "agent_profiles": [
                {"agent": "claude-code", "root": "known", "files": ["*.jsonl"]}]}
            files, _, coverage = discover(root, rules)
            self.assertEqual(files, set())
            self.assertEqual([(r["path"], r["enrolled"]) for r in coverage["gas_city_observe_paths"]],
                             [("~/known", True), ("~/new", False)])

    def test_denied_subdirectory_is_reported_alongside_readable_files(self):
        import os
        from unittest.mock import patch
        from session_files import discover_profiles
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            private = root / "agents/private"
            private.mkdir(parents=True)
            transcript = root / "agents/live.jsonl"
            transcript.write_text("{}\n")
            scandir = os.scandir

            def read(path):
                if path == private:
                    raise PermissionError
                return scandir(path)

            files = set()
            with patch("session_files.os.scandir", side_effect=read):
                result = discover_profiles(root, [{"agent": "pi", "root": "agents",
                                                    "files": ["**/*.jsonl"]}], files, set())
            self.assertEqual(files, {Path("agents/live.jsonl")})
            self.assertIn({"agent": "pi", "root": "agents/private", "status": "inaccessible"}, result)

class SingleNestedTranscript(unittest.TestCase):
    def test_nested_source_flattens_then_retains_a_rewrite(self):
        from session_tree import flatten_singletons
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "agent-sessions"
            old = root / "m/pi/2026-12-01/id/current/streams/hash/raw.jsonl"
            old.parent.mkdir(parents=True)
            old.write_bytes(b"old turn")
            checksum = digest(old)
            member = "streams/hash/raw.jsonl"
            cat = {"m/pi/id": {"date": "2026-12-01", "members": {member: checksum}, "revisions": {}}}
            flatten_singletons(root, cat)
            flat = root / "m/pi/2026-12-01/id.jsonl"
            self.assertEqual(flat.read_bytes(), b"old turn")
            source = base / "observed"
            source.write_bytes(b"summary")
            add(root, cat, "m", "pi", "id", "2026-12-02", member, source, digest(source))
            self.assertEqual(old.read_bytes(), b"summary")
            self.assertEqual((root / "m/pi/2026-12-01/id/versions" / checksum / member).read_bytes(), b"old turn")
            add(root, cat, "m", "pi", "second", "2026-12-02", member, source, digest(source))
            self.assertEqual((root / "m/pi/2026-12-02/second.jsonl").read_bytes(), b"summary")


class ArchivedSearchScope(unittest.TestCase):
    def test_canonical_literal_respects_sources_and_treats_sql_wildcards_as_text(self):
        import sqlite3
        from contextlib import closing
        from search_session_tree import source_scope, scoped_literal_hits

        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory).resolve()
            with closing(sqlite3.connect(index / "agent_search.db")) as db:
                db.executescript("""
                    CREATE TABLE conversations(id INTEGER, source_id TEXT, source_path TEXT, title TEXT);
                    CREATE TABLE messages(conversation_id INTEGER, idx INTEGER, content TEXT);
                    INSERT INTO conversations VALUES(1,'host','first','a'),(2,'host-revision','earlier','b');
                    INSERT INTO messages VALUES(1,0,'shared words'),(2,0,'shared words and 100%_done');
                """)
            self.assertEqual(source_scope(index, {"first"}), ("host", True))
            self.assertEqual(source_scope(index, {"first", "earlier"}), (None, False))
            self.assertFalse(scoped_literal_hits(index, {"first"}, "%_", 5))
            self.assertEqual([row["source_path"] for row in scoped_literal_hits(index, {"earlier"}, "%_", 5)],
                             ["earlier"])
