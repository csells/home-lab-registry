"""Run only against the private hashed inventories, never embedded fixtures."""
import itertools
import json
import os
from pathlib import Path
import unittest

import checkpoint_proofs as proofs


@unittest.skipUnless(os.environ.get("CHECKPOINT_PROOF_REVIEW"), "requires private checkpoint evidence")
class CheckpointProofs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["CHECKPOINT_PROOF_REVIEW"])
        cls.checkpoint = json.loads((cls.root / "request").read_bytes())["checkpoint"]

    def compare(self, *, change=None, select=None):
        with (self.root / "archived").open("rb") as offsite, (self.root / "published").open("rb") as live:
            if change:
                header = json.loads(next(offsite))
                change(header)
                offsite = itertools.chain([json.dumps(header)], offsite)
            return proofs.compare(live, offsite, self.checkpoint, select=select)

    def test_imported_members_are_proved_separately_from_bytes(self):
        summary = self.compare()
        self.assertTrue(summary["exclusions_match"])
        self.assertGreater(summary["imported_members"], summary["additional_objects"])
        self.assertGreater(summary["additional_objects"], 0)
        self.assertFalse(summary["full_checkpoint_verified"] or summary["restore_verified"])
        self.assertNotRegex(json.dumps(summary), r"[a-f0-9]{64}")

    def test_reject_changed_checkpoint_and_policy(self):
        for key in ("snapshot", "policy"):
            with self.assertRaises(ValueError):
                self.compare(change=lambda header: header.update({key: next(iter(header["heads"]))}))

    def test_reject_incomplete_attestations(self):
        def drop(header):
            header["inventory"]["proofs"].clear()
        with self.assertRaises(ValueError):
            self.compare(change=drop)

    def test_reject_truncated_or_duplicate_data(self):
        with (self.root / "archived").open("rb") as src:
            header, line = next(src), next(src)
        for data in ([header, line], [header, line, line]):
            with self.assertRaises(ValueError):
                proofs.read(iter(data))

    def test_reject_conflicting_member_mapping_and_length(self):
        with (self.root / "archived").open("rb") as src:
            header, line, other = next(src), next(src), next(src)
        original, second = json.loads(line), json.loads(other)
        for change in (original[:3] + [original[3] + 1, original[4]],
                       second[:2] + [original[2], original[3] + 1, second[4]]):
            # Restrict the header so failure cannot come from unrelated missing snapshots.
            subset = json.loads(header)
            subset["heads"] = {s: subset["heads"][s] for s in (original[0], change[0])}
            with self.assertRaises(ValueError):
                proofs.read(iter([json.dumps(subset), line, json.dumps(change),
                                  json.dumps(dict(complete=True, count=2))]))

    def test_reject_local_attestation_in_offsite_evidence(self):
        def change(header):
            header["inventory"]["proofs"][0][1] = "local"
        with self.assertRaises(ValueError):
            self.compare(change=change)

    def test_only_historical_scope(self):
        with (self.root / "archived").open("rb") as source:
            inventory = json.loads(next(source))["inventory"]
        with self.assertRaises(ValueError):
            self.compare(select=inventory["daily"])
        with self.assertRaises(ValueError):
            self.compare(select=[])
