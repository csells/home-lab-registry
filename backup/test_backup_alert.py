import json
from pathlib import Path
import sys
import tempfile
import unittest

import backup_alert
import backup_report

HOUR, DAY = 3600, 86400
NOW = 1_800_000_000


def op(kind, age, status="STATUS_SUCCESS"):
    return {kind: {}, "status": status, "unixTimeStartMs": str(int((NOW - age) * 1000)),
            "unixTimeEndMs": str(int((NOW - age) * 1000))}


class ReportTests(unittest.TestCase):
    def check(self, healthy, text, *operations):
        got, evidence = backup_report.assess(list(operations), NOW)
        self.assertEqual(got, healthy, evidence)
        self.assertIn(text, evidence)

    def test_backup_results(self):
        good, failed = op("operationBackup", HOUR), op("operationBackup", HOUR, "STATUS_ERROR")
        self.check(True, "last good", good)
        self.check(False, "The backup failed", op("operationBackup", 25 * HOUR), failed)
        self.check(False, "No good backup", failed)
        self.check(False, "No backup for 31 hours", op("operationBackup", 31 * HOUR))
        self.check(False, "No backup has run")
        # Tomorrow's scheduled run and a running one say nothing about today.
        self.check(True, "", good, op("operationBackup", -DAY, "STATUS_PENDING"),
                   op("operationBackup", 60, "STATUS_INPROGRESS"))

    def test_cleanup_failures_count_only_when_they_persist(self):
        since = backup_report.cleanup_failing_since
        bad = [op("operationForget", days * DAY + HOUR, "STATUS_ERROR") for days in range(4)]
        self.assertIsNone(since([], NOW))
        self.assertIsNone(since(bad[:2], NOW))
        self.assertEqual(since(bad, NOW), NOW - 3 * DAY - HOUR)
        self.assertIsNone(since([*bad[1:], op("operationForget", HOUR)], NOW))

    def test_disabled_and_separate_plans_are_skipped_and_new_ones_are_noticed(self):
        seen = {}

        class Registry:
            def active(self):
                return {"drive-backup-a": 1, "central-backup": 2}

            def observe(self, record, revision, healthy, evidence):
                seen[record] = healthy, evidence

        plans = backup_report.enabled({"plans": [{"id": "a"}, {"id": "own"}, {"id": "new"},
                                                 {"id": "off", "schedule": {"disabled": True}}]})
        result = backup_report.report(plans, ["own"], lambda plan: [], Registry())
        self.assertFalse(result)
        self.assertEqual(sorted(seen), ["central-backup", "drive-backup-a"])
        self.assertIn("record: new.", seen["central-backup"][1])


class AlertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.feed, self.sent, self.now = Path(directory.name) / "feed", [], NOW
        self.config = dict(state=f"{directory.name}/state.json", hold_minutes=20, link="LINK", mail={},
                           registry_command=[sys.executable, "-c",
                                             "import sys;print(open(sys.argv[1]).read())", str(self.feed)])

    def step(self, minutes=30, send=None, **health):
        self.feed.write_text(json.dumps(dict(services=[
            dict(id=i, spec=dict(name=i.upper(), lifecycle="active", capabilities=["backup-health"]),
                 health=dict(status=s, evidence=f"{i} evidence")) for i, s in health.items()])))
        self.now += minutes * 60
        before = len(self.sent)
        backup_alert.run(self.config, now=self.now, send=send or (lambda *a: self.sent.append(a[1:])))
        return self.sent[before:]

    def test_one_message_per_failure_and_one_on_recovery(self):
        self.assertEqual(self.step(a="healthy", b="healthy"), [])
        self.assertEqual(self.step(a="unhealthy", b="healthy"), [])
        (subject, body), = self.step(a="unhealthy", b="healthy")
        self.assertEqual(subject, "Backup problem: A")
        self.assertIn("a evidence", body)
        self.assertEqual(self.step(a="unhealthy", b="healthy"), [])
        self.assertEqual(self.step(a="stale", b="healthy"), [])
        self.assertEqual(self.step(a="healthy", b="healthy"), [])
        (subject, body), = self.step(60, a="healthy", b="healthy")
        self.assertEqual(subject, "Recovered: A")
        self.assertEqual(self.step(a="healthy", b="healthy"), [])

    def test_a_brief_problem_is_not_reported(self):
        self.step(a="unhealthy", b="healthy")
        self.assertEqual(self.step(10, a="unhealthy", b="healthy"), [])
        self.assertEqual(self.step(a="healthy", b="healthy"), [])
        self.assertEqual(self.step(a="unhealthy", b="healthy"), [])

    def test_a_silent_controller_is_one_incident_and_hides_no_earlier_failure(self):
        self.step(a="unhealthy", b="healthy")
        self.step(a="unhealthy", b="healthy")
        self.assertEqual(self.step(a="stale", b="stale"), [])
        (subject, body), = self.step(a="stale", b="unknown")
        self.assertEqual(subject, "Backup problem: Backup machine")
        self.assertIn("Still not fixed:\n- A", body)
        self.step(a="unhealthy", b="healthy")
        (subject, body), = self.step(60, a="unhealthy", b="healthy")
        self.assertEqual(subject, "Recovered: Backup machine")
        self.assertIn("Still not fixed:\n- A", body)
        self.step(a="healthy", b="healthy")
        (subject, _), = self.step(60, a="healthy", b="healthy")
        self.assertEqual(subject, "Recovered: A")

    def test_recoveries_are_sent_together_and_a_relapse_cancels_one(self):
        self.step(a="unhealthy", b="unhealthy", c="unhealthy", d="healthy")
        (subject, _), = self.step(a="unhealthy", b="unhealthy", c="unhealthy", d="healthy")
        self.assertEqual(subject, "3 backup problems")
        self.assertEqual(self.step(a="healthy", b="unhealthy", c="healthy", d="healthy"), [])
        self.assertEqual(self.step(a="healthy", b="healthy", c="unhealthy", d="healthy"), [])
        self.assertEqual(self.step(a="healthy", b="healthy", c="unhealthy", d="healthy"), [])
        (subject, body), = self.step(a="healthy", b="healthy", c="unhealthy", d="healthy")
        self.assertEqual(subject, "2 backups recovered")
        self.assertIn("Still not fixed:\n- C", body)

    def test_an_unreadable_or_empty_registry_is_reported(self):
        self.step(a="healthy", b="healthy")
        self.assertEqual(self.step(), [])
        self.config["registry_command"] = ["/nonexistent"]
        (subject, _), = self.step()
        self.assertEqual(subject, "Backup problem: Home-lab registry")

    def test_a_failed_send_is_retried(self):
        def fail(*_):
            raise OSError("mail server down")
        self.step(a="unhealthy", b="healthy")
        with self.assertRaises(OSError):
            self.step(send=fail, a="unhealthy", b="healthy")
        self.assertEqual(len(self.step(a="unhealthy", b="healthy")), 1)
        self.step(a="healthy", b="healthy")
        with self.assertRaises(OSError):
            self.step(60, send=fail, a="healthy", b="healthy")
        self.assertEqual(len(self.step(a="healthy", b="healthy")), 1)

    def test_a_retired_record_closes_quietly(self):
        self.step(a="unhealthy", b="healthy", c="healthy")
        self.step(a="unhealthy", b="healthy", c="healthy")
        self.assertEqual(self.step(b="healthy", c="healthy"), [])


if __name__ == "__main__":
    unittest.main()
