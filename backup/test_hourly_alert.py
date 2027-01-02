"""Replay a private, filtered export of a real hourly observation into a local Maildir."""
from contextlib import contextmanager, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
import json
from mailbox import Maildir
from pathlib import Path
from types import SimpleNamespace
import os
import tempfile
import unittest

from archive_operator import collecting, hourly_evidence, hourly_projection
from archive_query import watch_status
from exporters.fleet_inventory import prior_clocks, watch_cohort, watch_tag
from exporters.archive_alert import hourly_status, notify, probe_status, run, watched_fleet
from exporters.session_files import coverage_marks, coverage_problems


@unittest.skipUnless(os.getenv("SESSION_FAILED_REVIEW"), "needs a real completed partial round")
class FailedRound(unittest.TestCase):
    """Use a private projection with opaque machine, source and stamp identities."""
    def setUp(self):
        import hashlib
        from archive_operator import summarize_fleet
        data = self.data = json.loads(Path(os.environ["SESSION_FAILED_REVIEW"]).read_bytes())
        self.assertTrue(data["failure"] and data["clocks"])
        self.assertTrue(set(data["sources"]) - data["clocks"].keys() == data["failure"].keys())
        # Rebind the reduced report to its stripped policy. No routes or
        # credentials are needed to evaluate a completed failure.
        policy = dict(sources=[dict(id=s) for s in data["sources"]], local_receiver=None)
        report = dict(started=data["started"], finished=data["finished"],
                      revision=hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest(),
                      receipts=data["clocks"], failures=data["failure"])
        self.fleet = watch_status(summarize_fleet(policy, report))["fleet"]
        self.assertEqual(self.fleet["state"], "failed")
        self.assertIsNone(self.fleet["hourly_evidence"])
        self.assertEqual(len(self.fleet["failed_sources"]), len(data["failure"]))
        self.assertFalse(any(name in json.dumps(self.fleet) for name in data["sources"]))

    def test_disappearing_empty_machine(self):
        from exporters.fleet_inventory import census_issues
        inventory, census = self.data["rows"], self.data["censuses"]
        bindings = dict.fromkeys(self.data["bindings"])
        unknown = {n for n, row in inventory.items() if row["status"] == "unknown"}
        self.assertEqual(census_issues(bindings, inventory, census, unknown), set())
        empty = [k for k in bindings if inventory[k]["status"] == "inspected-empty"]
        self.assertTrue(empty)
        for name in empty:
            reduced, partial = inventory.copy(), census.copy()
            del reduced[name], partial[name]
            self.assertEqual(census_issues(bindings, inventory, partial, unknown), {name})
            self.assertEqual(census_issues(bindings, reduced, partial, unknown), {name})
        observed = next(row for row in census.values() if row["stamps"])
        for name, row in inventory.items():
            if row["status"] == "unknown":
                self.assertEqual(census_issues(bindings, inventory, {**census, name: observed}, unknown), {name})
            if row["status"] == "enrolled":
                inactive = {**inventory, name: dict(row, active=False)}
                self.assertEqual(census_issues(bindings, inactive, census, unknown), {name})

    def test_failure_without_receipt_bound_to_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "last-fleet"
            marks = set()
            self.assertEqual(watched_fleet(self.fleet, checkpoint, marks), "failed")
            self.assertTrue(marks == set(self.fleet["failed_sources"]))
            original = checkpoint.read_bytes()
            with self.assertRaisesRegex(ValueError, "replayed or changed"):
                watched_fleet(dict(self.fleet, failed_sources=[]), checkpoint, set())
            with self.assertRaisesRegex(ValueError, "Invalid failed source"):
                watched_fleet(dict(self.fleet, failed_sources=self.fleet["failed_sources"] * 2), checkpoint, set())
            self.assertTrue(checkpoint.read_bytes() == original)

    @unittest.skipUnless(os.getenv("SESSION_ALERT_SSH"), "requires a private staging listener")
    def test_new_omission_during_probe_failure(self):
        from hourly_transport import _command
        from qualify_hourly_transport import listener
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            box = Maildir(root / "inbox")
            self.addCleanup(box.close)
            args = SimpleNamespace(local=False, hourly=True, state=root / "state", delivery=None,
                                   recipient="postmaster@localhost", test=True, config=root / "config")

            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            with listener(dict(watch=self.fleet)) as (_, route, alternate):
                for host, expected in ((alternate, 1), (route["known_hosts"], 2),
                                       (route["known_hosts"], 2), (alternate, 2)):
                    cmd = _command(dict(route, known_hosts=host), operation="session-fleet-watch")
                    args.config.write_text(json.dumps(dict(archive_status_command=cmd, expected_cohort=self.fleet['cohort'])))
                    run(args, transport=transport)
                    self.assertEqual(len(box), expected)
            state = json.loads(args.state.read_bytes())
            self.assertTrue(set(state["active"]) == {"failed", "incomplete"})
            self.assertTrue(state["details"] == self.fleet["failed_sources"])
            for message in box:
                self.assertFalse(any(mark in message.as_string() for mark in state["details"]))

    @unittest.skipUnless(os.getenv("SESSION_RECOVERY_REVIEW") and os.getenv("SESSION_ALERT_SSH"),
                         "requires a fresh scheduled recovery and a staging listener")
    def test_scheduled_recovery_keeps_unresolved_members_visible(self):
        self.check_scheduled_round(withhold_census=False)

    @unittest.skipUnless(os.getenv("SESSION_RECOVERY_REVIEW") and os.getenv("SESSION_ALERT_SSH"),
                         "requires a fresh scheduled recovery and a staging listener")
    def test_completed_inventory_failure_preserves_new_member_warnings(self):
        self.check_scheduled_round(withhold_census=True)

    @unittest.skipUnless(os.getenv("SESSION_LOGIN_REVIEW") and os.getenv("SESSION_RECOVERY_REVIEW"),
                         "requires a real login-only inspection and prior scheduled inventory")
    def test_restricted_login_cannot_clear_a_machine(self):
        from exporters.fleet_inventory import record_census, unverified_machines
        data = json.loads(Path(os.environ["SESSION_RECOVERY_REVIEW"]).read_bytes())
        check = json.loads(Path(os.environ["SESSION_LOGIN_REVIEW"]).read_bytes())
        report, policy = data["report"], data["policy"]
        machine, row = check["id"], check["inventory"]
        self.assertGreater(datetime.fromisoformat(check["checked"]), datetime.fromisoformat(report["finished"]))
        self.assertEqual(report["inventory"][machine]["status"], "inspected-empty")
        self.assertFalse(unverified_machines(policy, report))
        self.assertIs(check["data"]["system_scope"], False)
        measurement = record_census(row, check["data"])
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(measurement, report["census"][machine])
        # Compare scope only. The later inspection is not a scheduled receipt.
        report["inventory"][machine] = row
        self.assertEqual(unverified_machines(policy, report), {machine})

    @unittest.skipUnless(os.getenv("SESSION_RECOVERY_REVIEW"), "requires the scheduled producer bindings")
    def test_source_and_census_omissions_have_separate_identities(self):
        from exporters.fleet_inventory import producer_bindings, unverified_machines
        data = json.loads(Path(os.environ["SESSION_RECOVERY_REVIEW"]).read_bytes())
        report, policy = data["report"], data["policy"]
        owners = producer_bindings(policy["producer_inventory"], report["inventory"])
        empty = next(n for n, row in report["inventory"].items() if row["status"] == "inspected-empty")
        for source in policy["sources"]:
            owner = owners[source["producer"]]
            receipts, census = report["receipts"].copy(), report["census"].copy()
            del receipts[source["id"]]
            partial = dict(report, receipts=receipts, census=census)
            self.assertEqual(unverified_machines(policy, partial), set())
            del census[owner], census[empty]
            self.assertEqual(unverified_machines(policy, partial), {owner, empty})
            self.assertEqual(unverified_machines(policy, dict(report, census=census)), {owner, empty})

    def check_scheduled_round(self, *, withhold_census):
        import hashlib
        from archive_operator import summarize_fleet
        from hourly_transport import _command
        from qualify_hourly_transport import listener

        data = json.loads(Path(os.environ["SESSION_RECOVERY_REVIEW"]).read_bytes())
        policy, report = data["policy"], data["report"]
        self.assertTrue(set(report["receipts"]) == set(data["evidence"]) == set(self.data["sources"]))
        self.assertLess(self.fleet["finished"], report["started"])
        report["revision"] = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
        # Old receivers do not emit marks. Require the retained, filtered
        # member report from the same round before evaluating the candidate.
        for name, receipt in report["receipts"].items():
            gaps = coverage_problems({"id": name}, data["evidence"][name])
            marks = coverage_marks(gaps)
            receipt.update(coverage_marks=marks[:512], coverage_overflow=len(marks) > 512)
        summary = summarize_fleet(policy, report, current=datetime.fromisoformat(report["finished"]))
        counts = summary["coverage"]
        self.assertEqual(counts["required_records"] + counts["excluded_or_retired"], len(report["inventory"]))
        self.assertEqual(counts["matched_sources"], len(report["receipts"]))
        self.assertEqual(counts["fresh_receipts"], counts["configured_sources"])
        self.assertEqual(counts["accepted_unknown"], len(report["gaps"]))
        self.assertEqual(counts["empty_with_home_counts"] + counts["empty_unverified"],
                         sum(r["status"] == "inspected-empty" for r in report["inventory"].values()))
        later = watch_status(summary)["fleet"]
        self.assertNotIn("coverage", later)
        self.assertEqual(later["cohort"], self.fleet["cohort"])
        self.assertTrue(later["reachable_fresh"] and later["state"] == "finished")
        members = set(later["hourly_evidence"]["marks"])
        if withhold_census:
            # Lose only a census. Both genuine receipt clocks and the cohort
            # still have to validate before any warning can be forwarded.
            empty = next(n for n, row in report["inventory"].items() if row["status"] == "inspected-empty")
            del report["census"][empty]
            incomplete = summarize_fleet(policy, report, current=datetime.fromisoformat(report["finished"]))
            self.assertIsNone(incomplete["coverage"]["matched_sources"])
            self.assertGreater(incomplete["coverage"]["empty_unverified"], 0)
            later = watch_status(incomplete)["fleet"]
            self.assertEqual(later["state"], "incomplete")
            self.assertFalse(later["reachable_fresh"])
            self.assertNotIn(empty, json.dumps(later))
            self.assertEqual(set(later["hourly_evidence"]["marks"]) - members,
                             {hashlib.sha256(b"missing-census\0" + empty.encode()).hexdigest()[:12]})
        remaining = later["hourly_evidence"]["marks"]
        self.assertTrue(remaining and not set(remaining).intersection(self.fleet["failed_sources"]))

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            box = Maildir(root / "inbox")
            self.addCleanup(box.close)
            args = SimpleNamespace(local=False, hourly=True, state=root / "state", delivery=None,
                                   recipient="postmaster@localhost", test=True, config=root / "config")

            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            def observe(fleet, expected):
                with listener(dict(watch=fleet)) as (_, route, _):
                    cmd = _command(route, operation="session-fleet-watch")
                    args.config.write_text(json.dumps(dict(archive_status_command=cmd, expected_cohort=self.fleet['cohort'])))
                    for _ in range(2):
                        run(args, transport=transport, current=datetime.fromisoformat(fleet["finished"]))
                        self.assertEqual(len(box), expected)
                return json.loads(args.state.read_bytes())

            self.assertEqual(observe(self.fleet, 1)["details"], self.fleet["failed_sources"])
            checkpoint = args.state.with_suffix(".last-fleet")
            if withhold_census:
                # Start with all member incidents already open. Only the
                # missing census can trigger a further notification.
                notify(args, "incomplete", transport, preserve=True, details=members)
                self.assertEqual(len(box), 2)
                before = checkpoint.read_bytes()
                truncated = dict(later["hourly_evidence"], marks=remaining[:-1])
                observe(dict(later, hourly_evidence=truncated), 2)
                self.assertEqual(checkpoint.read_bytes(), before)
            state = observe(later, 3 if withhold_census else 2)
            record = json.loads(checkpoint.read_bytes())
            self.assertEqual(record["finished"], later["finished"])
            if withhold_census:
                self.assertIsNone(record["completed"])
                self.assertEqual(set(state["active"]), {"failed", "incomplete"})
                self.assertEqual(set(state["details"]), set(remaining).union(self.fleet["failed_sources"]))
                self.assertEqual(observe(self.fleet, 3), state)
            else:
                self.assertEqual(state["active"], ["incomplete"])
                self.assertTrue(state["details"] == remaining)
                self.assertEqual(record["completed"], later["finished"])
            with self.assertRaisesRegex(ValueError, "replayed or changed"):
                watched_fleet(self.fleet, checkpoint, set())
            expired = datetime.fromisoformat(later["finished"]) + timedelta(seconds=4501)
            self.assertEqual(watched_fleet(later, checkpoint, set(), current=expired), "stale")


@unittest.skipUnless(os.getenv("SESSION_RECOVERY_REVIEW"), "requires a real scheduled recovery")
class MemberCoverage(unittest.TestCase):
    def test_independent_warnings_gate_whole_fleet_readiness(self):
        from exporters.fleet_inventory import member_coverage_clear

        data = json.loads(Path(os.environ["SESSION_RECOVERY_REVIEW"]).read_bytes())
        policy, receipts = data["policy"], data["report"]["receipts"]
        self.assertEqual(set(receipts), set(data["evidence"]))
        self.assertTrue(all(r["issues"] == 0 for r in receipts.values()))
        self.assertFalse(member_coverage_clear(policy, receipts))
        for name, row in receipts.items():
            marks = coverage_marks(coverage_problems({"id": name}, data["evidence"][name]))
            row.update(coverage_marks=marks[:512], coverage_overflow=len(marks) > 512)
        self.assertFalse(member_coverage_clear(policy, receipts))
        clean = [s for s in policy["sources"] if not receipts[s["id"]]["coverage_marks"]]
        self.assertTrue(0 < len(clean) < len(receipts))
        subset = {s["id"]: receipts[s["id"]] for s in clean}
        self.assertFalse(member_coverage_clear(policy, subset))
        reduced = dict(policy, sources=clean)
        self.assertTrue(member_coverage_clear(reduced, subset))
        row = next(iter(subset.values()))
        row.pop("coverage_overflow")
        self.assertFalse(member_coverage_clear(reduced, subset))


@unittest.skipUnless(os.getenv("SESSION_WATCH_REVIEW"), "requires a private complete hourly watch projection")
class WatchReview(unittest.TestCase):
    def setUp(self):
        recorded = json.loads(Path(os.environ["SESSION_WATCH_REVIEW"]).read_bytes())["fleet"]
        self.end = datetime.fromisoformat(recorded["finished"])
        self.fleet = watch_status(recorded)["fleet"]
        self.evidence = self.fleet["hourly_evidence"]
        self.assertGreater(len(self.evidence["clocks"]), 1)
        self.assertGreater(len(self.evidence["marks"]), 1)

    def test_partial_result_cannot_clear_coverage(self):
        for field in ("marks", "clocks"):
            for retained in (self.evidence[field][:-1], []):
                projection = dict(self.fleet, hourly_evidence=dict(self.evidence, **{field: retained}))
                details = set()
                self.assertEqual(hourly_status(projection, details, current=self.end), "failed")
                self.assertFalse(details)

    def test_duplicate_or_missing_source_cannot_clear_coverage(self):
        clocks = self.evidence["clocks"]
        for rows in (clocks[:-1], clocks[:-1] + clocks[:1],
                     clocks[:-1] + [dict(clocks[-1], source_tag=clocks[0]["source_tag"])]):
            changed = dict(self.fleet, hourly_evidence=hourly_projection(rows, []))
            self.assertEqual(hourly_status(changed, set(), current=self.end), "failed")
        self.assertEqual(hourly_status(dict(self.fleet, cohort=None), set(), current=self.end), "failed")

    def test_independent_cohort_survives_receiver_scope_loss(self):
        rows = self.evidence["clocks"][:-1]
        reduced = dict(self.fleet, cohort=watch_cohort(r["source_tag"] for r in rows),
                       hourly_evidence=hourly_projection(rows, self.evidence["marks"]))
        self.assertEqual(hourly_status(reduced, set(), current=self.end), "incomplete")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = SimpleNamespace(hourly=True, state=root / "state", config=root / "config")
            policy = dict(archive_status_command=["cat", str(root / "report")])
            for fleet, pin in ((reduced, self.fleet["cohort"]), (self.fleet, None)):
                (root / "report").write_text(json.dumps(watch_status(fleet)))
                args.config.write_text(json.dumps(dict(policy, expected_cohort=pin) if pin else policy))
                details = set()
                self.assertEqual(probe_status(args, details), "failed")
                self.assertFalse(details or args.state.with_suffix(".last-fleet").exists())

    def test_same_completion_cannot_drop_a_warning_even_with_matching_count(self):
        with tempfile.TemporaryDirectory() as root:
            checkpoint = Path(root) / "last-fleet"
            self.assertEqual(watched_fleet(self.fleet, checkpoint, set(), current=self.end), "incomplete")
            first = checkpoint.read_bytes()
            shortened = self.evidence["marks"][:-1]
            changed = dict(self.fleet, hourly_evidence=hourly_projection(self.evidence["clocks"], shortened))
            details = set()
            with self.assertRaisesRegex(ValueError, "replayed or changed"):
                watched_fleet(changed, checkpoint, details, current=self.end)
            self.assertFalse(details)
            self.assertTrue(first == checkpoint.read_bytes())
            self.assertFalse(any(m.encode() in first for m in self.evidence["marks"]))

    def test_duplicate_fleet_key_fails_before_age_check(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            args = SimpleNamespace(hourly=True, state=path / "state", config=path / "config")
            args.config.write_text(json.dumps({"archive_status_command": ["cat", str(path / "report")],
                                               "expected_cohort": self.fleet["cohort"]}))
            data = json.dumps(self.fleet)
            (path / "report").write_text('{"fleet":' + data + ',"fleet":' + data + '}')
            self.assertEqual(probe_status(args, set()), "failed")
            self.assertFalse(args.state.with_suffix(".last-fleet").exists())

    def test_protection_activity_ends_with_writer_lock(self):
        import hourly_inventory
        import hourly_writer
        with tempfile.TemporaryDirectory() as root:
            spool = Path(root).resolve()
            self.assertFalse(hourly_inventory.writer_running(spool))
            with hourly_writer.exclusive(spool):
                self.assertTrue(hourly_inventory.writer_running(spool))
            self.assertFalse(hourly_inventory.writer_running(spool))

    def test_missing_counts_and_replaced_mark_fail(self):
        for field in ("mark_count", "clock_count"):
            evidence = self.evidence.copy()
            del evidence[field]
            self.assertEqual(hourly_status(dict(self.fleet, hourly_evidence=evidence), set(), current=self.end),
                             "failed")
        marks = self.evidence["marks"]
        duplicate = dict(self.evidence, marks=marks[:-1] + marks[:1])
        self.assertEqual(hourly_status(dict(self.fleet, hourly_evidence=duplicate), set(), current=self.end),
                         "failed")

    def test_expired_replay_through_watcher_preserves_open_warnings(self):
        # Replay elapsed time against the actual source clocks. Keep the
        # receipt and the operating system clock unchanged.
        expired = self.end + timedelta(seconds=4501)
        with tempfile.TemporaryDirectory() as root, redirect_stdout(StringIO()):
            path = Path(root)
            box = Maildir(path / "inbox")
            self.addCleanup(box.close)
            args = SimpleNamespace(local=False, hourly=True, state=path / "state", delivery=None,
                                   recipient="postmaster@localhost", test=True, config=path / "config")
            args.config.write_text(json.dumps({"archive_status_command": ["cat", str(path / "report")],
                                               "expected_cohort": self.fleet["cohort"]}))
            (path / "report").write_text(json.dumps(watch_status(self.fleet)))

            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            details = set()
            status = hourly_status(self.fleet, details, current=self.end)
            self.assertEqual(status, "incomplete")
            notify(args, status, transport, details=details)
            old_mask = os.umask(0o077)
            try:
                for _ in range(2):
                    run(args, transport=transport, current=expired)
                    state = json.loads(args.state.read_bytes())
                    self.assertEqual(set(state["active"]), {"stale", "incomplete"})
                    self.assertTrue(set(state["details"]) == details)
                    self.assertEqual(len(box), 2)
            finally:
                os.umask(old_mask)

    def test_protection_watch_rejects_search_report_even_when_search_is_fresh(self):
        self.assertEqual(hourly_status(self.fleet, set(), current=self.end), "incomplete")
        with tempfile.TemporaryDirectory() as root, redirect_stdout(StringIO()):
            path = Path(root)
            box = Maildir(path / "inbox")
            self.addCleanup(box.close)
            args = SimpleNamespace(local=False, hourly=False, hourly_protection=True, state=path / "alert.json",
                                   recipient="postmaster@localhost", test=True, config=path / "config", delivery=None)
            (path / "search").write_text(json.dumps(watch_status(self.fleet)))
            args.config.write_text(json.dumps({"hourly_protection_command": ["cat", str(path / "search")],
                                               "max_age_seconds": 4500}))

            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            old_mask = os.umask(0o077)
            try:
                for _ in range(2):
                    run(args, transport=transport)
                    self.assertEqual(len(box), 1)
                    self.assertEqual(json.loads(args.state.read_bytes())["active"], ["hourly-unverified"])
                    self.assertFalse(args.state.with_suffix(".last-pair").exists())
            finally:
                os.umask(old_mask)

    def test_coverage_survives_failed_projection_and_recovery(self):
        with tempfile.TemporaryDirectory() as root, redirect_stdout(StringIO()):
            box = Maildir(Path(root) / "inbox")
            self.addCleanup(box.close)
            args = SimpleNamespace(local=False, hourly=True, state=Path(root) / "state",
                                   recipient="postmaster@localhost", test=True)

            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            missing = dict(self.fleet, hourly_evidence=dict(self.evidence, marks=[]))
            for fleet, expected in ((self.fleet, 1), (missing, 2), (missing, 2), (self.fleet, 2)):
                details = set()
                status = hourly_status(fleet, details, current=self.end)
                notify(args, status, transport, details=details, preserve=status in ("failed", "stale"))
                self.assertEqual(len(box), expected)
                state = json.loads(args.state.read_bytes())
                self.assertEqual(set(state["details"]), set(self.evidence["marks"]))
            self.assertEqual(state["active"], ["incomplete"])


@unittest.skipUnless(os.getenv("SESSION_ALERT_REVIEW"), "requires a private scheduled receipt projection")
class HourlyAlert(unittest.TestCase):
    @staticmethod
    def observation(path):
        data = json.loads(path.read_bytes())
        receipts = {}
        for name, observation in data["evidence"].items():
            marks = coverage_marks(coverage_problems({"id": name}, observation))
            receipts[name] = dict(observation["receipt"], coverage_marks=marks[:512],
                                  coverage_overflow=len(marks) > 512)
        fleet = dict(data["fleet"], hourly_evidence=hourly_evidence(receipts),
                     cohort=watch_cohort(map(watch_tag, receipts)))
        # Some retained projections omit round start. For interval controls
        # use a stricter lower bound from the first actual observation.
        fleet.setdefault("started", min(row["observed"] for row in receipts.values()))
        return receipts, fleet

    def setUp(self):
        self.receipts, self.fleet = self.observation(Path(os.environ["SESSION_ALERT_REVIEW"]))
        self.end = datetime.fromisoformat(self.fleet["finished"])
        self.start = min(datetime.fromisoformat(r["observed"]) for r in self.receipts.values())
        self.expired = self.start + timedelta(seconds=4501)
        self.details = set()
        self.assertEqual(hourly_status(self.fleet, self.details, current=self.end), "incomplete")
        self.assertGreater(len(self.details), 1)

    def partial_round(self, keep_warnings):
        """Withhold one real receipt while preserving the enrolled cohort and clocks."""
        import hashlib
        from archive_operator import summarize_fleet
        receipts, fleet = self.receipts, self.fleet
        if keep_warnings:
            receipts, fleet = self.observation(Path(os.environ["SESSION_ALERT_NEXT"]))
        remaining = {k: v for k, v in receipts.items() if bool(v["coverage_marks"]) == keep_warnings}
        self.assertEqual(len(remaining), 1)
        policy = dict(sources=[dict(id=k) for k in receipts], local_receiver=None)
        report = dict(started=fleet["started"], finished=fleet["finished"], receipts=remaining,
                      revision=hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest())
        partial = watch_status(summarize_fleet(policy, report))["fleet"]
        self.assertEqual(partial["state"], "failed")
        self.assertEqual(partial["cohort"], self.fleet["cohort"])
        return partial

    @unittest.skipUnless(os.getenv("SESSION_ALERT_NEXT"), "requires the following scheduled receipt")
    def test_partial_round_delivers_remaining_member_warnings(self):
        earlier, later = self.partial_round(False), self.partial_round(True)
        members = set(later["hourly_evidence"]["marks"])
        self.assertTrue(members)
        with tempfile.TemporaryDirectory() as root, redirect_stdout(StringIO()):
            folder = Path(root)
            box = Maildir(folder / "inbox")
            self.addCleanup(box.close)
            args = SimpleNamespace(hourly=True, local=False, state=folder / "state", delivery=None,
                                   recipient="postmaster@localhost", test=True, config=folder / "config")
            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            @contextmanager
            def endpoint(fleet):
                if os.getenv("SESSION_ALERT_SSH"):
                    from hourly_transport import _command
                    from qualify_hourly_transport import listener
                    with listener(dict(watch=fleet)) as (_, route, _):
                        yield _command(route, operation="session-fleet-watch")
                else:
                    (folder / "round").write_text(json.dumps(dict(fleet=fleet)))
                    yield ["cat", str(folder / "round")]

            evidence = later["hourly_evidence"]
            truncated = dict(later, hourly_evidence=dict(evidence, marks=evidence["marks"][:-1]))
            checkpoint = args.state.with_suffix(".last-fleet")
            for fleet, count in ((earlier, 1), (truncated, 1), (later, 2)):
                with endpoint(fleet) as command:
                    args.config.write_text(json.dumps(dict(archive_status_command=command,
                                                           expected_cohort=self.fleet["cohort"])))
                    for _ in range(2):
                        run(args, transport=transport, current=datetime.fromisoformat(fleet["finished"]))
                        self.assertEqual(len(box), count)
                        accepted = earlier if fleet is truncated else fleet
                        self.assertEqual(json.loads(checkpoint.read_bytes())["finished"], accepted["finished"])
            saved = json.loads(args.state.read_bytes())
            self.assertEqual(set(saved["active"]), {"incomplete", "failed"})
            expected = members.union(earlier["failed_sources"], later["failed_sources"])
            self.assertEqual(len(expected - set(saved["details"])), 0)
            self.assertEqual(len(saved["details"]), len(expected))
            for message in box:
                self.assertFalse(any(mark in message.as_string() for mark in expected))

    @unittest.skipUnless(os.getenv("SESSION_ALERT_NEXT"), "requires the following scheduled receipt")
    def test_partial_scope_cannot_clear_or_invent_warnings(self):
        later = self.partial_round(True)
        end = datetime.fromisoformat(later["finished"])
        evidence = later["hourly_evidence"]
        missing = evidence["missing_tags"]
        for tags in ([], missing * 2, [evidence["clocks"][0]["source_tag"]]):
            details = set()
            changed = dict(later, hourly_evidence=dict(evidence, missing_tags=tags))
            self.assertEqual(hourly_status(changed, details, current=end), "failed")
            self.assertFalse(details)
            with tempfile.TemporaryDirectory() as tmp:
                checkpoint = Path(tmp) / "checkpoint"
                self.assertEqual(watched_fleet(changed, checkpoint, details, current=end), "failed")
                self.assertFalse(checkpoint.exists() or details)
        as_success = dict(later, state="finished", reachable_fresh=True, failed_sources=[])
        self.assertEqual(hourly_status(as_success, set(), current=end), "failed")
        expired = end + timedelta(seconds=4501)
        details = set()
        self.assertEqual(hourly_status(later, details, current=expired), "stale")
        self.assertFalse(details)

    def test_all_sources_missing_preserves_each_source_incident(self):
        import hashlib
        from archive_operator import summarize_fleet
        policy = dict(sources=[dict(id=k) for k in self.receipts], local_receiver=None)
        report = dict(started=self.fleet["started"], finished=self.fleet["finished"], receipts={},
                      revision=hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest())
        empty = watch_status(summarize_fleet(policy, report))["fleet"]
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "checkpoint"
            details = set()
            self.assertEqual(watched_fleet(empty, checkpoint, details, current=self.end), "failed")
            self.assertEqual(len(details), len(self.receipts))
            self.assertEqual(details, set(empty["failed_sources"]))
            self.assertIsNone(json.loads(checkpoint.read_bytes())["completed"])

    @unittest.skipUnless(os.getenv("SESSION_ALERT_NEXT"), "requires the following scheduled receipt")
    def test_new_completion_cannot_reuse_one_still_fresh_receipt(self):
        _, later = self.observation(Path(os.environ["SESSION_ALERT_NEXT"]))
        end = datetime.fromisoformat(later["finished"])
        clocks = later["hourly_evidence"]["clocks"].copy()
        clocks[0] = self.fleet["hourly_evidence"]["clocks"][0]
        mixed = dict(later, hourly_evidence=hourly_projection(clocks, []))
        with tempfile.TemporaryDirectory() as root:
            checkpoint = Path(root) / "last-fleet"
            watched_fleet(self.fleet, checkpoint, set(), current=end)
            previous = checkpoint.read_bytes()
            with self.assertRaisesRegex(ValueError, "predates collection"):
                watched_fleet(mixed, checkpoint, set(), current=end)
            with self.assertRaisesRegex(ValueError, "Overlapping completed"):
                watched_fleet(dict(mixed, started=self.fleet["started"]), checkpoint, set(), current=end)
            self.assertEqual(previous, checkpoint.read_bytes())
            self.assertEqual(watched_fleet(later, checkpoint, set(), current=end), "incomplete")

    @unittest.skipUnless(os.getenv("SESSION_ALERT_NEXT"), "requires the following scheduled receipt")
    def test_overlapping_real_rounds_refuse_rollback_across_restart(self):
        _, later = self.observation(Path(os.environ["SESSION_ALERT_NEXT"]))
        end = datetime.fromisoformat(later["finished"])
        self.assertEqual(hourly_status(self.fleet, set(), current=end), "incomplete")
        with tempfile.TemporaryDirectory() as root:
            checkpoint = Path(root) / "last-fleet"
            for fleet in (self.fleet, later, later):
                self.assertEqual(watched_fleet(fleet, checkpoint, set(), current=end), "incomplete")
            accepted = checkpoint.read_bytes()
            details = set()
            with self.assertRaisesRegex(ValueError, "replayed or changed"):
                watched_fleet(self.fleet, checkpoint, details, current=end)
            self.assertFalse(details)
            self.assertTrue(accepted == checkpoint.read_bytes())
            self.assertEqual(watched_fleet(later, checkpoint, set(), current=end), "incomplete")

    @unittest.skipUnless(os.getenv("SESSION_ALERT_NEXT"), "requires the following scheduled receipt")
    def test_next_real_cut_advances_both_clocks_without_duplicate_warnings(self):
        later, fleet = self.observation(Path(os.environ["SESSION_ALERT_NEXT"]))
        self.assertEqual(self.receipts.keys(), later.keys())
        end = datetime.fromisoformat(fleet["finished"])
        self.assertTrue(self.end < end <= self.expired)
        for key, record in later.items():
            for field in ("observed", "received", "searchable"):
                self.assertLess(datetime.fromisoformat(self.receipts[key][field]),
                                datetime.fromisoformat(record[field]))
        details = set()
        self.assertEqual(hourly_status(fleet, details, current=self.expired), "incomplete")
        self.assertEqual(hourly_status(self.fleet, set(), current=self.expired), "stale")
        with tempfile.TemporaryDirectory() as root, redirect_stdout(StringIO()):
            box = Maildir(Path(root) / "inbox")
            args = SimpleNamespace(hourly=True, local=False, state=Path(root) / "state",
                                   recipient="postmaster@localhost", test=True)

            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            for marks in (self.details, details, details):
                notify(args, "incomplete", transport, details=marks)
            self.assertEqual(len(box), 1 + bool(details - self.details))
            self.assertEqual(set(json.loads(args.state.read_bytes())["details"]), details)
            box.close()

    def test_age_of_oldest_observation_survives_replay(self):
        self.assertEqual(hourly_status(self.fleet, set(), current=self.start + timedelta(seconds=4500)), "incomplete")
        self.assertEqual(hourly_status(self.fleet, set(), current=self.expired), "stale")
        self.assertEqual(hourly_status(self.fleet, set(), current=self.start-timedelta(seconds=1)), "stale")
        self.assertEqual(hourly_status(dict(self.fleet, hourly_evidence=None), set(), current=self.end), "failed")

    def test_watch_projection_excludes_private_source_fields(self):
        result = watch_status(dict(self.fleet, receipts=self.receipts))
        self.assertEqual(set(result), {"fleet"})
        self.assertFalse({"receipts", "ready", "last_success", "gaps"} & result["fleet"].keys())
        marks = set()
        self.assertEqual(hourly_status(result["fleet"], marks, current=self.end), "incomplete")
        self.assertEqual(marks, self.details)

    @unittest.skipUnless(os.getenv("SESSION_ALERT_SSH"), "requires private staging with loopback OpenSSH")
    def test_status_only_ssh_and_host_mismatch_preserve_warnings(self):
        import subprocess
        from hourly_transport import _command
        from qualify_hourly_transport import listener

        if datetime.now(UTC) < self.expired:
            self.skipTest("needs an expired scheduled receipt")
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            path = Path(folder)
            box = Maildir(path / "inbox")
            self.addCleanup(box.close)
            args = SimpleNamespace(local=False, hourly=True, state=path / "alert.json", delivery=None,
                                   recipient="postmaster@localhost", test=True, config=path / "config")

            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            def configure(route):
                command = _command(route, operation="session-fleet-watch")
                args.config.write_text(json.dumps(dict(archive_status_command=command, expected_cohort=self.fleet['cohort'])))
                return command

            notify(args, "incomplete", transport, details=self.details)
            with listener(dict(watch=watch_status(self.fleet)["fleet"])) as (_, route, alternate):
                refused = subprocess.run(_command(route), capture_output=True, timeout=15)
                self.assertNotEqual(refused.returncode, 0)
                self.assertFalse(refused.stdout)
                received = json.loads(subprocess.check_output(configure(route), timeout=15))
                self.assertTrue(received == watch_status(self.fleet))
                self.assertEqual(probe_status(args, set()), "stale")
                configure(dict(route, known_hosts=alternate))
                self.assertEqual(probe_status(args, set()), "failed")
                old = os.umask(0o077)
                try:
                    for expected in (2, 2, 3, 3):
                        if expected == 3:
                            configure(route)
                        run(args, transport=transport)
                        state = json.loads(args.state.read_bytes())
                        self.assertTrue(set(state["details"]) == self.details)
                        self.assertEqual(len(box), expected)
                    self.assertEqual(set(state["active"]), {"incomplete", "failed", "stale"})
                finally:
                    os.umask(old)

    @unittest.skipUnless(os.getenv("SESSION_ALERT_NEXT"), "requires the next scheduled receipt")
    def test_inflight_grace_requires_live_writer_and_previous_clock(self):
        import fcntl
        _, later = self.observation(Path(os.environ["SESSION_ALERT_NEXT"]))
        started = os.getenv("SESSION_ALERT_START") or later["started"]
        end = datetime.fromisoformat(later["finished"])
        self.assertLess(self.end, datetime.fromisoformat(started))
        self.assertLess(datetime.fromisoformat(started), end)
        report = dict(self.fleet, receipts=self.receipts)
        clocks = prior_clocks(report, self.receipts)
        self.assertEqual(clocks, self.fleet["hourly_evidence"]["clocks"])
        self.assertIsNone(prior_clocks(report, list(self.receipts)[1:]))
        self.assertIsNone(prior_clocks(dict(report, finished=None), self.receipts))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with (root / "fleet.lock").open("a") as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                running = collecting(root, clocks, len(self.receipts))
                self.assertEqual(running, clocks)
                self.assertIsNone(collecting(root, clocks[1:], len(self.receipts)))
                progress = watch_status(dict(state="incomplete", started=started, collecting=running,
                                             cohort=later["cohort"],
                                             collecting_count=len(self.receipts)))["fleet"]
                self.assertEqual(hourly_status(progress, set(), current=end), "active")
                duplicate = running[:-1] + running[:1]
                self.assertEqual(hourly_status(dict(progress, collecting=duplicate), set(), current=end), "failed")
                self.assertEqual(hourly_status(dict(progress, collecting=running[1:]), set(), current=end), "failed")
                checkpoint = root / "last-fleet"
                watched_fleet(self.fleet, checkpoint, set(), current=end)
                self.assertEqual(watched_fleet(progress, checkpoint, set(), current=end), "active")
                watched_fleet(later, checkpoint, set(), current=end)
                with self.assertRaisesRegex(ValueError, "Replayed collection progress"):
                    watched_fleet(progress, checkpoint, set(), current=end)
                self.assertEqual(hourly_status(progress, set(), current=self.expired), "stale")
                self.assertEqual(hourly_status(dict(progress, state="failed"), set(), current=end), "failed")
                self.assertEqual(hourly_status(progress, set(), current=self.end), "failed")
            progress["collecting"] = collecting(root, clocks, len(self.receipts))
            self.assertIsNone(progress["collecting"])
            self.assertEqual(hourly_status(progress, set(), current=end), "failed")

    def test_actual_marks_delivered_once_reopened_and_preserved_across_failure(self):
        with tempfile.TemporaryDirectory() as root, redirect_stdout(StringIO()):
            box = Maildir(Path(root) / "inbox")
            args = SimpleNamespace(local=False, state=Path(root) / "state", recipient="postmaster@localhost", test=True)

            @contextmanager
            def transport(args):
                yield args.recipient, box.add

            def report(details):
                return notify(args, "incomplete", transport, details=details)

            prior = set(sorted(self.details)[:-1])
            report(prior)
            report(self.details)
            report(self.details)
            self.assertEqual(len(box), 2)
            notify(args, "stale", transport, preserve=True)
            self.assertEqual(set(json.loads(args.state.read_bytes())["details"]), self.details)
            report(self.details)
            self.assertEqual(len(box), 3)
            report(prior)
            report(self.details)
            self.assertEqual(len(box), 4)
            for message in box:
                self.assertFalse(any(mark in message.as_string() for mark in self.details))
            box.close()


@unittest.skipUnless(os.getenv("MAC_SCOPE_REVIEW"), "requires a private source and receipt comparison")
class MacPreflight(unittest.TestCase):
    def setUp(self):
        from exporters.session_files import mac_preflight
        self.check = mac_preflight
        self.file = Path(os.environ["MAC_SCOPE_REVIEW"])
        data = json.loads(self.file.read_bytes())
        self.enrollment = data["census"]
        self.active = set(data["measurement"]["profiles"])
        self.stores = data["measurement"]["stores"]
        self.observed = self.check(self.active, self.stores, {}, self.enrollment)
        self.assertTrue(self.observed["preflight"])
        self.assertFalse(self.observed["unreviewed_roots"] or self.observed["missing"])
        self.assertTrue(self.observed["expected"] == sorted(data["measurement"]["prior"]))
        self.assertGreater(data["measurement"]["aliases"], 0)

    def test_unreviewed_profile_stays_visible_after_full_previous_receipt(self):
        remaining = self.enrollment["profiles"][:-1]
        subset = dict(self.enrollment, profiles=remaining)
        receipt = self.observed
        for _ in range(2):
            receipt = self.check(self.active, self.stores, receipt, subset)
            self.assertTrue(set(receipt["unreviewed_roots"]) == self.active - set(remaining))
            self.assertFalse(receipt["missing"])
            marks = coverage_marks(coverage_problems({"id": "native"}, {"coverage": {"mac_conversations": receipt}}))
            self.assertEqual(len(marks), 1)
        self.assertFalse(self.check(self.active, self.stores, receipt, self.enrollment)["unreviewed_roots"])

    def test_missing_scope_store_and_return(self):
        receipt = self.check(self.active, self.stores, self.observed, {})
        self.assertFalse(receipt["preflight"])
        self.assertEqual(len(receipt["unreviewed_roots"]), len(self.active) + len(self.stores))
        for _ in range(2):
            receipt = self.check(self.active, {}, receipt, self.enrollment)
            self.assertTrue(set(receipt["missing"]) == self.stores.keys())
        self.assertFalse(self.check(self.active, self.stores, receipt, self.enrollment)["missing"])

    def test_different_file_identity_cannot_replace_a_store_pin(self):
        stat = self.file.stat()
        mismatch = dict.fromkeys(self.stores, [stat.st_dev, stat.st_ino])
        self.assertFalse(mismatch == self.stores)
        receipt = self.check(self.active, mismatch, self.observed, self.enrollment)
        self.assertTrue(receipt["store_pins"] == self.stores)
        self.assertFalse(receipt["store_pins"] == mismatch)
        self.assertEqual(receipt["changed_stores"], sorted(self.stores))
        from exporters.mac_conversations import outstanding
        from exporters.session_files import mac_store_allowed
        self.assertEqual(outstanding(receipt)["issues"], sorted(self.stores))
        for name in self.stores:
            self.assertFalse(mac_store_allowed(self.file.parent, Path(name), receipt))
        returned = self.check(self.active, self.stores, receipt, self.enrollment)
        self.assertFalse(returned["changed_stores"])
        self.assertEqual(returned["store_pins"], self.stores)
