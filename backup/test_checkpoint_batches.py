"""Exercise interruption and replay against real private controller results."""
import os
from pathlib import Path
import tempfile
import unittest

import checkpoint_batches as batches


@unittest.skipUnless(os.environ.get("CHECKPOINT_BATCH_REVIEW"), "needs real encrypted member reads")
class CheckpointBatches(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["CHECKPOINT_BATCH_REVIEW"])
        request = batches.decode((root / "batch").read_bytes())
        with (root / "published").open("rb") as live, (root / "archived").open("rb") as saved:
            cls.scope = batches.compare(live, saved, request["checkpoint"], select=request["select"])
        cls.rows = (root / "journal").read_bytes().splitlines(keepends=True)
        cls.first = batches.decode(cls.rows[0])
        cls.sid = cls.first["snapshot"]
        cls.plan = batches.batch(cls.scope, cls.sid, {})
        cls.root = root

    def test_interrupted_then_resume(self):
        with tempfile.TemporaryFile(dir=self.root) as journal:
            with self.assertRaises(ValueError):
                batches.record(self.scope, self.plan, self.rows[:1], journal)
            journal.seek(0)
            done = batches.verified(self.scope, journal)
            self.assertEqual(len(done), 1)
            next_read = batches.batch(self.scope, self.sid, done)
            self.assertNotIn(self.first["member"], next_read["scope"][self.sid])
            with self.assertRaises(ValueError):
                batches.record(self.scope, self.plan, self.rows[:1], journal)

    def test_reject_duplicate_and_truncated_rows(self):
        for rows in (self.rows[:1] * 2, [self.rows[0][:-3]]):
            with self.assertRaises(ValueError):
                batches.verified(self.scope, rows)

    def test_reject_changed_policy_location_and_length(self):
        for field, other in (("policy", self.sid), ("snapshot", self.first["member"]),
                             ("size", self.first["size"] + 1)):
            with self.assertRaises(ValueError):
                batches.check_row(self.scope, dict(self.first, **{field: other}))

    def test_distinct_objects_across_overlapping_snapshots(self):
        done = batches.verified(self.scope, self.rows)
        seen = set()
        for sid, items in self.scope["scope"].items():
            plan = batches.batch(self.scope, sid, done)
            selected = plan["scope"][sid].values()
            self.assertLessEqual(sum(n for _, n in selected), batches.MAX_BYTES)
            self.assertLessEqual(len(selected), batches.MAX_MEMBERS)
            self.assertEqual(len(selected), len({key for key, _ in selected}))
            self.assertTrue(done.keys().isdisjoint(key for key, _ in selected))
            present = {key for key, _ in items.values()} & done.keys()
            if seen & present:
                return
            seen.update(present)
        self.fail("Need overlapping snapshots with verified objects")

    def test_member_and_byte_bounds(self):
        for values in (dict(count=0), dict(count=batches.MAX_MEMBERS + 1),
                       dict(budget=batches.MAX_BYTES + 1), dict(budget=True)):
            with self.assertRaises(ValueError):
                batches.batch(self.scope, self.sid, {}, **values)
        plan = batches.batch(self.scope, self.sid, {}, count=1)
        self.assertEqual(len(batches.validate(plan)[1]), 1)

    def test_separate_evidence_cannot_inflate_journal_or_cross_policy(self):
        request = batches.decode((self.root / "batch").read_bytes())
        omitted = batches.deferred(self.scope, request)
        self.assertTrue(omitted and omitted.isdisjoint(batches.verified(self.scope, self.rows)))
        request["defer"]["policy"] = self.sid
        with self.assertRaises(ValueError):
            batches.deferred(self.scope, request)

    def test_series_skips_overlapping_pins_and_restarts_at_last_verified_member(self):
        plans = batches.series(self.scope, self.sid, set(), count=1)
        self.assertEqual(len(plans), batches.MAX_BATCHES)
        first = next(line for line in self.rows
                     if batches.decode(line)["snapshot"] == self.sid
                     and batches.decode(line)["member"] in plans[0]["scope"][self.sid])
        seen = set()
        for plan in plans:
            _, members = batches.validate(plan)
            for checksum, _ in members.values():
                self.assertTrue(checksum not in seen)
                seen.add(checksum)
        with tempfile.TemporaryFile(dir=self.root) as journal:
            with self.assertRaises(ValueError):
                batches.record_series(self.scope, plans, [first], journal)
            journal.seek(0)
            done = batches.verified(self.scope, journal)
            self.assertEqual(len(done), 1)
            retry = batches.series(self.scope, self.sid, done, count=1)
            self.assertTrue(plans[1:] == retry[:-1])

    def test_series_refuses_duplicate_plans_before_reading_the_repository(self):
        with self.assertRaises(ValueError):
            batches.combine([self.plan, self.plan], self.scope["policy"])
        with self.assertRaises(ValueError):
            batches.combine([self.plan], self.sid)
