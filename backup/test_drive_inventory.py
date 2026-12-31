"""Run against the private outputs of drive_inventory on an isolated verifier."""
import hashlib
import io
import json
import os
from pathlib import Path
import unittest

import drive_inventory as audit


@unittest.skipUnless(os.environ.get("DRIVE_INVENTORY_REVIEW"), "requires a real Drive inventory")
class RecoveryInventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["DRIVE_INVENTORY_REVIEW"])
        cls.archive = json.loads((root / "reader").read_bytes(), object_pairs_hook=audit.unique)
        cls.records = (root / "drive").read_bytes().splitlines(keepends=True)

    def test_complete_accounting(self):
        result = audit.compare(self.archive, self.records)
        self.assertGreater(result["daily"], 0)
        self.assertFalse(result["restore_verified"])
        self.assertEqual(result["daily"] + result["hourly_references"], len(self.records) - 1)
        for key in ("objects", "bytes"):
            self.assertEqual(result["eligible"][key], result["matched"][key] + result["unmatched"][key])
            self.assertEqual(result["unmatched"][key], result["unmatched_latest"][key]
                             + result["unmatched_historical_only"][key])
        self.assertNotRegex(json.dumps(result), r"[a-f0-9]{64}")

    def test_reject_truncation_replay_and_trailing_rows(self):
        rows = self.records
        for damaged in (rows[:-1], rows[1:], rows[:1] + rows, rows + rows[:1]):
            with self.assertRaises(ValueError):
                audit.compare(self.archive, damaged)

    def test_reject_length_change_for_matching_digest(self):
        for i, line in enumerate(self.records):
            row = json.loads(line)
            matches = row.get("files", {}).keys() & self.archive["objects"].keys()
            if matches:
                row["files"][next(iter(matches))] += 1
                with self.assertRaises(ValueError):
                    audit.compare(self.archive, self.records[:i] + [json.dumps(row)] + self.records[i+1:])
                return
        self.fail("No shared digest for negative control")

    def test_reject_corrupt_receipt_input(self):
        record = self.records[0]
        digest = hashlib.sha256(record).hexdigest()
        with self.assertRaises(ValueError):
            audit.decoded(record.rstrip(), digest)
        with self.assertRaises(ValueError):
            audit.compare(self.archive, io.BytesIO(record[:len(record) // 2]))


@unittest.skipUnless(os.environ.get("DRIVE_PROVENANCE_REVIEW"), "requires a real historical inventory")
class HistoricalInventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["DRIVE_PROVENANCE_REVIEW"])
        cls.archive = json.loads((root / "evidence").read_bytes(), object_pairs_hook=audit.unique)
        cls.records = (root / "verified-daily").read_bytes().splitlines()
        cls.history = (root / "history").read_bytes().splitlines()

    def compare(self, history):
        from recovery_provenance import provenance
        return provenance(self.archive, self.records, history)

    def test_partition(self):
        report = self.compare(self.history)
        self.assertFalse(report["restore_verified"])
        self.assertNotRegex(json.dumps(report), r"[a-f0-9]{64}")
        for k in ("objects", "bytes"):
            buckets = report["gap_by_origin"]
            self.assertEqual(report["daily_gap"][k], sum(v[k] for v in buckets.values()))
            self.assertEqual(report["unresolved"][k] + buckets["historical_manifest"][k],
                             report["daily_gap"][k])

    def test_refuse_incomplete_or_duplicate_inventory(self):
        rows = self.history
        for damaged in (rows[:-1], rows[1:], rows[:1] + rows, rows + rows[:1]):
            with self.assertRaises(ValueError):
                self.compare(damaged)

    def test_reject_member_size_change(self):
        keys = {(row[2], row[5]) for row in self.archive["references"]}
        daily = set().union(*(json.loads(line).get("files", {}) for line in self.records))
        for i, line in enumerate(self.history[:-1]):
            row = json.loads(line)
            for path, entry in row["membership"].items():
                if (row["snapshot"], path) in keys and entry[0] not in daily:
                    entry[1] += 1
                    with self.assertRaises(ValueError):
                        self.compare(self.history[:i] + [json.dumps(row)] + self.history[i+1:])
                    return
        self.fail("No extra historical member for negative control")

    def test_refuse_different_repository_of_same_size(self):
        last = json.loads(self.history[-1])
        outside = set(self.archive["anchors"]) - set(last["all_ids"])
        if not outside:
            self.skipTest("Requires a local receipt outside the encrypted snapshot inventory")
        last["all_ids"][0] = outside.pop()
        with self.assertRaises(ValueError):
            self.compare(self.history[:-1] + [json.dumps(last)])


@unittest.skipUnless(os.environ.get("DRIVE_MEMBER_REVIEW"), "requires private member readback")
class MemberRecovery(unittest.TestCase):
    def test_exact_request_and_response(self):
        from verify_drive_members import check, select
        root = Path(os.environ["DRIVE_MEMBER_REVIEW"])
        reader = json.loads((root / "evidence").read_bytes(), object_pairs_hook=audit.unique)
        with (root / "verified-daily").open("rb") as daily, (root / "history").open("rb") as history:
            requests = select(reader, daily, history)
        self.assertTrue(requests == json.loads((root / "requests").read_bytes()))
        rows = (root / "readback").read_bytes().splitlines()
        result = check(reader, requests, rows)
        self.assertEqual(result["inputs"], len(rows) - 1)
        self.assertFalse(result["restore_verified"])
        self.assertNotRegex(json.dumps(result), r"[a-f0-9]{64}")
        for damaged in (rows[:-1], rows[1:], rows[:1] + rows, rows + rows[:1]):
            with self.assertRaises(ValueError):
                check(reader, requests, damaged)
        for i, line in enumerate(rows[:-1]):
            row = json.loads(line)
            if row["role"] == "aggregate":
                row["projected"].clear()
                with self.assertRaises(ValueError):
                    check(reader, requests, rows[:i] + [json.dumps(row)] + rows[i+1:])
                return
