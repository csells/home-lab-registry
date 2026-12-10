#!/usr/bin/env python3
"""Consume verified restic receipts and index their retained conversation members."""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path

from archive_index import HEX, REPO, register
from browse import CONFIG, absolute, complete, restic
from exporters.session_tree import catalog_files


def checked(raw, digest):
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Manifest differs from its verified receipt")
    return json.loads(raw)


def members(manifest, root):
    root = Path(absolute(root))
    sessions = root / "agent-sessions"
    if isinstance(manifest, list):
        files = (
            (root / item["folder"] / name, digest)
            for item in manifest
            for name, digest in item["files"].items()
        )
    else:
        files = catalog_files(manifest, sessions).items()
    for path, digest in files:
        yield "/" + path.relative_to(sessions).as_posix(), str(path), digest


@contextmanager
def decrypted(repo, snapshot, member):
    with restic(repo, "dump", snapshot, "--", member) as proc:
        yield proc.stdout
        complete(proc)


def read(repo, snapshot, path):
    with decrypted(repo, snapshot, path) as stream:
        return stream.read()


def index_receipt(database, confdir, mount, sid, raw, pin, root, stamp):
    if not HEX.fullmatch(sid):
        raise ValueError("Expected a full snapshot ID")
    catalog = checked(raw, pin)
    snapshot_root = mount / sid
    rows = list(members(catalog, str(root)))
    # Feed immutable paths to the stock incremental indexer. Its explicit-file
    # mode avoids purging older snapshots when a mount is temporarily offline.
    paths_by_hash = {}
    if database.is_file():
        with closing(sqlite3.connect(database)) as db:
            paths_by_hash.update(
                db.execute("SELECT hash,min(local) FROM files GROUP BY hash")
            )
    paths = set()
    for _, member, digest in rows:
        location = paths_by_hash.setdefault(
            digest, str(snapshot_root / member.lstrip("/"))
        )
        paths.add(Path(location))
    for path in paths:
        if (
            path.resolve(strict=True) != path
            or not path.is_file()
            or "\n" in str(path)
            or "\r" in str(path)
        ):
            raise ValueError("Expected a mounted regular snapshot member")
    if paths:
        subprocess.run(
            ["recollindex", "-c", str(confdir), "-i"],
            check=True,
            input="".join(str(p) + "\n" for p in paths).encode(),
        )
    register(database, sid, pin, stamp, rows, snapshot_root)


def refresh(database, confdir, mount, repo, root):
    """Follow immutable verification markers in order, retry outstanding generations."""
    with restic(
        repo, "snapshots", "--json", "--tag", "archive-verified:" + REPO
    ) as proc:
        markers = json.load(proc.stdout) or []
        complete(proc)
    if not markers:
        raise ValueError("No verified archive receipts")
    missing = []
    for item in sorted(markers, key=lambda row: row["time"]):
        marker = json.loads(read(repo, item["id"], "/archive-verified.json"))
        sid = marker["snapshot"]
        if marker["schema"] != 1 or "archive-capture:" + sid not in item["tags"]:
            raise ValueError("Verification marker does not identify this capture")
        capture = checked(
            read(repo, sid, str(root / "capture.json")), marker["capture_sha256"]
        )
        if capture["archive"] != REPO or capture["schema"] != 1:
            raise ValueError("Wrong capture archive")
        pin = capture.get("session_catalog_sha256")
        if not pin:
            # Earlier raw-only snapshots require a source manifest mapping. Never
            # record them as covered by the cumulative catalog importer.
            missing.append(sid)
            continue
        if database.exists():
            with closing(sqlite3.connect(database)) as db:
                if db.execute(
                    "SELECT 1 FROM publications WHERE snapshot=? AND manifest=?",
                    (sid, pin),
                ).fetchone():
                    continue
        index_receipt(
            database,
            confdir,
            mount,
            sid,
            read(repo, sid, str(root / "session-catalog.json")),
            pin,
            root,
            item["time"],
        )
    if missing:
        raise ValueError(
            f"{len(missing)} raw capture receipts need a verified conversation path mapping"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--capture-root", required=True)
    parser.add_argument("--recoll-config", required=True, type=Path)
    parser.add_argument("--snapshot-mount", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    repo = next(r for r in json.loads(CONFIG.read_bytes())["repos"] if r["id"] == REPO)
    refresh(
        args.database,
        args.recoll_config.resolve(),
        args.snapshot_mount.resolve(strict=True),
        repo,
        Path(absolute(args.capture_root)),
    )


if __name__ == "__main__":
    main()
