"""Independent, short-lived authorization for one published-files transfer.

Run the relay as a separate forced command with write access only to its
private runtime directory. No source paths or exclusion lists cross the wire.
"""
from contextlib import contextmanager, ExitStack
import fcntl
import os
from pathlib import Path
import secrets
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

from hourly_recovery import canonical, check, parse, pin, sha

COMMAND = "hourly-grant-v1"
RECOVERY_COMMAND = "hourly-recovery-grant-v1"
TTL = 120
SKEW = 5


def _send(stream, value):
    frame = canonical(value) + b"\n"
    check(len(frame) <= 1024 and stream.write(frame) == len(frame), "grant-write")
    stream.flush()


def _line(stream, timeout):
    deadline = time.monotonic() + timeout
    data = bytearray()
    while len(data) <= 1024:
        left = deadline - time.monotonic()
        check(left > 0 and select.select([stream], [], [], left)[0], "grant-timeout")
        chunk = os.read(stream.fileno(), 1025 - len(data))
        if not chunk:
            check(not data, "grant-truncated")
            return None
        data.extend(chunk)
        if data.endswith(b"\n"):
            value = parse(data)
            check(type(value) is dict and data == canonical(value) + b"\n", "grant-frame")
            return value
    raise ValueError("grant-size")


def _private(path):
    check(path.is_absolute() and path.resolve(strict=True) == path, "grant-path")
    for item in (path, *path.parents):
        info = item.lstat()
        check(info.st_uid == 0 and not info.st_mode & 0o022, "grant-owner")


def relay(folder, expected, policy, controller, source, sink, *, ttl=TTL):
    """Never resurrect an expired grant. Preserve the epoch only in this process."""
    import policy_witness

    check(os.geteuid() == 0 and type(ttl) is int and 1 <= ttl <= policy_witness.MAX_TTL, "grant-role")
    _private(folder)
    path = folder / "current"
    binding = dict(controller=pin(controller), cut=pin(expected), policy=pin(policy))
    epoch = secrets.token_hex(32)
    with ExitStack() as cleanup:
        lock = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        cleanup.callback(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check(not os.path.lexists(path), "grant-already-present")
        active = None
        try:
            while True:
                nonce = secrets.token_hex(32)
                _send(sink, dict(challenge=nonce, epoch=epoch if active else None))
                request = _line(source, ttl)
                if request is None:
                    break
                check(set(request) == {*binding, "challenge", "observed"}
                      and request["challenge"] == nonce and all(request[k] == v for k, v in binding.items()),
                      "grant-binding")
                stamp = request["observed"]
                check(type(stamp) in (float, int) and abs(time.time() - stamp) < SKEW, "grant-clock")
                if active is not None:
                    check(path.read_bytes() == active and policy_witness.current(path, cut=expected) == policy,
                          "grant-interrupted")
                doc = dict(request, version=2, boot=policy_witness.boot(), path=str(path), ttl=ttl,
                           start=policy_witness.elapsed(), epoch=epoch)
                raw = canonical(doc)
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as output:
                    tmp = Path(output.name)
                    try:
                        output.write(raw)
                        output.flush()
                        os.fchmod(output.fileno(), 0o444)
                        if active is not None:
                            policy_witness.current(path, cut=expected)
                        os.replace(tmp, path)
                        active = raw
                    finally:
                        tmp.unlink(missing_ok=True)
                check(policy_witness.current(path, cut=expected) == policy, "grant-invalid")
        finally:
            if active is not None and path.exists() and path.read_bytes() == active:
                path.unlink()
        check(not os.path.lexists(path), "grant-not-withdrawn")
        _send(sink, dict(withdrawn=epoch))


class Lease:
    """One controller connection shared by the writer and its read-only view."""
    def __init__(self, proc, expected, observe, *, interval=30):
        self.proc, self.expected, self.observe = proc, pin(expected), observe
        self.interval = interval
        self.lock = threading.Lock()
        self.epoch = None
        self.failed = False
        self.renewals = 0
        self.next_check = 0
        self.policy = None
        self.nonce = self._challenge(None)
        self.current()

    def _challenge(self, epoch):
        response = _line(self.proc.stdout, 15)
        check(response and set(response) == {"challenge", "epoch"} and response["epoch"] == epoch,
              "grant-challenge")
        return pin(response["challenge"])

    def current(self, *, force=False):
        with self.lock:
            check(not self.failed and self.proc.poll() is None, "grant-closed")
            try:
                if force or time.monotonic() >= self.next_check:
                    controller, policy, observed = self.observe()
                    check(self.policy is None or self.policy == policy, "changed-policy")
                    self.policy = pin(policy)
                    _send(self.proc.stdin, dict(controller=pin(controller), cut=self.expected,
                                                policy=self.policy, challenge=self.nonce, observed=observed))
                    response = _line(self.proc.stdout, 15)
                    check(response and set(response) == {"epoch", "challenge"}
                          and (self.epoch is None or response["epoch"] == self.epoch)
                          and response["challenge"] != self.nonce, "grant-interrupted")
                    self.epoch = pin(response["epoch"])
                    self.nonce = pin(response["challenge"])
                    self.renewals += 1
                    self.next_check = time.monotonic() + self.interval
                return self.policy
            except BaseException:
                self.failed = True
                raise

    def withdraw(self):
        self.proc.stdin.close()
        check(_line(self.proc.stdout, 10) == dict(withdrawn=self.epoch)
              and self.proc.wait(timeout=10) == 0, "grant-close")


@contextmanager
def channel(command, expected, observe, *, interval=30):
    """Start a single preconfigured SSH command. A broken channel is terminal."""
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          bufsize=0, start_new_session=True, env={"PATH": "/usr/bin:/bin", "LANG": "C"}) as proc:
        try:
            lease = Lease(proc, expected, observe, interval=interval)
            yield lease
            lease.withdraw()
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


def configured(route, expected, current):
    return _configured(route, expected, current, COMMAND)


def recovery_observer(custody, authority, chain, expected, current):
    """Refuse a stale restore even if its policy still matches."""
    import hourly_ledger

    authority = tuple(authority)
    pin(chain)
    pin(expected)

    def observe():
        check(current() == authority[2], "changed-policy")
        receipts = parse(hourly_ledger.export_receipts(custody, authority, chain))["receipts"]
        check(receipts[-1][2] == expected, "wrong-receipt")
        check(current() == authority[2], "changed-policy")
        return authority[2]

    return observe


@contextmanager
def recovery_channel(route, custody, authority, chain, expected, current):
    """Only the independent custodian can renew a grant for the latest receipt."""
    observer = recovery_observer(custody, authority, chain, expected, current)
    observer()
    with _configured(route, expected, observer, RECOVERY_COMMAND) as lease:
        yield lease
        lease.current(force=True)


def _configured(route, expected, current, command):
    from hourly_transport import _command

    def observe():
        policy = current()
        return sha(socket.gethostname().encode()), policy, time.time()

    return channel(_command(route, operation=command), expected, observe)


def recovery_main(folder, expected, policy, controller):
    """Fixed independent pins only. No access to the lost source or its capture file."""
    check(os.environ.get("SSH_ORIGINAL_COMMAND") == RECOVERY_COMMAND, "wrong-operation")
    relay(folder, pin(expected), pin(policy), pin(controller), sys.stdin.buffer, sys.stdout.buffer)


def main(folder, capture, controller):
    import hourly_inventory

    check(os.environ.get("SSH_ORIGINAL_COMMAND") == COMMAND, "wrong-operation")
    _private(capture)
    check(stat.S_ISREG(capture.stat().st_mode) and capture.stat().st_size <= 8 << 20, "grant-capture")
    raw = capture.read_bytes()
    expected = sha(raw)
    policy = parse(raw)["anchor"]["policy"]
    check(hourly_inventory.inspect_capture(raw, expected, policy)["files_only"], "wrong-profile")
    relay(folder, expected, policy, controller, sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 6 and sys.argv[1] == "--recovery":
            recovery_main(Path(sys.argv[2]), *sys.argv[3:])
        elif len(sys.argv) == 4:
            main(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
        else:
            raise ValueError("grant-settings")
    except Exception:
        raise SystemExit(1) from None
