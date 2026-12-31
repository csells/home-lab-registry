"""Seed a private, unpublished session library from a read-only published generation.

No directory copy, source database, aggregate history file or runtime settings.
The sender only serves manifest entries. The receiver checkpoints verified objects
by digest. Each short batch releases the published generation's shared read lock.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

PIN = re.compile("[0-9a-f]{64}")
BLOCKED = re.compile(r"(^|/)(?:\.env[^/]*|\.ssh|\.aws|\.gnupg|credentials?|secrets?|auth|keychains?|"
                     r"id_(?:rsa|dsa|ed25519)|.*\.(?:db|sqlite\d*|key|pem|pfx|p12|kdbx|keychain-db))"
                     r"(?:[-.][^/]*)?(?:/|$)", re.I)


def checked(row):
    path = Path(row["path"])
    if (not path.is_absolute() or path.as_posix() != row["path"] or len(path.parts) < 5
            or ".." in path.parts or path.anchor != "/" or not PIN.fullmatch(row["hash"])
            or row["bytes"] < 0 or BLOCKED.search(str(path))):
        raise ValueError("Ineligible member in session inventory")
    return path.relative_to("/")


def inventory(generation=None):
    with ((generation or Path.cwd()) / "manifest.jsonl").open("rb") as manifest:
        for line in manifest:
            row = json.loads(line)
            checked(row)
            yield row


def check_header(head):
    if head.startswith((b"SQLite format 3", b"-----BEGIN ", b"bplist00", b"\x37\x7f\x06\x82",
                        b"\x37\x7f\x06\x83")):
        raise ValueError("Unexpected database or credential container")


def _emit_member(generation, pin, size, relative, output):
    file = generation / relative
    if file.resolve(strict=True) != file or not file.is_file() or file.stat().st_size != size:
        raise ValueError("Changed publication")
    with file.open("rb") as stream:
        head = stream.read(32)
        check_header(head)
        output.write((pin + "\n").encode())
        output.write(head)
        shutil.copyfileobj(stream, output, 1024 * 1024)


def emit(request, output, *, generation=None):
    generation = Path.cwd() if generation is None else generation
    if generation.resolve(strict=True) != generation:
        raise ValueError("Indirect generation")
    wanted = set(request)
    seen = set()
    for row in inventory(generation):
        pin, name = row["hash"], row["path"]
        current = name not in seen
        seen.add(name)
        if pin not in wanted:
            continue
        root = Path("agent-sessions") if current else Path("history") / pin
        _emit_member(generation, pin, row["bytes"], root / checked(row), output)
        wanted.remove(pin)
        if not wanted:
            return
    if wanted:
        raise ValueError("Requested pins no longer in published generation")


class Publication:
    """Resolve the first eligible location per digest once for a pinned transfer."""

    def __init__(self, generation, expected):
        if generation.resolve(strict=True) != generation:
            raise ValueError("Indirect generation")
        self.generation = generation
        self.locations = {}
        self.sizes = {}
        seen = set()
        digest = hashlib.sha256()
        with (generation / "manifest.jsonl").open("rb") as stream:
            for line in stream:
                digest.update(line)
                row = json.loads(line)
                relative = checked(row)
                pin, size = row["hash"], row["bytes"]
                if type(size) is not int or self.sizes.setdefault(pin, size) != size:
                    raise ValueError("Inconsistent member size")
                if pin not in self.locations:
                    root = Path("history") / pin if row["path"] in seen else Path("agent-sessions")
                    self.locations[pin] = root / relative
                seen.add(row["path"])
        if not self.sizes or digest.hexdigest() != expected:
            raise ValueError("Changed publication")

    def emit(self, batch, output):
        for pin in batch:
            _emit_member(self.generation, pin, self.sizes[pin], self.locations[pin], output)


def members(generation=None):
    sizes = {}
    for row in inventory(generation):
        if sizes.setdefault(row["hash"], row["bytes"]) != row["bytes"]:
            raise ValueError("Inconsistent member size")
    if not sizes:
        raise ValueError("Empty source")
    return sizes


def pending(sizes):
    objects = Path("objects")
    objects.mkdir(mode=0o700, exist_ok=True)
    for pin, size in sizes.items():
        target = objects / pin
        if target.is_symlink() or (target.exists() and (not target.is_file() or target.stat().st_size != size)):
            raise ValueError("Invalid checkpoint")
        if not target.exists():
            yield pin


def receive(stream, sizes):
    objects = Path("objects")
    requested = set(pending(sizes))
    while header := stream.readline(66):
        pin = header[:-1].decode("ascii")
        if header[-1:] != b"\n" or pin not in requested:
            raise ValueError("Unexpected object")
        requested.remove(pin)
        with tempfile.NamedTemporaryFile(dir=objects) as f:
            digest = hashlib.sha256()
            remaining = sizes[pin]
            while remaining:
                block = stream.read(min(remaining, 1024 * 1024))
                if not block:
                    raise EOFError("Incomplete object")
                remaining -= len(block)
                digest.update(block)
                f.write(block)
            if digest.hexdigest() != pin:
                raise ValueError("Object differs from pin")
            f.flush()
            os.fchmod(f.fileno(), 0o440)
            os.fsync(f.fileno())
            os.link(f.name, objects / pin)
    fd = os.open(objects, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["catalog", "send", "request", "receive", "audit", "status"])
    parser.add_argument("--batch-mib", type=int, default=4096)
    args = parser.parse_args()
    if args.operation == "catalog":
        for row in inventory():
            print(json.dumps(row, separators=(",", ":")))
        return
    if args.operation == "send":
        with subprocess.Popen(["zstd", "-q", "-1", "-c"], stdin=subprocess.PIPE) as child:
            with child.stdin as output:
                emit(json.load(sys.stdin), output)
            if child.wait():
                raise ValueError("Compression failed")
        return
    with open(".seed.lock", "a") as lock:
        if args.operation != "status":
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sizes = members()
        if args.operation == "receive":
            receive(sys.stdin.buffer, sizes)
            return
        missing = list(pending(sizes))
        if args.operation == "request":
            total = 0
            batch = []
            for pin in sorted(missing, key=sizes.get):
                batch.append(pin)
                total += sizes[pin]
                if total >= args.batch_mib * 1024**2:
                    break
            print(json.dumps(batch))
            return
        if args.operation == "audit":
            if missing:
                raise ValueError("Incomplete seed")
            for pin in sizes:
                with (Path("objects") / pin).open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                        raise ValueError("Invalid stored object")
        print(json.dumps(dict(objects=len(sizes), missing=len(missing), total_bytes=sum(sizes.values()),
                              remaining_bytes=sum(sizes[p] for p in missing))))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("Seed failed: " + type(exc).__name__)
