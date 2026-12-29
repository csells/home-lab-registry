"""Qualify two real incremental fleet receipts against their sources and live inventory."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from archive_health import check
from exporters.session_files import COVERAGE_METRICS, capture, coverage_problems, relative_path
from index_archive_receipts import checked, component, file_digest
from local_archive import file_under
from local_capture import bootstrap_checkpoint


def profile_sample(work):
    key = json.loads((work / "local-capture.json").read_bytes())["capture"]
    while key:
        root = work / "mount" / component(key) / "capture"
        receipt = checked((root / "capture.json").read_bytes(), key)
        for name, source in receipt["sources"].items():
            if source["kind"] != "native":
                continue
            folder = root / component(name)
            manifest = checked((folder / "manifest.json").read_bytes(), source["sha256"])
            for item in sorted(manifest["files"], key=lambda r: r["bytes"]):
                path = relative_path(item["path"])
                if not (item["bytes"] and path.suffix == ".jsonl"
                        and path.parts[:2] in {(".codex", "sessions"), (".claude", "projects")}):
                    continue
                return file_under(folder, "/" + str(path)), path, item["sha256"], name
        key = receipt.get("parent")
    raise ValueError("No retained native profile available for the access drill")


def profile_drill(work):
    """Remove and restore read access only on a private copy of a real profile."""
    source, path, pin, name = profile_sample(work)
    agent = "codex" if path.parts[0] == ".codex" else "claude-code"
    rules = dict(agent_profiles=[dict(agent=agent, root=path.parts[0], files=["**/*.jsonl"])])
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as out:
        tmp = Path(directory).resolve()
        target = tmp / path
        target.parent.mkdir(parents=True)
        shutil.copyfile(source, target)
        if file_digest(target) != pin:
            raise ValueError("Profile input digest mismatch")
        profile = tmp / path.parts[0]
        try:
            profile.chmod(0)
            blocked = capture(tmp, Path(out), rules)
        finally:
            profile.chmod(0o700)
        if (blocked["deferred"] or blocked["files"] or
                coverage_problems(dict(id=name), blocked) != [f"{name} has inaccessible agent profiles"]):
            raise AssertionError("Expected a zero-deferral warning. Run as an unprivileged user")
        restored = capture(tmp, Path(out), rules)
        if coverage_problems(dict(id=name), restored) or restored["revisions"].get(str(path)) != pin:
            raise AssertionError("Profile failed to recover")


def qualify(config):
    work = Path(config["work"]).resolve(strict=True)
    health = check(config)
    unresolved = set(health["problems"]) - {"backup missing", "verified_restore missing"}
    if unresolved or health["writer_busy"]:
        raise ValueError("Fleet capture is incomplete or busy", sorted(unresolved))
    sources = {s["id"]: s for s in config["sources"]}
    key = health["capture"]
    current = checked((work / "mount" / key / "capture/capture.json").read_bytes(), key)
    parent = current["parent"]
    previous = checked((work / "mount" / parent / "capture/capture.json").read_bytes(), parent)
    if current.get("bootstrap") or set(previous["sources"]) != set(sources):
        raise ValueError("Need two consecutive fleet receipts after initial enrollment")
    from exporters import fleet_inventory
    policy = config["producer_inventory"]
    if not policy.get("all_machines"):
        raise ValueError("Fleet qualification requires all-machine discovery")
    observed = fleet_inventory.discover(policy)
    fleet_inventory.require_fleet(observed, sources)
    for receipt in (previous, current):
        if not receipt.get("producer_inventory"):
            raise ValueError("Missing producer inventory")
        fleet_inventory.require_fleet(receipt["producer_inventory"], receipt["sources"])
        def bindings(rows):
            return {k: (r["status"], sorted(r["sources"])) for k, r in rows.items()}
        if bindings(observed) != bindings(receipt["producer_inventory"]):
            raise ValueError("Producer inventory changed during fleet qualification")
        for name, source in sources.items():
            entry = receipt["sources"][name]
            if (entry["kind"], entry["scope"]) != (source["kind"], source["scope"]):
                raise ValueError("Source identity changed")
    if "bootstrap" in previous:
        for name in previous["bootstrap"]["sources"]:
            source = sources[name]
            bootstrap_checkpoint(work, config["bootstrap"], source)
            try:
                bootstrap_checkpoint(work, config["bootstrap"], dict(source, scope=None))
            except ValueError as exc:
                if "scope mismatch" not in str(exc):
                    raise
            else:
                raise AssertionError("Bootstrap accepted a changed scope")
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        for digest in (parent, key):
            if not db.execute("SELECT 1 FROM attestations WHERE snapshot=? AND manifest=? AND proof='local'",
                              (digest, digest)).fetchone():
                raise ValueError("Missing local attestation")
            for name in sources:
                entry = (current if digest == key else previous)["sources"][name]
                folder = work / "mount" / digest / "capture" / name
                manifest = checked((folder / "manifest.json").read_bytes(), entry["sha256"])
                if digest == key and not entry["deferred"]:
                    # Exercise a real omission without rewriting a source receipt.
                    absent = COVERAGE_METRICS - set(health["producer_metrics"][name])
                    strict = dict(sources[name], required_coverage=sorted(absent))
                    warnings = coverage_problems(strict, manifest)
                    for metric in absent:
                        if f"{name} has no {metric} coverage report" not in warnings:
                            raise AssertionError("Missing producer report was silently accepted")
                # Health requires every earlier deferral to have an explicit
                # later file under the same source identity and scope.
                if (entry["files"] != len(manifest["files"]) or entry["missing_attachments"]
                        or entry["deferred"] != len(manifest.get("deferred", []))
                        or (digest == key and entry["deferred"])):
                    raise ValueError("Incomplete source receipt")
    # Exercise alarm conditions against real observations without changing the VM.
    for field, value, expected in (
            ("minimum_free_bytes", health["free_bytes"] * 2, "low disk space"),
            ("max_capture_age_seconds", 0, "capture outside freshness window"),
            ("expected_source_ids", list(sources)[1:], "source coverage mismatch")):
        if expected not in check(dict(config, **{field: value}))["problems"]:
            raise AssertionError("Health check failed to detect " + expected)
    print(json.dumps(dict(files=[{k: v["files"] for k, v in receipt["sources"].items()}
                                 for receipt in (previous, current)], health=health)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--profile-drill", action="store_true", help="exercise profile permissions in scratch only")
    args = parser.parse_args()
    config = json.loads(args.config.read_bytes())
    if args.profile_drill:
        profile_drill(Path(config["work"]).resolve(strict=True))
        print("Verified profile access failure and recovery with zero deferrals")
    else:
        qualify(config)
