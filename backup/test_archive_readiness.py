from argparse import Namespace
from contextlib import contextmanager, redirect_stderr
from io import StringIO
import json
import smtplib
import sqlite3
import hashlib
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from archive_health import enrollment_problems
from archive_index import extra_indexes
from archive_payload import validate
from index_maintenance import trigger
from latest_search import partition_segments
from local_capture import run
from restore_local_archive import output_path
from exporters.archive_alert import delivery_problems, local_problems, notify, save, probe_status
from exporters.fleet_inventory import archive_space
from exporters.session_files import coverage_problems, require_space, required_reports


class ReadinessTests(unittest.TestCase):
    def test_monitor_each_archive_volume(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "config").mkdir()
            library = work / "library"
            library.mkdir()
            settings = dict(work=tmp, library=str(library), minimum_free_bytes=1)
            result = archive_space(settings)
            self.assertEqual(set(result["free_bytes"]), {"work", "index", "library"})
            self.assertFalse(result["low"])
            settings["minimum_free_bytes"] = shutil.disk_usage(work).total + 1
            self.assertEqual(set(archive_space(settings)["low"]), {"work", "index", "library"})
            settings["minimum_free_bytes"] = 0
            with self.assertRaises(ValueError):
                archive_space(settings)
            (work / "config").rmdir()
            with self.assertRaises(FileNotFoundError):
                archive_space(settings | {"minimum_free_bytes": 1})

    def test_reclaim_only_abandoned_work_before_reserve_check(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            segments = work / "config/segments"
            key = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
            active = segments / key
            abandoned = segments / ".building-12345678"
            scratch = work / ".capture-abcdefgh"
            merge = work / ".fold-abcdefgh"
            unrelated = work / ".capture-87654321"
            for path in (active, abandoned, scratch, unrelated, merge):
                path.mkdir(parents=True)
            (scratch / ".collecting").touch()
            (merge / ".maintenance").touch()
            with sqlite3.connect(work / "locations.db") as db:
                db.execute("CREATE TABLE search_segments(segment,local)")
                db.execute("INSERT INTO search_segments VALUES(?,?)", (key, __file__))
            db.close()
            cfg = dict(work=tmp, library=tmp, minimum_free_bytes=shutil.disk_usage(tmp).total)
            with self.assertRaisesRegex(ValueError, "reserve"):
                run(cfg, "daily")
            self.assertTrue(active.is_dir() and unrelated.is_dir())
            self.assertFalse(abandoned.exists() or scratch.exists() or merge.exists())

    def test_rejected_new_alert_keeps_prior_acknowledgment(self):
        @contextmanager
        def reject(args):
            def send(message):
                raise smtplib.SMTPDataError(550, b"rejected")
            yield "test@example.invalid", send

        with TemporaryDirectory() as tmp:
            args = Namespace(local=True, state=Path(tmp) / "state", recipient="operator", test=True)
            accepted = dict(status="space", recipient=args.recipient, accepted=True)
            save(args.state, accepted)
            with self.assertRaises(smtplib.SMTPDataError):
                notify(args, {"space", "index"}, reject)
            self.assertEqual(json.loads(args.state.read_bytes()), accepted)
            self.assertEqual(notify(args, "space", None), 1)

    def test_incidents_clear_and_recur_independently(self):
        sent = []

        @contextmanager
        def transport(args):
            yield "test@example.invalid", sent.append

        with TemporaryDirectory() as tmp:
            args = Namespace(local=True, state=Path(tmp) / "state", recipient="operator", test=True)
            for problem, status in (("unresolved deferred inputs", "incomplete"),
                                    ("index maintenance deferred for space", "scratch")):
                save(args.state, dict(status=status, recipient=args.recipient, accepted=True))
                for added, topic in (("index behind capture", "index"),
                                     ("backup outside freshness window", "backup"),
                                     ("verified_restore missing", "restore")):
                    both = local_problems([problem, added])
                    sent.clear()
                    notify(args, both, transport)
                    notify(args, both, None)
                    self.assertEqual(len(sent), 1)
                    self.assertEqual(str(sent[0]["Subject"]), f"[Staging test] Agent archive alert — {topic}")
                    notify(args, "failed", transport)
                    notify(args, both, None)
                    self.assertEqual(len(sent), 2)
                    notify(args, local_problems([problem]), None)

    def test_failed_health_probe_retains_safe_diagnostic(self):
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as errors:
            args = Namespace(local=True, config=Path(tmp) / "private-path")
            self.assertEqual(probe_status(args), "failed")
            self.assertIn("FileNotFoundError", errors.getvalue())
            self.assertNotIn("private-path", errors.getvalue())

    def test_missing_or_unreadable_delivery_config_still_signals_lag(self):
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as errors:
            config = Path(tmp) / "private-delivery"
            self.assertEqual(delivery_problems(config, Path(tmp)), {"index"})
            config.write_bytes(Path(__file__).read_bytes())
            self.assertEqual(delivery_problems(config, Path(tmp)), {"index"})
            self.assertIn("JSONDecodeError", errors.getvalue())
            self.assertNotIn(str(config), errors.getvalue())

    def test_maintenance_signals(self):
        current = dict(segments=7, indexed_locations=100, hidden_base_locations=9)
        self.assertIsNone(trigger(current))
        self.assertEqual(trigger(dict(current, segments=8)), "segment count")
        self.assertEqual(trigger(dict(current, hidden_base_locations=10)), "obsolete locations")
        self.assertEqual(local_problems(["index maintenance failed or interrupted"]), {"maintenance"})
        self.assertEqual(local_problems(["index maintenance deferred for space"]), {"scratch"})
        self.assertEqual(local_problems(["index maintenance deferred for space", "low disk space"]), {"space", "scratch"})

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
            args = Namespace(local=True, state=state, recipient="operator")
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
