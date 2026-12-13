from argparse import Namespace
import hashlib
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from archive_health import enrollment_problems
from archive_index import extra_indexes
from archive_payload import validate
from latest_search import partition_segments
from restore_local_archive import output_path
from exporters.archive_alert import notify, save
from exporters.session_files import coverage_problems, require_space, required_reports


class ReadinessTests(unittest.TestCase):
    def test_partial_segment_reuses_only_live_members(self):
        here = Path(__file__).parent
        paths = sorted(str(path) for path in here.glob("*.py"))
        a, b, c, d = paths[:4]
        grouped = {a: {a}, b: {b, c}, d: {d}}
        self.assertEqual(partition_segments(grouped, {a, b}), ({a: {a}}, {b}))
        self.assertEqual(partition_segments(grouped, set(paths)), (grouped, set()))
        self.assertEqual(partition_segments(grouped, set()), ({}, set()))

    def test_segment_restore_restricts_names_and_requires_index(self):
        key = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "work/config"
            name = f"config/segments/{key}/xapiandb/postlist.glass"
            self.assertEqual(output_path(root, name), root / "work" / name)
            with self.assertRaisesRegex(ValueError, "Missing"):
                extra_indexes(config, [key])
            for invalid in (name.replace(key, ".."), name.replace(key, "short"),
                            name.replace("postlist.glass", "flintlock"), name.replace("xapiandb", "..")):
                with self.assertRaises(ValueError):
                    output_path(root, invalid)

    def test_payload_requires_raw_only_digests(self):
        # Use actual file digests to exercise the set comparison.
        first, second = (hashlib.sha256(Path(f).read_bytes()).hexdigest()
                         for f in (__file__, Path(__file__).with_name("local_capture.py")))
        mapping = dict(schema=1, capture=first, objects=[second],
                       raw={first + "/capture/capture.json": first})
        validate(mapping, {first: first, second: second})
        for payload in ({second: second}, {first: second, second: second}):
            with self.assertRaisesRegex(ValueError, "payload"):
                validate(mapping, payload)

    def test_recovery_paths_are_restricted(self):
        root = Path(__file__).parent
        for member in ("/locations.db", "config/xapiandb/../../unexpected.glass",
                       "payload/../config", "local-backup.json", "local-verified-restore.json"):
            with self.assertRaises(ValueError):
                output_path(root, member)

    def test_reserve_before_extraction(self):
        with TemporaryDirectory() as directory:
            target = Path(directory)
            free = shutil.disk_usage(target).free
            require_space(target, 0, 1)
            with self.assertRaisesRegex(ValueError, "reserve"):
                require_space(target, free, free)

    def test_report_roles(self):
        self.assertEqual(required_reports(dict(coverage_role="cli")), {"agent_profiles", "native_retention"})
        self.assertEqual(required_reports(dict(coverage_role="bb")), {"server_provider_threads"})
        self.assertIn("worker_runs", required_reports(dict(coverage_role="worker")))
        with self.assertRaises(ValueError):
            required_reports(dict(coverage_role="other"))

    def test_scheduled_monitor_requires_enrollment(self):
        self.assertTrue(enrollment_problems(dict(id="source", kind="native")))
        self.assertTrue(enrollment_problems(dict(id="source", kind="bb", coverage_role="bb")))
        self.assertTrue(enrollment_problems(dict(id="source", kind="bb", coverage_role="cli")))
        self.assertFalse(enrollment_problems(dict(id="source", kind="native", coverage_role="worker")))

    def test_missing_and_invalid_reports(self):
        source = dict(id="worker", coverage_role="worker")
        self.assertEqual(coverage_problems(source, {"coverage": {"worker_runs": None}}),
                         ["worker has no worker_runs coverage report"])
        with self.assertRaisesRegex(ValueError, "Invalid worker_runs"):
            coverage_problems(source, {"coverage": {"worker_runs": []}})

    def test_recovery_and_uncertain_delivery(self):
        with TemporaryDirectory() as d:
            state = Path(d) / "incident.json"
            args = Namespace(state=state, recipient="operator")
            for accepted in (False, True):
                save(state, dict(recipient=args.recipient, status="space", accepted=accepted))
                if not accepted:
                    with self.assertRaises(RuntimeError):
                        notify(args, None, None)
                    self.assertTrue(state.exists())
                else:
                    self.assertEqual(notify(args, "space", None), 1)
                    self.assertEqual(notify(args, None, None), 0)
                    self.assertFalse(state.exists())
