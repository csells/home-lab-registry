"""Run on the producer side of a restricted SSH command.

An operator supplies the fixed command and custody endpoint locally. Never
take them from the SSH client. Only the ordinary request and tar cross SSH.
The custodian runs under a different account, with a single authenticated
journal request and a dedicated Unix listener for this export.
"""
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
from contextlib import contextmanager

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from producer_witness import KINDS, declaration, exact, journal_original, require


def peer_uid(sock):
    if hasattr(sock, "getpeereid"):
        return sock.getpeereid()[0]
    if sys.platform == "darwin":
        # CPython on macOS exposes SCM_RIGHTS but not socket.getpeereid().
        import ctypes
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        getpeereid = ctypes.CDLL(None, use_errno=True).getpeereid
        if getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
            raise OSError(ctypes.get_errno(), "Cannot verify local custodian")
        return uid.value
    data = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", data)[1]


def channel(endpoint, custodian_uid):
    """Refuse a substituted endpoint before starting the exporter."""
    path = Path(endpoint)
    require(path.is_absolute() and path.resolve(strict=True) == path)
    for parent in path.parents:
        info = parent.stat()
        require(info.st_uid in (0, custodian_uid) and not info.st_mode & 0o022)
    info = path.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == custodian_uid)
    require(os.geteuid() not in (0, custodian_uid))
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(60)
        sock.connect(str(path))
        require(peer_uid(sock) == custodian_uid)
        return sock
    except BaseException:
        sock.close()
        raise


def export(argv, kind, binding, endpoint, custodian_uid, scratch, request, output, *, timeout=900):
    """Entry point for the operator-installed producer wrapper."""
    import collect_plan
    require(kind in KINDS and argv and Path(argv[0]).is_absolute() and "--witness-fd" not in argv)
    require(isinstance(binding, str) and len(binding) == 64 and bytes.fromhex(binding).hex() == binding)
    require(isinstance(request, bytes) and 0 < len(request) <= 128 << 20)
    with channel(endpoint, custodian_uid) as control:
        control.settimeout(timeout)
        control.sendall(KINDS[kind] + bytes.fromhex(binding))
        require(exact(control, 1) == b"+")

        def witness(sock):
            # Transfer the anonymous producer endpoint only to the local custodian.
            require(socket.send_fds(control, [b"W"], [sock.fileno()]) == 1)
            # The producer requires EOF from the custodian before it emits tar.
            sock.close()
            control.shutdown(socket.SHUT_WR)
            require(exact(control, 1) == b"=" and not control.recv(1))
            return True

        with collect_plan.capture_stream(argv, scratch, request, 0, kind, timeout=timeout,
                                         typed_status=True, witness=witness) as stream:
            while block := stream.read(1 << 20):
                require(output.write(block) == len(block))
            output.flush()


def receive(control, producer_uid, journal, request, tokens, *, timeout=900):
    """One connection, one approved kind, binding, sequence and predecessor."""
    with control:
        control.settimeout(timeout)
        require(producer_uid not in (0, os.geteuid()) and peer_uid(control) == producer_uid)
        kind = request["kind"]
        require(exact(control, 33) == KINDS[kind] + bytes.fromhex(request["binding"]))
        with journal.locked() as db:
            require(journal.request(db, kind, kind, request["seq"], tokens) == request)
        # Require the independently installed declaration before running any producer.
        declaration(journal, request)
        control.sendall(b"+")
        data, fds, flags, _ = socket.recv_fds(control, 1, 1)
        try:
            require(data == b"W" and len(fds) == 1 and not flags & socket.MSG_CTRUNC)
            require(not control.recv(1))
            with socket.socket(fileno=os.dup(fds[0])) as producer:
                ticket = journal_original(producer, journal, request, tokens)
        finally:
            for fd in fds:
                os.close(fd)
        control.sendall(b"=")
        return ticket


@contextmanager
def listener(endpoint, timeout=900):
    """Bind a private single-export socket. Never replace a running listener."""
    endpoint = Path(endpoint)
    require(endpoint.is_absolute() and endpoint.parent.resolve(strict=True) == endpoint.parent)
    info = endpoint.parent.stat()
    require(info.st_uid == os.geteuid() != 0 and not info.st_mode & 0o022)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.settimeout(timeout)
        server.bind(str(endpoint))
        bound = endpoint.lstat()
        try:
            # The directory permits traversal. receive verifies the peer UID
            # before reading any message or giving access to a declaration.
            endpoint.chmod(0o622)
            server.listen(1)
            yield server
        finally:
            if os.path.samestat(bound, endpoint.lstat()):
                endpoint.unlink()


def serve_once(server, producer_uid, journal, kind, sequence, tokens, *, timeout=900):
    """The local operator supplies the identity and order, never the caller."""
    require(kind in KINDS)
    control, _ = server.accept()
    with control:
        with journal.locked() as db:
            request = journal.request(db, kind, kind, sequence, tokens)
        return receive(control, producer_uid, journal, request, tokens, timeout=timeout)


def launch(config, incoming, outgoing):
    """Read only a fixed operator-owned route, independent of SSH input."""
    path = Path(config)
    require(path.is_absolute() and path.resolve(strict=True) == path)
    for parent in path.parents:
        info = parent.stat()
        require(info.st_uid == 0 and not info.st_mode & 0o022)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        require(info.st_uid == 0 and stat.S_ISREG(info.st_mode) and not info.st_mode & 0o022)
        require(info.st_nlink == 1 and 0 < info.st_size <= 65536)
        route = json.load(f)
    require(set(route) == {"argv", "kind", "binding", "endpoint", "custodian_uid", "scratch"})
    require(type(route["custodian_uid"]) is int and route["custodian_uid"] > 0)
    require(isinstance(route["argv"], list) and all(isinstance(arg, str) for arg in route["argv"]))
    request = incoming.read((128 << 20) + 1)
    export(**route, request=request, output=outgoing)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        require(len(sys.argv) == 2)
        launch(sys.argv[1], sys.stdin.buffer, sys.stdout.buffer)
    except Exception as exc:
        sys.exit("Witnessed session export stopped (" + type(exc).__name__ + ")")
