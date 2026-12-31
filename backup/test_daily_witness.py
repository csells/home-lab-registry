"""Exercise the independently observed scheduled backup in a private review."""
from datetime import timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest

import daily_witness as witness


@unittest.skipUnless(os.getenv("DAILY_WITNESS_REVIEW"), "requires signed scheduled evidence")
class DailyWitness(unittest.TestCase):
    def setUp(self):
        directory = Path(os.environ["DAILY_WITNESS_REVIEW"])
        self.envelope = (directory / "published").read_bytes()
        self.key = (directory / "watcher.pub").read_bytes()
        self.signed = json.loads(self.envelope)
        self.row = self.signed["row"]
        self.operation = self.row["operation"]
        self.cut = witness.timestamp(self.row["cut"])

    def test_original_cut_does_not_refresh_on_replay(self):
        boundary = self.cut + timedelta(hours=30)
        self.assertTrue(witness.verify(self.envelope, self.key, self.operation, boundary) == self.row)
        for time in (boundary + timedelta(microseconds=1), self.cut):
            with self.assertRaises(ValueError):
                witness.verify(self.envelope, self.key, self.operation, time)

    def test_reject_substitution_wrong_operation_and_truncation(self):
        now = self.cut + timedelta(hours=2)
        with self.assertRaises(ValueError):
            witness.verify(self.envelope, self.key, self.operation + 1, now)
        changed = dict(self.row, marker=self.row["receipt"])
        for damaged in (witness.body(dict(self.signed, row=changed)), self.envelope[:-1]):
            with self.assertRaises(ValueError):
                witness.verify(damaged, self.key, self.operation, now)

    def test_interrupted_write_does_not_block_the_next_handoff(self):
        with tempfile.TemporaryDirectory() as staging:
            folder = Path(staging)
            pending = folder / "pending"
            pending.write_bytes(self.envelope[:32])
            target = folder / "published"
            witness.store_envelope(target, self.signed)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertTrue(pending.read_bytes() == self.envelope[:32])
            checked = witness.verify(target.read_bytes(), self.key, self.operation, self.cut + timedelta(hours=2))
            self.assertTrue(checked == self.row)
