import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import bb_event_ledger
import fleet_inventory
import t3_sessions
import session_files
import worker_journal


class ProducerCoverageTests(unittest.TestCase):
    def test_staging_cannot_be_collected_even_if_another_binding_claims_it(self):
        inventory = {"host": {"status": "enrolled", "sources": ["one", "two"]},
                     "stage": {"status": "excluded-staging", "sources": ["two"]},
                     "new-producer": {"status": "unknown", "sources": []}}
        fleet_inventory.validate_sources(inventory, iter(["one"]))
        with self.assertRaisesRegex(ValueError, "excluded"):
            fleet_inventory.validate_sources(inventory, iter(["two"]))
        self.assertIn("new-producer needs producer inventory reconciliation",
                      fleet_inventory.problems(inventory, {"one"}))
        self.assertTrue(any("host lacks" in p for p in fleet_inventory.problems(inventory, {"one"})))

    def test_t3_attachment_requires_unique_source_identity_and_matching_size(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            dest = root / "capture"
            dest.mkdir()
            name = Path("one.png")
            (root / name).write_bytes(b"image bytes")
            digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
            ref = {"id": "one", "sizeBytes": 11}
            paths = {"one": [(name, digest)]}
            files, revisions = [], {}
            args = (root, dest, {}, files, revisions)
            self.assertFalse(t3_sessions.capture_attachment({"id": "missing"}, Path("thread"), paths, *args))
            self.assertFalse(t3_sessions.capture_attachment(dict(ref, sizeBytes=3), Path("thread"), paths, *args))
            self.assertTrue(t3_sessions.capture_attachment(ref, Path("thread"), paths, *args))
            self.assertEqual((dest / files[0]["path"]).read_bytes(), (root / name).read_bytes())

    def test_ordered_event_check_rejects_mutation_with_unchanged_count(self):
        data = [{"id": str(i), "seq": i, "type": "reply", "data": {"text": "λ" * 70000}, "threadId": "a"}
                for i in range(2)]
        expected = bb_event_ledger.Ledger()
        for event in data:
            expected.add(event["id"], event["seq"], event["type"], event["data"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.json"
            path.write_text(json.dumps(data, indent=2))
            bb_event_ledger.verify(path, "a", expected.receipt())
            path.write_text(json.dumps(data[::-1]))
            with self.assertRaisesRegex(ValueError, "differs"):
                bb_event_ledger.verify(path, "a", expected.receipt())

    def test_t3_retains_rewrite_to_empty_and_avoids_identity_collisions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.executescript("""
                    CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY, created_at TEXT);
                    CREATE TABLE orchestration_v2_projection_messages(message_id TEXT PRIMARY KEY, thread_id TEXT);
                    CREATE TABLE orchestration_v2_projection_turn_items(turn_item_id TEXT PRIMARY KEY, thread_id TEXT);
                    INSERT INTO orchestration_v2_projection_threads VALUES('a:b','2026-01-02'),('encoded-613a62','2026-01-01');
                    INSERT INTO orchestration_v2_projection_messages VALUES('old','a:b');
                """)
            first, second = root / "first", root / "second"
            first.mkdir()
            second.mkdir()
            rules = {"t3_database": source.name}
            one = session_files.capture(root, first, rules)
            self.assertEqual(len(one["files"]), 3)
            with sqlite3.connect(source) as db:
                db.execute("DELETE FROM orchestration_v2_projection_messages")
            two = session_files.capture(root, second, rules, one["revisions"])
            self.assertEqual(len(two["files"]), 1)
            self.assertEqual(two["files"][0]["bytes"], 0)
            self.assertGreater((first / two["files"][0]["path"]).stat().st_size, 0)

    def test_worker_receipt_cannot_certify_a_gap_or_an_unsealed_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "launch.json").write_text(json.dumps({"run_id": folder.name}))
            events = folder / "events.jsonl"
            events.write_bytes(b'{"seq":1,"event":{"type":"input"}}\n')
            self.assertEqual(worker_journal.inspect(folder)["status"], "unsealed")
            seal = {"events": 1, "sha256": hashlib.sha256(events.read_bytes()).hexdigest(), "exit_code": 0}
            (folder / "exit.json").write_text(json.dumps(seal))
            self.assertEqual(worker_journal.inspect(folder)["status"], "sealed")
            events.write_bytes(events.read_bytes().replace(b'input', b'other'))
            self.assertEqual(worker_journal.inspect(folder)["status"], "seal-mismatch")
            events.write_bytes(events.read_bytes().replace(b'"seq":1', b'"seq":3'))
            self.assertEqual(worker_journal.inspect(folder)["status"], "invalid-event")
