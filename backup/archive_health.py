"""Read-only readiness check for a local archive. Run independently of the writer."""
import argparse
from datetime import datetime, UTC
import json
from pathlib import Path
import sys

from archive_coverage import coverage
from archive_status import status
from exporters import fleet_inventory, session_files
from index_archive_receipts import checked, component


def sealed_directory(directory, manifest):
    """A sealed run can span incremental exports, so use the cumulative pins."""
    run = manifest.get("coverage", {}).get("worker_runs", {}).get(Path(directory).name)
    if not run or run["status"] != "sealed":
        return False
    pins = manifest["revisions"]
    return (pins.get(directory + "/events.jsonl") == run["sha256"]
            and directory + "/launch.json" in pins and directory + "/exit.json" in pins)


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
            arrived.update(p for p in pending if sealed_directory(p, manifest))
            recovered += len(arrived)
            remaining = (pending - arrived).union(deferred)
            if remaining:
                waiting[identity] = remaining
    return dict(outstanding=sum(map(len, waiting.values())), recovered=recovered)


def enrollment_problems(source):
    name = source["id"]
    role = source.get("coverage_role")
    if not role and not source.get("required_coverage"):
        return [f"{name} has no producer reporting policy"]
    required = session_files.required_reports(source)
    if source["kind"] == "bb":
        providers = source.get("enrolled_provider_ids")
        if ("server_provider_threads" not in required or not isinstance(providers, list)
                or not providers or not all(isinstance(p, str) and p for p in providers)):
            return [f"{name} needs BB provider enrollment"]
    elif role == "bb":
        return [f"{name} has an incompatible producer role"]
    return []


def check(config, *, now=None, scheduled=False):
    work = Path(config["work"])
    report = status(work)
    problems = []
    now = now or datetime.now(UTC)
    space = fleet_inventory.archive_space(config)
    free = space["free_bytes"]["work"]
    if space["low"]:
        problems.append("low disk space")
    capture = report["capture"] or {}
    deferred = deferred_inputs(work, capture.get("capture"))
    if deferred["outstanding"]:
        problems.append("unresolved deferred inputs")
    sources = capture.get("sources", {})
    producer_metrics = {}
    expected = {s["id"]: s for s in config["sources"]}
    if scheduled:
        for source in expected.values():
            problems.extend(enrollment_problems(source))
    if not expected or set(sources) != set(expected) or set(config["expected_source_ids"]) != set(expected):
        problems.append("source coverage mismatch")
    inventory = fleet_inventory.discover(config["producer_inventory"])
    fleet_inventory.validate_sources(inventory, sources)
    problems.extend(fleet_inventory.problems(inventory, sources))
    for name in sources.keys() & expected.keys():
        if any(sources[name][k] != expected[name].get(k) for k in ("kind", "scope")):
            problems.append(f"{name} scope changed")
        folder = work / "mount" / component(capture["capture"]) / "capture" / component(name)
        manifest = checked((folder / "manifest.json").read_bytes(), sources[name]["sha256"])
        # These are typed reports. The other coverage keys can be private file names.
        producer_metrics[name] = sorted(k for k in session_files.COVERAGE_METRICS
                                        if manifest.get("coverage", {}).get(k) is not None)
        problems.extend(session_files.coverage_problems(expected[name], manifest))
        if (len(manifest.get("deferred", [])) != sources[name]["deferred"]
                or manifest.get("missing_attachments", 0) != sources[name]["missing_attachments"]):
            problems.append(f"{name} manifest and receipt disagree")
    if report["pending"]:
        problems.append("unfinished publication")
    if not report["writer_busy"] and (work / "daily-in-progress.json").exists():
        problems.append("daily capture failed or interrupted")
    if not capture or not report["index"] or capture["capture"] != report["index"]["capture"]:
        problems.append("index behind capture")
    maintenance = (report["index"] or {}).get("maintenance")
    if maintenance == "deferred":
        problems.append("index maintenance deferred for space")
    elif maintenance == "failed" or (maintenance == "running" and not report["writer_busy"]):
        problems.append("index maintenance failed or interrupted")
    streams = {}
    if report["index_matches_capture"]:
        streams = coverage(work, Path(config["library"]))
        for provider, counts in streams.items():
            if counts["missing_or_stale"]:
                problems.append(f"{provider} native streams missing or stale in search")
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
    return dict(problems=problems, marks=session_files.coverage_marks(problems), maintenance=maintenance, streams=streams, producer_metrics=producer_metrics,
                deferred=deferred, free_bytes=free, space=space, writer_busy=report["writer_busy"],
                captured_sources=len(sources), unclassified=capture.get("unclassified", {}),
                capture=capture.get("capture"), index=(report["index"] or {}).get("capture"),
                backup=report["backup"], verified_restore=report["verified_restore"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--scheduled", action="store_true", help="also require explicit producer enrollment")
    args = parser.parse_args()
    try:
        result = check(json.loads(args.config.read_bytes()), scheduled=args.scheduled)
    except Exception as error:
        sys.exit(f"Archive health failed ({type(error).__name__})")
    print(json.dumps(result))
    sys.exit(bool(result["problems"]))
