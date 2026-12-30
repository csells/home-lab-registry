#!/usr/bin/env python3
"""Collect verified source deltas locally and advance Recoll in a separate operation."""
import argparse
from contextlib import closing, contextmanager
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import traceback

from archive_index import HEX, REPO
from index_archive_receipts import checked, component, file_digest
import index_maintenance
from latest_search import observations, publish_latest, search_members
from local_archive import check_history, file_under, publish
from prompt_history import location
from receive_search_receipt import clone, register_sources, require_populated_index, save

# The existing standalone exporter scripts import their siblings by name.
sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
from collect_plan import collect_one
from session_files import require_space

ROOT = Path("/capture")


@contextmanager
def capture_scratch(work):
    # A hard stop bypasses TemporaryDirectory cleanup. Mark ownership
    # before writing any inputs and never infer it from tmp* alone.
    with tempfile.TemporaryDirectory(dir=work, prefix=".capture-") as tmp:
        folder = Path(tmp)
        (folder / ".collecting").touch(exist_ok=False)
        yield folder


def cleanup_capture(work):
    for folder in work.glob(".capture-*"):
        if (re.fullmatch(r"\.capture-[a-z0-9_]{8}", folder.name) and not folder.is_symlink()
                and (folder / ".collecting").is_file()):
            shutil.rmtree(folder)


def mapping(config, profiles):
    return dict(reference=config["reference_sha256"],
                profiles=hashlib.sha256(json.dumps(profiles, sort_keys=True).encode()).hexdigest())


def bootstrap_checkpoint(work, seed, source):
    """Continue the latest imported fleet capture without skipping an unimported delta."""
    directory = Path(seed["directory"]).resolve(strict=True)
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        latest = db.execute("""
            SELECT a.snapshot, a.manifest FROM attestations a JOIN publications p USING(snapshot)
            WHERE a.proof='capture' ORDER BY p.stamp DESC, a.snapshot DESC LIMIT 1
        """).fetchone()
    if not latest or latest[0] != seed["snapshot"]:
        raise ValueError("Bootstrap must match the latest imported capture")
    receipt = checked((directory / "capture.json").read_bytes(), latest[1])
    name = component(source["id"])
    prior = receipt["sources"][name]
    if (receipt["schema"], receipt["archive"], prior["kind"], prior["scope"]) != (
            1, REPO, source["kind"], source["scope"]):
        raise ValueError("Bootstrap archive or source scope mismatch")
    payload = (directory / name / "manifest.json").read_bytes()
    checked(payload, prior["sha256"])
    return payload


def collect(work, config, profiles):
    sources = config["sources"]
    if not sources or len({s["id"] for s in sources}) != len(sources):
        raise ValueError("Expected distinct capture sources")
    if set(config.get("expected_source_ids", [])) - {s["id"] for s in sources}:
        raise ValueError("An expected source is missing from the local capture configuration")
    inventory = None
    if "producer_inventory" in config:
        import fleet_inventory
        inventory = fleet_inventory.discover(config["producer_inventory"])
        fleet_inventory.validate_sources(inventory, (s["id"] for s in sources))
        problems = fleet_inventory.problems(inventory, {s["id"] for s in sources})
        if problems:
            raise ValueError("Incomplete producer coverage: " + ", ".join(problems))
    pointer = work / "local-capture.json"
    prior = {}
    parent = None
    if pointer.exists():
        parent = json.loads(pointer.read_bytes())["capture"]
        if not HEX.fullmatch(parent):
            raise ValueError("Invalid local capture reference")
        base = work / "mount" / parent / ROOT.name
        receipt = checked((base / "capture.json").read_bytes(), parent)
        if "mapping" in receipt and receipt["mapping"] != mapping(config, profiles):
            raise ValueError("Source mapping changed. Reconcile the previous checkpoint before capture.")
        prior = receipt["sources"]
        if prior.keys() - {s["id"] for s in sources}:
            raise ValueError("Source missing from the local capture configuration")
    with capture_scratch(work) as tmp:
        staged = tmp / "pending"
        incoming = staged / ROOT.name
        incoming.mkdir(parents=True)
        descriptions = {}
        seeded = []
        for source in sources:
            name = component(source["id"])
            if profiles[name]["kind"] != source["kind"]:
                raise ValueError("Source profile mismatch")
            scope = source.get("scope")
            previous = prior.get(name)
            checkpoint = None
            if source.get("incremental"):
                if not scope:
                    raise ValueError("Incremental capture requires a stable source scope")
                if previous and (previous["scope"], previous["kind"]) == (scope, source["kind"]):
                    checkpoint = (base / name / "manifest.json").read_bytes()
                    checked(checkpoint, previous["sha256"])
                elif config.get("bootstrap"):
                    checkpoint = bootstrap_checkpoint(work, config["bootstrap"], source)
                    seeded.append(name)
            print(f"Collecting {name}", flush=True)
            observed = datetime.now(UTC).isoformat()
            transfer = collect_one(source, incoming, checkpoint, reserve=config.get("minimum_free_bytes", 0),
                                   objects=Path(config["library"]).resolve() / "objects" if source.get("bb_suffixes") else None)
            manifest = incoming / name / "manifest.json"
            data = json.loads(manifest.read_bytes())
            if {"codex_inventory", "session_members", "session_export"} & data.get("coverage", {}).keys():
                if not config.get("producer_inventory", {}).get("all_machines"):
                    raise ValueError("Session exports require all-machine discovery")
                fleet_inventory.require_fleet(inventory, (s["id"] for s in sources))
            descriptions[name] = dict(kind=source["kind"], scope=scope, sha256=file_digest(manifest),
                                      files=len(data["files"]), deferred=len(data.get("deferred", [])),
                                      missing_attachments=data.get("missing_attachments", 0))
            if source.get("session_delta") or source.get("bb_suffixes"):
                descriptions[name].update(transfer=transfer, capture_started=observed,
                                          received=datetime.now(UTC).isoformat())
        receipt = dict(archive=REPO, schema=2, sources=descriptions, stamp=datetime.now(UTC).isoformat(),
                       mapping=mapping(config, profiles), parent=parent)
        if inventory is not None:
            receipt["producer_inventory"] = inventory
        if seeded:
            receipt["bootstrap"] = dict(snapshot=config["bootstrap"]["snapshot"], sources=seeded)
        save(incoming / "capture.json", receipt)
        (staged / "id").write_text(file_digest(incoming / "capture.json"))
        staged.rename(work / "pending")


def share_members(database, folder, objects, scratch):
    """Coalesce private local inputs with the verified files on the same volume."""
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        for member, pin in db.execute("SELECT member,hash FROM files WHERE snapshot=?", (folder.name,)):
            # Projection scratch files are regenerated on retry. Never give
            # that writer a hard link to a published object.
            if projected := location(member):
                member, pin = projected["path"], projected["source_pin"]
            source = file_under(folder, member)
            obj = objects / pin
            if not source.samefile(obj):
                link = scratch / "member"
                os.link(obj, link)
                link.replace(source)


def commit(work, library, profiles, catalog, config):
    pending = work / "pending"
    key = (pending / "id").read_text()
    if not HEX.fullmatch(key):
        raise ValueError("Invalid local capture ID")
    # Local IDs are receipt digests. They never denote restic snapshots.
    folder = work / "mount" / key
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / ROOT.name
    if (pending / ROOT.name).exists():
        (pending / ROOT.name).rename(destination)
    receipt = checked((destination / "capture.json").read_bytes(), key)
    if receipt["archive"] != REPO or receipt["schema"] != 2:
        raise ValueError("Invalid local capture")
    if receipt["mapping"] != mapping(config, profiles):
        raise ValueError("Restore the original profiles and reference to resume this capture")
    pointer = work / "local-capture.json"
    prior = json.loads(pointer.read_bytes())["capture"] if pointer.exists() else None
    if prior not in (key, receipt["parent"]):
        raise ValueError("Pending capture belongs to a different checkpoint")
    with capture_scratch(work) as tmp:
        candidate = tmp / "candidate.db"
        clone(work / "locations.db", candidate)
        gaps = register_sources(work, destination, ROOT, receipt, key, key, receipt["stamp"],
                                profiles, catalog, proof="local", database=candidate)
        # Keep new paths invisible to listing until every version is readable.
        result = publish(library, candidate, work / "mount", reuse=True)
        share_members(candidate, folder, library / "objects", tmp)
        clone(candidate, work / "locations.db")
        evidence = dict(capture=key, stamp=receipt["stamp"], unclassified=gaps,
                        sources=receipt["sources"])
        save(work / "local-capture.json", evidence)
        pending.rename(tmp / "done")
        return dict(evidence, publication=result)


def verify_checkpoint(work, library, *, scrub=False):
    key = json.loads((work / "local-capture.json").read_bytes())["capture"]
    if not HEX.fullmatch(key):
        raise ValueError("Invalid capture pointer")
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        if check_history(library / "current", db) != db.execute("SELECT count(*) FROM files").fetchone()[0]:
            raise ValueError("The published generation does not match the locator")
        receipts = dict(db.execute("SELECT snapshot,manifest FROM attestations WHERE proof='local'"))
        current = key
        raw = unmapped = 0
        while current:
            if receipts.pop(current, None) != current:
                raise ValueError("Capture is absent from this locator")
            folder = work / "mount" / current / ROOT.name
            receipt = checked((folder / "capture.json").read_bytes(), current)
            mapped = set(db.execute("SELECT member,hash FROM files WHERE snapshot=?", (current,)))
            for name, desc in receipt["sources"].items():
                source = folder / name
                manifest = checked((source / "manifest.json").read_bytes(), desc["sha256"])
                for entry in manifest["files"]:
                    member = file_under(source, "/" + entry["path"])
                    if member.stat().st_size != entry["bytes"] or (scrub and file_digest(member) != entry["sha256"]):
                        raise ValueError("Original capture member differs from its source manifest")
                    raw += 1
                    if (str(ROOT / name / entry["path"]), entry["sha256"]) not in mapped:
                        unmapped += 1
            current = receipt.get("parent")
        if receipts:
            raise ValueError("Capture pointer omits retained local receipts")
    return key, dict(local_original_inputs=raw, local_unmapped_inputs=unmapped)


def scrub_objects(library):
    pins = set()
    heads = set()
    generation = (library / "current").resolve(strict=True)
    with (generation / "manifest.jsonl").open() as stream:
        for line in stream:
            row = json.loads(line)
            path, pin = row["path"], row["hash"]
            folder = generation / "agent-sessions"
            if path in heads and not file_under(folder, path).samefile(library / "objects" / pin):
                folder = generation / "history" / pin
            if not file_under(folder, path).samefile(library / "objects" / pin):
                raise ValueError("Published member differs from the object store")
            heads.add(path)
            pins.add(pin)
            if projection := location(row["member"]):
                original = projection["source_pin"]
                if not file_under(generation / "sources" / original, "/history.jsonl").samefile(
                        library / "objects" / original):
                    raise ValueError("Missing original prompt aggregate")
                pins.add(original)
    for pin in pins:
        if file_digest(file_under(library / "objects", "/" + pin)) != pin:
            raise ValueError("Archive object failed independent scrub")
    return len(pins)


def preflight(work, config, key):
    """Verify handoff inputs without creating a backup or changing protection state."""
    from search_checkpoint import generation
    require_populated_index(work)
    indexed = json.loads((work / "local-index.json").read_bytes())
    if indexed["capture"] != key:
        raise ValueError("Index is behind the selected capture")
    receipt = checked((work / "mount" / key / ROOT.name / "capture.json").read_bytes(), key)
    profiles = json.loads((work / "profiles.json").read_bytes())
    checked((work / "reference.json").read_bytes(), config["reference_sha256"])
    if receipt.get("mapping") != mapping(config, profiles):
        raise ValueError("Missing or stale recovery configuration")
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Locator integrity check failed")
        db.row_factory = sqlite3.Row
        wanted = {(r["path"], r["hash"], r["bytes"]) for r in search_members(observations(db))}
        actual = {tuple(r) for r in db.execute("SELECT path,hash,bytes FROM search_files")}
        if wanted != actual:
            raise ValueError("Indexed pins do not match this capture")
    return dict(index_generation=generation(work), indexed_files=len(actual), backup_performed=False)


def refresh(work, library, config, key):
    """Publish before maintenance, so a deferred fold never delays visibility."""
    reserve = config.get("minimum_free_bytes", 0)
    require_space(work, reserve)
    counts = publish_latest(work / "locations.db", work / "config", work / "mount",
                            objects=library / "objects", segmented=config.get("index_segments", True),
                            flush_mb=config.get("segment_flush_mb"))
    result = dict(capture=key, stamp=datetime.now(UTC).isoformat(), publication=counts)
    pointer = work / "local-index.json"
    if index_maintenance.trigger(counts):
        result["maintenance"] = dict(state="running")
        save(pointer, result)
        try:
            report = index_maintenance.maintain(work, counts, reserve)
        except Exception as exc:
            result["maintenance"] = dict(state="failed", error=type(exc).__name__)
            save(pointer, result)
            raise
        result["maintenance"] = report
        if report["state"] == "completed":
            counts.update(segments=report.get("remaining_segments", 0), hidden_base_locations=0,
                          purged_locations=report["purged_locations"])
    else:
        result["maintenance"] = dict(state="idle")
    save(pointer, result)
    return result


def run(config, op):
    work = Path(config["work"]).resolve(strict=True)
    library = Path(config["library"]).resolve()
    if work.stat().st_dev != library.stat().st_dev:
        raise ValueError("Keep local captures and archive objects on the same filesystem")
    with (work / "locations.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if op in ("daily", "index", "capture"):
            cleanup_capture(work)
            index_maintenance.cleanup(work / "config")
        if op in ("index", "scrub", "preflight"):
            if (work / "pending").exists():
                raise ValueError("Finish publishing the pending local capture first")
            key, raw = verify_checkpoint(work, library, scrub=op != "index")
            if op != "index":
                result = dict(capture=key, **raw)
                if op == "preflight":
                    result.update(preflight(work, config, key))
                result["verified_objects"] = scrub_objects(library)
                return result
            require_populated_index(work)
            return refresh(work, library, config, key)
        attempt = work / "daily-in-progress.json"
        if op == "daily":
            # An exporter can fail before pending/ exists. Persist the attempt
            # under the writer lock so process death is visible to the monitor.
            save(attempt, dict(started=datetime.now(UTC).isoformat()))
        require_space(work, config.get("minimum_free_bytes", 0))
        profiles = json.loads((work / "profiles.json").read_bytes())
        catalog = checked((work / "reference.json").read_bytes(), config["reference_sha256"])
        if (work / "pending").exists():
            print("Resuming previously verified inputs", flush=True)
            replay = commit(work, library, profiles, catalog, config)
            if op == "capture":
                return replay
            # The daily job must also collect changes since the interruption.
            # Keep the same writer lock and use the replayed receipt as parent.
        if (work / "local-capture.json").exists():
            verify_checkpoint(work, library)
        collect(work, config, profiles)
        result = commit(work, library, profiles, catalog, config)
        if op == "daily":
            attempt.unlink()
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("op", choices=("capture", "daily", "index", "scrub", "preflight"))
    args = parser.parse_args()
    os.umask(0o027)
    try:
        print(json.dumps(run(json.loads(args.config.read_bytes()), args.op)))
    except Exception as error:
        detail = type(error).__name__
        # A code location distinguishes validation failures without
        # logging private exception messages, paths or command arguments.
        source = Path(__file__).resolve().parent
        for frame in reversed(traceback.extract_tb(error.__traceback__)):
            module = Path(frame.filename)
            if module.parent in (source, source / "exporters"):
                detail += f", {module.name}:{frame.lineno} in {frame.name}"
                break
        if isinstance(error, subprocess.CalledProcessError):
            detail += f", child exit {error.returncode}"
        elif isinstance(error, OSError):
            detail += f", errno {error.errno}"
        sys.exit(f"Archive {args.op} failed ({detail})")
