"""Read-only observation of a scheduled daily originals backup.

The controller emits a small projection over its authenticated operator
pipe. A separate staging signer never receives a repository credential or
an archive file. The original snapshot time is the only freshness clock.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from drive_inventory import pin, require, timestamp, unique, verified_captures


def operation(client, repo, identifier):
    rows = [op for op in client.operations(repo) if str(op["id"]) == str(identifier)]
    require(len(rows) == 1)
    op, = rows
    require(op["planId"] == op["repoId"] == repo and "operationBackup" in op)
    require(str(op["flowId"]) == str(identifier))
    return op


def completed(op):
    require(op["status"] == "STATUS_SUCCESS")
    sid = pin(op["snapshotId"])
    require(op["operationBackup"]["lastStatus"]["summary"]["snapshotId"] == sid)
    start, end = (int(op[key]) for key in ("unixTimeStartMs", "unixTimeEndMs"))
    require(0 < start <= end)
    return sid, start, end


def observe(client, repository, identifier, delivery, listing, dump, received):
    """Bind the exact operation, commit, encrypted marker, capture and receiver."""
    op = operation(client, repository, identifier)
    sid, start, end = completed(op)
    root = Path(delivery["capture_root"])
    pointer = root.parent / "committed-snapshot"
    require(pointer.read_text().strip() == sid)
    digest = hashlib.sha256((root / "capture.json").read_bytes()).hexdigest()
    tag = "archive-capture:" + sid

    def pair():
        selected = [row for row in listing() if row["id"] == sid or tag in (row.get("tags") or [])]
        require(len(selected) == 2)
        return sorted(selected, key=lambda row: row["id"] != sid)

    snapshots = pair()
    source, marker = snapshots
    require(source["id"] == sid and source["paths"] == [str(root)])
    require("archive-verified:" + repository in marker["tags"])
    (rec, daily), = verified_captures(snapshots, dump, repository)
    require(daily is not None and rec["snapshot"] == sid and rec["receipt"] == digest)
    mid = pin(marker["id"])
    require(mid in received())
    require(pair() == snapshots and pointer.read_text().strip() == sid)
    require(hashlib.sha256((root / "capture.json").read_bytes()).hexdigest() == digest)
    require(completed(operation(client, repository, identifier)) == (sid, start, end))
    return dict(version=1, operation=int(identifier), started=start, ended=end,
                snapshot=sid, marker=mid, receipt=digest, cut=rec["stamp"], verified=marker["time"])


def controller(identifier):
    from archive_index import REPO
    from backup_report import Backrest
    from drive_inventory import repository_reader

    require(not sys.stdout.isatty())
    config = json.loads(Path("/etc/lab-backup-monitor/report.json").read_bytes())
    client = Backrest(config["backrest_url"], config["backrest_login"])
    unit = "agent-session-search-delivery.service"

    def property_value(name):
        return subprocess.check_output(["systemctl", "show", unit, "--value", "-p", name],
                                       text=True, timeout=10).strip()

    # A previous release can still have a valid route to the old receiver.
    # Bind the lookup to the active service's actual release directory.
    directory = Path(property_value("WorkingDirectory")).resolve(strict=True)
    delivery_file = (directory / "config.json").resolve(strict=True)
    require(directory.is_relative_to("/opt") and "search_receipt_feed.py config.json" in property_value("ExecStart"))
    require(delivery_file.is_relative_to("/opt") and delivery_file.is_file())
    for path in {directory, delivery_file, *directory.parents, *delivery_file.parents}:
        require(not path.is_symlink() and path.stat().st_uid == 0 and not path.stat().st_mode & 0o022)
    delivery = json.loads(delivery_file.read_bytes())

    def received():
        data = subprocess.check_output([*delivery["receiver"], "status"], cwd=directory,
                                       stderr=subprocess.DEVNULL, timeout=30)
        ids = json.loads(data)
        require(isinstance(ids, list) and len(ids) == len(set(map(pin, ids))))
        return ids

    repository, listing, dump = repository_reader()
    require(repository == REPO)
    return observe(client, REPO, identifier, delivery, listing, dump, received)


def validate(row, identifier, now):
    require(set(row) == {"version", "operation", "started", "ended", "snapshot", "marker",
                         "receipt", "cut", "verified"})
    require(all(type(row[k]) is int for k in ("version", "operation", "started", "ended")))
    require(row["version"] == 1 and row["operation"] == identifier > 0)
    require(len({pin(row[k]) for k in ("snapshot", "marker", "receipt")}) == 3)
    cut, verified = timestamp(row["cut"]), timestamp(row["verified"])
    require(0 < row["started"] <= row["ended"] <= int(now.timestamp() * 1000))
    require(row["started"] <= int(cut.timestamp() * 1000) <= row["ended"])
    require(cut <= verified <= now)
    return (now - cut).total_seconds()


def body(row):
    return json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def verify(envelope, public_key, identifier, now, *, max_age=30 * 3600):
    """Use an independently pinned key and the watcher clock, never the file mtime."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from cryptography.exceptions import InvalidSignature

    key = load_pem_public_key(public_key)
    require(isinstance(key, Ed25519PublicKey) and type(max_age) is int and max_age > 0)
    signed = json.loads(envelope, object_pairs_hook=unique)
    require(set(signed) == {"row", "signature"})
    row = signed["row"]
    try:
        key.verify(bytes.fromhex(signed["signature"]), body(row))
    except InvalidSignature:
        raise ValueError("Unverified daily receipt") from None
    age = validate(row, identifier, now)
    require(0 <= age <= max_age)
    return row


def store_envelope(target, signed):
    """An interrupted writer must never reserve the next writer's filename."""
    folder = target.parent
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".publishing-", delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(body(signed))
            out.flush()
            os.fsync(out.fileno())
            os.replace(temporary, target)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def publish(folder, identifier, row):
    """Only the signer owns this private directory. Never refresh a replay."""
    import fcntl
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    require(folder.is_dir() and not folder.is_symlink() and folder.stat().st_uid == os.geteuid())
    require(folder.stat().st_mode & 0o077 == 0)
    with (folder / "publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = datetime.now(timezone.utc)
        validate(row, identifier, now)
        key = load_pem_private_key((folder / "signer.pem").read_bytes(), password=None)
        require(isinstance(key, Ed25519PrivateKey))
        target = folder / "published"
        signed = dict(row=row, signature=key.sign(body(row)).hex())
        if target.exists():
            old = json.loads(target.read_bytes(), object_pairs_hook=unique)
            prior = old["row"]
            key.public_key().verify(bytes.fromhex(old["signature"]), body(prior))
            validate(prior, prior["operation"], now)
            if signed == old:
                return old
            require(identifier > prior["operation"] and timestamp(row["cut"]) > timestamp(prior["cut"]))
            require(row["snapshot"] != prior["snapshot"] and row["marker"] != prior["marker"])
        store_envelope(target, signed)
        return signed
