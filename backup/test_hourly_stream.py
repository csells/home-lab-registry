"""Negative controls with a real published catalog and fresh independent grant."""
from contextlib import ExitStack
import errno
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from hourly_recovery import canonical, parse, sha
import hourly_stream
import hourly_writer
import policy_witness


@unittest.skipUnless(os.getenv("PUBLISHED_REVIEW") and os.getenv("HOURLY_AUTHORITY"),
                     "requires a private inventory and current external policy")
class PublishedStream(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["PUBLISHED_REVIEW"])
        cls.authority = Path(os.environ["HOURLY_AUTHORITY"])
        with (cls.root / "package.z").open("rb") as f:
            package = parse(f.readline(65536))["package"]
            packed = f.read()
        raw = canonical(package)
        cls.receipt = sha(raw)
        cls.capture, cls.packed = raw, packed
        cls.other = package["anchor"]["head"]
        buffer = io.BytesIO()
        hourly_stream._Relay(buffer, lambda: None).begin(raw, packed)
        cls.data = buffer.getvalue()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name) / "restore"

    def test_other_receipt_refused_before_transport(self):
        source = io.BytesIO(self.data)
        with self.assertRaisesRegex(ValueError, "unwitnessed-cut"):
            hourly_stream.receive_bound(source, self.other, self.authority, self.dest, files_only=True)
        self.assertEqual(source.tell(), 0)
        self.assertFalse(self.dest.exists())

    def test_reproducible_session_draw(self):
        """Exercise real observations without opening private session bodies."""
        from archive_index import session_key
        import hourly_readback
        from qualify_archive_sample import design

        ref = parse(self.capture)["ref"]
        rows = []
        with policy_witness.continuous(self.authority, cut=self.receipt):
            with hourly_readback.catalog(self.packed, ref["observations"]) as source:
                source.readline(64 << 20)
                for i in range(ref["observations"]):
                    if i % 1024 == 0:
                        self.assertTrue(policy_witness.current(self.authority, cut=self.receipt) == ref["policy"])
                    path, digest, size, *_ = parse(source.readline(65537))
                    rows.append((path, digest, size, None))
            draw, sample, counts = design(self.receipt, rows)
            self.assertTrue((draw, sample, counts) == design(self.receipt, reversed(rows + rows[:100])))
            self.assertTrue(draw == design(self.receipt, rows, supplement=0)[0])
            self.assertEqual(len({session_key(p) for p, _, _ in draw}), len(draw))
            self.assertEqual(len(draw), min(299, counts["population"]))
            if counts["population"] >= 299:
                self.assertLessEqual(0.99 ** len(draw), 0.05)
                self.assertGreater(0.99 ** (len(draw) - 1), 0.05)
            self.assertEqual(len(design(self.receipt, rows[:1])[0]), 1)
            with self.assertRaisesRegex(ValueError, "sampling-parameters"):
                design(self.receipt, rows, confidence=1)
            self.assertTrue(policy_witness.current(self.authority, cut=self.receipt) == ref["policy"])

    @unittest.skipUnless(os.getenv("PUBLISHED_OBJECTS"), "requires the admitted private object spool")
    def test_filtered_increment_readback(self):
        """Restore selected real pins together, withholding the rest of the snapshot."""
        import hashlib
        import hourly_readback
        from qualify_hourly_recovery import TemporaryRepository

        objects = Path(os.environ["PUBLISHED_OBJECTS"])
        self.assertEqual(objects.resolve(strict=True), objects)
        self.assertFalse(Path("/proc/swaps").read_text().splitlines()[1:])

        def guard():
            return policy_witness.current(self.authority, cut=self.receipt)

        with policy_witness.continuous(self.authority, cut=self.receipt), \
                tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            view = hourly_readback.review_catalog(self.capture, self.packed, self.receipt, guard, None,
                                                   files_only=True)
            group = sorted((h, n) for h, n in view.sizes.items() if 0 < n < 65536)[:17]
            self.assertGreaterEqual(len(group), 3)
            root = Path(tmp)
            scratch = root / "scratch"
            scratch.mkdir(mode=0o700)
            outgoing = root / "hourly" / "objects"
            outgoing.mkdir(parents=True)
            for digest, size in group:
                guard()
                src = objects / digest
                self.assertTrue(src.resolve(strict=True) == src and src.stat().st_size == size)
                data = src.read_bytes()
                self.assertTrue(hashlib.sha256(data).hexdigest() == digest)
                (outgoing / digest).write_bytes(data)
                (outgoing / digest).chmod(0o400)
            repo = TemporaryRepository(root / "repo")
            sid = repo.append("--tag", "private-partial-review", "hourly", cwd=root)
            shutil.rmtree(outgoing.parent)
            pending = dict(group[1:])
            hourly_readback.verify_objects(repo, sid, pending, False, guard, scratch=scratch)
            self.assertFalse(any(scratch.iterdir()))
            name, size = group[0]
            with self.assertRaisesRegex(ValueError, "unsafe-object"):
                hourly_readback.verify_objects(repo, sid, pending | {name: size + 1}, False, guard, scratch=scratch)
            self.assertFalse(any(scratch.iterdir()))
            scratch.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "unsafe-scratch"):
                hourly_readback.verify_objects(repo, sid, pending, False, guard, scratch=scratch)
            guard()

    def test_recovery_without_controller_files(self):
        import hourly_readback
        import producer_policy

        with policy_witness.continuous(self.authority, cut=self.receipt):
            policy = policy_witness.current(self.authority, cut=self.receipt)
            with hourly_stream.recovery_policy({}, self.receipt, policy, grant=self.authority) as current:
                package = parse(self.capture)
                with hourly_readback.catalog(self.packed, package["ref"]["observations"]) as stream:
                    header = stream.readline(64 << 20)
                self.assertEqual(sha(header[:-1]), package["metadata"])
                self.assertTrue(producer_policy.digest(parse(header)["policy"]) == current())
            for receipt, trusted, grant, reason in (
                (self.receipt, policy, None, "missing-independent-policy"),
                (self.other, policy, self.authority, "unwitnessed-cut"),
                (self.receipt, self.other, self.authority, "changed-policy"),
            ):
                with self.assertRaisesRegex(ValueError, reason):
                    with hourly_stream.recovery_policy({}, receipt, trusted, grant=grant):
                        self.fail("unverified authority accepted")
            # Selecting both authorities must not weaken either one.
            with self.assertRaises(FileNotFoundError):
                with hourly_stream.recovery_policy({"purge_policy": self.dest}, self.receipt, policy,
                                                   grant=self.authority):
                    self.fail("missing selected exclusion file accepted")

    def test_source_age_uses_older_of_both_published_receipts(self):
        from datetime import datetime, timedelta
        import hourly_inventory
        import hourly_readback
        import published_files
        from exporters.archive_alert import protection_age, protection_clocks

        with policy_witness.continuous(self.authority, cut=self.receipt):
            package = parse(self.capture)
            self.assertTrue(policy_witness.current(self.authority, cut=self.receipt) == package["ref"]["policy"])
            with hourly_readback.catalog(self.packed, package["ref"]["observations"]) as stream:
                header = stream.readline(64 << 20)
            self.assertTrue(sha(header[:-1]) == package["metadata"])
            times = hourly_inventory.source_times(published_files.active_heads(parse(header)))
            observed = hourly_inventory.watch_clocks(times)
            self.assertEqual(set(observed), {"bb", "native"})
            first, last = sorted(datetime.fromisoformat(t) for t in observed.values())
            self.assertLess(first, last)
            end = first + timedelta(seconds=4500)
            clocks = protection_clocks(observed, end)
            self.assertIsNone(protection_age(clocks, end, 4500))
            self.assertEqual(protection_age(clocks, end + timedelta(seconds=1), 4500), "hourly-overdue")
            with self.assertRaises(ValueError):
                protection_clocks(observed, first)
            for key in times:
                with self.assertRaises(ValueError):
                    hourly_inventory.watch_clocks({key: times[key]})
            print("source ages", len(times), int((last - first).total_seconds()))

    def test_publication_lookup_against_complete_pinned_manifest(self):
        """Use the original manifest encoding. Read no session bodies."""
        import hourly_cut
        import hourly_readback
        import session_seed

        package = parse(self.capture)
        ref = package["ref"]
        with policy_witness.continuous(self.authority, cut=self.receipt):
            def guard():
                self.assertTrue(policy_witness.current(self.authority, cut=self.receipt) == ref["policy"])

            guard()
            self.dest.mkdir(mode=0o700)
            manifest = self.dest / "manifest.jsonl"
            limit = shutil.disk_usage(self.dest).free - (48 << 20)
            with hourly_readback.catalog(self.packed, ref["observations"]) as source, manifest.open("xb") as out:
                self.assertTrue(sha(source.readline()[:-1]) == package["metadata"])
                for i in range(ref["observations"]):
                    if not i % 1024:
                        guard()
                    path, digest, size, sid, member, stamp, proof, *_ = parse(source.readline(65537))
                    row = dict(path=path, hash=digest, bytes=size, snapshot=sid, member=member,
                               stamp=stamp, manifest_sha256=proof, origin="local")
                    data = json.dumps(row).encode() + b"\n"
                    self.assertLess(out.tell() + len(data), limit)
                    out.write(data)
                self.assertFalse(source.read(1))
            guard()
            started = time.monotonic()
            lookup = session_seed.Publication(self.dest, ref["originalManifest"])
            elapsed = time.monotonic() - started
            guard()
            self.assertTrue(sha(canonical(sorted(lookup.sizes.items()))) == ref["objectTable"])
            self.assertEqual(len(lookup.locations), ref["objects"])
            self.assertEqual(sum(lookup.sizes.values()), ref["bytes"])
            groups = list(hourly_cut.batches(lookup.sizes))
            self.assertTrue({key for group in groups for key in group} == lookup.locations.keys())
            historical = sum(path.parts[0] == "history" for path in lookup.locations.values())
            self.assertTrue(0 < historical < ref["objects"])
            guard()
            print("lookup", ref["observations"], ref["objects"], ref["bytes"], len(groups),
                  historical, round(elapsed, 2))

    def metadata_directory(self):
        self.dest.mkdir(mode=0o700)
        folder = self.dest / "hourly"
        folder.mkdir(mode=0o700)
        for sub in ("objects", "manifests"):
            (folder / sub).mkdir(mode=0o700)
        for name, data in (("capture.json", self.capture), ("cut.z", self.packed)):
            (folder / name).write_bytes(data)
            (folder / name).chmod(0o400)
        return folder

    def test_catalog_over_ssh(self):
        import hourly_transport
        from qualify_hourly_transport import listener

        def policy():
            return policy_witness.current(self.authority, cut=self.receipt)

        self.dest.mkdir(mode=0o700)
        info = dict(review=str(self.root), authority=str(self.authority), expected=self.receipt)
        ref = parse(self.capture)["ref"]
        with policy_witness.continuous(self.authority, cut=self.receipt), listener(info) as (_, route, _):
            route = dict(route, timeout=60)
            epoch = policy_witness.epoch()
            with hourly_writer.exclusive(self.dest):
                for receipt, grant in ((self.other, epoch), (self.receipt, self.other)):
                    with hourly_writer.streaming_folder(self.dest) as folder:
                        with self.assertRaisesRegex(ValueError, "source-incomplete"):
                            with hourly_transport.transport(route, receipt, policy, epoch=grant,
                                                             catalog_folder=folder):
                                self.fail("accepted mismatched grant")
                        self.assertEqual({p.name for p in folder.iterdir()}, {"objects", "manifests"})
                    self.assertFalse(any(self.dest.iterdir()))
                with hourly_writer.streaming_folder(self.dest) as folder:
                    with hourly_transport.transport(route, self.receipt, policy, epoch=epoch,
                                                    catalog_folder=folder) as fetch, ExitStack() as stack:
                        self.assertEqual((folder / "capture.json").read_bytes(), self.capture)
                        self.assertEqual((folder / "cut.z").read_bytes(), self.packed)
                        view, unchanged = hourly_writer._prepare(
                            folder, self.receipt, policy, None, None, True, stack, fetch)
                        self.assertEqual(len(view.sizes), ref["objects"])
                        self.assertEqual(sum(view.sizes.values()), ref["bytes"])
                        self.assertEqual(sha(canonical(sorted(view.sizes.items()))), ref["objectTable"])
                        unchanged()
                        with self.assertRaisesRegex(ValueError, "unread-handoff"):
                            view.complete()
                        self.assertEqual(view.transfers, 0)
                    self.assertFalse(os.path.ismount(folder / "objects"))
                self.assertFalse(any(self.dest.iterdir()))
        print("catalog", ref["observations"], ref["objects"], ref["bytes"], len(self.packed))

    @unittest.skipUnless(os.getenv("PUBLISHED_PRIOR") and os.getenv("HOURLY_PRIOR_AUTHORITY"),
                         "requires an independently authorized previous inventory")
    def test_published_increment_plan(self):
        """Prove selection only. A catalog cannot authorize reuse of a stored blob."""
        from collections import Counter
        from dataclasses import replace
        import hourly_readback
        import hourly_retention
        import hourly_view

        def admit(root, authority, previous=None):
            with (root / "package.z").open("rb") as source:
                package = parse(source.readline(65536))["package"]
                packed = source.read((385 << 20) + 1)
            raw = canonical(package)
            receipt = sha(raw)

            def policy():
                return policy_witness.current(authority, cut=receipt)

            with policy_witness.continuous(authority, cut=receipt):
                self.assertEqual(parse((root / "sourceAnchor").read_bytes()), package["anchor"])
                for tag in ("before", "after"):
                    self.assertEqual((root / tag).read_text().strip(), policy())
                view = hourly_readback.review_catalog(raw, packed, receipt, policy, None,
                                                      previous, files_only=True)
                if previous is None:
                    with hourly_readback.catalog(packed, package["ref"]["observations"]) as stream:
                        tokens = parse(stream.readline(64 << 20))["policy"]
                    self.retained = hourly_retention.freeze(view, tokens, receipt, policy)
                    self.trusted = sha(self.retained)
                return view

        prior = admit(Path(os.environ["PUBLISHED_PRIOR"]), Path(os.environ["HOURLY_PRIOR_AUTHORITY"]))
        latest = admit(self.root, self.authority, prior)
        self.assertTrue(prior.sizes.items() < latest.sizes.items())
        self.assertTrue(prior.observations < latest.observations)
        changes = latest.observations - prior.observations
        additions = latest.sizes.keys() - prior.sizes.keys()
        self.assertEqual(additions, {row[3] for row in changes if row[3] not in prior.sizes})
        self.assertEqual({row[1].split("/", 3)[2] for row in changes}, {"bb", "native"})
        from qualify_published_delta import check_republication, check_retained_predecessor
        self.assertEqual(check_republication(prior.heads, latest.heads, prior.direct_heads,
                                             latest.direct_heads, {r[0] for r in prior.publications}), 2)
        with self.assertRaisesRegex(ValueError, "source-rollback"):
            hourly_readback.continuity(latest.heads, prior.heads)

        def policy():
            return policy_witness.current(self.authority, cut=self.receipt)

        with policy_witness.continuous(self.authority, cut=self.receipt):
            self.assertEqual(check_retained_predecessor(prior, (self.retained, self.trusted),
                                                        policy, self.root), 3)
            def compare(view, proof=self.retained):
                return hourly_retention.verify(view, proof, self.trusted, policy)

            report = compare(latest)
            self.assertEqual(report["preserved"], len(prior.observations))
            self.assertFalse(report["retirement_verified"])
            with self.assertRaisesRegex(ValueError, "wrong-retention-proof"):
                compare(latest, self.retained[:-1])
            with self.assertRaisesRegex(ValueError, "changed-policy"):
                hourly_retention.verify(latest, self.retained, self.trusted, lambda: self.other)
            # These actual additions were absent before the update. Exercise
            # the presence detector alone, without manufacturing case approval.
            probes = {sha(h.encode()) for h in additions}
            hourly_retention._absent(prior, probes, policy)
            with self.assertRaisesRegex(ValueError, "retired-object-returned"):
                hourly_retention._absent(latest, probes, policy)
            counts = Counter(r[3] for r in prior.observations)
            shared = next(r for r in prior.observations if counts[r[3]] > 1)
            for field in ("observations", "publications", "attestations"):
                first = shared if field == "observations" else next(iter(getattr(prior, field)))
                damaged = replace(latest, **{field: getattr(latest, field) - {first}})
                with self.assertRaisesRegex(ValueError, "changed-survivors"):
                    compare(damaged)
            del damaged
            print("conservation", report["preserved"], len(prior.publications), len(prior.attestations),
                  sum(n > 1 for n in counts.values()), len(probes))
            view = hourly_view.BatchReader(self.root, latest.sizes, prior.sizes,
                                          self.deny_transport, policy, self.receipt)
            self.assertEqual(view.groups.keys(), {h for h in additions if latest.sizes[h]})
            groups = {id(batch): batch for batch in view.groups.values()}
            self.assertEqual(sum(map(len, groups.values())), len(view.groups))
            for group in groups.values():
                self.assertTrue(all(h in additions and latest.sizes[h] == n for h, n in group.items()))
            with self.assertRaisesRegex(ValueError, "unread-handoff"):
                view.complete()
            self.assertEqual(view.transfers, 0)
            folder = self.metadata_directory()
            evidence = self.dest / "retention"
            evidence.write_bytes(self.retained)
            evidence.chmod(0o400)
            config = dict(retention=dict(path=str(evidence), sha256=self.trusted))
            proof = hourly_retention.configured(config)
            with self.assertRaisesRegex(ValueError, "conflicting-retention-proof"):
                hourly_retention.configured(config, (self.retained, self.other))
            with self.assertRaisesRegex(ValueError, "payload-members"):
                hourly_writer.preflight(folder, self.receipt, policy, files_only=True, retention=proof)
            with self.assertRaisesRegex(ValueError, "wrong-retention-proof"):
                hourly_writer.preflight(folder, self.receipt, policy, files_only=True,
                                        retention=(self.retained[:-1], self.trusted))
            evidence.chmod(0o600)
            evidence.write_bytes(self.retained[:-1])
            with self.assertRaisesRegex(ValueError, "wrong-retention-proof"):
                hourly_retention.configured(config)
        print("increment", len(prior.sizes), len(additions), sum(latest.sizes[h] for h in additions),
              len(changes), len(groups))

    def test_bounded_view_requires_actual_bytes(self):
        folder = self.metadata_directory()
        objects = folder / "objects"
        ref = parse(self.capture)["ref"]

        def policy():
            return policy_witness.current(self.authority, cut=self.receipt)

        # The real inventory is present, but this grant includes no body
        # transport. Listing it must not count as a successful backup.
        with policy_witness.continuous(self.authority, cut=self.receipt), ExitStack() as stack:
            reader, unchanged = hourly_writer._prepare(
                folder, self.receipt, policy, None, None, True, stack, self.deny_transport)
            self.assertTrue(os.path.ismount(objects))
            self.assertEqual(len(reader.sizes), ref["objects"])
            self.assertEqual(sum(reader.sizes.values()), ref["bytes"])
            self.assertEqual(sha(canonical(sorted(reader.sizes.items()))), ref["objectTable"])
            self.assertEqual(reader.transfers, 0)
            with self.assertRaisesRegex(ValueError, "unread-handoff"):
                reader.complete()
            name = max(reader.sizes, key=reader.sizes.get)
            with self.assertRaises(OSError) as refusal:
                with (objects / name).open("rb") as stream:
                    stream.read(1)
            self.assertEqual(refusal.exception.errno, errno.EIO)
            self.assertTrue(reader.failed and not reader.verified and reader.stream is None)
            with self.assertRaisesRegex(ValueError, "unread-handoff"):
                reader.complete()
        self.assertFalse(os.path.ismount(objects))
        self.assertFalse(any(objects.iterdir()))

    @staticmethod
    def deny_transport(batch, sink):
        raise PermissionError("metadata-only")

    def test_incomplete_real_publication_refused_before_append(self):
        folder = self.metadata_directory()

        def policy():
            return policy_witness.current(self.authority, cut=self.receipt)

        with policy_witness.continuous(self.authority, cut=self.receipt):
            with self.assertRaisesRegex(ValueError, "wrong-receipt"):
                hourly_writer.preflight(folder, self.other, policy, files_only=True)
            with self.assertRaisesRegex(ValueError, "wrong-scope"):
                hourly_writer.preflight(folder, self.receipt, policy, files_only=False)
            with self.assertRaisesRegex(ValueError, "payload-members"):
                hourly_writer.preflight(folder, self.receipt, policy, files_only=True)

    def retention_baseline(self):
        import hourly_readback
        import hourly_retention

        def policy():
            return policy_witness.current(self.authority, cut=self.receipt)

        with policy_witness.continuous(self.authority, cut=self.receipt):
            view = hourly_readback.review_catalog(self.capture, self.packed, self.receipt, policy, None,
                                                  files_only=True)
            with hourly_readback.catalog(self.packed, len(view.observations)) as stream:
                tokens = parse(stream.readline(64 << 20))["policy"]
            return hourly_retention.freeze(view, tokens, self.receipt, policy)

    @unittest.skipUnless(os.getenv("HOURLY_PACK_REVIEW") == "1", "requires private Linux tmpfs and Restic")
    def test_pack_restore_checks_survivors_before_objects(self):
        import hourly_readback
        from qualify_hourly_recovery import TemporaryRepository

        def policy():
            return policy_witness.current(self.authority, cut=self.receipt)

        self.assertFalse(Path("/proc/swaps").read_text().splitlines()[1:])
        with policy_witness.continuous(self.authority, cut=self.receipt), \
                tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            root = Path(tmp)
            self.dest = root / "source"
            folder = self.metadata_directory()
            baseline = self.retention_baseline()
            repo = TemporaryRepository(root / "repo")
            repo.entry["env"] = ["RESTIC_CACHE_DIR=" + str(root / "cache")]
            sid = repo.append("--tag", "private-partial-review", folder.name, cwd=self.dest)
            target = root / "quarantine"
            damaged = parse(baseline)
            damaged["snapshots"].pop()
            incomplete = canonical(damaged)
            with self.assertRaisesRegex(ValueError, "changed-survivors"):
                hourly_readback.restore_published(repo, sid, self.receipt, policy, target,
                                                  retention=(incomplete, sha(incomplete)))
            self.assertFalse(target.exists())
            with self.assertRaisesRegex(ValueError, "wrong-members"):
                hourly_readback.restore_published(repo, sid, self.receipt, policy, target,
                                                  retention=(baseline, sha(baseline)))
            self.assertFalse(target.exists())

    def test_rebuild_requires_witness_and_all_restored_files(self):
        import recover_index

        folder = self.metadata_directory()
        target = self.dest / "rebuilt"
        with self.assertRaisesRegex(ValueError, "unwitnessed-cut"):
            recover_index.rebuild_published(folder, target, self.other, self.authority, retention=None)
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(ValueError, "invalid-index-workers"):
            recover_index.rebuild_published(folder, target, self.receipt, self.authority, workers=0,
                                            retention=None)
        self.assertFalse(target.exists())
        baseline = self.retention_baseline()
        # A valid commitment must still reach the missing-payload check.
        # Withhold a real publication from the comparison, independently
        # pin that altered proof and require refusal before creating output.
        damaged = parse(baseline)
        damaged["snapshots"].pop()
        incomplete = canonical(damaged)
        with self.assertRaisesRegex(ValueError, "changed-survivors"):
            recover_index.rebuild_published(folder, target, self.receipt, self.authority,
                                            retention=(incomplete, sha(incomplete)))
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(ValueError, "wrong-retention-proof"):
            hourly_stream.receive_bound(io.BytesIO(self.data), self.receipt, self.authority, target,
                                        files_only=True, retention=(incomplete, sha(baseline)))
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(ValueError, "payload-members"):
            recover_index.rebuild_published(folder, target, self.receipt, self.authority,
                                            retention=(baseline, sha(baseline)))
        self.assertFalse((target / "work/locations.db").exists())
        self.assertFalse((target / "library/current").exists())

    def test_profile_mismatch_before_directory(self):
        with self.assertRaisesRegex(ValueError, "wrong-scope"):
            hourly_stream.receive_bound(io.BytesIO(self.data), self.receipt, self.authority,
                                        self.dest, files_only=False)
        self.assertFalse(self.dest.exists())

    def test_transport_truncated_in_catalog(self):
        with self.assertRaisesRegex(ValueError, "interrupted-stream"):
            hourly_stream.receive_bound(io.BytesIO(self.data[:-1]), self.receipt, self.authority,
                                        self.dest, files_only=True)
        self.assertFalse(self.dest.exists())

    def test_receipt_is_not_a_substitute_for_files(self):
        wire = self.data + b"\n" + self.receipt.encode() + b"\n"
        with self.assertRaisesRegex(ValueError, "payload-members"):
            hourly_stream.receive_bound(io.BytesIO(wire), self.receipt, self.authority, self.dest, files_only=True)
        self.assertFalse((self.dest / "work/locations.db").exists())
        self.assertFalse((self.dest / "library/current").exists())
