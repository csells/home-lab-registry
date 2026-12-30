import hashlib
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest

import bb_native_links
import bb_event_ledger
from collect_plan import collect_one
import fleet_inventory
import t3_sessions
import session_files
import worker_journal
import retain_native
import native_watermarks
from unittest.mock import patch


class ProducerCoverageTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv("SESSION_FLEET_REVIEW"), "needs the private sender's fresh real receipts")
    def test_saved_census_rejects_equal_count_substitution(self):
        import fleet_sender
        config = json.loads(Path(os.environ["SESSION_FLEET_REVIEW"]).read_bytes())
        report = json.loads((Path(config["state"]) / "fleet-health.json").read_bytes())
        self.assertTrue(fleet_sender.accepted_coverage(config, report))
        receipt = max(report["receipts"].values(), key=lambda row: len(row["stamps"]))
        stamps = receipt["stamps"]
        self.assertGreater(len(set(stamps)), 1)
        original = stamps[0]
        stamps[0] = next(s for s in stamps if s != original)
        self.assertFalse(fleet_sender.accepted_coverage(config, report))
        stamps[0] = original
        receipt["deferred"] += 1
        self.assertFalse(fleet_sender.accepted_coverage(config, report))
        receipt["deferred"] -= 1
        self.assertTrue(fleet_sender.accepted_coverage(config, report))
        report["census"].clear()
        self.assertFalse(fleet_sender.accepted_coverage(config, report))

    def test_same_digest_after_deferral_is_sent_once_including_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(Path(tmp) / "data.db")) as db:
            root = Path(tmp).resolve()
            shutil.copyfile(__file__, root / "stream")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE records(id)")
            rules = {"file_globs": ["stream"], "sqlite_globs": ["data.db"]}
            (root / "rules").write_text(json.dumps(rules))
            for name in ("first", "busy"):
                (root / name).mkdir()
            first = session_files.capture(root, root / "first", rules)
            self.assertFalse(first["deferred"])
            with patch.object(session_files, "read_exact", side_effect=session_files.Changed):
                busy = session_files.capture(root, root / "busy", rules, first["revisions"])
            self.assertCountEqual(busy["deferred"], ["stream", "data.db"])
            for expected in (["stream", "data.db", "data.db-wal"], []):
                with tempfile.TemporaryFile() as out:
                    subprocess.run([sys.executable, "-B", session_files.__file__, "--root", root,
                                    "--config", root / "rules", "--since", "-"],
                                   input=json.dumps(busy).encode(), stdout=out, check=True)
                    out.seek(0)
                    with tarfile.open(fileobj=out) as tar:
                        busy = json.load(tar.extractfile("manifest.json"))
                        self.assertCountEqual(tar.getnames(), [*expected, "manifest.json"])
                self.assertFalse(busy["deferred"])
                self.assertEqual(busy["revisions"], first["revisions"])

    def test_transfer_reserve_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "stream").write_bytes(Path(__file__).read_bytes())
            command = [sys.executable, session_files.__file__, "--root", root, "--file", "stream"]
            source = dict(id="native", kind="native", command=list(map(str, command)))
            # Real free space moves while other jobs run.
            with (patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=1000)),
                  self.assertRaisesRegex(ValueError, "reserve")):
                collect_one(source, root, None, reserve=1000)
            self.assertFalse((root / "native/stream").exists())
            shutil.rmtree(root / "native")
            collect_one(source, root, None, reserve=1)
            self.assertEqual((root / "native/stream").read_bytes(), Path(__file__).read_bytes())

    def test_native_links_distinguish_missing_and_prompt_only_histories(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE threads(id, provider_id);
                CREATE TABLE events(thread_id, provider_thread_id);
                INSERT INTO threads VALUES ('a','codex'), ('b','codex');
                INSERT INTO events VALUES ('a',''), ('a','match'), ('a','match'),
                    ('a','prompt'), ('a','missing'), ('b',NULL);
            """)
            catalog = {
                "mac/bb/a": {"members": {"events.json": "events-digest"}},
                "mac/codex/match": {"members": {"rollout.jsonl": "native-digest"}, "revisions": []},
                "mac/codex/prompt": {"members": {"prompt-history.jsonl": "prompt-digest"}, "revisions": []},
            }
            result = bb_native_links.compare(db, catalog, "mac", ["codex"])
        self.assertEqual(result["threads"], 2)
        self.assertEqual(len(result["links"]), 4)
        self.assertEqual({r["provider_thread"]: r["native_status"] for r in result["links"]}, {
            None: "no-provider-id", "match": "native-catalog-entry",
            "prompt": "prompt-only-native-entry", "missing": "no-native-catalog-entry",
        })
        self.assertTrue(all(r["bb_events_sha256"] == "events-digest"
                            for r in result["links"] if r["thread"] == "a"))

    def test_spool_census_finds_a_journal_omitted_by_export_selectors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            spool = root / "native-retention"
            spool.mkdir()
            (spool / "hooks.jsonl").write_text("{}\n")
            capture = session_files.capture(root, root / "out", {"native_retention_spool": spool.name})
            row = capture["coverage"]["native_retention"]["journals"]["native-retention/hooks.jsonl"]
            self.assertEqual(row["status"], "uncollected")
            self.assertIsNone(row["watermark"])

    def test_interrupted_hook_remains_visible_after_a_later_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "native.jsonl"
            source.write_text("{}\n")
            spool = root / "native-retention"
            event = {"session_id": "sample", "hook_event_name": "PreCompact", "transcript_path": str(source)}
            with patch.object(retain_native, "retain", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                retain_native.run("codex", [root], spool, event)
            retain_native.run("codex", [root], spool, event)
            path = spool / "codex/sample/hooks.jsonl"
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            status, mark = native_watermarks.inspect_journal(path, sha, None)
            self.assertEqual((status, mark["unfinished_hooks"], mark["records"]), ("continuous", 1, 3))

    def test_verified_journal_prefix_survives_rewrites_and_missing_captures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            spool = root / "native-retention"
            spool.mkdir()
            path = spool / "hooks.jsonl"
            rules = {"native_retention_spool": spool.name, "file_globs": ["native-retention/*.jsonl"]}
            key = path.relative_to(root).as_posix()
            before = b'{"hook":{"index":1},"observations":{}}\n'
            after = b'{"hook":{"index":2},"observations":{}}\n'
            checkpoint = {}
            for i, (payload, status, records) in enumerate([
                (before, "continuous", 1), (before + after, "continuous", 2),
                (after, "verified-prefix-missing", 2), (after, "verified-prefix-missing", 2),
                (None, "missing", 2), (before + after + b"{", "invalid-record", 2),
                (before + after + after, "continuous", 3),
            ]):
                if payload is None:
                    path.unlink()
                else:
                    path.write_bytes(payload)
                target = root / str(i)
                target.mkdir()
                checkpoint = session_files.capture(root, target, rules, checkpoint.get("revisions"),
                    prior_retention=checkpoint.get("coverage", {}).get("native_retention"))
                (target / "manifest.json").write_text(json.dumps(checkpoint))
                session_files.verify(target)
                metric = checkpoint["coverage"]["native_retention"]
                self.assertGreater(metric["free_bytes"], 0)
                self.assertEqual(metric["spool_bytes"], len(payload or b""))
                row = metric["journals"][key]
                self.assertEqual((row["status"], row["watermark"]["records"]), (status, records))
                warnings = session_files.coverage_problems(
                    {"id": "native", "required_coverage": ["native_retention", "worker_runs"]}, checkpoint)
                self.assertIn("native has no worker_runs coverage report", warnings)
                self.assertNotIn("native has no native_retention coverage report", warnings)
                self.assertFalse(checkpoint["deferred"])
                self.assertEqual(any("unverified continuity" in problem for problem in warnings),
                                 status != "continuous")

    def test_staging_cannot_be_collected_even_if_another_binding_claims_it(self):
        inventory = {"host": {"status": "enrolled", "sources": ["one", "two"]},
                     "stage": {"status": "excluded-staging", "sources": ["two"]},
                     "new-producer": {"status": "unknown", "sources": []}}
        fleet_inventory.validate_sources(inventory, iter(["one"]))
        with self.assertRaisesRegex(ValueError, "Unreconciled"):
            fleet_inventory.require_fleet(inventory, ["one"])
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            fleet_inventory.require_fleet({"host": inventory["host"], "duplicate": inventory["host"]}, ["one", "two"])
        fleet_inventory.require_fleet({"host": inventory["host"]}, ["one", "two"])
        with self.assertRaisesRegex(ValueError, "excluded"):
            fleet_inventory.validate_sources(inventory, iter(["two"]))
        self.assertIn("new-producer needs producer inventory reconciliation",
                      fleet_inventory.problems(inventory, {"one"}))
        self.assertTrue(any("host lacks" in p for p in fleet_inventory.problems(inventory, {"one"})))

    def test_t3_attachment_requires_unique_source_identity_and_matching_size(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            dest = root / "capture"
            dest.mkdir()
            name = Path("one.png")
            (root / name).write_bytes(b"image bytes")
            digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
            ref = {"id": "one", "sizeBytes": 11}
            paths = {"one": [(name, digest)]}
            files, revisions = [], {}
            args = (root, dest, {}, files, revisions)
            self.assertFalse(t3_sessions.capture_attachment({"id": "missing"}, Path("thread"), paths, *args))
            self.assertFalse(t3_sessions.capture_attachment(dict(ref, sizeBytes=3), Path("thread"), paths, *args))
            self.assertTrue(t3_sessions.capture_attachment(ref, Path("thread"), paths, *args))
            self.assertEqual((dest / files[0]["path"]).read_bytes(), (root / name).read_bytes())

    def test_ordered_event_check_rejects_mutation_with_unchanged_count(self):
        data = [{"id": str(i), "seq": i, "type": "reply", "data": {"text": "λ" * 70000}, "threadId": "a"}
                for i in range(2)]
        expected = bb_event_ledger.Ledger()
        for event in data:
            expected.add(event["id"], event["seq"], event["type"], event["data"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.json"
            path.write_text(json.dumps(data, indent=2))
            bb_event_ledger.verify(path, "a", expected.receipt())
            path.write_text(json.dumps(data[::-1]))
            with self.assertRaisesRegex(ValueError, "differs"):
                bb_event_ledger.verify(path, "a", expected.receipt())

    def test_t3_retains_rewrite_to_empty_and_avoids_identity_collisions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.executescript("""
                    CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY, created_at TEXT);
                    CREATE TABLE orchestration_v2_projection_messages(message_id TEXT PRIMARY KEY, thread_id TEXT);
                    CREATE TABLE orchestration_v2_projection_turn_items(turn_item_id TEXT PRIMARY KEY, thread_id TEXT);
                    INSERT INTO orchestration_v2_projection_threads VALUES('a:b','2026-01-02'),('encoded-613a62','2026-01-01');
                    INSERT INTO orchestration_v2_projection_messages VALUES('old','a:b');
                """)
            first, second = root / "first", root / "second"
            first.mkdir()
            second.mkdir()
            rules = {"t3_database": source.name}
            one = session_files.capture(root, first, rules)
            self.assertEqual(len(one["files"]), 3)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("DELETE FROM orchestration_v2_projection_messages")
            two = session_files.capture(root, second, rules, one["revisions"])
            self.assertEqual(len(two["files"]), 1)
            self.assertEqual(two["files"][0]["bytes"], 0)
            self.assertGreater((first / two["files"][0]["path"]).stat().st_size, 0)

    def test_worker_receipt_cannot_certify_a_gap_or_an_unsealed_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            def check_worker(status):
                run = worker_journal.inspect(folder)
                self.assertEqual(run["status"], status)
                warnings = session_files.coverage_problems(
                    {"id": "worker"}, {"coverage": {"worker_runs": {folder.name: run}}})
                self.assertEqual(warnings, [] if status == "sealed" else ["worker has 1 incomplete worker journals"])

            (folder / "launch.json").write_text(json.dumps({"run_id": folder.name}))
            events = folder / "events.jsonl"
            events.write_bytes(b'{"seq":1,"event":{"type":"input"}}\n')
            check_worker("unsealed")
            seal = {"events": 1, "sha256": hashlib.sha256(events.read_bytes()).hexdigest(), "exit_code": 0}
            (folder / "exit.json").write_text(json.dumps(seal))
            check_worker("sealed")
            events.write_bytes(events.read_bytes().replace(b'input', b'other'))
            check_worker("seal-mismatch")
            events.write_bytes(events.read_bytes().replace(b'"seq":1', b'"seq":3'))
            check_worker("invalid-event")
