"""Policy-bound batches over a dedicated, pinned SSH route.

The forced command chooses the source and authorization locally. Requests
contain only the independently committed cut and digest/size pairs.
"""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time
import zlib

from hourly_recovery import canonical, check, parse, pin, sha

COMMAND = "hourly-batch-v3"
REQUEST_LIMIT = 32768
RECEIPT_LIMIT = 1024
CATALOG_FILES = (("capture.json", 8 << 20), ("cut.z", 385 << 20))


def framed_size(batch):
    check(type(batch) is dict and 0 < len(batch) <= 256, "batch-count")
    for digest, size in batch.items():
        check(pin(digest) and type(size) is int and 0 <= size <= 3 << 30, "batch-member")
    size = sum(batch.values())
    check(len(batch) == 1 or size <= 256 << 20, "batch-size")
    return size + len(batch) * 65


class _Authorized:
    """Check the same grant throughout a large object and before its receipt."""
    def __init__(self, sink, guard):
        self.sink, self.guard = sink, guard

    def write(self, data):
        self.guard()
        written = self.sink.write(data)
        check(written == len(data), "short-source")
        return written


def _send_catalog(source, sink, guarded, expected, epoch, catalog, verify):
    raw, packed = catalog()
    check(sha(raw) == expected, "wrong-receipt")
    sizes = [len(raw), len(packed)]
    check(all(0 < size <= limit for size, (_, limit) in zip(sizes, CATALOG_FILES)), "catalog-size")
    verify()
    guarded.write(canonical(dict(ready=True, sizes=sizes)) + b"\n")
    sink.flush()
    for i, data in enumerate((raw, packed)):
        request = canonical(dict(cut=expected, epoch=epoch, part=i)) + b"\n"
        check(source.readline(REQUEST_LIMIT + 1) == request, "wrong-catalog-part")
        verify()
        with memoryview(data) as view:
            for offset in range(0, len(view), 1 << 20):
                guarded.write(view[offset:offset + (1 << 20)])
        verify()
        guarded.write(canonical(dict(part=i, digest=sha(data))) + b"\n")
        sink.flush()


def serve(source, sink, expected, handoff, *, epoch, guard, verify, catalog=None):
    """One grant per connection. A clean close acknowledges the exact batch count."""
    guarded = _Authorized(sink, guard)
    start = dict(cut=pin(expected), epoch=pin(epoch), begin=True)
    line = source.readline(REQUEST_LIMIT + 1)
    requested = line == canonical(dict(start, catalog=True)) + b"\n"
    check((requested and catalog is not None) or line == canonical(start) + b"\n", "wrong-start")
    guard()
    verify()
    if requested:
        _send_catalog(source, sink, guarded, expected, epoch, catalog, verify)
    else:
        guarded.write(canonical(dict(ready=True)) + b"\n")
        sink.flush()
    count = 0
    while True:
        line = source.readline(REQUEST_LIMIT + 1)
        check(len(line) <= REQUEST_LIMIT and line.endswith(b"\n"), "bad-request")
        request = parse(line)
        guard()
        if "finish" in request:
            check(line == canonical(dict(cut=expected, epoch=epoch, finish=count)) + b"\n"
                  and not source.read(1), "wrong-finish")
            verify()
            guarded.write(canonical(dict(finished=count)) + b"\n")
            sink.flush()
            return
        batch = request["batch"]
        framed_size(batch)
        frame = dict(cut=pin(expected), epoch=pin(epoch), sequence=count, batch=batch)
        check(line == canonical(frame) + b"\n", "wrong-request")
        receipt = handoff(batch, guarded)
        check(receipt == dict(cut=expected, objects=sha(canonical(sorted(batch.items()))),
                              count=len(batch), length=sum(batch.values())), "wrong-handoff")
        guarded.write(canonical(dict(sequence=count, receipt=receipt)) + b"\n")
        sink.flush()
        count += 1


def indexed_handoff(generation, cut, observe):
    """Hold only metadata for this connection. Recheck authority on every batch."""
    import export_source
    import session_seed

    publication = None

    def handoff(batch, sink):
        nonlocal publication
        if publication is None:
            publication = session_seed.Publication(generation, cut["anchor"]["published"])
        return export_source.handoff(batch, publication.sizes, cut, observe, sink,
                                     generation=generation, publication=publication)

    return handoff


def published(work, library, capture, authority):
    """Forced command for a previously approved published-files cut only."""
    import export_source
    import hourly_inventory
    import policy_witness
    import published_files

    check(os.environ.get("SSH_ORIGINAL_COMMAND") == COMMAND, "wrong-operation")
    with capture.open("rb") as file:
        raw = file.read((8 << 20) + 1)
    expected = sha(raw)
    with policy_witness.continuous(authority, cut=expected):
        def policy():
            return policy_witness.current(authority, cut=expected)

        check(hourly_inventory.inspect_capture(raw, expected, policy())["files_only"], "wrong-profile")
        cut = parse(raw)

        def observe():
            with export_source.readonly(work, library) as (db, head, current):
                meta, _ = published_files.read_metadata(db)
                anchor = published_files.anchor(db, head, current / "manifest.jsonl", meta)
            return anchor, policy()

        with export_source.readonly(work, library) as (_, _, generation):
            check((generation / "manifest.jsonl").stat().st_ino == cut["anchor"]["generation"],
                  "changed-generation")
        handoff = indexed_handoff(generation, cut, observe)

        def catalog():
            class Compressor:
                def write(self, data):
                    check(len(data) <= 384 << 20, "catalog-bound")
                    self.packed = zlib.compress(data, 1)
                    return len(data)

            output = Compressor()
            package, _ = published_files.snapshot(work, library, output, cut["anchor"], observe)
            check(canonical(package) == raw, "changed-catalog")
            return raw, output.packed

        serve(sys.stdin.buffer, sys.stdout.buffer, expected, handoff, epoch=policy_witness.epoch(), guard=policy,
              verify=lambda: export_source.fence(cut["anchor"], observe), catalog=catalog)


def _file(value, private):
    path = Path(value)
    info = path.lstat()
    check(path.is_absolute() and path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode)
          and info.st_uid in (0, os.geteuid()) and not info.st_mode & (0o077 if private else 0o022)
          and re.fullmatch(r"/[a-zA-Z0-9._/-]+", str(path)), "invalid-route-file")
    return str(path)


def _command(route, *, operation=COMMAND):
    check(set(route) == {"host", "port", "user", "identity", "known_hosts", "timeout"}, "source-settings")
    host, user, port = route["host"], route["user"], route["port"]
    check(re.fullmatch(r"[A-Za-z0-9][a-zA-Z0-9.-]{0,252}", host)
          and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]{0,63}", user)
          and type(port) is int and 0 < port < 65536, "source-route")
    return ["/usr/bin/ssh", "-T", "-F", "/dev/null", "-p", str(port), "-l", user,
            "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oIdentityAgent=none",
            "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null",
            "-oUserKnownHostsFile=" + _file(route["known_hosts"], False),
            "-oUpdateHostKeys=no", "-oClearAllForwardings=yes", "-oConnectTimeout=10",
            "-oConnectionAttempts=1", "-i", _file(route["identity"], True), host, operation]


def _exchange(proc, timeout, request, remaining, sink, guard, *, final=False):
    """Bound each frame separately. The last exchange requires EOF and clean exit."""
    deadline = time.monotonic() + timeout
    next_guard = 0

    def budget(force=False):
        nonlocal next_guard
        now = time.monotonic()
        if force or now >= next_guard:
            guard()
            next_guard = now + 1
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("source-deadline")
        return left

    budget()
    receipt = bytearray()
    with selectors.DefaultSelector() as poller:
        os.set_blocking(proc.stdin.fileno(), False)
        poller.register(proc.stdin, selectors.EVENT_WRITE)
        while request:
            if not poller.select(min(1, budget())):
                continue
            n = proc.stdin.write(request)
            check(n, "short-request")
            request = request[n:]
        poller.unregister(proc.stdin)
        if final:
            proc.stdin.close()
        poller.register(proc.stdout, selectors.EVENT_READ)
        # Pipes often split a single frame into thousands of short
        # reads. Check authority at least once per second while waiting
        # and before each bounded write to private quarantine.
        pending = bytearray()
        while True:
            if not poller.select(min(1, budget())):
                continue
            limit = min((1 << 20) - len(pending), remaining) if remaining else RECEIPT_LIMIT + 1
            block = os.read(proc.stdout.fileno(), limit)
            if not block:
                break
            if remaining:
                pending.extend(block)
                remaining -= len(block)
                if not remaining or len(pending) == 1 << 20:
                    budget(force=True)
                    check(sink.write(pending) == len(pending), "short-quarantine")
                    pending.clear()
            else:
                receipt.extend(block)
                check(len(receipt) <= RECEIPT_LIMIT, "extra-output")
                if not final and b"\n" in receipt:
                    break
    if final:
        while proc.poll() is None:
            try:
                proc.wait(timeout=min(1, budget()))
            except subprocess.TimeoutExpired:
                pass
        check(proc.returncode == 0, "source-incomplete")
    budget(force=True)
    check(remaining == 0 and receipt.endswith(b"\n"), "source-incomplete")
    result = parse(receipt)
    check(canonical(result) + b"\n" == receipt, "invalid-trailer")
    return result


def _receive_catalog(proc, timeout, expected, epoch, guard, folder, reply):
    check(set(reply) == {"ready", "sizes"} and reply["ready"] is True, "source-unready")
    sizes = reply["sizes"]
    check(type(sizes) is list and len(sizes) == len(CATALOG_FILES) and all(
        type(n) is int and 0 < n <= limit for n, (_, limit) in zip(sizes, CATALOG_FILES)), "catalog-size")
    for i, (name, _) in enumerate(CATALOG_FILES):
        request = canonical(dict(cut=expected, epoch=epoch, part=i)) + b"\n"
        with (folder / name).open("xb") as target:
            os.fchmod(target.fileno(), 0o400)
            digest = hashlib.sha256()

            class Sink:
                def write(self, data):
                    digest.update(data)
                    return target.write(data)

            frame = _exchange(proc, timeout, request, sizes[i], Sink(), guard)
            check(canonical(frame) == canonical(dict(part=i, digest=digest.hexdigest())), "catalog-frame")
            if i == 0:
                check(digest.hexdigest() == expected, "wrong-receipt")
    guard()


@contextmanager
def transport(route, expected, guard, *, epoch, catalog_folder=None):
    """A failed connection is never reopened within the same transfer."""
    command = _command(route)
    timeout = route["timeout"]
    check(type(timeout) is int and 1 <= timeout <= 3600, "source-timeout")
    expected, epoch = pin(expected), pin(epoch)
    count = 0
    guard()
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True,
                          env={"PATH": "/usr/bin:/bin", "LANG": "C"}) as proc:
        def fetch(batch, sink):
            nonlocal count
            size = framed_size(batch)
            request = canonical(dict(cut=expected, epoch=epoch, sequence=count, batch=batch)) + b"\n"
            check(len(request) <= REQUEST_LIMIT, "long-request")
            frame = _exchange(proc, timeout, request, size, sink, guard)
            check(set(frame) == {"sequence", "receipt"} and type(frame["sequence"]) is int
                  and frame["sequence"] == count, "wrong-sequence")
            count += 1
            return frame["receipt"]

        try:
            start = dict(cut=expected, epoch=epoch, begin=True)
            if catalog_folder is not None:
                start["catalog"] = True
            reply = _exchange(proc, timeout, canonical(start) + b"\n", 0, None, guard)
            if catalog_folder is not None:
                _receive_catalog(proc, timeout, expected, epoch, guard, catalog_folder, reply)
            else:
                check(reply == dict(ready=True) and reply["ready"] is True, "source-unready")
            yield fetch
            end = canonical(dict(cut=expected, epoch=epoch, finish=count)) + b"\n"
            reply = _exchange(proc, timeout, end, 0, None, guard, final=True)
            check(reply == dict(finished=count) and type(reply["finished"]) is int, "wrong-finish")
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    try:
        # Only arguments from the forced command are trusted, never request paths.
        work, library, capture, authority = map(Path, sys.argv[1:])
        published(work, library, capture, authority)
    except Exception:
        raise SystemExit(1) from None
