#!/usr/bin/env python3
"""Collect verified source deltas locally and advance Recoll in a separate operation."""
import argparse
from contextlib import closing
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from archive_index import HEX, REPO
from index_archive_receipts import checked, component, file_digest
from latest_search import observations, publish_latest, search_members
from local_archive import check_history, file_under, publish
from prompt_history import location
from receive_search_receipt import register_sources, require_populated_index

# The existing standalone exporter scripts import their siblings by name.
sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
from collect_plan import collect_one
from session_files import require_space

ROOT = Path("/capture")


def save(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        json.dump(value, out, sort_keys=True)
    Path(out.name).replace(path)


def clone(source, target):
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, closing(
        sqlite3.connect(target, timeout=60)
    ) as dst:
        src.backup(dst)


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
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        staged = Path(tmp) / "pending"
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
            collect_one(source, incoming, checkpoint, reserve=config.get("minimum_free_bytes", 0))
            manifest = incoming / name / "manifest.json"
            data = json.loads(manifest.read_bytes())
            descriptions[name] = dict(kind=source["kind"], scope=scope, sha256=file_digest(manifest),
                                      files=len(data["files"]), deferred=len(data.get("deferred", [])),
                                      missing_attachments=data.get("missing_attachments", 0))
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
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        candidate = Path(tmp) / "candidate.db"
        clone(work / "locations.db", candidate)
        gaps = register_sources(work, destination, ROOT, receipt, key, key, receipt["stamp"],
                                profiles, catalog, proof="local", database=candidate)
        # Keep new paths invisible to listing until every version is readable.
        result = publish(library, candidate, work / "mount", reuse=True)
        share_members(candidate, folder, library / "objects", Path(tmp))
        clone(candidate, work / "locations.db")
        evidence = dict(capture=key, stamp=receipt["stamp"], unclassified=gaps,
                        sources=receipt["sources"])
        save(work / "local-capture.json", evidence)
        pending.rename(Path(tmp) / "done")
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


def run(config, op):
    work = Path(config["work"]).resolve(strict=True)
    library = Path(config["library"]).resolve()
    if work.stat().st_dev != library.stat().st_dev:
        raise ValueError("Keep local captures and archive objects on the same filesystem")
    with (work / "locations.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
            require_space(work, config.get("minimum_free_bytes", 0))
            counts = publish_latest(work / "locations.db", work / "config", work / "mount",
                                    objects=library / "objects", segmented=config.get("index_segments"),
                                    flush_mb=config.get("segment_flush_mb"))
            result = dict(capture=key, stamp=datetime.now(UTC).isoformat(), publication=counts)
            save(work / "local-index.json", result)
            return result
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
    print(json.dumps(run(json.loads(args.config.read_bytes()), args.op)))
