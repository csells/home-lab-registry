"""Negative controls using only a private earlier comparison and admitted cut."""
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
import os
from pathlib import Path
import unittest

import checkpoint_coverage as coverage
from checkpoint_proofs import digest
from hourly_recovery import check, parse, sha, canonical
import policy_witness
import qualify_checkpoint_batches as parts
from qualify_published_sample import available


@unittest.skipUnless(os.environ.get("COVERAGE_REVIEW"), "requires private comparison and active grant")
class CoverageReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["COVERAGE_REVIEW"])
        authority = Path(os.environ["COVERAGE_AUTHORITY"])
        with (root / "package.z").open("rb") as stream:
            receipt = sha(canonical(parse(stream.readline(65536))["package"]))
        cls.enterClassContext(policy_witness.continuous(authority, cut=receipt))
        cls.review, _, _ = coverage.admit(root, authority)

        def guard():
            check(policy_witness.current(authority, cut=receipt) == cls.review.policy, "changed-policy")

        cls.guard = staticmethod(guard)
        cls.receipt = receipt
        cls.origins = coverage.baseline(root.parent, cls.review.policy)
        counts = Counter(row[1] for row in cls.origins.values())
        cls.row = next(row for row in cls.review.observations
                       if counts[row[3]] > 1 and row[5] is not None
                       and (row[0], digest(row[5])) in cls.origins)
        cls.target = {cls.row[3]: cls.row[4]}

    def test_shared_revision_is_counted_once(self):
        result = coverage.compare(self.origins, self.target, self.review, self.guard)
        self.assertEqual(result["outstanding_objects"], 1)
        self.assertGreater(result["outstanding_observations"], 1)
        self.assertFalse(result["restore_verified"])

    def test_lost_reference_with_bytes_present(self):
        altered = replace(self.review, observations=self.review.observations - {self.row})
        with self.assertRaisesRegex(ValueError, "missing-mapping"):
            coverage.compare(self.origins, self.target, altered, self.guard)

    def test_lost_object(self):
        altered = replace(self.review, sizes=self.review.sizes.copy())
        del altered.sizes[self.row[3]]
        with self.assertRaisesRegex(ValueError, "missing-revision"):
            coverage.compare(self.origins, self.target, altered, self.guard)

    def test_lost_publication_proof(self):
        proofs = frozenset(r for r in self.review.attestations if r[:2] != (self.row[0], "local"))
        with self.assertRaisesRegex(ValueError, "missing-publication"):
            coverage.compare(self.origins, self.target, replace(self.review, attestations=proofs), self.guard)

    @classmethod
    def daily(cls):
        if hasattr(cls, "_daily"):
            return cls._daily
        root = Path(os.environ["COVERAGE_REVIEW"]).parent
        witness = Path(os.environ["DAILY_WITNESS_REVIEW"])
        operation = int(os.environ["REFRESH_OPERATION"])
        evidence = {}
        _, outstanding = coverage.checkpoint_supplement.reconcile(
            root, witness, operation, datetime.now(timezone.utc), evidence=evidence)
        coverage.compare(cls.origins, outstanding, cls.review, cls.guard)
        cls._daily = outstanding, evidence
        return cls._daily

    @unittest.skipUnless(os.getenv("DAILY_WITNESS_REVIEW") and os.getenv("REFRESH_OPERATION"),
                         "requires the signed scheduled operation")
    def test_full_scope_reconciles_every_byte_and_version(self):
        outstanding, evidence = self.daily()
        result = coverage.recovery_scope(self.review, self.origins, outstanding, evidence, self.guard)
        self.assertFalse(result["restore_verified"])
        groups = result["groups"]
        self.assertEqual(result["eligible"]["objects"], len(self.review.sizes))
        self.assertEqual(result["eligible"]["bytes"], sum(self.review.sizes.values()))
        self.assertEqual(result["observations"], len(self.review.observations))
        self.assertEqual(result["paths"], len({row[2] for row in self.review.observations}))
        self.assertEqual(groups["baseline_unresolved"]["objects"], len(outstanding))
        self.assertEqual(groups["new_declared"]["objects"] + groups["new_unmatched"]["objects"],
                         len(self.review.sizes) - len(evidence["baseline"]))
        for k in ("objects", "bytes"):
            self.assertEqual(sum(row[k] for row in groups.values()), result["eligible"][k])
            for row in groups.values():
                self.assertEqual(row[k], row["latest"][k] + row["historical_only"][k])
            self.assertEqual(result["without_match"][k],
                             groups["baseline_unresolved"][k] + groups["new_unmatched"][k])

    @unittest.skipUnless(os.getenv("DAILY_WITNESS_REVIEW") and os.getenv("REFRESH_OPERATION"),
                         "requires the signed scheduled operation")
    def test_ambiguous_or_unaccounted_evidence_refused(self):
        outstanding, evidence = self.daily()
        one = {next(iter(outstanding))}
        for missing, claimed in ((outstanding.keys() - one, evidence["witnessed"]),
                                 (outstanding.keys(), evidence["witnessed"] | one)):
            with self.assertRaisesRegex(ValueError, "overlapping-or-incomplete"):
                coverage.recovery_scope(self.review, self.origins, {k: outstanding[k] for k in missing},
                                        dict(evidence, witnessed=claimed), self.guard)
        with self.assertRaisesRegex(ValueError, "different-policy"):
            coverage.recovery_scope(self.review, self.origins, outstanding, dict(evidence, policy=None), self.guard)

    @unittest.skipUnless(os.environ.get("COVERAGE_PARTS"), "requires private operator journal")
    def test_replay_private_readback(self):
        outstanding, _ = self.daily()
        folders = [Path(p) for p in parse(os.environ["COVERAGE_CACHES"])]
        cached = available(folders, outstanding)
        request = parts.plan(outstanding, cached, self.receipt, self.review)
        self.assertTrue(request["sizes"].keys().isdisjoint(cached))
        self.assertTrue(request["sizes"].keys() | cached.keys() == outstanding.keys())
        directory = Path(os.environ["COVERAGE_PARTS"])
        closing = parse((directory / "final").read_bytes())
        records = [parse(path.read_bytes()) for path in sorted(
            (p for p in directory.iterdir() if p.name.isdecimal()), key=lambda p: int(p.name))]
        result = parts.reconcile(request, closing, records)
        self.assertEqual(result["objects"], len(outstanding) - len(cached))
        self.assertEqual(result["bytes"], sum(outstanding.values()) - sum(outstanding[h] for h in cached))
        self.assertFalse(result["offsite"] or result["restore_verified"])
        self.assertGreater(len(records), 1)
        with self.assertRaisesRegex(ValueError, "part-count"):
            parts.reconcile(request, closing, records[:-1])
        with self.assertRaisesRegex(ValueError, "wrong-part"):
            parts.reconcile(request, closing, records[:-1] + records[:1])
        with self.assertRaisesRegex(ValueError, "wrong-part"):
            parts.reconcile(request, closing, records[::-1])
        incomplete = request["observations"].copy()
        incomplete.popitem()
        with self.assertRaisesRegex(ValueError, "different-drill"):
            parts.reconcile(dict(request, observations=incomplete), closing, records)
        self.guard()

    @unittest.skipUnless(os.getenv("COVERAGE_ADDITIONS"), "requires additional daily projection journal")
    def test_additional_readbacks_require_exact_source_and_complete_journal(self):
        from io import BytesIO
        from exporters import purge_filter
        import checkpoint_batches as batches
        import checkpoint_supplement as supplement

        outstanding, evidence = self.daily()
        root = Path(os.environ["COVERAGE_REVIEW"]).parent
        operation = int(os.environ["REFRESH_OPERATION"])
        matches = supplement.verify_additions(root, operation, self.review, evidence, self.guard)
        self.assertTrue(matches)
        result = coverage.recovery_scope(self.review, self.origins, outstanding, evidence,
                                         self.guard, additional=set(matches))
        groups = result["groups"]
        self.assertEqual(groups["new_projection"]["objects"], len(matches))
        self.assertEqual(groups["new_projection"]["bytes"], sum(self.review.sizes[h] for h in matches))
        with self.assertRaisesRegex(ValueError, "unexpected-projection"):
            coverage.recovery_scope(self.review, self.origins, outstanding, evidence,
                                    self.guard, additional=set(matches) | {next(iter(outstanding))})
        request = parse((root / f"extraPrefix{operation}").read_bytes())
        response = parse((root / f"extraHints{operation}").read_bytes())
        scope, _ = supplement.positives(request, response)
        plans = batches.series(scope, request["snapshot"], set())
        lines = (root / f"extraJournal{operation}").read_bytes().splitlines(keepends=True)
        for altered in (lines[:-1], lines[:1] + lines, lines[1:]):
            with self.assertRaises(ValueError):
                supplement.verify(request, response, plans, BytesIO(b"".join(altered)), self.review.sizes)
        row = next(iter(request["choices"].values()))
        other = next(o.split(":", 1) for *_, o, _links in self.review.observations
                     if purge_filter.session_token(*o.split(":", 1)) != row["owner"])
        with self.assertRaises(ValueError):
            supplement.inspect_member(None, None, other, row, set(), self.guard)
        self.guard()
