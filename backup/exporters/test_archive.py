"""Regression checks for archive receipt admission and projection deltas."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import codex_projection
import index_archive


class VerificationReceiptTests(unittest.TestCase):
    def test_only_qualified_capture_is_selected(self):
        good, rejected = "a" * 64, "b" * 64
        records = [
            {"paths": ["/archive-verified.json"], "tags": [f"archive-capture:{good}"]},
        ]
        listing = [
            {"id": snapshot, "paths": ["/archive/current"], "time": "2026-01-01T00:00:00Z"}
            for snapshot in (good, rejected)
        ]
        config = {
            "restic_command": ["restic"],
            "capture_plans": [{"root": "/archive/current", "tag": "daily", "verification_archive": "test"}],
        }
        with (patch.object(index_archive.subprocess, "check_output", return_value=json.dumps(records)),
              patch.object(index_archive.subprocess, "run",
                           return_value=subprocess.CompletedProcess(["restic"], 0, json.dumps(listing)))):
            self.assertEqual(set(index_archive.archive_snapshots(config)), {good})

    def test_invalid_receipt_cannot_qualify_capture(self):
        bad = [{"paths": ["/different-file"], "tags": ["archive-capture:" + "a" * 64]}]
        with patch.object(index_archive.subprocess, "check_output", return_value=json.dumps(bad)):
            with self.assertRaisesRegex(ValueError, "Invalid archive verification snapshot"):
                index_archive.qualified_snapshots(["restic"], "test")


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
