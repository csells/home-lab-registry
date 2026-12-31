"""Deliver one operator decision and separately collect its confirmed receipt.

Use distinct forced commands and identities. No archive bytes or repository access.
An acknowledgement confirms receipt of a request, never backup completion.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import hourly_inventory
import hourly_ledger
import hourly_transport
import hourly_writer
from hourly_recovery import canonical, check, parse, pin, sha


COMMAND = "hourly-admit-v1"
RECEIPT = "hourly-receipt-v1"


def _recovery_path(custody, recovery):
    # A missing mount must not turn into another copy on the ledger disk.
    device, _, _ = hourly_writer._directory(recovery)
    check(device != custody.lstat().st_dev, "recovery-on-custody-filesystem")
    return recovery / "receipts.json"


def anchor_bytes(authority, head, capture):
    """Provision the initial record explicitly from independently held pins."""
    initial = hourly_inventory.start_chain(*authority)
    check((pin(head) == initial) == (capture is None), "wrong-anchor-basis")
    return canonical(dict(version=1, authority=list(authority), head=head,
                          capture=None if capture is None else pin(capture)))


def _anchor_path(anchor, recovery, custody=None):
    device = hourly_writer._directory(anchor)[0]
    check(device != hourly_writer._directory(recovery)[0]
          and (custody is None or device != custody.lstat().st_dev), "shared-anchor-filesystem")
    return anchor / "head.json"


def _anchor(path, authority, guard):
    check(os.path.lexists(path) and path.lstat().st_mode & 0o777 == 0o400, "missing-private-anchor")
    raw = hourly_writer._inspect(path, 1024, guard)[1]
    data = parse(raw)
    check(isinstance(data, dict) and "head" in data and "capture" in data
          and raw == anchor_bytes(authority, data["head"], data["capture"]), "invalid-anchor")
    return data["head"], data["capture"]


def recovery_inputs(recovery, anchor, authority, expected, guard):
    """Read a separately mounted trusted head and history with writers disabled."""
    path = _anchor_path(anchor, recovery)
    head, capture = _anchor(path, authority, guard)
    check(pin(expected) == capture, "unapproved-anchor")
    raw = _portable(recovery / "receipts.json", guard)
    check(raw is not None, "missing-recovery-copy")
    pairs = hourly_ledger.receipt_rows(raw)
    check(pairs[-1][2] == expected, "wrong-recovery-tip")
    hourly_inventory.require_chain(*authority, pairs, head)
    check(_anchor(path, authority, guard) == (head, capture), "changed-anchor")
    guard()
    return raw, head


def mounted_inputs(recovery, anchor, authority, expected, guard):
    """Keep both recovery mounts pinned after the initial full chain check."""
    paths = (recovery, recovery / "receipts.json", anchor, _anchor_path(anchor, recovery))

    def identities():
        # The full check validates ownership, modes and separate filesystems.
        # Avoid rereading the entire history per transfer block.
        return tuple((s.st_dev, s.st_ino, s.st_ctime_ns, s.st_size)
                     for s in (path.lstat() for path in paths))

    guard()
    initial = identities()
    raw, head = recovery_inputs(recovery, anchor, authority, expected, guard)

    def verify():
        guard()
        check(identities() == initial, "changed-recovery-media")

    verify()
    return raw, head, verify


def _portable(path, guard):
    if not os.path.lexists(path):
        return None
    check(path.lstat().st_mode & 0o777 == 0o400, "private-recovery-copy")
    return hourly_writer._inspect(path, 64 << 20, guard)[1]


def _publish(custody, recovery, authority, head, guard):
    """Called under the recovery directory lock, after a confirmed commit."""
    path = _recovery_path(custody, recovery)
    raw = hourly_ledger.export_receipts(custody, authority, head)
    check(len(raw) <= 64 << 20, "recovery-copy-too-large")
    old = _portable(path, guard)
    if old != raw:
        previous = parse(raw)["receipts"][:-1]
        prior = hourly_inventory.canonical(dict(version=1, receipts=previous)) if previous else None
        check(old == prior, "wrong-recovery-predecessor")

        def validate():
            check(_portable(path, guard) == old, "changed-recovery-copy")
            check(hourly_ledger.head(custody, authority) == head, "changed-custody")
            guard()

        _install(path, raw, validate)
    _sync(recovery)
    check(_portable(path, guard) == raw, "recovery-readback")
    check(hourly_ledger.head(custody, authority) == head, "changed-custody")
    guard()


def _predecessor(custody, authority, prior):
    if prior == hourly_inventory.start_chain(*authority):
        return None, None
    raw = hourly_ledger.export_receipts(custody, authority, prior)
    return raw, hourly_ledger.receipt_rows(raw)[-1][2]


def send(route, authority, prior, expected, guard, *, custody, recovery, anchor):
    """Never displace the controller tip before its portable receipt is verified."""
    raw = hourly_writer.request_bytes(authority, prior, expected)
    with hourly_writer.exclusive(recovery), hourly_writer.exclusive(anchor):
        path = _recovery_path(custody, recovery)
        trusted = _anchor_path(anchor, recovery, custody)
        check(hourly_ledger.scheduled_action(custody, authority, prior, expected) == "append",
              "custody-not-ready")
        previous, capture = _predecessor(custody, authority, prior)
        _sync(recovery)
        check(_portable(path, guard) == previous, "unverified-recovery-copy")
        _sync(anchor)
        check(_anchor(trusted, authority, guard) == (prior, capture), "unverified-anchor")
        reply = _request(route, COMMAND, raw, guard)
        check(reply == dict(accepted=sha(raw)), "wrong-acknowledgement")


def _request(route, operation, raw, guard):
    command = hourly_transport._command(route, operation=operation)
    timeout = route["timeout"]
    check(type(timeout) is int and 1 <= timeout <= 3600, "admission-timeout")
    guard()
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True,
                          env={"PATH": "/usr/bin:/bin", "LANG": "C"}) as proc:
        try:
            reply = hourly_transport._exchange(proc, timeout, raw, 0, None, guard, final=True)
        finally:
            if proc.poll() is None:
                proc.kill()
    guard()
    return reply


def collect(route, custody, authority, prior, expected, guard, *, recovery, anchor):
    """Save one confirmed generation at the custodian, including after a lost reply.

    The custodian supplies a separate, already initialized digest ledger.
    Never accept an unrequested capture or fill a gap from controller history.
    """
    raw = hourly_writer.request_bytes(authority, prior, expected)
    with hourly_writer.exclusive(recovery), hourly_writer.exclusive(anchor):
        _recovery_path(custody, recovery)
        trusted = _anchor_path(anchor, recovery, custody)
        saved = _anchor(trusted, authority, guard)
        action = hourly_ledger.scheduled_action(custody, authority, prior, expected)
        if action == "append":
            _, previous = _predecessor(custody, authority, prior)
            check(saved == (prior, previous), "unverified-anchor")
        else:
            pairs, tip, _ = hourly_ledger.resolution(custody, authority, prior, expected)
            previous = pairs[-2][2] if len(pairs) > 1 else None
            check(saved in ((prior, previous), (tip, expected)), "unverified-anchor")
        reply = _request(route, RECEIPT, raw, guard)
        chain = _retain(custody, authority, prior, expected, reply, guard)
        _publish(custody, recovery, authority, chain, guard)
        if saved != (chain, expected):
            def validate():
                check(_anchor(trusted, authority, guard) == saved, "changed-anchor")
                check(hourly_ledger.head(custody, authority) == chain, "changed-custody")
                guard()

            _install(trusted, anchor_bytes(authority, chain, expected), validate)
        _sync(anchor)
        check(_anchor(trusted, authority, guard) == (chain, expected), "anchor-readback")
        guard()
        return chain


def _retain(custody, authority, prior, expected, reply, guard):
    raw = hourly_writer.request_bytes(authority, prior, expected)
    check(isinstance(reply, dict) and set(reply) == {"request", "snapshot", "marker", "head"}
          and reply["request"] == sha(raw), "wrong-confirmation")
    record = prior, pin(reply["snapshot"]), pin(reply["marker"]), expected
    chain = hourly_inventory.advance_chain(*record)
    check(chain == pin(reply["head"]), "wrong-head")
    guard()
    check(hourly_ledger.prepare(custody, authority, *record) == chain, "changed-custody")
    guard()
    check(hourly_ledger.commit(custody, authority, *record) == chain, "changed-custody")
    check(hourly_ledger.head(custody, authority) == chain, "changed-custody")
    guard()
    return chain


def confirm(source, sink, path, root, ledger, authority, guard):
    """Read only the requested, admitted, committed tip under the writer lock."""
    check(os.environ.get("SSH_ORIGINAL_COMMAND") == RECEIPT, "wrong-operation")
    raw = source.read(2049)
    check(0 < len(raw) <= 2048, "request-bound")
    expected, prior = hourly_writer.request_pins(raw, authority)
    with hourly_writer.exclusive(root):
        guard()
        saved, previous, action, unchanged = hourly_writer.scheduled_request(path, root, ledger, authority)
        check((saved, previous, action) == (expected, prior, "confirm"), "unconfirmed-request")
        pairs, chain, pending = hourly_ledger.resolution(ledger, authority, prior, expected)
        snapshot, marker, capture = pairs[-1]
        check(not pending and capture == expected and hourly_ledger.head(ledger, authority) == chain,
              "unconfirmed-head")
        reply = canonical(dict(request=sha(raw), snapshot=snapshot, marker=marker, head=chain)) + b"\n"
        guard()
        unchanged()
        check(sink.write(reply) == len(reply), "short-confirmation")
        sink.flush()


def _install(path, raw, validate):
    """Caller holds the controller writer lock. Publish only complete requests."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            check(stream.write(raw) == len(raw), "short-request")
            stream.flush()
            os.fchmod(stream.fileno(), 0o400)
            os.fsync(stream.fileno())
            validate()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def _sync(parent):
    # A prior attempt could have stopped between rename and directory fsync.
    # Repeat the sync even when acknowledging an identical request.
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def receive(source, sink, path, root, ledger, authority, guard):
    """A sender cannot choose a location, start a writer or skip a pending request."""
    check(os.environ.get("SSH_ORIGINAL_COMMAND") == COMMAND, "wrong-operation")
    raw = source.read(2049)
    check(0 < len(raw) <= 2048, "request-bound")
    expected, prior = hourly_writer.request_pins(raw, authority)
    with hourly_writer.exclusive(root):
        guard()
        hourly_writer._directory(path.parent)
        check(not path.is_relative_to(root) and path != ledger, "request-location")
        action = hourly_ledger.scheduled_action(ledger, authority, prior, expected)
        same = False
        exists = os.path.lexists(path)
        if exists:
            old, before, state, unchanged = hourly_writer.scheduled_request(path, root, ledger, authority)
            same = (old, before) == (expected, prior)
            check(same or (state == "confirm" and action == "append"), "unresolved-request")

        def validate():
            guard()
            if exists:
                unchanged()
            else:
                check(not os.path.lexists(path), "changed-admission")
            check(hourly_ledger.scheduled_action(ledger, authority, prior, expected) == action,
                  "changed-controller")

        if not same:
            _install(path, raw, validate)
        else:
            validate()
        _sync(path.parent)
        saved, previous, current, verify = hourly_writer.scheduled_request(path, root, ledger, authority)
        check((saved, previous, current) == (expected, prior, action), "changed-admission")
        guard()
        verify()
    reply = canonical(dict(accepted=sha(raw))) + b"\n"
    check(sink.write(reply) == len(reply), "short-acknowledgement")
    sink.flush()


def configured(handler):
    history_path = Path("/etc/agent-conversation-archive/history.json")
    original = history_path.read_bytes()
    history = parse(original)
    root = hourly_writer._writer_root(history)
    config = history["hourly_history"]
    check(config.get("writer_input") == "stream" and "scheduled_request" in config, "schedule-disabled")
    policy_path = history["purge_policy"]
    policy = hourly_inventory.policy_digest(policy_path)
    authority = (pin(config["payload"]["id"]), pin(config["witness"]["id"]), policy)

    def guard():
        check(history_path.read_bytes() == original and hourly_inventory.policy_digest(policy_path) == policy,
              "changed-authority")

    handler(sys.stdin.buffer, sys.stdout.buffer, Path(config["scheduled_request"]), root,
            Path(config["ledger"]), authority, guard)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        check(sys.argv[1:] in ([], ["--receipt"]), "wrong-operation")
        configured(confirm if sys.argv[1:] else receive)
    except Exception:
        raise SystemExit(1) from None
