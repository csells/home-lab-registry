"""Exercise real encrypted receipt comparisons without printing any private pins."""
from collections import Counter
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest

from checkpoint_batches import canonical, decode
import checkpoint_daily as daily


@unittest.skipUnless(os.getenv("DAILY_REVIEW"), "needs a private daily comparison")
class DailyComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["DAILY_REVIEW"])
        cls.lines = (cls.root / "dailyVerified").read_bytes().splitlines()
        cls.baseline = decode((cls.root / "dailyBaseline").read_bytes())
        cls.checkpoint = decode((cls.root / "batch").read_bytes())["checkpoint"]
        cls.summary, cls.policy, cls.groups = cls.compare(cls.lines, daily.projections)
        cls.partial = (cls.root / "projectionreply0942").read_bytes().splitlines()
        if decode(cls.partial.pop()) != {"complete": True}:
            raise ValueError("Missing projection trailer")

    @classmethod
    def compare(cls, lines, action=daily.reconcile):
        with ExitStack() as stack:
            files = [stack.enter_context((cls.root / key).open("rb"))
                     for key in ("published", "archived", "direct1015")]
            return action(*files, cls.checkpoint, lines, cls.baseline)

    def test_different_populations_stay_separate(self):
        self.assertEqual(self.summary["daily_gap"], self.baseline["unmatched"])
        self.assertGreater(self.summary["daily_only"]["objects"], 0)
        self.assertGreater(self.summary["checkpoint_daily_only"]["objects"], 0)
        self.assertFalse(self.summary["restore_verified"])
        self.assertNotRegex(str(self.summary), r"[a-f0-9]{64}")
        eligible = Counter(h for members in self.groups.values() for h in members)
        self.assertTrue(eligible and set(eligible.values()) == {1})
        captures = {r["snapshot"]: r["files"] for r in map(decode, self.lines[:-1])}
        self.assertTrue(all(captures[sid].get(h) == n for sid, _, h, n in self.groups))

    def test_missing_repeated_or_changed_scope_rejected(self):
        end = decode(self.lines[-1])
        for lines in (self.lines[:-1], self.lines[:1] + self.lines,
                      self.lines[:-1] + [canonical(dict(end, policy=self.checkpoint))],
                      self.lines[:-1] + [canonical(dict(end, ids=end["ids"][:-1]))]):
            with self.assertRaises(ValueError):
                self.compare(lines)

    def test_journal_and_bounded_batches(self):
        completed, hits = daily.verified(self.groups, self.policy, self.partial)
        self.assertTrue({"bb-events", "bb-null-overrides"} <= set(hits.values()))
        for invalid in (self.partial * 2, [canonical(dict(decode(self.partial[0]), policy=self.checkpoint))]):
            with self.assertRaises(ValueError):
                daily.verified(self.groups, self.policy, invalid)
        seen = completed.copy()
        for batch in daily.batches(self.groups, self.policy, completed):
            plans = batch["plans"]
            self.assertTrue(0 < len(plans) <= 64 and sum(p[1] for p in plans.values()) <= 1 << 30)
            for k, (h, n, _) in plans.items():
                key = batch["snapshot"], k, h, n
                self.assertTrue(key not in seen)
                seen.add(key)
        self.assertTrue(seen == self.groups.keys())

    def test_interruption_keeps_checked_objects_but_fails_the_batch(self):
        first = decode(self.partial[0])
        key = first["snapshot"], first["member"], first["source"], first["length"]
        groups = {key: self.groups[key]}
        requests = list(daily.batches(groups, self.policy, set()))
        with tempfile.TemporaryFile(dir=self.root) as journal:
            with self.assertRaises(ValueError):
                daily.record(groups, self.policy, requests, self.partial[:1], journal)
            journal.seek(0)
            self.assertTrue(daily.verified(groups, self.policy, journal)[0] == {key})
            with self.assertRaises(ValueError):
                daily.record(groups, self.policy, requests, self.partial[:1], journal)

    def test_alternatives_exhaust_unmatched_pairs_only(self):
        with (self.root / "projectionJournal").open("rb") as first:
            completed, hits = daily.verified(self.groups, self.policy, first)
        self.assertTrue(completed == self.groups.keys())
        with (self.root / "projectionJournal").open("rb") as first:
            def retry(*args):
                return daily.projections(*args, primary=first)
            _, policy, others = self.compare(self.lines, retry)
        self.assertTrue(policy == self.policy)
        tested = {(h, key[2]) for key, values in self.groups.items() for h in values}
        for key, values in others.items():
            for h in values:
                self.assertTrue(h not in hits and (h, key[2]) not in tested)
                tested.add((h, key[2]))
        with (self.root / "alternativeJournal").open("rb") as second:
            completed, additional = daily.verified(others, policy, second)
        self.assertTrue(completed == others.keys() and hits.keys().isdisjoint(additional))
