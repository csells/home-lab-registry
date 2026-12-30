"""Regression checks for Codex projection deltas."""

from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import bb_history
import codex_projection


class BBInventoryTests(unittest.TestCase):
    def test_inventory_reads_committed_wal_without_creating_source_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            live = root / "live"
            live.mkdir()
            source = root / "bb.db"
            with closing(sqlite3.connect(live / "bb.db")) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE threads(id, project_id, deleted_at, created_at)")
                writer.execute("INSERT INTO threads VALUES ('thread', 'project', NULL, 1)")
                writer.commit()
                for suffix in ("", "-wal"):
                    (root / ("bb.db" + suffix)).write_bytes((live / ("bb.db" + suffix)).read_bytes())
            before = {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}
            def digest(private_db, thread):
                self.assertNotEqual(private_db, source)
                self.assertEqual(thread, "thread")
                return (), (), (), "revision"

            output = StringIO()
            with (patch("sys.argv", ["bb_history.py", "--inventory"]),
                  patch.object(bb_history, "bb_bytes", return_value=json.dumps({"dataDir": str(root)}).encode()),
                  patch.object(bb_history, "thread_inventory", side_effect=digest),
                  redirect_stdout(output)):
                self.assertEqual(bb_history.main(), 0)
            self.assertEqual(json.loads(output.getvalue())["revisions"], {"thread": "revision"})
            self.assertEqual(before, {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()})


class CodexProjectionTests(unittest.TestCase):
    def test_unchanged_folder_is_skipped_and_changed_folder_is_complete(self):
        identity = "00000000-0000-4000-8000-000000000001"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with closing(sqlite3.connect(root / "history.sqlite")) as database:
                database.executescript("""
                    CREATE TABLE thread_history_projection_state (thread_id TEXT);
                    CREATE TABLE thread_turns (thread_id TEXT, rollout_ordinal INTEGER, turn_id TEXT);
                    CREATE TABLE thread_items (
                        thread_id TEXT, rollout_ordinal INTEGER, turn_id TEXT, item_id TEXT,
                        item_type TEXT, item_json TEXT
                    );
                    CREATE TABLE thread_realtime_items (thread_id TEXT, rollout_ordinal INTEGER, item_id TEXT);
                """)
                database.execute("INSERT INTO thread_items VALUES (?, 1, 'turn', 'item', 'agentMessage', ?)",
                                 (identity, json.dumps({"text": "original"})))
                database.commit()
                first = codex_projection.export(database, root / "first")
                database.rollback()
                repeat = codex_projection.export(database, root / "repeat", first["revisions"])
                database.rollback()
                self.assertEqual(repeat["files"], [])
                self.assertEqual(repeat["revisions"], first["revisions"])
                database.execute("UPDATE thread_items SET item_json = ?", (json.dumps({"text": "revised"}),))
                database.commit()
                revised = codex_projection.export(database, root / "revised", repeat["revisions"])
                self.assertEqual(len(revised["files"]), 2)
                transcript = root / "revised" / "codex-projection" / identity / "transcript.md"
                self.assertIn("revised", transcript.read_text())


if __name__ == "__main__":
    unittest.main()
