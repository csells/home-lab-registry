"""Read-only readiness check for a local archive. Run independently of the writer."""
import argparse
from datetime import datetime, UTC
import json
from pathlib import Path
import shutil
import sys

from archive_status import status
from exporters import fleet_inventory
from index_archive_receipts import checked, component


def deferred_inputs(work, key):
    """A later clean export alone cannot prove a changing file was captured."""
    chain = []
    while key:
        folder = work / "mount" / component(key) / "capture"
        receipt = checked((folder / "capture.json").read_bytes(), key)
        chain.append((folder, receipt["sources"]))
        key = receipt.get("parent")
    waiting = {}
    recovered = 0
    for folder, sources in reversed(chain):
        for name, entry in sources.items():
            identity = name, entry["kind"], entry["scope"]
            if not entry["deferred"] and identity not in waiting:
                continue
            path = folder / component(name) / "manifest.json"
            manifest = checked(path.read_bytes(), entry["sha256"])
            deferred = manifest.get("deferred", [])
            if len(deferred) != entry["deferred"]:
                raise ValueError("Deferred count differs from source manifest")
            pending = waiting.pop(identity, set())
            arrived = pending.intersection(item["path"] for item in manifest["files"])
            recovered += len(arrived)
            remaining = (pending - arrived).union(deferred)
            if remaining:
                waiting[identity] = remaining
    return dict(outstanding=sum(map(len, waiting.values())), recovered=recovered)


def check(config, *, now=None):
    work = Path(config["work"])
    report = status(work)
    problems = []
    now = now or datetime.now(UTC)
    free = shutil.disk_usage(work).free
    if free < config["minimum_free_bytes"]:
        problems.append("low disk space")
    capture = report["capture"] or {}
    deferred = deferred_inputs(work, capture.get("capture"))
    if deferred["outstanding"]:
        problems.append("unresolved deferred inputs")
    sources = capture.get("sources", {})
    expected = {s["id"]: s for s in config["sources"]}
    if not expected or set(sources) != set(expected) or set(config["expected_source_ids"]) != set(expected):
        problems.append("source coverage mismatch")
    inventory = fleet_inventory.discover(config["producer_inventory"])
    fleet_inventory.validate_sources(inventory, sources)
    problems.extend(fleet_inventory.problems(inventory, sources))
    for name in sources.keys() & expected.keys():
        if any(sources[name][k] != expected[name].get(k) for k in ("kind", "scope")):
            problems.append(f"{name} scope changed")
        if sources[name]["deferred"] or sources[name]["missing_attachments"]:
            problems.append(f"{name} incomplete")
    if report["pending"]:
        problems.append("unfinished publication")
    if not capture or not report["index"] or capture["capture"] != report["index"]["capture"]:
        problems.append("index behind capture")
    for name in ("capture", "backup", "verified_restore"):
        receipt = report[name]
        if not receipt:
            problems.append(f"{name} missing")
            continue
        # Running a job again against an old capture must not hide protection lag.
        stamp = datetime.fromisoformat(receipt["stamp"])
        observed = datetime.fromisoformat(receipt.get("capture_stamp", receipt["stamp"]))
        age = (now - observed).total_seconds()
        if not observed <= stamp <= now or age > config[f"max_{name}_age_seconds"]:
            problems.append(f"{name} outside freshness window")
    return dict(problems=problems, deferred=deferred, free_bytes=free, writer_busy=report["writer_busy"],
                captured_sources=len(sources), unclassified=capture.get("unclassified", {}),
                capture=capture.get("capture"), index=(report["index"] or {}).get("capture"),
                backup=report["backup"], verified_restore=report["verified_restore"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    result = check(json.loads(args.config.read_bytes()))
    print(json.dumps(result))
    sys.exit(bool(result["problems"]))
