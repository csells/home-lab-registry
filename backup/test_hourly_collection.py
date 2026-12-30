"""Read-only qualification against the hourly controller's actual review receipts."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import unittest

import archive_operator
import archive_query
from exporters import fleet_inventory


@unittest.skipUnless(os.environ.get("SESSION_HOURLY_REVIEW"), "needs a private hourly review")
class HourlyCollection(unittest.TestCase):
    def setUp(self):
        self.config = Path(os.environ["SESSION_HOURLY_REVIEW"])
        self.policy = json.loads(self.config.read_bytes())
        self.report = json.loads((Path(self.policy["state"]) / "fleet-health.json").read_bytes())
        self.receiver = json.loads(Path(self.policy["local_receiver"]).read_bytes())
        self.assertTrue(self.report.get("finished"))
        self.assertTrue(fleet_inventory.accepted_coverage(self.policy, self.report))

    def test_cadence_and_index_latency_are_separate(self):
        for receipt in self.report["receipts"].values():
            observed = datetime.fromisoformat(receipt["observed"])
            limit = observed + timedelta(minutes=75)
            self.assertTrue(fleet_inventory.fresh(receipt, hourly=True, current=limit))
            self.assertFalse(fleet_inventory.fresh(receipt, current=limit))
            self.assertFalse(fleet_inventory.fresh(receipt, hourly=True, current=limit + timedelta(seconds=1)))
            late = dict(receipt, searchable=(observed + timedelta(minutes=16)).isoformat())
            self.assertFalse(fleet_inventory.fresh(late, hourly=True, current=limit))

    def test_controller_status_and_coverage(self):
        work = Path(self.receiver["work"])
        result = archive_query.query(work, {"op": "collection-status"}, fleet_config=self.config)
        summary = result["fleet"]
        self.assertTrue(summary["reachable_fresh"])
        self.assertEqual(summary["ready"], not self.report["gaps"])
        self.assertNotIn("receipts", summary)
        self.assertNotIn("sources", summary)
        with self.assertRaises(ValueError):
            archive_operator.fleet_status(self.config, work=Path(self.receiver["library"]))
        for s in self.policy["sources"]:
            self.assertNotIn("receiver", s)
            self.assertTrue(s["binding"] == self.receiver["sources"][s["id"]])
        self.report["census"].clear()
        self.assertFalse(archive_operator.summarize_fleet(self.policy, self.report)["reachable_fresh"])

    def test_incomplete_round_cannot_serve_old_success(self):
        self.report.pop("finished")
        summary = archive_operator.summarize_fleet(self.policy, self.report)
        self.assertEqual(summary["state"], "incomplete")
        self.assertFalse(summary["reachable_fresh"] or summary["ready"])

    def test_policy_change_invalidates_scope(self):
        self.policy.pop("local_receiver")
        self.assertFalse(archive_operator.summarize_fleet(self.policy, self.report)["reachable_fresh"])

    def test_same_count_different_membership(self):
        stamps = [stamp for receipt in self.report["receipts"].values() for stamp in receipt["stamps"]]
        if len(set(stamps)) < 2:
            self.skipTest("needs two different enrolled profiles")
        row = next(row for row in self.report["receipts"].values() if row["stamps"])
        row["stamps"][0] = next(stamp for stamp in stamps if stamp != row["stamps"][0])
        self.assertFalse(fleet_inventory.accepted_coverage(self.policy, self.report))
        self.assertFalse(archive_operator.summarize_fleet(self.policy, self.report)["reachable_fresh"])
