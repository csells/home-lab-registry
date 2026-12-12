"""Qualify two real incremental fleet receipts against their sources and live inventory."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from archive_health import check
from index_archive_receipts import checked
from local_capture import bootstrap_checkpoint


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
    for receipt in (previous, current):
        if not receipt.get("producer_inventory"):
            raise ValueError("Missing producer inventory")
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
    args = parser.parse_args()
    qualify(json.loads(args.config.read_bytes()))
