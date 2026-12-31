"""Use private evidence from a verified daily operation and a prior hourly comparison."""
from copy import deepcopy
from datetime import datetime, timezone
import io
import os
from pathlib import Path
import unittest

import checkpoint_refresh as refresh
from checkpoint_batches import decode
from daily_witness import verify
from drive_inventory import timestamp


@unittest.skipUnless(os.getenv("REFRESH_REVIEW"), "requires a completed private archive comparison")
class RefreshReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["REFRESH_REVIEW"])
        operation = int(os.environ["REFRESH_OPERATION"])
        witness = Path(os.environ["DAILY_WITNESS_REVIEW"])
        cls.package = decode((root / f"refresh{operation}").read_bytes())
        # The marker can predate the Backrest operation's completion.
        proof = cls.package["verified"]
        observed = max(timestamp(proof["verified"]), datetime.fromtimestamp(proof["ended"] / 1000, timezone.utc))
        cls.proof = verify((witness / "published").read_bytes(), (witness / "watcher.pub").read_bytes(),
                           operation, observed)
        cls.previous = decode((root / "dailyBaseline").read_bytes())["last_daily"]
        baseline = decode((root / f"open{operation}").read_bytes())
        cls.policy, cls.remaining = baseline["policy"], baseline["sizes"]
        cls.plans = decode((root / "freshPlans").read_bytes())
        cls.response = (root / "freshResult").read_bytes()
        cls.scope = refresh.select(cls.package, cls.previous, cls.policy, cls.remaining, cls.proof)

    def confirm(self, response):
        return refresh.confirm(self.scope, self.plans, io.BytesIO(response), self.remaining)

    def test_all_declared_matches_rehashed_once(self):
        hits = self.confirm(self.response)
        self.assertTrue(hits.keys() == self.remaining.keys() & self.package["capture"]["files"].keys())
        self.assertTrue(all(self.remaining[h] == n for h, n in hits.items()))

    def test_old_cut_or_wrong_policy(self):
        for previous, policy in ((self.proof["cut"], self.policy), (self.previous, self.proof["marker"])):
            with self.assertRaises(ValueError):
                refresh.select(self.package, previous, policy, self.remaining, self.proof)

    def test_substituted_receipt_or_mismatched_length(self):
        for field in ("receipt", "size"):
            copy = deepcopy(self.package)
            if field == "receipt":
                copy["capture"][field] = self.proof["marker"]
            else:
                h = next(iter(self.remaining.keys() & copy["capture"]["files"].keys()))
                copy["capture"]["files"][h] += 1
            with self.assertRaises(ValueError):
                refresh.select(copy, self.previous, self.policy, self.remaining, self.proof)

    def test_dropped_duplicate_and_trailing_rows(self):
        rows = self.response.splitlines(keepends=True)
        for altered in [rows[:-1], rows[1:], [rows[0], *rows], [*rows, rows[-1]]]:
            with self.assertRaises(ValueError):
                self.confirm(b"".join(altered))


@unittest.skipUnless(os.getenv("SUPPLEMENT_REVIEW"), "requires private projected daily readback")
class SupplementReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["SUPPLEMENT_REVIEW"])
        operation = int(os.environ["REFRESH_OPERATION"])

        def get(name):
            return decode((root / name).read_bytes())

        cls.package = get(f"refresh{operation}")
        cls.metadata = get("freshMeta")
        cls.remaining = {h: n for h, n in get(f"open{operation}")["sizes"].items()
                         if h not in cls.package["capture"]["files"]}
        cls.request = get("suppRequest")
        cls.response = get("suppHints")
        cls.plans = get("suppPlans")
        cls.journal = (root / "suppJournal").read_bytes()
        cls.root = root

    def check(self, journal):
        from checkpoint_supplement import verify as verify_projections
        return verify_projections(self.request, self.response, self.plans, io.BytesIO(journal), self.remaining)

    def test_disjoint_recomputed_targets(self):
        from checkpoint_supplement import plan
        self.assertTrue(plan(self.root, self.package, self.metadata, self.remaining) == self.request)
        hits = self.check(self.journal)
        self.assertTrue(hits and hits.keys() <= self.remaining.keys())
        self.assertTrue(hits.keys().isdisjoint(self.package["capture"]["files"]))

    def test_refuse_substituted_member_and_policy(self):
        from checkpoint_supplement import plan
        alternate = deepcopy(self.metadata)
        alternate["rows"][0][2] += 1
        for wrong in (alternate, dict(self.metadata, policy=self.package["verified"]["marker"])):
            with self.assertRaises(ValueError):
                plan(self.root, self.package, wrong, self.remaining)

    def test_require_encrypted_matches_even_with_local_hints(self):
        from checkpoint_batches import canonical
        rows = self.journal.splitlines(keepends=True)
        row = decode(rows[0])
        self.assertTrue(row.pop("hits"))
        for invalid in ([], rows[:-1], [rows[0], *rows], [canonical(row) + b"\n", *rows[1:]]):
            with self.assertRaises(ValueError):
                self.check(b"".join(invalid))

    def test_reject_missing_candidate_and_changed_request(self):
        from checkpoint_supplement import positives
        changed = deepcopy(self.request)
        changed["choices"].pop(next(iter(changed["choices"])))
        with self.assertRaises(ValueError):
            positives(changed, self.response)
        partial = deepcopy(self.response)
        partial["results"].pop(next(iter(partial["results"])))
        with self.assertRaises(ValueError):
            positives(self.request, partial)
