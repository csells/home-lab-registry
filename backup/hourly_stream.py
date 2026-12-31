"""One committed encrypted generation to a fresh, private recovery reader.

Use a separate authenticated channel for the expected receipt and policy.
The receiver gets no repository credentials. An interrupted sender cannot
finish either the transport or the private search index.
"""
from contextlib import contextmanager
from pathlib import Path
import struct
import tempfile

from hourly_recovery import check, parse, pin
import hourly_inventory
import hourly_readback
import hourly_retention

HEADER = struct.Struct(">8sII")
MAGIC = b"hourly02"


class _Relay:
    def __init__(self, sink, guard):
        self.sink = sink
        self.guard = guard

    def emit(self, data):
        view = memoryview(data)
        while view:
            self.guard()
            n = self.sink.write(view[:1 << 20])
            check(n and 0 < n <= min(len(view), 1 << 20), "short-transfer")
            view = view[n:]
        self.guard()

    def begin(self, raw, packed):
        self.emit(HEADER.pack(MAGIC, len(raw), len(packed)))
        self.emit(raw)
        self.emit(packed)


def _pinned_history(ledger, authority, chain, expected):
    """Reject an old but self-consistent ledger before reading either inventory."""
    import hourly_ledger

    pairs = parse(hourly_ledger.export_receipts(ledger, authority, pin(chain)))["receipts"]
    check(pairs[-1][2] == pin(expected), "wrong-receipt")
    return pairs


def rebuilt_history(payload, witness, current_policy, scratch, receipts, authority, chain, expected):
    """Also verify the identities of already open repository handles."""
    authority = tuple(authority)
    check(authority[:2] == (payload.identity, witness.identity), "wrong-authority")
    return recovery_ledger(current_policy, scratch, receipts, authority, chain, expected)


@contextmanager
def recovery_ledger(current_policy, scratch, receipts, authority, chain, expected):
    """Open a temporary ledger without reaching the original controller.

    The operator supplies repository identities, policy, committed chain
    head and capture digest separately from the portable receipt export.
    Never use a listing to supply missing receipts or overwrite live state.
    """
    import hourly_ledger

    authority = tuple(authority)
    check(len(authority) == 3 and authority[2] == pin(current_policy()), "wrong-authority")
    pin(chain)
    pin(expected)
    hourly_ledger.private(scratch / "ledger")
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        ledger = Path(directory) / "ledger"
        hourly_ledger.restore_receipts(ledger, receipts, authority, chain, current_policy, capture=expected)
        pairs = _pinned_history(ledger, authority, chain, expected)

        def head():
            check(current_policy() == authority[2] and hourly_ledger.head(ledger, authority) == chain,
                  "changed-head")
            return chain

        head()
        yield pairs, head
        head()


@contextmanager
def recovery_policy(history, expected, trusted, *, grant=None, media_guard=None):
    """Read independent policy throughout controller recovery, including the last byte."""
    from contextlib import nullcontext
    import policy_witness

    pin(expected)
    pin(trusted)
    check(grant is not None or "purge_policy" in history, "missing-independent-policy")
    with (policy_witness.continuous(grant, cut=expected) if grant is not None else nullcontext()):
        def current():
            if grant is not None:
                check(policy_witness.current(grant, cut=expected) == trusted, "changed-policy")
            if "purge_policy" in history:
                check(hourly_inventory.policy_digest(history["purge_policy"]) == trusted, "changed-policy")
            if media_guard is not None:
                media_guard()
            return trusted

        current()
        yield current
        current()


def send_mounted(history, scratch, recovery, anchor, authority, expected, guard, sink, *, files_only,
                 grant=None, retention=None):
    """Require the original recovery media and operator approval throughout delivery."""
    import hourly_admission

    receipts, chain, verify = hourly_admission.mounted_inputs(recovery, anchor, authority, expected, guard)
    return send_recovered(history, scratch, receipts, authority, chain, expected, sink, files_only=files_only,
                          grant=grant, retention=retention, media_guard=verify)


def send_recovered(history, scratch, receipts, authority, chain, expected, sink, *, files_only, grant=None,
                   retention=None, media_guard=None):
    """Disaster recovery only. Do not open or fall back to the configured ledger."""
    check("hourly_history" in history, "unconfigured-hourly")
    config = history["hourly_history"]
    retention = hourly_retention.configured(config, retention)
    authority = tuple(authority)
    check(len(authority) == 3 and authority[:2] == (config["payload"]["id"], config["witness"]["id"]),
          "wrong-authority")
    with recovery_policy(history, expected, authority[2], grant=grant, media_guard=media_guard) as policy:
        # Validate the independent export before loading credentials or
        # making remote repository requests. Reuse this ledger for delivery.
        with recovery_ledger(policy, scratch, receipts, authority, chain, expected) as (pairs, head):
            data, proof = hourly_inventory._pair_entries(config, dedicated=True)
            payload = hourly_inventory.Repository(data, authority[0])
            witness = hourly_inventory.Repository(proof, authority[1])
            return _deliver_recovered(payload, witness, policy, head, pairs, expected, sink, files_only, retention)


def send_rebuilt(payload, witness, policy, scratch, receipts, authority, chain, expected, sink, *, files_only,
                 retention=None):
    """Check retained metadata and lineage before the first session byte."""
    with rebuilt_history(payload, witness, policy, scratch, receipts, authority, chain, expected) as (pairs, head):
        return _deliver_recovered(payload, witness, policy, head, pairs, expected, sink, files_only, retention)


def _deliver_recovered(payload, witness, policy, head, pairs, expected, sink, files_only, retention):
    hourly_readback.audit_retained(payload, witness, policy, head, pairs, files_only=files_only,
                                   retention=retention)
    return send(payload, witness, policy, head, expected, sink, files_only=files_only, committed=pairs)


def send_configured(history, chain, expected, sink, *, files_only, retention=None):
    """Both pins come from independent custody. Never fall back to a daily plan."""
    import hourly_ledger

    check("hourly_history" in history, "unconfigured-hourly")
    retention = hourly_retention.configured(history["hourly_history"], retention)
    payload, witness, policy, ledger = hourly_inventory._repositories(
        history["hourly_history"], history["purge_policy"])
    authority = (payload.identity, witness.identity, policy())
    committed = _pinned_history(ledger, authority, chain, expected)

    def head():
        check(policy() == authority[2] and hourly_ledger.head(ledger, authority) == chain, "changed-head")
        return chain

    if retention is not None:
        hourly_readback.audit_retained(payload, witness, policy, head, committed, files_only=files_only,
                                       retention=retention)
    return send(payload, witness, policy, head, expected, sink, files_only=files_only, committed=committed)


def send(payload, witness, current_policy, head, expected, sink, *, files_only, committed=None):
    """Controller only. Pin the current chain before delivery and before EOF."""
    policy = pin(current_policy())
    chain = pin(head())

    def guard():
        check(current_policy() == policy, "changed-policy")

    def select():
        guard()
        rows = hourly_inventory.audit(payload, witness, current_policy, committed=committed)
        row = hourly_inventory.select_current(rows, payload.identity, witness.identity,
                                              policy, chain, rows[-1]["snapshot"])
        check(row["receipt"] == pin(expected) and row["files_only"] is files_only, "wrong-receipt")
        guard()
        return row

    row = select()
    relay = _Relay(sink, guard)
    result = hourly_readback.verify(payload, row["snapshot"], expected, current_policy,
                                    files_only=files_only, relay=relay)
    if "source_times" in row:
        check(row["source_times"] == hourly_inventory.source_times(result.heads), "wrong-receipt-times")
    check(select() == row and head() == chain, "changed-head")
    relay.emit(b"\n" + expected.encode() + b"\n")
    sink.flush()
    return dict(objects=result.reread, bytes=row["size"], files_only=files_only)


def _exact(stream, size):
    data = bytearray()
    while len(data) < size:
        block = stream.read(min(size - len(data), 1 << 20))
        check(block, "interrupted-stream")
        data.extend(block)
    return data


class _Group:
    """An explicit delimiter ends a seed wire. EOF alone is never a delimiter."""
    def __init__(self, source, trailer=None):
        self.source = source
        self.trailer = trailer
        self.done = False

    def read(self, n):
        check(not self.done, "closed-group")
        return self.source.read(n)

    def readline(self, n):
        check(not self.done, "closed-group")
        line = self.source.readline(n)
        check(line, "interrupted-stream")
        if line != b"\n":
            return line
        if self.trailer is not None:
            check(self.source.readline(66) == self.trailer and not self.source.read(1), "missing-commit")
        self.done = True
        return b""


def receive(source, expected, current_policy, destination, *, files_only, retention=None):
    """Use only inside an independent continuous policy check, never auto-adopt."""
    import recover_index

    policy = pin(current_policy())

    def guard():
        check(current_policy() == policy, "changed-policy")

    wire = recover_index.CheckedWire(source, guard)
    magic, raw_size, packed_size = HEADER.unpack(_exact(wire, HEADER.size))
    check(magic == MAGIC and 0 < raw_size <= 8 << 20 and 0 < packed_size <= 385 << 20, "stream-header")
    raw = bytes(_exact(wire, raw_size))
    summary = hourly_inventory.inspect_capture(raw, pin(expected), policy)
    check(summary["files_only"] is files_only, "wrong-scope")
    cut = parse(raw)
    catalog = hourly_readback.catalog(_exact(wire, packed_size), summary["observations"])
    trailer = expected.encode() + b"\n"
    objects = _Group(wire, trailer if files_only else None)
    manifests = None if files_only else _Group(wire, trailer)

    def observe():
        guard()
        return cut["anchor"], policy

    result = recover_index.restore(cut, catalog, objects, manifests, destination, observe,
                                   files_only=files_only, retention=retention)
    guard()
    check(objects.done and (files_only or manifests.done) and result["objects"] == summary["objects"],
          "incomplete-recovery")
    return result


def receive_bound(source, expected, authority, destination, *, files_only, retention=None):
    import policy_witness
    with policy_witness.continuous(authority, cut=pin(expected)):
        return receive(source, expected, lambda: policy_witness.current(authority, cut=expected),
                       destination, files_only=files_only, retention=retention)
