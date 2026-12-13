#!/usr/bin/env python3
"""Apply one verified capture to a populated search index without retaining a raw mirror."""
import argparse
import errno
import fcntl
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath

from archive_index import HEX, REPO, segments
from browse import absolute
from index_archive_receipts import checked, component, file_digest, index_receipt, index_rows, raw_members
from latest_search import publish_latest, recoll_files


def require_populated_index(work):
    """Keep a missing or incomplete checkpoint from triggering a historical rebuild."""
    confdir = work / "config"
    if not (confdir / "xapiandb" / "iamglass").is_file():
        raise ValueError("The populated Xapian database is required")
    uri = (work / "locations.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        expected = {path for path, in db.execute("SELECT DISTINCT local FROM search_files")}
        active = segments(db)
    # Interrupted imports may leave extra unpublished postings. The importer
    # reconciles those on retry, provided the current published set is intact.
    if not expected or not expected.issubset(recoll_files(confdir, active)):
        raise ValueError("Published search locations are missing from this checkpoint")


def capture_files(stream, directory, root):
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for entry in archive:
            name = PurePosixPath(entry.name)
            if ".." in name.parts or not (entry.isdir() or entry.isreg()):
                raise ValueError("Unexpected archive member")
            if entry.isdir():
                continue
            if name.is_absolute():
                name = name.relative_to("/")
            for prefix in (PurePosixPath(str(root).lstrip("/")), PurePosixPath(root.name)):
                if name.is_relative_to(prefix):
                    name = name.relative_to(prefix)
                    break
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry.size > shutil.disk_usage(target.parent).free:
                raise OSError(errno.ENOSPC, "Insufficient space for the next archive member")
            with target.open("xb") as out, archive.extractfile(entry) as inp:
                shutil.copyfileobj(inp, out, 1024 * 1024)


def register_sources(work, destination, root, cap, sid, pin, stamp, profiles, catalog, *,
                     proof="capture", database=None):
    """Map a verified raw capture using the same rules for local and restored files."""
    dbpath = database or work / "locations.db"
    mount = work / "mount"
    gaps = {}
    days = None
    if proof == "local":
        days = {}
        with closing(sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True)) as db:
            for (path,) in db.execute("SELECT DISTINCT path FROM files"):
                parts = path.strip("/").split("/")
                if len(parts) >= 4:
                    machine, agent, day, name = parts[:4]
                    identity = Path(name).stem if len(parts) == 4 else name
                    key = "/".join((machine, agent, identity))
                    days[key] = min(day, days.get(key, day))
    for source, description in cap["sources"].items():
        base = destination / component(source)
        manifest = checked((base / "manifest.json").read_bytes(), description["sha256"])
        for f in manifest["files"]:
            member = base / absolute("/" + f["path"]).lstrip("/")
            if not member.is_file() or file_digest(member) != f["sha256"]:
                raise ValueError("Invalid source payload")
        profile = profiles.get(source)
        mapped = []
        if profile and profile["kind"] == description["kind"]:
            mapped = [v for v in raw_members(profile, manifest, root / source, catalog, base,
                                              local_days=days) if v is not None]
        elif proof == "local":
            raise ValueError("Local source profile changed during capture")
        unmapped = len(manifest["files"]) - len(mapped)
        if profile and profile["kind"] == description["kind"] == "native":
            from prompt_history import rows as prompt_rows
            for entry in manifest["files"]:
                if Path(entry["path"]).name == "history.jsonl":
                    projected = list(prompt_rows(profile["machine"], catalog, mount / sid,
                                                 str(root / source / entry["path"]), entry["sha256"]))
                    mapped.extend(projected)
        gaps[source] = unmapped
        index_rows(dbpath, work / "config", mount, sid, pin, stamp, mapped, proof=proof)
    return gaps


def apply(config, stream):
    p = Path(config["work"])
    header = json.loads(stream.readline(65536))
    marker, mid = header["marker"], header["id"]
    sid, pin = marker["snapshot"], marker["capture_sha256"]
    stamp = header["time"]
    if not all(HEX.fullmatch(x) for x in (sid, mid, pin)) or marker["schema"] != 1 or not datetime.fromisoformat(stamp).tzinfo:
        raise ValueError("Invalid capture receipt")
    root = Path(absolute(config["capture_root"]))
    if header["root"] != str(root):
        raise ValueError("Unexpected capture root")
    dbpath = p / "locations.db"
    catalog = checked((p / "reference.json").read_bytes(), config["reference_sha256"])
    profiles = json.loads((p / "profiles.json").read_bytes())
    with (p / "locations.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require_populated_index(p)
        mount = p / "mount"
        mount.mkdir(exist_ok=True)
        # Use stable URLs in the index even though the bytes are fetched on demand.
        with tempfile.TemporaryDirectory(dir=mount, prefix=".intake-") as tmp:
            stage = Path(tmp) / "data"
            stage.mkdir()
            capture_files(stream, stage, root)
            while stream.read(1024 * 1024):
                pass
            cap = checked((stage / "capture.json").read_bytes(), pin)
            if cap["archive"] != REPO or cap["schema"] != 1:
                raise ValueError("Capture belongs to another archive")
            destination = mount / sid / root.relative_to("/")
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                # A retry may reuse the earlier immutable source directory.
                if (destination / "capture.json").read_bytes() != (stage / "capture.json").read_bytes():
                    raise ValueError("Conflicting staged capture")
            else:
                stage.rename(destination)
            gaps = {}
            if cap.get("session_catalog_sha256"):
                index_receipt(dbpath, p / "config", mount, sid, (destination / "session-catalog.json").read_bytes(),
                              cap["session_catalog_sha256"], root, stamp)
            else:
                gaps = register_sources(p, destination, root, cap, sid, pin, stamp, profiles, catalog)
            counts = publish_latest(dbpath, p / "config", mount)
            evidence = dict(snapshot=sid, stamp=stamp, unclassified=gaps, publication=counts)
            receipts = p / "applied"
            receipts.mkdir(exist_ok=True)
            temp = Path(tmp) / "receipt.json"
            temp.write_text(json.dumps(evidence))
            shutil.rmtree(destination)
            virtual = mount / sid / ".session-search"
            if virtual.is_dir():
                shutil.rmtree(virtual)
            temp.replace(receipts / mid)
            print(json.dumps(evidence))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    cfg = json.loads(args.config.read_bytes())
    os.umask(0o077)
    command = os.environ.get("SSH_ORIGINAL_COMMAND")
    if command == "status":
        print(json.dumps(sorted(p.name for p in (Path(cfg["work"]) / "applied").glob("*") if HEX.fullmatch(p.name))))
    elif command == "receive":
        apply(cfg, sys.stdin.buffer)
    else:
        raise SystemExit("Unsupported search feed operation")
