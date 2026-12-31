"""Use only the operator's digest-only rehearsal record. Never write the original."""
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import tempfile
import unittest

import hourly_ledger as ledger


@unittest.skipUnless(os.getenv("HOURLY_LEDGER_REVIEW"), "requires two approved staged generations")
class LedgerReview(unittest.TestCase):
    def setUp(self):
        original = Path(os.environ["HOURLY_LEDGER_REVIEW"])
        with closing(ledger.connect(original, read=True)) as db:
            self.policy, = db.execute("SELECT policy FROM authority").fetchone()
            self.first, self.second = db.execute("SELECT * FROM receipts ORDER BY generation")
        self.authority = (*self.first[1:3], self.policy)
        self.assertTrue(ledger.head(original, self.authority) == self.second[-1])
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.db = Path(scratch.name).resolve() / "controller.db"

    def append(self, entry):
        ledger.prepare(self.db, self.authority, *entry[3:7])
        return ledger.commit(self.db, self.authority, *entry[3:7])

    def recovery_directory(self):
        scratch = tempfile.TemporaryDirectory(dir=os.environ.get("HOURLY_RECOVERY_SCRATCH", "/dev/shm"))
        self.addCleanup(scratch.cleanup)
        recovery = Path(scratch.name).resolve()
        self.assertNotEqual(recovery.stat().st_dev, self.db.parent.stat().st_dev)
        return recovery

    def anchor_directory(self):
        from hourly_admission import anchor_bytes
        scratch = tempfile.TemporaryDirectory(dir=os.environ.get("HOURLY_ANCHOR_SCRATCH", Path.home()))
        self.addCleanup(scratch.cleanup)
        anchor = Path(scratch.name).resolve()
        trusted = anchor / "head.json"
        trusted.write_bytes(anchor_bytes(self.authority, self.first[3], None))
        trusted.chmod(0o400)
        return anchor

    def request(self, entry):
        payload, witness, policy = self.authority
        return ledger.canonical(dict(version=1, payload=payload, witness=witness, policy=policy,
                                     previous=entry[3], capture=entry[6]))

    @unittest.skipUnless(os.getenv("HOURLY_ADMISSION_SSH") == "1", "private Linux guest only")
    def test_custody_handoff_over_ssh(self):
        import subprocess
        import hourly_admission
        import hourly_transport
        import hourly_writer
        from qualify_hourly_transport import listener

        original = Path(os.environ["HOURLY_LEDGER_REVIEW"])
        spool = self.db.parent / "spool"
        spool.mkdir(mode=0o700)
        request = self.db.parent / "request"
        ledger.initialize(self.db, self.policy)
        custody = self.db.parent / "custody"
        recovery = self.recovery_directory()
        anchor = self.anchor_directory()
        ledger.initialize(custody, self.policy)
        info = dict(admission=str(request), spool=str(spool), ledger=str(self.db),
                    pins=self.authority, review_ledger=str(original), head=self.second[-1])

        def guard():
            self.assertTrue(ledger.head(original, self.authority) == self.second[-1])

        with listener(info) as (_, route, alternate), listener(dict(info, receipt_only=True)) as (_, reader, _):
            def send(entry, endpoint=route):
                hourly_admission.send(endpoint, self.authority, entry[3], entry[6], guard,
                                      custody=custody, recovery=recovery, anchor=anchor)

            def rejected(raw, operation=hourly_admission.COMMAND):
                result = subprocess.run(hourly_transport._command(route, operation=operation),
                                        input=raw, capture_output=True, timeout=10)
                self.assertTrue(result.returncode and not result.stdout)

            with self.assertRaises(ValueError):
                send(self.first, dict(route, known_hosts=alternate))
            rejected(self.request(self.first), hourly_transport.COMMAND)
            rejected(self.request(self.first) + self.request(self.first))
            rejected(self.request(self.second))
            with hourly_writer.exclusive(spool):
                rejected(self.request(self.first))
            self.assertFalse(request.exists())
            for entry in (self.first, self.second):
                # Break the return pipe inside the guest after the real SSH
                # request. The sender has no permission to infer success.
                with listener(dict(info, close_reply=True)) as (_, broken, _):
                    with self.assertRaisesRegex(ValueError, "source-incomplete"):
                        send(entry, broken)
                installed = hourly_writer._identity(request.lstat())
                send(entry)
                self.assertTrue(hourly_writer._identity(request.lstat()) == installed)
                self.assertTrue(request.read_bytes() == self.request(entry))
                self.assertEqual(request.stat().st_mode & 0o777, 0o400)
                identity = hourly_writer._identity(request.lstat())
                for state in ("append", "reconcile", "confirm"):
                    if state == "reconcile":
                        ledger.prepare(self.db, self.authority, *entry[3:7])
                    elif state == "confirm":
                        ledger.commit(self.db, self.authority, *entry[3:7])
                    send(entry)
                    self.assertEqual(hourly_writer.scheduled_request(
                        request, spool, self.db, self.authority)[2], state)
                    if entry == self.first and state != "confirm":
                        rejected(self.request(self.second))
                        # Even a different real capture pinned to the same
                        # prior cannot displace the outstanding request.
                        rejected(hourly_writer.request_bytes(self.authority, entry[3], self.second[6]))
                    if entry == self.second:
                        rejected(self.request(self.first))
                    self.assertTrue(hourly_writer._identity(request.lstat()) == identity)
                self.assertFalse(any(spool.iterdir()))
                hourly_admission.collect(reader, custody, self.authority, entry[3], entry[6], guard,
                                         recovery=recovery, anchor=anchor)
        self.assertTrue(ledger.export_receipts(self.db, self.authority, self.second[-1]) == self.checkpoint())

    @unittest.skipUnless(os.getenv("HOURLY_ADMISSION_SSH") == "1", "private Linux guest only")
    def test_separate_receipt_custody_over_ssh(self):
        import hourly_admission
        import hourly_writer
        from qualify_hourly_transport import listener

        original = Path(os.environ["HOURLY_LEDGER_REVIEW"])
        spool = self.db.parent / "spool"
        spool.mkdir(mode=0o700)
        request = self.db.parent / "request"
        custody = self.db.parent / "custody"
        recovery = self.recovery_directory()
        portable = recovery / "receipts.json"
        anchor = self.anchor_directory()
        trusted = anchor / "head.json"
        initial = trusted.read_bytes()
        ledger.initialize(self.db, self.policy)
        ledger.initialize(custody, self.policy)
        info = dict(admission=str(request), spool=str(spool), ledger=str(self.db),
                    pins=self.authority, review_ledger=str(original), head=self.second[-1])

        def guard():
            self.assertTrue(ledger.head(original, self.authority) == self.second[-1])

        with listener(info) as (_, writer, _), listener(dict(info, receipt_only=True)) as (_, reader, _):
            def collect(entry, route=reader):
                return hourly_admission.collect(route, custody, self.authority, entry[3], entry[6], guard,
                                                recovery=recovery, anchor=anchor)

            def send(entry, route=writer, directory=recovery):
                hourly_admission.send(route, self.authority, entry[3], entry[6], guard,
                                      custody=custody, recovery=directory, anchor=anchor)

            with self.assertRaisesRegex(ValueError, "recovery-on-custody-filesystem"):
                send(self.first, directory=custody.parent)
            with self.assertRaisesRegex(ValueError, "shared-anchor-filesystem"):
                hourly_admission.send(writer, self.authority, self.first[3], self.first[6], guard,
                                      custody=custody, recovery=recovery, anchor=spool)
            with hourly_writer.exclusive(anchor), self.assertRaises(BlockingIOError):
                send(self.first)
            trusted.rename(anchor / "withheld")
            with self.assertRaisesRegex(ValueError, "missing-private-anchor"):
                send(self.first)
            (anchor / "withheld").rename(trusted)
            with self.assertRaises(ValueError):
                collect(self.first)
            with self.assertRaises(ValueError):
                send(self.first, reader)
            self.assertFalse(request.exists())
            for entry in (self.first, self.second):
                send(entry)
                with self.assertRaises(ValueError):
                    collect(entry)
                ledger.prepare(self.db, self.authority, *entry[3:7])
                with self.assertRaises(ValueError):
                    collect(entry)
                ledger.commit(self.db, self.authority, *entry[3:7])
                with self.assertRaises(ValueError):
                    collect(entry, writer)
                with hourly_writer.exclusive(spool), self.assertRaises(ValueError):
                    collect(entry)
                with listener(dict(info, receipt_only=True, close_reply=True)) as (_, broken, _):
                    with self.assertRaises(ValueError):
                        collect(entry, broken)
                self.assertEqual(ledger.scheduled_action(custody, self.authority, entry[3], entry[6]), "append")
                if entry == self.first:
                    with self.assertRaises(ValueError):
                        collect(self.second)
                    with self.assertRaises(ValueError):
                        send(self.second)
                    self.assertTrue(request.read_bytes() == self.request(self.first))
                else:
                    with self.assertRaises(ValueError):
                        collect(self.first)
                    # Recovery after interruption between local prepare and commit.
                    ledger.prepare(custody, self.authority, *entry[3:7])
                    # Loss of the first portable copy must block success
                    # even after the second receipt reaches the local ledger.
                    portable.rename(recovery / "prior")
                    with self.assertRaisesRegex(ValueError, "wrong-recovery-predecessor"):
                        collect(entry)
                    self.assertFalse(portable.exists())
                    self.assertTrue(ledger.head(custody, self.authority) == entry[-1])
                    (recovery / "prior").rename(portable)
                    # Preserve an unexpected copy for operator review,
                    # even when it has the expected size and permissions.
                    prior = portable.read_bytes()
                    wrong = ledger.canonical(dict(version=1, receipts=[list(entry[4:7])]))
                    self.assertEqual(len(wrong), len(prior))
                    self.assertNotEqual(wrong, prior)
                    portable.rename(recovery / "prior")
                    portable.write_bytes(wrong)
                    portable.chmod(0o400)
                    with self.assertRaisesRegex(ValueError, "wrong-recovery-predecessor"):
                        collect(entry)
                    self.assertTrue(portable.read_bytes() == wrong)
                    (recovery / "prior").replace(portable)
                self.assertTrue(collect(entry) == entry[-1])
                saved = hourly_writer._identity(portable.lstat())
                pinned = hourly_writer._identity(trusted.lstat())
                self.assertTrue(trusted.read_bytes() == hourly_admission.anchor_bytes(
                    self.authority, entry[-1], entry[6]))
                self.assertTrue(portable.read_bytes() == ledger.export_receipts(custody, self.authority, entry[-1]))
                self.assertTrue(collect(entry) == entry[-1])
                self.assertEqual(saved, hourly_writer._identity(portable.lstat()))
                self.assertEqual(pinned, hourly_writer._identity(trusted.lstat()))
                if entry == self.first:
                    # Interrupt after publishing history and before installing its trusted head.
                    first_tip, first_copy = trusted.read_bytes(), portable.read_bytes()
                    trusted.unlink()
                    trusted.write_bytes(initial)
                    trusted.chmod(0o400)
                    with self.assertRaisesRegex(ValueError, "unverified-anchor"):
                        send(self.second)
                    self.assertTrue(request.read_bytes() == self.request(self.first))
                    self.assertTrue(collect(entry) == entry[-1])
                    self.assertTrue(trusted.read_bytes() == first_tip)
                    self.assertEqual(saved, hourly_writer._identity(portable.lstat()))
                    # Simulate loss after custody commit, before durable export.
                    portable.rename(recovery / "withheld")
                    with self.assertRaisesRegex(ValueError, "unverified-recovery-copy"):
                        send(self.second)
                    self.assertTrue(request.read_bytes() == self.request(self.first))
                    self.assertTrue(collect(entry) == entry[-1])
                    self.assertTrue(portable.read_bytes() == (recovery / "withheld").read_bytes())
                    portable.chmod(0o600)
                    with self.assertRaisesRegex(ValueError, "private-recovery-copy"):
                        send(self.second)
                    portable.chmod(0o400)
                    with hourly_writer.exclusive(recovery), self.assertRaises(BlockingIOError):
                        send(self.second)
                self.assertTrue(request.read_bytes() == self.request(entry))
                self.assertTrue(ledger.head(self.db, self.authority) == entry[-1])

        # No controller, custody database or SSH listener during recovery.
        self.db.rename(self.db.with_name("unavailable"))
        custody.rename(custody.with_name("custody-unavailable"))
        def recover(entry):
            return hourly_admission.recovery_inputs(recovery, anchor, self.authority, entry[6], lambda: None)

        with self.assertRaisesRegex(ValueError, "unapproved-anchor"):
            recover(self.first)
        portable.rename(recovery / "latest")
        portable.write_bytes(first_copy)
        portable.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "wrong-recovery-tip"):
            recover(self.second)
        trusted.rename(anchor / "latest")
        trusted.write_bytes(first_tip)
        trusted.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "unapproved-anchor"):
            recover(self.second)
        (anchor / "latest").replace(trusted)
        (recovery / "latest").replace(portable)
        raw, head = recover(self.second)
        self.assertTrue(raw == self.checkpoint())
        self.restore(raw, expected=head)
        self.assertTrue(ledger.head(self.db, self.authority) == self.second[-1])

    def test_custodian_rejects_mismatched_proof_and_changed_authority(self):
        import hourly_admission
        from hourly_recovery import sha

        ledger.initialize(self.db, self.policy)
        entry = self.first
        receipt = dict(request=sha(self.request(entry)), snapshot=entry[4], marker=entry[5], head=entry[-1])

        def save(reply, guard):
            hourly_admission._retain(self.db, self.authority, entry[3], entry[6], reply, guard)

        for changes in (dict(request=sha(self.request(self.second))), dict(head=self.second[-1]),
                        dict(marker=self.second[5]), dict(snapshot=entry[5]), dict(capture=entry[6])):
            with self.assertRaises(ValueError):
                save(dict(receipt, **changes), lambda: None)
            self.assertEqual(ledger.scheduled_action(self.db, self.authority, entry[3], entry[6]), "append")

        def check_pending():
            if ledger.scheduled_action(self.db, self.authority, entry[3], entry[6]) == "reconcile":
                raise ValueError("authority-withdrawn")

        with self.assertRaisesRegex(ValueError, "authority-withdrawn"):
            save(receipt, check_pending)
        with self.assertRaises(ValueError):
            ledger.head(self.db, self.authority)
        save(receipt, lambda: None)
        self.assertTrue(ledger.head(self.db, self.authority) == entry[-1])

    def test_scheduled_admission_across_restarts(self):
        import hourly_writer

        spool = self.db.parent / "spool"
        spool.mkdir(mode=0o700)
        request = self.db.parent / "request"

        def classify(entry, action):
            with hourly_writer.exclusive(spool):
                digest, prior, outcome, unchanged = hourly_writer.scheduled_request(
                    request, spool, self.db, self.authority)
                self.assertTrue((digest, prior) == (entry[6], entry[3]))
                self.assertEqual(outcome, action)
                unchanged()
                return unchanged

        ledger.initialize(self.db, self.policy)
        for entry in (self.first, self.second):
            if request.exists():
                request.unlink()
            request.write_bytes(self.request(entry))
            request.chmod(0o400)
            classify(entry, "append")
            ledger.prepare(self.db, self.authority, *entry[3:7])
            classify(entry, "reconcile")
            ledger.commit(self.db, self.authority, *entry[3:7])
            unchanged = classify(entry, "confirm")
            replacement = self.db.parent / "rotated"
            replacement.write_bytes(self.request(entry))
            replacement.chmod(0o400)
            replacement.replace(request)
            with self.assertRaisesRegex(ValueError, "changed-admission"):
                unchanged()
            classify(entry, "confirm")
        self.assertTrue(ledger.export_receipts(self.db, self.authority, self.second[-1]) == self.checkpoint())

    def test_schedule_never_falls_back_to_append(self):
        def classify(entry):
            return ledger.scheduled_action(self.db, self.authority, entry[3], entry[6])

        with self.assertRaises(FileNotFoundError):
            classify(self.first)
        ledger.initialize(self.db, self.policy)
        with self.assertRaises(ValueError):
            classify(self.second)
        self.append(self.first)
        with self.assertRaises(ValueError):
            ledger.scheduled_action(self.db, self.authority, self.first[-1], self.first[6])
        ledger.prepare(self.db, self.authority, *self.second[3:7])
        with self.assertRaises(ValueError):
            classify(self.first)
        self.append(self.second)
        with self.assertRaises(ValueError):
            classify(self.first)
        with closing(ledger.connect(self.db)) as db:
            db.execute("UPDATE receipts SET marker=snapshot WHERE generation=2")
        with self.assertRaises(ValueError):
            classify(self.second)

    def test_schedule_refuses_untrusted_request(self):
        import hourly_writer

        spool = self.db.parent / "spool"
        spool.mkdir(mode=0o700)
        request = self.db.parent / "request"
        ledger.initialize(self.db, self.policy)
        raw = self.request(self.first)
        request.write_bytes(raw)
        request.chmod(0o600)
        with self.assertRaises(ValueError):
            hourly_writer.scheduled_request(request, spool, self.db, self.authority)
        request.chmod(0o400)
        link = self.db.parent / "indirect"
        link.symlink_to(request)
        with self.assertRaises(ValueError):
            hourly_writer.scheduled_request(link, spool, self.db, self.authority)
        request.rename(spool / "request")
        with self.assertRaises(ValueError):
            hourly_writer.scheduled_request(spool / "request", spool, self.db, self.authority)
        for policy in (self.policy, self.first[-1]):
            bad = dict(json.loads(raw), policy=policy)
            if policy == self.policy:
                bad["source"] = self.first[6]
            request.write_bytes(ledger.canonical(bad))
            request.chmod(0o400)
            with self.assertRaisesRegex(ValueError, "wrong-admission"):
                hourly_writer.scheduled_request(request, spool, self.db, self.authority)
            request.unlink()

    def test_interrupted_verification_and_lost_commit_reply(self):
        ledger.initialize(self.db, self.policy)
        pairs = []
        for entry in (self.first, self.second):
            prior, snapshot, marker, receipt = entry[3:7]
            with self.assertRaises(ValueError):
                ledger.commit(self.db, self.authority, prior, snapshot, marker, receipt)
            with self.assertRaises(ValueError):
                ledger.resolution(self.db, self.authority, prior, receipt)
            pairs.append((snapshot, marker, receipt))
            for _ in range(2):
                result = ledger.exchange(self.db, ["prepare", *self.authority, *entry[3:7]])
                self.assertTrue(result == entry[-1])
            # Reopen on disk for every call. Neither the previous receipt nor
            # the unconfirmed pair may pass for a current protected copy.
            for operation in ("head", "basis"):
                with self.assertRaises(ValueError):
                    ledger.exchange(self.db, [operation, *self.authority])
            with self.assertRaises(ValueError):
                ledger.export_receipts(self.db, self.authority, prior)
            for action in (ledger.prepare, ledger.commit):
                with self.assertRaises(ValueError):
                    action(self.db, self.authority, prior, marker, snapshot, receipt)
            for before, capture in ((entry[-1], receipt), (prior, marker)):
                with self.assertRaises(ValueError):
                    ledger.resolution(self.db, self.authority, before, capture)
            self.assertTrue(ledger.resolution(self.db, self.authority, prior, receipt) ==
                            (pairs, entry[-1], True))
            ledger.commit(self.db, self.authority, *entry[3:7])
            self.assertTrue(ledger.resolution(self.db, self.authority, prior, receipt) ==
                            (pairs, entry[-1], False))
            self.assertTrue(ledger.head(self.db, self.authority) == entry[-1])
        with self.assertRaises(ValueError):
            ledger.resolution(self.db, self.authority, self.first[3], self.first[6])

    def test_damaged_pending_pair_never_falls_back_to_older_head(self):
        ledger.initialize(self.db, self.policy)
        self.append(self.first)
        ledger.prepare(self.db, self.authority, *self.second[3:7])
        with closing(ledger.connect(self.db)) as db:
            db.execute("UPDATE pending SET snapshot=marker")
        with self.assertRaises(ValueError):
            ledger.head(self.db, self.authority)
        with self.assertRaises(ValueError):
            ledger.resolution(self.db, self.authority, self.second[3], self.second[6])
        with self.assertRaises(ValueError):
            self.append(self.second)

    def test_missing_or_empty_never_initializes_on_read(self):
        with self.assertRaises(FileNotFoundError):
            ledger.head(self.db, self.authority)
        self.assertFalse(self.db.exists())
        ledger.initialize(self.db, self.policy)
        with self.assertRaises(ValueError):
            ledger.head(self.db, self.authority)
        with self.assertRaises(FileExistsError):
            ledger.initialize(self.db, self.policy)

    def test_writer_basis_never_substitutes_for_recovery_head(self):
        request = ["basis", *self.authority]
        with self.assertRaises(FileNotFoundError):
            ledger.exchange(self.db, request)
        ledger.initialize(self.db, self.policy)
        self.assertTrue(ledger.exchange(self.db, request) == self.first[3])
        with self.assertRaises(ValueError):
            ledger.exchange(self.db, ["head", *self.authority])
        for entry in (self.first, self.second):
            self.append(entry)
            self.assertTrue(ledger.exchange(self.db, request) == entry[-1])
            with self.assertRaises(ValueError):
                ledger.exchange(self.db, ["basis", *self.authority[:2], self.first[6]])

    def test_order_and_lost_ack(self):
        ledger.initialize(self.db, self.policy)
        with self.assertRaises(ValueError):
            self.append(self.second)
        for row in (self.first, self.second):
            for _ in range(2):
                self.assertTrue(self.append(row) == row[-1])
                self.assertTrue(ledger.head(self.db, self.authority) == row[-1])
        with self.assertRaises(ValueError):
            self.append(self.first)
        with closing(ledger.connect(self.db, read=True)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 2)

    def test_recovery_grant_follows_latest_confirmed_receipt(self):
        from hourly_grant import recovery_observer

        def observer(head, receipt, current=lambda: self.policy):
            return recovery_observer(self.db, self.authority, head, receipt, current)

        ledger.initialize(self.db, self.policy)
        self.append(self.first)
        old = observer(self.first[-1], self.first[6])
        latest = observer(self.second[-1], self.second[6])
        self.assertTrue(old() == self.policy)
        ledger.prepare(self.db, self.authority, *self.second[3:7])
        for check in (old, latest):
            with self.assertRaises(ValueError):
                check()
        ledger.commit(self.db, self.authority, *self.second[3:7])
        self.assertTrue(latest() == self.policy)
        changing = iter([self.policy, self.first[-1]])
        for check in (old, observer(self.second[-1], self.first[6]),
                      observer(self.second[-1], self.second[6], lambda: next(changing))):
            with self.assertRaises(ValueError):
                check()

    def test_swapped_stores_or_substituted_authority(self):
        ledger.initialize(self.db, self.policy)
        self.append(self.first)
        payload, witness, policy = self.authority
        for invalid in ((witness, payload, policy), (payload, witness, self.first[-1])):
            with self.assertRaises(ValueError):
                ledger.commit(self.db, invalid, *self.second[3:7])
            with self.assertRaises(ValueError):
                ledger.head(self.db, invalid)
        self.assertTrue(ledger.head(self.db, self.authority) == self.first[-1])

    def test_damaged_predecessor_refused(self):
        ledger.initialize(self.db, self.policy)
        self.append(self.first)
        self.append(self.second)
        with closing(ledger.connect(self.db)) as db:
            db.execute("UPDATE receipts SET marker=snapshot WHERE generation=1")
        with self.assertRaises(ValueError):
            ledger.head(self.db, self.authority)
        with self.assertRaises(ValueError):
            self.append(self.second)

    def checkpoint(self):
        original = Path(os.environ["HOURLY_LEDGER_REVIEW"])
        return ledger.export_receipts(original, self.authority, self.second[-1])

    def restore(self, raw, *, authority=None, expected=None, policy=None, capture=None):
        ledger.restore_receipts(self.db, raw, authority or self.authority, expected or self.second[-1],
                                policy or (lambda: self.policy), capture=self.second[6] if capture is None else capture)

    def test_restore_checks_approved_capture_before_install(self):
        history = self.checkpoint()
        earlier = ledger.canonical(dict(version=1, receipts=json.loads(history)["receipts"][:1]))
        # Each chain head is genuine for its export. Its approved capture
        # must be supplied separately and agree with the last generation.
        for raw, head, wrong in ((earlier, self.first[-1], self.second[6]),
                                 (history, self.second[-1], self.first[6])):
            with self.assertRaises(ValueError):
                self.restore(raw, expected=head, capture=wrong)
            self.assertFalse(self.db.exists())
        self.restore(history, capture=self.second[6])
        self.assertTrue(ledger.head(self.db, self.authority) == self.second[-1])

    def test_recovery_preflight_without_repository_handles(self):
        from hourly_stream import recovery_ledger
        history = self.checkpoint()
        scratch = self.db.parent
        args = scratch, history, self.authority, self.second[-1]
        with self.assertRaises(ValueError):
            with recovery_ledger(lambda: self.policy, *args, self.first[6]):
                self.fail("accepted superseded capture")
        self.assertFalse(any(scratch.iterdir()))
        policy = self.policy
        with self.assertRaisesRegex(ValueError, "changed-head"):
            with recovery_ledger(lambda: policy, *args, self.second[6]) as (rows, head):
                self.assertTrue(rows == json.loads(history)["receipts"] and head() == self.second[-1])
                policy = self.first[-1]
        self.assertFalse(any(scratch.iterdir()))

    @unittest.skipUnless(os.getenv("HOURLY_ADMISSION_SSH") == "1", "private Linux guest only")
    def test_recovery_checks_separately_held_head(self):
        import hourly_admission as admission
        from hourly_stream import recovery_ledger
        anchor = self.anchor_directory()
        recovery = self.recovery_directory()
        trusted, portable = anchor / "head.json", recovery / "receipts.json"
        history = self.checkpoint()
        head, capture = self.second[-1], self.second[6]

        def replace(path, contents):
            path.unlink(missing_ok=True)
            path.write_bytes(contents)
            path.chmod(0o400)

        def read(guard=lambda: None):
            return admission.recovery_inputs(recovery, anchor, self.authority, capture, guard)

        replace(trusted, admission.anchor_bytes(self.authority, head, capture))
        with self.assertRaisesRegex(ValueError, "missing-recovery-copy"):
            read()
        replace(portable, history)
        with self.assertRaisesRegex(ValueError, "shared-anchor-filesystem"):
            admission.recovery_inputs(anchor, anchor, self.authority, capture, lambda: None)
        with self.assertRaisesRegex(ValueError, "invalid-anchor"):
            admission.recovery_inputs(recovery, anchor, (self.authority[1], self.authority[0], self.policy),
                                      capture, lambda: None)
        raw, trusted_head = read()
        with recovery_ledger(lambda: self.policy, self.db.parent, raw, self.authority,
                             trusted_head, capture) as (rows, verify):
            self.assertTrue(len(rows) == 2 and verify() == head)
        self.assertFalse(any(self.db.parent.iterdir()))
        for malformed in (history + b"\n", ledger.canonical(dict(version=1, receipts=[rows[-1]])),
                          ledger.canonical(dict(version=1, receipts=[rows[-1][:2]]))):
            replace(portable, malformed)
            with self.assertRaises(ValueError):
                read()
        replace(portable, history)
        # Withdraw the tip while reading the portable bytes.
        calls = 0

        def withdraw():
            nonlocal calls
            calls += 1
            if calls == 2:
                replace(trusted, admission.anchor_bytes(self.authority, self.first[-1], self.first[6]))

        with self.assertRaisesRegex(ValueError, "changed-anchor"):
            read(withdraw)

    @unittest.skipUnless(os.getenv("HOURLY_RECOVERY_POLICY"), "requires the real approved recovery policy")
    def test_mounted_authority_required_through_delivery(self):
        import io
        import hourly_admission as admission
        import hourly_stream as stream

        anchor, recovery = self.anchor_directory(), self.recovery_directory()
        trusted, portable = anchor / "head.json", recovery / "receipts.json"
        history = self.checkpoint()
        head, capture = self.second[-1], self.second[6]
        settings = dict(purge_policy=os.environ["HOURLY_RECOVERY_POLICY"])

        def install(path, raw):
            path.unlink(missing_ok=True)
            path.write_bytes(raw)
            path.chmod(0o400)

        def read():
            install(trusted, admission.anchor_bytes(self.authority, head, capture))
            install(portable, history)
            return admission.mounted_inputs(recovery, anchor, self.authority, capture, lambda: None)

        for change in ("none", "older-head", "replaced-history", "missing-head"):
            with self.subTest(change=change):
                raw, chain, verify = read()
                output = io.BytesIO()
                outcome = nullcontext()
                if change == "missing-head":
                    outcome = self.assertRaises(FileNotFoundError)
                elif change != "none":
                    outcome = self.assertRaisesRegex(ValueError, "changed-recovery-media")
                with outcome:
                    with stream.recovery_policy(settings, capture, self.policy, media_guard=verify) as current:
                        with stream.recovery_ledger(current, self.db.parent, raw, self.authority,
                                                    chain, capture) as (rows, current_head):
                            self.assertTrue(len(rows) == 2 and current_head() == head)
                            relay = stream._Relay(output, current)
                            relay.emit(raw[:1])
                            if change == "older-head":
                                install(trusted, admission.anchor_bytes(self.authority, self.first[-1],
                                                                        self.first[6]))
                            elif change == "replaced-history":
                                install(portable, history)
                            elif change == "missing-head":
                                trusted.unlink()
                            relay.emit(raw[1:])
                self.assertTrue(output.getvalue() == (history if change == "none" else history[:1]))
                self.assertFalse(any(self.db.parent.iterdir()))

        # Withdraw the real head as soon as ledger reconstruction starts.
        # The mounted sender must stop before resolving any repository handle.
        read()
        settings["hourly_history"] = dict(payload=dict(id=self.authority[0]),
                                           witness=dict(id=self.authority[1]))
        output = io.BytesIO()

        def withdraw():
            if trusted.exists() and any(self.db.parent.iterdir()):
                trusted.unlink()

        with self.assertRaises(FileNotFoundError) as failure:
            stream.send_mounted(settings, self.db.parent, recovery, anchor, self.authority,
                                capture, withdraw, output, files_only=True)
        self.assertTrue(failure.exception.filename == str(trusted))
        self.assertFalse(output.tell() or any(self.db.parent.iterdir()))

    def test_portable_recovery_and_idempotent_successor(self):
        raw = self.checkpoint()
        self.restore(raw)
        self.assertTrue(ledger.export_receipts(self.db, self.authority, self.second[-1]) == raw)
        self.assertTrue(self.append(self.second) == self.second[-1])
        with self.assertRaises(FileExistsError):
            self.restore(raw)
        self.assertTrue(ledger.head(self.db, self.authority) == self.second[-1])

    def test_recovery_rejects_incomplete_history_before_install(self):
        raw = self.checkpoint()
        first, second = json.loads(raw)["receipts"]
        for rows in ([first], [second], [second, first], []):
            with self.assertRaises(ValueError):
                self.restore(ledger.canonical(dict(version=1, receipts=rows)))
            self.assertFalse(self.db.exists())
        for damaged in (raw[:-1], raw + b"\n"):
            with self.assertRaises(ValueError):
                self.restore(damaged)
            self.assertFalse(self.db.exists())

    def test_independent_authority_cannot_be_replaced_by_portable_copy(self):
        raw = self.checkpoint()
        payload, witness, policy = self.authority
        checks = iter([policy, self.first[-1]])
        for args in (dict(expected=self.first[-1]), dict(authority=(witness, payload, policy)),
                     dict(policy=lambda: self.first[-1]), dict(policy=lambda: next(checks))):
            with self.assertRaises(ValueError):
                self.restore(raw, **args)
            self.assertFalse(self.db.exists())

    def test_paired_omission_rejected_against_recovered_authority(self):
        from hourly_inventory import select_current
        self.restore(self.checkpoint())
        expected = ledger.head(self.db, self.authority)
        rows = [dict(snapshot=r[4], marker=r[5], receipt=r[6]) for r in (self.first, self.second)]
        self.assertTrue(select_current(rows, *self.authority, expected, rows[-1]["snapshot"]) == rows[-1])
        for retained in (rows[:1], rows[1:], rows[::-1]):
            with self.assertRaises(ValueError):
                select_current(retained, *self.authority, expected, retained[-1]["snapshot"])

    def test_retained_audit_requires_complete_independent_sequence(self):
        from hourly_inventory import require_chain

        pairs = json.loads(self.checkpoint())["receipts"]
        require_chain(*self.authority, pairs, self.second[-1])
        for altered in ([], pairs[:1], pairs[1:], pairs[::-1], pairs + pairs[:1]):
            with self.assertRaises(ValueError):
                require_chain(*self.authority, altered, self.second[-1])
        with self.assertRaises(ValueError):
            require_chain(*self.authority, pairs, self.first[-1])
        payload, witness, policy = self.authority
        with self.assertRaises(ValueError):
            require_chain(witness, payload, policy, pairs, self.second[-1])

    def test_membership_checks_both_repositories_before_readback(self):
        from hourly_inventory import require_membership
        pairs = json.loads(self.checkpoint())["receipts"]
        snapshots = {r[0] for r in pairs}
        markers = {r[1] for r in pairs}
        require_membership(pairs, snapshots, markers)
        for data, proofs in ((snapshots, markers - {self.first[5]}),
                             (snapshots - {self.second[4]}, markers),
                             ({self.first[4]}, {self.first[5]}),
                             (snapshots | {self.first[5]}, markers),
                             (markers, snapshots)):
            with self.assertRaises(ValueError):
                require_membership(pairs, data, proofs)

    def test_stream_requires_current_independent_chain_and_receipt(self):
        from hourly_stream import _pinned_history

        raw = self.checkpoint()
        self.restore(raw)
        current, old = self.second, self.first
        pairs = _pinned_history(self.db, self.authority, current[-1], current[6])
        self.assertTrue(pairs == json.loads(raw)["receipts"])
        for chain, receipt in ((old[-1], old[6]), (current[-1], old[6]), (old[-1], current[6])):
            with self.assertRaises(ValueError):
                _pinned_history(self.db, self.authority, chain, receipt)
