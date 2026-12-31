"""Replay a real encrypted recovery rehearsal with an independently read policy."""
import hashlib
import json
import os
from pathlib import Path
import unittest

import hourly_inventory as hourly
import purge_history


@unittest.skipUnless(os.getenv("HOURLY_INVENTORY_REVIEW"), "requires private recovery evidence")
class HourlyInventoryReview(unittest.TestCase):
    def setUp(self):
        data = json.loads(Path(os.environ["HOURLY_INVENTORY_REVIEW"]).read_bytes(),
                          object_pairs_hook=hourly.unique)
        self.row, self.policy = data["row"], data["policy"]
        self.capture = hourly.canonical(data["cut"])
        # The rehearsal retained a hash of the canonical marker, not a key.
        self.marker = dict(schema=2, snapshot=self.row["snapshot"],
                           capture_sha256=self.row["cut"], kind="hourly-originals")
        self.raw = hourly.canonical(self.marker)
        self.assertTrue(hashlib.sha256(self.raw).hexdigest() == self.row["receiptHash"])

    def test_authenticated_reference(self):
        sid, digest = hourly.marker_target(self.raw)
        self.assertTrue(sid == self.row["snapshot"] and sid != self.row["receipt"])
        summary = hourly.inspect_capture(self.capture, digest, self.policy)
        self.assertGreater(summary["objects"], 0)
        self.assertGreaterEqual(summary["observations"], summary["objects"])

    def test_wrong_authority_and_digest(self):
        for name, digest, policy in (
            ("marker substituted", self.row["receiptHash"], self.policy),
            ("policy substituted", self.row["cut"], self.row["receiptHash"]),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                hourly.inspect_capture(self.capture, digest, policy)

    def test_truncated_and_swapped(self):
        for wrong in (self.raw[:-1], self.capture):
            with self.assertRaises(ValueError):
                hourly.marker_target(wrong)
        with self.assertRaises(ValueError):
            hourly.inspect_capture(self.capture[:-1], self.row["cut"], self.policy)

    def test_legacy_purge_cannot_certify_hourly_history(self):
        self.assertTrue(purge_history.hourly_marker(self.marker))
        self.assertEqual(purge_history.hourly_hold()["encrypted_history"], "partial")
