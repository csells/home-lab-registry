"""Private rehearsal only. Real OpenSSH, loopback, fresh keys, no external route."""
from contextlib import closing, contextmanager
import io
import os
from pathlib import Path
import pwd
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

from hourly_recovery import canonical, check, parse, sha
import hourly_transport


def serve_catalog(info):
    """Replay a witnessed inventory only. Never serve a body from an old cut."""
    import hourly_readback
    import policy_witness

    root = Path(info["review"])
    expected = info["expected"]
    authority = Path(info["authority"])

    def guard():
        return policy_witness.current(authority, cut=expected)

    with policy_witness.continuous(authority, cut=expected):
        with (root / "package.z").open("rb") as stream:
            package = parse(stream.readline(65536))["package"]
            raw, packed = canonical(package), stream.read((385 << 20) + 1)
        check(sha(raw) == expected and len(packed) <= 385 << 20, "wrong-review")

        def verify():
            check(parse((root / "sourceAnchor").read_bytes()) == package["anchor"], "changed-anchor")
            check(all((root / tag).read_text().strip() == guard() for tag in ("before", "after")),
                  "different-policy")

        def catalog():
            hourly_readback.review_catalog(raw, packed, expected, guard, None, files_only=True)
            return raw, packed

        def refuse(batch, sink):
            raise PermissionError("metadata-only")

        hourly_transport.serve(sys.stdin.buffer, sys.stdout.buffer, expected, refuse,
                               epoch=policy_witness.epoch(), guard=guard, verify=verify, catalog=catalog)


def serve_review(settings):
    """The listener's private settings restrict each key to a single exercise."""
    import export_source
    import policy_witness
    from evidence_checks import external

    info = parse(settings.read_bytes())
    if set(info) == {"watch"}:
        from archive_query import watch_status
        check(os.environ.get("SSH_ORIGINAL_COMMAND") == "session-fleet-watch", "wrong-operation")
        sys.stdout.buffer.write(canonical(watch_status(info["watch"])) + b"\n")
        return
    if "admission" in info:
        import hourly_admission
        import hourly_ledger

        def guard():
            check(hourly_ledger.head(Path(info["review_ledger"]), info["pins"]) == info["head"],
                  "changed-custody")

        def accept(output):
            handler = hourly_admission.confirm if info.get("receipt_only") else hourly_admission.receive
            handler(sys.stdin.buffer, output, Path(info["admission"]), Path(info["spool"]),
                    Path(info["ledger"]), info["pins"], guard)

        if info.get("close_reply"):
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb", buffering=0) as broken:
                return accept(broken)
        return accept(sys.stdout.buffer)
    check(os.environ.get("SSH_ORIGINAL_COMMAND") == hourly_transport.COMMAND, "wrong-operation")
    if "review" in info:
        return serve_catalog(info)
    authority = Path(info["authority"])
    root = Path(info["root"])
    generation = (root / "library/current").resolve(strict=True)
    check(generation.parent == root / "library", "wrong-generation")
    raw = Path(info["capture"]).read_bytes()
    check(sha(raw) == info["expected"], "wrong-capture")
    cut = parse(raw)

    def live():
        policy = policy_witness.current(authority, cut=info["anchor"])
        check(external(authority)["epoch"] == info["epoch"], "wrong-epoch")
        check((root / "library/current").resolve(strict=True) == generation, "changed-generation")
        with closing(sqlite3.connect((root / "work/locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            sid, stamp = db.execute("SELECT snapshot,stamp FROM publications ORDER BY stamp DESC LIMIT 1").fetchone()
            return export_source.describe(db, dict(snapshot=sid, stamp=stamp),
                                          generation / "manifest.jsonl", {"bb": "bb"}), policy

    handoff = hourly_transport.indexed_handoff(generation, cut, live)

    with policy_witness.continuous(authority, cut=info["anchor"]):
        hourly_transport.serve(sys.stdin.buffer, sys.stdout.buffer, info["expected"], handoff,
                               epoch=policy_witness.epoch(),
                               verify=lambda: export_source.fence(cut["anchor"], live),
                               guard=lambda: policy_witness.current(authority, cut=info["anchor"]))


def refusals(daemon, route, alternate, expected, sizes, guard, epoch):
    first = min(sizes)
    batch = {first: sizes[first]}
    for endpoint, cut, grant in ((dict(route, known_hosts=alternate), expected, epoch),
                                 (route, first, epoch), (route, expected, first)):
        refused = io.BytesIO()
        try:
            with hourly_transport.transport(endpoint, cut, guard, epoch=grant) as fetch:
                fetch(batch, refused)
        except ValueError as exc:
            check(str(exc) == "source-incomplete" and not refused.tell(), "unexpected-ssh-failure")
        else:
            raise ValueError("unapproved-ssh-transfer")

    # Pause only our disposable listener. An SSH connection without a reply
    # must not outlive the controller's batch deadline.
    daemon.send_signal(signal.SIGSTOP)
    try:
        refused = io.BytesIO()
        started = time.monotonic()
        try:
            with hourly_transport.transport(dict(route, timeout=1), expected, guard, epoch=epoch) as fetch:
                fetch(batch, refused)
        except TimeoutError as exc:
            check(str(exc) == "source-deadline" and not refused.tell()
                  and 1 <= time.monotonic() - started < 4, "deadline-not-enforced")
        else:
            raise ValueError("accepted-timeout")
    finally:
        daemon.send_signal(signal.SIGCONT)

    # A real successful first frame must not authorize replay or an
    # acknowledgement of a different number of batches.
    start = canonical(dict(cut=expected, epoch=epoch, begin=True)) + b"\n"
    request = canonical(dict(cut=expected, epoch=epoch, sequence=0, batch=batch)) + b"\n"
    wrong_end = canonical(dict(cut=expected, epoch=epoch, finish=0)) + b"\n"
    for invalid in (request, wrong_end):
        guard()
        result = subprocess.run(hourly_transport._command(route), input=start + request + invalid,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
                                env={"PATH": "/usr/bin:/bin", "LANG": "C"})
        guard()
        stream = io.BytesIO(result.stdout)
        check(result.returncode == 1 and parse(stream.readline()) == {"ready": True}, "ssh-handshake")
        check(stream.readline() == (first + "\n").encode() and sha(stream.read(batch[first])) == first,
              "ssh-first-batch")
        check(parse(stream.readline())["sequence"] == 0 and not stream.read(1), "ssh-replay")


@contextmanager
def loopback(receiver, capture, journal, expected, sizes, guard, *, baseline):
    info = dict(authority=str(journal.authority), anchor=journal.anchor, epoch=journal.guard(),
                root=str(receiver), capture=str(capture), expected=expected)
    with listener(info) as (daemon, route, alternate):
        epoch = journal.guard()
        if baseline:
            refusals(daemon, route, alternate, expected, sizes, guard, epoch)
        yield lambda: hourly_transport.transport(route, expected, guard, epoch=epoch)


@contextmanager
def listener(info):
    """No changes to the VM's configured SSH service, keys or user permissions."""
    user = pwd.getpwuid(os.geteuid())
    parent = Path("/run/user") / str(user.pw_uid)
    check(user.pw_uid != 0 and parent.stat().st_uid == user.pw_uid and not parent.stat().st_mode & 0o077
          and subprocess.check_output(["stat", "-f", "-c", "%T", parent]).strip() == b"tmpfs",
          "private-runtime")
    with tempfile.TemporaryDirectory(dir=parent) as name:
        root = Path(name)
        for key in ("host", "reader"):
            subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", root / key],
                           check=True, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        settings = root / "source"
        settings.write_bytes(canonical(info))
        settings.chmod(0o400)
        script = Path(__file__).resolve()
        command = shlex.join(["/usr/bin/python3", "-B", str(script), str(settings)])
        check(not any(c in command for c in ('"', '\n', '\\')), "unsafe-path")
        (root / "access").write_text('restrict,command="' + command + '" ' + (root / "reader.pub").read_text())
        (root / "access").chmod(0o400)
        with socket.socket() as candidate:
            candidate.bind(("127.0.0.1", 0))
            port = candidate.getsockname()[1]
        for target, key in (("known", "host.pub"), ("alternate", "reader.pub")):
            (root / target).write_text(f"[127.0.0.1]:{port} " + (root / key).read_text())
            (root / target).chmod(0o400)
        config = root / "sshd"
        config.write_text(f"""ListenAddress 127.0.0.1
Port {port}
HostKey {root}/host
AuthorizedKeysFile {root}/access
PidFile {root}/pid
AllowUsers {user.pw_name}
AuthenticationMethods publickey
UsePAM no
DisableForwarding yes
PermitTTY no
PermitUserRC no
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
""")
        route = dict(host="127.0.0.1", user=user.pw_name, port=port, identity=root / "reader",
                     known_hosts=root / "known", timeout=10)
        with subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", config], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env={"PATH": "/usr/bin:/bin"}) as daemon:
            try:
                until = time.monotonic() + 5
                while not (root / "pid").exists():
                    check(daemon.poll() is None and time.monotonic() < until, "sshd-start")
                    time.sleep(.02)
                check(int((root / "pid").read_text()) == daemon.pid, "wrong-listener")
                yield daemon, route, root / "alternate"
            finally:
                daemon.terminate()
                try:
                    daemon.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    daemon.kill()
    check(not root.exists(), "ssh-cleanup")


if __name__ == "__main__":
    try:
        serve_review(Path(sys.argv[1]))
    except Exception:
        raise SystemExit(1) from None
