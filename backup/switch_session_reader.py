"""Atomically change the private review reader while both catalogs are frozen."""
import argparse
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from materialize_session_archive import verified_handoff


UNITS = {"unified": "session-review", "independent": "session-independent"}


def ready(target):
    name = UNITS[target]
    for suffix in (".socket", "-catalog.service"):
        subprocess.run(["systemctl", "is-active", "--quiet", name + suffix], check=True)
    if not Path("/run", name + ".sock").is_socket():
        raise ValueError("Missing private reader socket")


def switch(root, target, *, check_ready):
    if target not in UNITS:
        raise ValueError("Unknown reader")
    source, detached = root / "unified", root / "standalone/archive"
    selector = root / "review-target"
    if any(path.resolve(strict=True) != path for path in (source, detached, selector)):
        raise ValueError("Unexpected reader layout")
    with selector.open("rb") as current:
        fcntl.flock(current, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(current.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > 32
                or info.st_nlink != 1 or info.st_mode & 0o022):
            raise ValueError("Unsafe reader selector")
        old = current.read(32).strip().decode("ascii")
        if old not in UNITS or old == target:
            raise ValueError("Unexpected current reader")
        with verified_handoff(source, detached, source / "policy.json") as evidence:
            check_ready(target)
            with tempfile.TemporaryDirectory(dir=root) as scratch:
                pending = Path(scratch) / "selector"
                with pending.open("xb") as candidate:
                    candidate.write((target + "\n").encode())
                    candidate.flush()
                    os.fchown(candidate.fileno(), -1, info.st_gid)
                    os.fchmod(candidate.fileno(), stat.S_IMODE(info.st_mode))
                    # Preserve the restricted SSH account's read access exactly.
                    acl = "system.posix_acl_access"
                    if acl in os.listxattr(current.fileno()):
                        os.setxattr(candidate.fileno(), acl, os.getxattr(current.fileno(), acl))
                    elif acl in os.listxattr(candidate.fileno()):
                        os.removexattr(candidate.fileno(), acl)
                    os.fsync(candidate.fileno())
                latest = selector.lstat()
                if not os.path.samestat(info, latest) or latest.st_ctime_ns != info.st_ctime_ns:
                    raise ValueError("Reader selector changed")
                os.replace(pending, selector)
                directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=UNITS)
    os.umask(0o077)
    print(switch(Path(__file__).resolve().parents[1], parser.parse_args().target, check_ready=ready))
