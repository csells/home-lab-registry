"""Refusal checks on real private, fingerprint-only evidence from a scheduled round."""
import json
import os
from pathlib import Path
import unittest

from checkpoint_delta import unique, verify


@unittest.skipUnless(os.getenv("SESSION_DELTA_REVIEW"), "requires a paired independent census and receipt")
class ScheduledDelta(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(Path(os.environ["SESSION_DELTA_REVIEW"]).read_bytes(), object_pairs_hook=unique)
        self.result = verify(**self.data)

    def test_changed_round(self):
        for summary in self.result["members"].values():
            self.assertGreater(summary["changed_or_added"], 0)
            self.assertEqual(summary["current"], summary["previous"] + summary["added"] - summary["disappeared"])
            self.assertEqual(summary["delivered"], summary["changed_or_added"] + summary["repeated"])

    def test_omitted_delivery_even_if_receiver_totals_agree(self):
        old = self.data["before"]["native"]["all"]
        delta = self.data["after"]["native"]["delta"]
        changed = next(name for name, version in delta.items() if old.get(name) != version)
        del delta[changed]
        del self.data["published"]["native"][changed]
        self.data["report"]["receipts"]["native"]["files"] -= 1
        with self.assertRaises(ValueError):
            verify(**self.data)

    def test_publication_disagreement(self):
        self.data["published"]["bb"].popitem()
        with self.assertRaises(ValueError):
            verify(**self.data)

    def test_disappearing_unchanged_member_stays_visible(self):
        old = self.data["before"]["native"]["all"]
        new = self.data["after"]["native"]
        key = next(iter(old.keys() & new["all"].keys() - new["delta"].keys()))
        del new["all"][key]
        result = verify(**self.data)
        self.assertFalse(result["all_reconciled"])
        self.assertGreater(result["members"]["native"]["disappeared"],
                           self.result["members"]["native"]["disappeared"])

    def test_profile_substitution(self):
        stamps = self.data["census"]["stamps"]
        stamps[0] = next(s for s in stamps if s != stamps[0])
        with self.assertRaises(ValueError):
            verify(**self.data)

    def test_wrong_round(self):
        self.data["report"]["receipts"]["bb"]["observed"] = self.data["census"]["start"]
        with self.assertRaises(ValueError):
            verify(**self.data)

    def test_membership_change_needs_both_censuses_and_published_additions(self):
        if not self.data.get("transitions"):
            self.skipTest("No growth during this round")
        transitions = self.data.pop("transitions")
        with self.assertRaises(ValueError):
            verify(**self.data)
        self.data["transitions"] = transitions
        births = transitions[0]["births"]
        name, created = births.popitem()
        with self.assertRaises(ValueError):
            verify(**self.data)
        births[name] = self.data["report"]["finished"]
        with self.assertRaises(ValueError):
            verify(**self.data)
        births[name] = created
        self.data["followup"]["stamps"] = self.data["census"]["stamps"]
        with self.assertRaises(ValueError):
            verify(**self.data)

    def test_physical_evidence_covers_every_changed_version(self):
        if "links" not in self.data:
            self.skipTest("No physical observation for this round")
        for kind, links in self.data["links"].items():
            summary = self.result["members"][kind]
            totals = summary["physical"]
            self.assertEqual(sum(totals[k] for k in ("current", "historical", "binary", "empty")),
                             summary["delivered"])
            self.assertEqual(totals["logical_bytes"], totals["payload_bytes"] + totals["reused_bytes"])
            if not links:
                continue
            name, evidence = links.popitem()
            with self.assertRaises(ValueError):
                verify(**self.data)
            links[name] = evidence
            with self.assertRaises(ValueError):
                links[name] = [name, *evidence[1:]]
                verify(**self.data)
            links[name] = evidence

    def test_physical_evidence_rejects_byte_disagreement(self):
        if "links" not in self.data:
            self.skipTest("No physical observation for this round")
        self.data["report"]["receipts"]["bb"]["payload_bytes"] += 1
        with self.assertRaises(ValueError):
            verify(**self.data)


@unittest.skipUnless(os.getenv("SESSION_DELTA_PREVIOUS") and os.getenv("SESSION_DELTA_REVIEW"),
                     "requires adjacent scheduled rounds and physical evidence")
class AdjacentRounds(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pair = [json.loads(Path(os.environ[k]).read_bytes(), object_pairs_hook=unique)
                    for k in ("SESSION_DELTA_PREVIOUS", "SESSION_DELTA_REVIEW")]

    def test_actual_pair_and_broken_chain(self):
        from checkpoint_delta import consecutive
        first, second = self.pair
        self.assertTrue(consecutive(first, second)["adjacent_hours"])
        for wrong in (dict(second, before=first["before"]), dict(second, links=None), first):
            with self.assertRaises(ValueError):
                consecutive(first, wrong)
