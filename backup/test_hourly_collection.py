"""Read-only qualification against the hourly controller's actual review receipts."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import archive_operator
import archive_query
from exporters import fleet_inventory
from exporters import guest_census
from exporters import session_census


@unittest.skipUnless(os.getenv("SESSION_DISCOVERY_REVIEW"), "requires paired registry and hourly evidence")
class DiscoveryReview(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
        try:
            import fleet_sender
            self.sender = fleet_sender
        finally:
            sys.path.pop(0)
        data = json.loads(Path(os.environ["SESSION_DISCOVERY_REVIEW"]).read_bytes())
        self.config, self.report = data["config"], data["report"]
        self.registry = data["registry"]
        self.live = fleet_inventory.registry_inventory(
            dict(self.config["producer_inventory"], census_bindings=True), data["registry"])

    def review(self):
        return fleet_inventory.discovery_review(self.config, self.report, self.live)

    def test_receipted_scope_and_legacy_empty_hosts(self):
        review = self.review()
        self.assertEqual(review["changed_bindings"], 0)
        self.assertTrue(review["scoped_current"])
        self.assertGreater(review["last_round"]["empty_unverified"], 0)
        self.assertFalse(review["fleet_current"])
        self.assertEqual(review["last_round"]["accepted_unknown"], len(self.config["accepted_gaps"]))
        self.assertEqual(review["current_census_owners"],
                         review["last_round"]["enrolled_census_owners"]
                         + review["last_round"]["empty_unverified"]
                         + review["last_round"]["empty_with_home_counts"]
                         + review["last_round"]["unknown"])

    def test_omission_in_either_direction_invalidates_scope(self):
        for rows in (self.live, self.report["inventory"]):
            key = next(k for k, row in rows.items() if row["status"] == "excluded")
            saved = rows.pop(key)
            review = self.review()
            self.assertEqual(review["changed_bindings"], 1)
            self.assertFalse(review["scoped_current"] or review["fleet_current"])
            rows[key] = saved

    def test_host_and_source_binding_loss(self):
        row = next(r for r in self.report["inventory"].values() if r["status"] == "enrolled")
        for key in ("host", "active"):
            value = row.pop(key)
            self.assertFalse(self.review()["scoped_current"])
            row[key] = value
        row["sources"].pop()
        self.assertFalse(self.review()["scoped_current"])

    def test_revision_alone_does_not_invalidate_receipts(self):
        for row in self.live.values():
            row.pop("registry_revision", None)
        self.assertTrue(self.review()["scoped_current"])

    def test_incomplete_round_refused(self):
        self.report.pop("finished")
        with self.assertRaises(ValueError):
            self.review()

    def test_prior_round_without_scoped_success_stays_unverified(self):
        self.report.pop("reachable_fresh")
        self.assertFalse(self.review()["scoped_current"])

    def test_unchanged_registry_cannot_replace_missing_census(self):
        owner = next(name for name in self.report["census"] if self.live[name]["status"] == "enrolled")
        self.report["census"].pop(owner)
        review = self.review()
        self.assertEqual(review["changed_bindings"], 0)
        self.assertFalse(review["scoped_current"] or review["fleet_current"])

    def registry_reply(self):
        # Replay only the real registry projection. No exporter or receiver is started.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        reply = Path(scratch.name) / "registry"
        self.config["producer_inventory"]["registry_list_command"] = ["cat", str(reply)]
        reply.write_text(json.dumps({"services": self.registry}))
        return reply

    def test_changed_health_during_registry_read_refused(self):
        health = self.registry_reply().with_name("health")
        before = json.dumps(self.report).encode()
        health.write_bytes(before)
        self.assertTrue(self.sender.current_discovery(self.config, health, before, self.report)["scoped_current"])
        health.write_bytes(before[:len(before) // 2])
        with self.assertRaisesRegex(ValueError, "Collection changed"):
            self.sender.current_discovery(self.config, health, before, self.report)

    def test_final_check_preserves_receipts_on_drift_and_read_failure(self):
        reply = self.registry_reply()
        receipts = self.report["receipts"]
        healthy = set(receipts)
        before = json.dumps(receipts, sort_keys=True)
        result = self.sender.finish_collection(self.config, self.report, healthy)
        self.assertTrue(fleet_inventory.accepted_coverage(self.config, result))
        self.assertEqual(result["gaps"], self.report["gaps"])
        for evidence in (self.registry[1:], None):
            # Withhold a registry record, then interrupt the response.
            reply.write_text(json.dumps({"services": evidence}) if evidence is not None else "")
            result = self.sender.finish_collection(self.config, self.report, healthy)
            self.assertFalse(result["ready"] or fleet_inventory.accepted_coverage(self.config, result))
            self.assertEqual(len(result["gaps"]), len(self.report["gaps"]) + 1)
            self.assertEqual(json.dumps(result["receipts"], sort_keys=True), before)
            self.assertEqual(result["failures"], self.report["failures"])


@unittest.skipUnless(os.getenv("SESSION_PRODUCER_REVIEW"), "requires a live registry projection and real inspections")
class ProducerReconciliation(unittest.TestCase):
    def setUp(self):
        review = json.loads(Path(os.environ["SESSION_PRODUCER_REVIEW"]).read_bytes())
        self.registry, self.policy = review["registry"], review["policy"]
        self.live, self.reports = review["live"], review["reports"]
        self.system, = (n for n, r in self.reports.items() if r["system_scope"] is True)
        self.login, = (n for n, r in self.reports.items() if r["system_scope"] is False)

    def reconcile(self):
        return session_census.reconcile(self.registry, self.reports, producer_inventory=self.policy)

    def test_matches_hourly_registry_scope_including_guests(self):
        previous = session_census.reconcile(self.registry, {})
        self.assertTrue(set(self.live) - previous.keys())
        rows = self.reconcile()
        self.assertEqual(set(rows), set(self.live))
        for name, binding in self.live.items():
            if binding["status"] in ("excluded", "excluded-staging", "retired", "registry-missing"):
                self.assertEqual(rows[name]["status"], binding["status"])
            elif name not in self.reports:
                self.assertEqual(rows[name]["status"], "unexamined")
        self.assertEqual(rows[self.system]["status"], "inspected")
        self.assertEqual(rows[self.login]["status"], "incomplete")

    def test_missing_scope_evidence_stays_incomplete(self):
        data = self.reports[self.system].copy()
        for key in ("system_scope", "states", "homes", "home_counts"):
            self.reports[self.system] = {k: v for k, v in data.items() if k != key}
            self.assertEqual(self.reconcile()[self.system]["status"], "incomplete")

    def test_unbound_report_and_duplicate_registry_row_refused(self):
        missing = next(r for r in self.registry["services"] if r["id"] == self.login)
        self.registry["services"].append(missing)
        with self.assertRaises(ValueError):
            self.reconcile()
        self.registry["services"].pop()
        self.registry["services"].remove(missing)
        with self.assertRaises(ValueError):
            self.reconcile()


@unittest.skipUnless(os.getenv("SESSION_SCOPE_REVIEW"), "requires filtered system and login censuses")
class EmptyCensus(unittest.TestCase):
    def test_only_system_inspection_can_clear_an_empty_machine(self):
        rows = json.loads(Path(os.environ["SESSION_SCOPE_REVIEW"]).read_bytes())
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        self.assertEqual({r["data"]["system_scope"] for r in rows}, {True, False})
        for record in rows:
            row, data = record["inventory"], record["data"]
            self.assertTrue(row["active"] and not row["sources"] and row["status"] == "unknown")
            current = row.copy()
            measured = fleet_inventory.record_census(current, data)
            self.assertFalse(measured["profiles"] or measured["stamps"])
            if data["system_scope"]:
                self.assertEqual(current["status"], "inspected-empty")
                self.assertEqual(current["inspected_homes"], len(data["home_counts"]))
            else:
                self.assertEqual(current["status"], "unknown")
                self.assertNotIn("inspected_homes", current)
            for field in ("system_scope", "home_counts", "homes"):
                missing = row.copy()
                try:
                    fleet_inventory.record_census(missing, {k: v for k, v in data.items() if k != field})
                except ValueError:
                    pass
                self.assertEqual(missing["status"], "unknown")


@unittest.skipUnless(os.getenv("SESSION_DIRECT_CENSUS"), "requires a pinned Linux producer")
class DirectCensus(unittest.TestCase):
    def test_bound_producer(self):
        config = json.loads(Path(os.environ["SESSION_DIRECT_CENSUS"]).read_bytes())
        machine = config["producer"]
        route = config["direct_census"]
        report = guest_census.direct_census(machine, route)
        self.assertEqual(report["producer"], machine)
        self.assertIs(report["system_scope"], True)
        self.assertGreater(report["homes"], 0)
        self.assertTrue(all("root" not in item for item in report["profiles"]))
        fleet_inventory.census_measurement(report)
        later = guest_census.direct_census(machine, route)
        with self.assertRaises(ValueError):
            guest_census.checked_report(machine, later["request"], json.dumps(report))
        with self.assertRaises(ValueError):
            guest_census.checked_report(machine, later["request"], json.dumps(
                {key: value for key, value in later.items() if key != "request"}))
        with self.assertRaises(ValueError):
            guest_census.checked_report(machine, later["request"], json.dumps(
                {key: value for key, value in later.items() if key != "system_scope"}))
        with self.assertRaises(ValueError):
            guest_census.direct_census(machine, dict(route, command=""))
        with self.assertRaises(ValueError):
            guest_census.direct_census(machine, dict(route, known_hosts=""))
        with self.assertRaises((subprocess.CalledProcessError, ValueError)):
            guest_census.direct_census(machine + "-wrong", route)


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
