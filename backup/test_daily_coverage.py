"""Recheck filtered, independently read back daily observations in private staging."""
from contextlib import contextmanager, redirect_stdout
from io import StringIO
import json
from mailbox import Maildir
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from exporters import archive_alert, daily_coverage as daily, purge_filter, session_files


class ReportValidation(unittest.TestCase):
    def test_truncation_cannot_clear_incidents(self):
        for data in ("", "{}", "null", "[]"):
            with self.assertRaises(ValueError):
                archive_alert.daily_status(data, set(), {})

    def test_expired_readback_cannot_clear_a_gap(self):
        key, snap, pin = (daily.digest(value) for value in ("member", "snapshot", "content"))
        absent = dict(lost=[key], files={}, versions={})
        expired = {key: [snap, pin]}
        self.assertEqual(daily.recovery_snapshots(expired, [key], set()), [])
        self.assertEqual(daily.advance(absent, snap, set(), {}, lambda keys: expired), ({}, set()))

    def test_changed_or_reappearing_file_cannot_use_an_older_copy(self):
        key, snap, pin, changed = (daily.digest(v) for v in ("member", "snapshot", "old", "new"))
        prior = {key: [snap, pin]}
        present = dict(lost=[], versions={key: changed}, files={})
        self.assertEqual(daily.advance(present, snap, {snap}, prior, self.fail), ({}, set()))
        self.assertEqual(daily.last_versions({key}, [present, dict(present, versions={key: pin})]),
                         {key: changed})
        self.assertEqual(daily.last_versions({key}, [dict(present, versions={}), present]), {})


@unittest.skipUnless(os.getenv("SESSION_DAILY_REVIEW"), "requires a private daily Drive readback")
class DailyReview(unittest.TestCase):
    def setUp(self):
        d = self.d = json.loads(Path(os.environ["SESSION_DAILY_REVIEW"]).read_bytes())
        self.names = set(d["current"]["lost"])
        self.pins = daily.last_versions(self.names, d["prior"])
        self.copies = d["legacy"] | d["verified"]
        self.live = set(d["live"])
        self.assertEqual(set(self.pins), self.names)
        self.assertEqual(self.pins, {key: pin for key, (_, pin) in self.copies.items()})
        self.assertEqual(len(self.names) + len(d["links"]) + len(d["excluded"]), d["alerts"])

    def test_policy_covers_only_absent_expectations(self):
        ids = self.d["excluded"]
        source = dict(kind="bb", require_thread_census=True, expected_threads=ids)
        policy = {purge_filter.session_token("bb", key) for key in ids}
        self.assertEqual(daily.expected(source, {}, policy)[1], len(ids))
        self.assertEqual(daily.expected(source, {}, set()), (source, 0))
        observed = dict(event_ledgers=dict.fromkeys(ids))
        self.assertEqual(daily.expected(source, observed, policy), (source, 0))
        self.assertTrue(session_files.coverage_problems(dict(source, id="bb"), observed))

    def test_omitted_history_and_changed_version(self):
        self.assertNotEqual(self.pins, daily.last_versions(self.names, self.d["prior"][:1]))
        earlier = self.d["prior"][-1]
        copies = {k: [self.d["cuts"][-1], v] for k, v in earlier["files"].items()}
        saved, _ = daily.advance(self.d["prior"][2], self.d["cuts"][3], self.live, copies)
        self.assertEqual(set(saved), {k for k, (_, v) in copies.items() if self.pins[k] == v})
        self.assertFalse(daily.advance(self.d["current"], self.d["cuts"][0], self.live, {})[1])

    def test_unchanged_at_install_then_missing(self):
        present, missing = self.d["prior"][2], self.d["prior"][1]
        wanted = set(missing["lost"])
        self.assertTrue(wanted)
        self.assertTrue(wanted <= present["versions"].keys() - present["files"].keys())
        prior, _ = daily.advance(present, self.d["cuts"][3], self.live, {})
        calls = []

        def recover(keys):
            calls.append(keys)
            return {key: self.copies[key] for key in keys}

        for _ in range(2):
            prior, kept = daily.advance(missing, self.d["cuts"][2], self.live, prior, recover)
            self.assertEqual(kept, wanted)
        self.assertEqual(calls, [wanted])

    def test_legacy_copies_are_candidates_only_while_retained(self):
        legacy = self.d["legacy"]
        old = {snap for snap, _ in legacy.values()}
        newer = {snap for snap, _ in self.d["verified"].values()}
        self.assertTrue(old and newer and not old & newer)
        candidates = daily.recovery_snapshots(self.copies, legacy, self.live)
        self.assertIn(candidates[0], old)
        self.assertEqual(set(daily.recovery_snapshots(self.copies, legacy, self.live - old)), newer)
        self.assertEqual(daily.recovery_snapshots({}, legacy, self.live), [])

    def test_retention_expiry_reopens_during_another_incident(self):
        d = self.d
        copies = self.copies
        for snap, record in reversed(list(zip(d["cuts"][:4], [d["current"], *d["prior"][:3]]))):
            copies, retained = daily.advance(record, snap, self.live, copies)
            self.assertEqual(retained, set(record["lost"]))
        expired = {v[0] for v in d["legacy"].values()}
        _, after = daily.advance(d["current"], d["cuts"][0], self.live - expired, copies)
        self.assertEqual(retained - after, set(d["legacy"]))
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            root = Path(directory)
            box = Maildir(root / "mail")
            self.addCleanup(box.close)
            args = SimpleNamespace(state=root / "alert.json", recipient="postmaster@localhost",
                                   local=False, test=True)

            @contextmanager
            def inbox(args):
                yield args.recipient, box.add

            for keep, count in [(retained, 1), (after, 2), (after, 2), (retained, 2), (after, 3)]:
                gaps = dict(issues=d["links"])
                if keep != retained:
                    gaps["lost_members"] = sorted(retained - keep)
                issue = session_files.discovery_gaps("native", gaps)
                data = daily.summary([issue], len(keep), len(d["excluded"]), False)
                details, report = set(), {}
                status = archive_alert.daily_status(json.dumps(data), details, report)
                self.assertEqual(details, set(issue.marks))
                archive_alert.notify(args, status, inbox, details=details, daily=report)
                self.assertEqual(len(box), count)
            for message in box:
                body = message.get_payload(decode=True).decode()
                self.assertIn("Discovery or link checks", body)
                self.assertFalse(any(x in body for x in [*details, *self.names, *d["links"], *d["excluded"]]))
