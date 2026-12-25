#!/usr/bin/env python3
"""Apply one verified capture to a populated search index and optional local library."""
import argparse
import errno
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath

from archive_index import FOLDED, HEX, REPO, segments
import index_maintenance
from local_archive import publish, retire_generations
from browse import absolute
from index_archive_receipts import checked, component, file_digest, index_receipt, index_rows, raw_members
from latest_search import publish_latest, recoll_files


def save(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        json.dump(value, out, sort_keys=True)
    Path(out.name).replace(path)


def clone(source, target):
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, closing(
        sqlite3.connect(target, timeout=60)
    ) as dst:
        src.backup(dst)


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


def capture_files(stream, directory, root, reserve=0):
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
            if entry.size + reserve > shutil.disk_usage(target.parent).free:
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


def local_library(config):
    work = Path(config["work"])
    library = Path(config["library"]).resolve(strict=True)
    if library.stat().st_dev != work.stat().st_dev or (work / "local-capture.json").exists():
        raise ValueError("Use a dedicated Drive receiver and a library on the same filesystem")
    if config.get("separate_index") and (work / "config").stat().st_dev == work.stat().st_dev:
        raise ValueError("Dedicated search filesystem is not mounted")
    for path, key in ((work, "work_uuid"), (work / "config", "index_uuid")):
        if key in config:
            observed = subprocess.check_output(
                ["findmnt", "--noheadings", "--output", "UUID", "--target", path], text=True
            ).strip()
            if not observed or observed != config[key]:
                raise ValueError("Unexpected archive filesystem")
    if not (library / "current/manifest.jsonl").is_file():
        raise ValueError("Restore the local library before enabling delivery")
    return library


def apply(config, stream):
    p = Path(config["work"])
    header = json.loads(stream.readline(65536))
    marker, mid = header["marker"], header["id"]
    sid, pin = marker["snapshot"], marker["capture_sha256"]
    stamp = header["time"]
    if not all(HEX.fullmatch(x) for x in (sid, mid, pin)) or marker["schema"] != 1 or not datetime.fromisoformat(stamp).tzinfo:
        raise ValueError("Invalid capture receipt")
    root = Path(absolute(config["capture_root"]))
    if header["root"] != str(root) or not root.name:
        raise ValueError("Unexpected capture root")
    dbpath = p / "locations.db"
    catalog = checked((p / "reference.json").read_bytes(), config["reference_sha256"])
    profiles = json.loads((p / "profiles.json").read_bytes())
    with (p / "locations.lock").open("r" if "library" in config else "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        library = local_library(config) if "library" in config else None
        reserve = config.get("minimum_free_bytes", 0)
        pending = p / "drive-pending.json"
        mount = p / "mount"
        if library:
            expected = set(config["expected_source_ids"])
            if not expected or expected - profiles.keys() or type(reserve) is not int or reserve < 0:
                raise ValueError("Invalid receiver enrollment or reserve")
            ack = p / "applied" / mid
            if ack.exists():
                prior = json.loads(ack.read_bytes())
                if prior["snapshot"] != sid or prior["stamp"] != stamp:
                    raise ValueError("Conflicting applied receipt")
                while stream.read(1024 * 1024):
                    pass
                print(json.dumps(prior))
                return
            if pending.exists():
                unfinished = json.loads(pending.read_bytes())
                if (unfinished["id"], unfinished["snapshot"], unfinished["root"]) != (mid, sid, str(root)):
                    raise ValueError("Resume the interrupted receipt first")
                # The sender always retransmits the entire immutable capture.
                # Discard only this writer's unacknowledged transfer scratch.
                previous = mount / sid / root.relative_to("/")
                if previous.is_dir():
                    shutil.rmtree(previous)
            index_maintenance.cleanup(p / "config")
            retire_generations(library)
            for tmp in mount.glob(".intake-*"):
                if not tmp.is_symlink() and (tmp / ".receiving").is_file():
                    shutil.rmtree(tmp)
        require_populated_index(p)
        mount.mkdir(exist_ok=True)
        # Preserve the snapshot paths used as Recoll URLs across retries.
        with tempfile.TemporaryDirectory(dir=mount, prefix=".intake-") as tmp:
            stage = Path(tmp) / "data"
            stage.mkdir()
            if library:
                (Path(tmp) / ".receiving").touch()
            capture_files(stream, stage, root, reserve)
            while stream.read(1024 * 1024):
                pass
            cap = checked((stage / "capture.json").read_bytes(), pin)
            if cap["archive"] != REPO or cap["schema"] != 1:
                raise ValueError("Capture belongs to another archive")
            candidate = dbpath
            if library:
                sources = cap.get("sources", {})
                if not cap.get("session_catalog_sha256") and (
                        not sources or expected - sources.keys()
                        or any(profiles.get(k, {}).get("kind") != v["kind"] for k, v in sources.items())):
                    raise ValueError("Receipt source coverage differs from receiver enrollment")
                candidate = Path(tmp) / "candidate.db"
                clone(dbpath, candidate)
                save(pending, dict(id=mid, snapshot=sid, stamp=stamp, root=str(root)))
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
                index_receipt(candidate, p / "config", mount, sid, (destination / "session-catalog.json").read_bytes(),
                              cap["session_catalog_sha256"], root, stamp)
            else:
                gaps = register_sources(p, destination, root, cap, sid, pin, stamp, profiles, catalog,
                                        database=candidate)
            if library:
                # Publish all pins before they can show up in search. A failed
                # index update leaves the earlier hits readable via history.
                publish(library, candidate, mount, reuse=True, managed=True)
                clone(candidate, dbpath)
                counts = publish_latest(dbpath, p / "config", mount, objects=library / "objects",
                                        segmented=True, flush_mb=config.get("segment_flush_mb"))
            else:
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
            if library:
                pointer = p / "drive-index.json"
                head = dict(evidence, id=mid)
                if pointer.exists():
                    prior = json.loads(pointer.read_bytes())
                    if datetime.fromisoformat(prior["stamp"]) > datetime.fromisoformat(stamp):
                        head.update({k: prior[k] for k in ("snapshot", "id", "stamp", "unclassified")})
                save(pointer, head)
                pending.unlink()
            temp.replace(receipts / mid)
            print(json.dumps(evidence))


def adopt_receipts(work, library):
    """Initialize the delivery head of an offline, pre-library search checkpoint."""
    pointer = work / "drive-index.json"
    if pointer.exists():
        return
    latest = None
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        for path in (work / "applied").glob("*"):
            if not HEX.fullmatch(path.name):
                continue
            data = json.loads(path.read_bytes())
            stamp = datetime.fromisoformat(data["stamp"])
            if not stamp.tzinfo or not db.execute(
                    "SELECT 1 FROM publications WHERE snapshot=?", (data["snapshot"],)).fetchone():
                raise ValueError("Applied receipt does not match the restored locator")
            key = stamp, path.name
            if latest is None or key > latest[0]:
                latest = key, dict(data, id=path.name)
    if latest:
        head = latest[1]
        head["publication"] = publish_latest(work / "locations.db", work / "config", work / "mount",
                                             objects=library / "objects", segmented=True)
        save(pointer, head)


def maintain(config):
    """Run once after catch-up. Even an idle delivery retries a deferred consolidation."""
    work = Path(config["work"])
    pointer = work / "drive-index.json"
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        library = local_library(config)
        retire_generations(library)
        index_maintenance.cleanup(work / "config")
        if (work / "drive-pending.json").exists():
            raise ValueError("Finish receiving the pending snapshot before maintenance")
        adopt_receipts(work, library)
        if not pointer.exists():
            return
        head = json.loads(pointer.read_bytes())
        counts = head["publication"]
        if not index_maintenance.trigger(counts):
            return
        prior = head.get("maintenance", {}).get("state")
        head["maintenance"] = dict(state="running")
        save(pointer, head)
        try:
            # Recover a killed exchange, including death between committing
            # the locator and recording the smaller segment count.
            if prior in ("failed", "running") or (work / "config/xapiandb" / FOLDED).exists():
                counts = head["publication"] = publish_latest(
                    work / "locations.db", work / "config", work / "mount",
                    objects=library / "objects", segmented=True)
            result = index_maintenance.maintain(work, counts, config.get("minimum_free_bytes", 0))
        except Exception:
            head["maintenance"] = dict(state="failed")
            save(pointer, head)
            raise
        if result["state"] == "completed":
            counts.update(segments=0, hidden_base_locations=0)
        head["maintenance"] = result
        save(pointer, head)
        print(json.dumps(result))


def rebuild(config):
    """Index every visible file again under the current text rules. Run by an operator."""
    work = Path(config["work"])
    pointer = work / "drive-index.json"
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        library = local_library(config)
        index_maintenance.cleanup(work / "config")
        if (work / "drive-pending.json").exists():
            raise ValueError("Finish receiving the pending snapshot before a rebuild")
        head = json.loads(pointer.read_bytes())
        head["publication"] = publish_latest(work / "locations.db", work / "config", work / "mount",
                                             objects=library / "objects", segmented=True,
                                             flush_mb=config.get("segment_flush_mb"), rebuild=True)
        save(pointer, head)
        print(json.dumps(head["publication"]), flush=True)
    # A deferred or interrupted switch is retried by the next scheduled delivery.
    maintain(config)


def health(config):
    from archive_status import status

    work = Path(config["work"])
    local_library(config)
    state = status(work)
    head = state["delivery"] or {}
    problems = []
    if min(shutil.disk_usage(path).free for path in (work, work / "config")) < config.get("minimum_free_bytes", 0):
        problems.append("low disk space")
    if state["pending"] and not state["writer_busy"]:
        problems.append("unfinished publication")
    if head.get("maintenance") == "deferred":
        problems.append("index maintenance deferred for space")
    if head.get("maintenance") == "failed" or (
            head.get("maintenance") == "running" and not state["writer_busy"]):
        problems.append("index maintenance failed or interrupted")
    return dict(snapshot=head.get("snapshot"), problems=problems)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--rebuild", action="store_true", help="index every visible file again (operator only)")
    args = parser.parse_args()
    cfg = json.loads(args.config.read_bytes())
    os.umask(0o027 if "library" in cfg else 0o077)
    command = os.environ.get("SSH_ORIGINAL_COMMAND")
    if args.rebuild:
        if command:
            raise SystemExit("A rebuild runs only from a local shell")
        rebuild(cfg)
    elif command == "status":
        if "library" in cfg:
            local_library(cfg)
        print(json.dumps(sorted(p.name for p in (Path(cfg["work"]) / "applied").glob("*") if HEX.fullmatch(p.name))))
    elif command == "maintain":
        maintain(cfg)
    elif command == "health":
        print(json.dumps(health(cfg)))
    elif command == "receive":
        apply(cfg, sys.stdin.buffer)
    else:
        raise SystemExit("Unsupported search feed operation")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        command = os.environ.get("SSH_ORIGINAL_COMMAND")
        operation = command if command in ("status", "receive", "maintain", "health") else "request"
        sys.exit(f"Archive {operation} failed ({type(error).__name__})")
