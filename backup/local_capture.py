#!/usr/bin/env python3
"""Collect verified source deltas locally and advance Recoll in a separate operation."""
import argparse
from contextlib import closing
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from archive_index import HEX, REPO
from index_archive_receipts import checked, component, file_digest
from latest_search import publish_latest
from local_archive import file_under, publish
from prompt_history import location
from receive_search_receipt import register_sources, require_populated_index

# The existing standalone exporter scripts import their siblings by name.
sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
from collect_plan import collect_one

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
    pointer = work / "local-capture.json"
    prior = {}
    if pointer.exists():
        previous = json.loads(pointer.read_bytes())["capture"]
        if not HEX.fullmatch(previous):
            raise ValueError("Invalid local capture reference")
        base = work / "mount" / previous / ROOT.name
        prior = checked((base / "capture.json").read_bytes(), previous)["sources"]
        if prior.keys() - {s["id"] for s in sources}:
            raise ValueError("Source missing from the local capture configuration")
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        staged = Path(tmp) / "pending"
        incoming = staged / ROOT.name
        incoming.mkdir(parents=True)
        descriptions = {}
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
            print(f"Collecting {name}", flush=True)
            collect_one(source, incoming, checkpoint)
            manifest = incoming / name / "manifest.json"
            data = json.loads(manifest.read_bytes())
            descriptions[name] = dict(kind=source["kind"], scope=scope, sha256=file_digest(manifest),
                                      files=len(data["files"]), deferred=len(data.get("deferred", [])),
                                      missing_attachments=data.get("missing_attachments", 0))
        receipt = dict(archive=REPO, schema=1, sources=descriptions, stamp=datetime.now(UTC).isoformat())
        if inventory is not None:
            receipt["producer_inventory"] = inventory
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


def commit(work, library, profiles, catalog):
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
    if receipt["archive"] != REPO or receipt["schema"] != 1:
        raise ValueError("Invalid local capture")
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        candidate = Path(tmp) / "candidate.db"
        clone(work / "locations.db", candidate)
        gaps = register_sources(work, destination, ROOT, receipt, key, key, receipt["stamp"],
                                profiles, catalog, proof="local", database=candidate)
        # Keep new paths invisible to listing until every version is readable.
        result = publish(library, candidate, work / "mount")
        share_members(candidate, folder, library / "objects", Path(tmp))
        clone(candidate, work / "locations.db")
        evidence = dict(capture=key, stamp=receipt["stamp"], unclassified=gaps,
                        sources=receipt["sources"])
        save(work / "local-capture.json", evidence)
        pending.rename(Path(tmp) / "done")
        return dict(evidence, publication=result)


def run(config, op):
    work = Path(config["work"]).resolve(strict=True)
    library = Path(config["library"]).resolve()
    if work.stat().st_dev != library.stat().st_dev:
        raise ValueError("Keep local captures and archive objects on the same filesystem")
    with (work / "locations.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if op == "index":
            if (work / "pending").exists():
                raise ValueError("Finish publishing the pending local capture first")
            key = json.loads((work / "local-capture.json").read_bytes())["capture"]
            require_populated_index(work)
            counts = publish_latest(work / "locations.db", work / "config", work / "mount")
            result = dict(capture=key, stamp=datetime.now(UTC).isoformat(), publication=counts)
            save(work / "local-index.json", result)
            return result
        profiles = json.loads((work / "profiles.json").read_bytes())
        catalog = checked((work / "reference.json").read_bytes(), config["reference_sha256"])
        if not (work / "pending").exists():
            collect(work, config, profiles)
        else:
            print("Resuming previously verified inputs", flush=True)
        return commit(work, library, profiles, catalog)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("op", choices=("capture", "index"))
    args = parser.parse_args()
    os.umask(0o027)
    print(json.dumps(run(json.loads(args.config.read_bytes()), args.op)))
