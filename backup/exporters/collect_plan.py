#!/usr/bin/env python3
"""Prepare a complete verified session capture for one Backrest run."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

import bb_history
import session_files
import session_tree


def checksum(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def snapshot_file(config: dict, snapshot: str, file: Path) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{64}", snapshot):
        raise ValueError("Expected the full successful restic snapshot ID")
    result = subprocess.run(
        [*config["restic_command"], "dump", snapshot, str(file)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=600,
    )
    if result.returncode:
        raise RuntimeError("Unable to read the capture checkpoint from restic")
    return result.stdout


def read_checkpoint(config: dict, staging: Path) -> dict:
    pointer = staging / "committed-snapshot"
    if not config.get("restic_command"):
        return {}
    if not pointer.exists():
        checkpoints = {}
        for source in config["sources"]:
            seed = source.get("bootstrap")
            if seed is None:
                continue
            if not source.get("incremental") or seed["scope"] != source.get("scope"):
                raise ValueError("Bootstrap checkpoint does not match the configured source scope")
            manifest = Path(seed["manifest"])
            if not manifest.is_absolute() or ".." in manifest.parts or manifest.name != "manifest.json":
                raise ValueError("Expected an absolute archive path to a bootstrap manifest")
            content = snapshot_file(config, seed["snapshot"], manifest)
            if checksum(content) != seed["sha256"]:
                raise ValueError("Bootstrap manifest digest differs from the retained capture")
            checkpoints[source["id"]] = content
        return checkpoints
    snapshot = pointer.read_text().strip()
    archived = snapshot_file(config, snapshot, staging / "current" / "capture.json")
    receipt = json.loads(archived)
    if receipt["schema"] != 1 or receipt["archive"] != config["archive_id"]:
        raise ValueError("The checkpoint belongs to a different session archive")
    checkpoints = {}
    for source in config["sources"]:
        name = source["id"]
        if not source.get("incremental"):
            continue
        saved = receipt["sources"].get(name)
        if saved and saved["scope"] == source["scope"] and saved["kind"] == source["kind"]:
            payload = snapshot_file(config, snapshot, staging / "current" / name / "manifest.json")
            if checksum(payload) != saved["sha256"]:
                raise ValueError("The encrypted checkpoint manifest differs from its capture receipt")
            checkpoints[name] = payload
    print(f"Loaded durable session checkpoint {snapshot[:12]}", file=sys.stderr, flush=True)
    return checkpoints


VERIFIED_FILENAME = "archive-verified.json"
VERIFIED_CAPTURE_TAG = "archive-capture:"


def verification_tag(archive: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", archive):
        raise ValueError("Verification receipts require a simple archive ID")
    return f"archive-verified:{archive}"


def publish_verification(config: dict, snapshot: str, receipt: bytes) -> None:
    payload = json.dumps({"schema": 1, "snapshot": snapshot,
                          "capture_sha256": checksum(receipt)}).encode() + b"\n"
    subprocess.run(
        [*config["restic_command"], "backup", "--stdin", "--stdin-filename", VERIFIED_FILENAME,
         "--tag", verification_tag(config["archive_id"]), "--tag", VERIFIED_CAPTURE_TAG + snapshot],
        input=payload, check=True, timeout=600,
    )


def verify_session_delta(config, previous, snapshot, root, target, parent_pin, new_pin):
    """Verify changed contents against their hashes, relying on a previously verified restic tree."""
    restored = target / root.relative_to("/")
    catalog_path = root.parent / "session-catalog.json"
    old = snapshot_file(config, previous, catalog_path)
    new = (restored.parent / catalog_path.name).read_bytes()
    if checksum(old) != parent_pin or checksum(new) != new_pin:
        raise ValueError("Session delta catalog differs from its receipt")
    before = session_tree.catalog_files(json.loads(old), root)
    after = session_tree.catalog_files(json.loads(new), root)
    changes = subprocess.check_output([*config["restic_command"], "diff", "--json", previous, snapshot],
                                      stdin=subprocess.DEVNULL, timeout=3600)
    changed = set()
    for line in changes.splitlines():
        event = json.loads(line)
        if event["message_type"] == "change":
            path = Path(event["path"])
            if path.is_relative_to(root):
                changed.add(path)
    required = {path for path, value in after.items() if value != before.get(path)}
    if not required <= changed:
        raise ValueError("Expected session changes are absent from the stored snapshot")
    listing = subprocess.check_output([*config["restic_command"], "ls", "--json", "--recursive", snapshot, "--", str(root)],
                                      stdin=subprocess.DEVNULL, timeout=3600)
    listed = set()
    for line in listing.splitlines():
        item = json.loads(line)
        if item.get("struct_type") == "node" and item["type"] != "dir":
            if item["type"] != "file":
                raise ValueError("Unexpected special file in archive")
            listed.add(Path(item["path"]))
    if listed != set(after):
        raise ValueError("Session files in the stored snapshot differ from its catalog")
    touched = sorted(changed & listed)
    if touched:
        with tempfile.NamedTemporaryFile(mode="w", dir=restored.parent) as include:
            for path in touched:
                # Session components are quoted. Escape any pattern characters in the staging prefix.
                include.write("".join(("\\" + c) if c in "\\*?[]" else c for c in str(path)) + "\n")
            include.flush()
            # The target is the same temporary restore root used for the raw capture.
            subprocess.run([*config["restic_command"], "restore", snapshot, "--target", target,
                            "--include-file", include.name], stdin=subprocess.DEVNULL, check=True, timeout=3600)
        for path in touched:
            local = restored / path.relative_to(root)
            if local.is_symlink() or session_tree.digest(local) != after[path]:
                raise ValueError("Changed session content differs from its capture manifest")
    print(f"Read back {len(touched)} changed session files of {len(after)}", file=sys.stderr, flush=True)


def commit(config: dict, staging: Path, snapshot: str) -> None:
    receipt_path = staging / "current" / "capture.json"
    with (staging / "prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt = receipt_path.read_bytes()
        capture = json.loads(receipt)
        if capture["schema"] != 1 or capture["archive"] != config["archive_id"]:
            raise ValueError("Current capture belongs to a different session archive")
        if snapshot_file(config, snapshot, receipt_path) != receipt:
            raise ValueError("Successful snapshot contains a different capture generation")
        session_root = receipt_path.parent / "agent-sessions"
        previous_pointer = staging / "committed-snapshot"
        parent_pin = capture.get("parent_session_catalog")
        previous = previous_pointer.read_text().strip() if parent_pin and previous_pointer.exists() else None
        incremental = bool(config.get("verify_session_deltas", True) and previous and previous != snapshot)
        with tempfile.TemporaryDirectory(prefix="readback-", dir=staging) as directory:
            subprocess.run(
                [*config["restic_command"], "restore", snapshot, "--target", directory,
                 *(["--exclude", str(session_root)] if incremental else [])],
                stdin=subprocess.DEVNULL, check=True, timeout=3600,
            )
            restored = Path(directory) / receipt_path.parent.relative_to("/")
            if incremental:
                verify_session_delta(config, previous, snapshot, session_root, Path(directory),
                                     parent_pin, capture["session_catalog_sha256"])
            elif "session_catalog_sha256" in capture:
                session_tree.verify(restored, capture["session_catalog_sha256"])
            if "session_coverage_sha256" in capture and session_tree.digest(restored / "session-coverage.json") != capture["session_coverage_sha256"]:
                raise ValueError("Discovery coverage differs from capture receipt")
            for name, source in capture["sources"].items():
                folder = restored / name
                if checksum((folder / "manifest.json").read_bytes()) != source["sha256"]:
                    raise ValueError("Successful snapshot contains a different source manifest")
                if source["kind"] == "bb":
                    bb_history.verify(folder)
                else:
                    session_files.verify(folder, scratch=Path(directory))
            if config.get("publish_session_files") and "session_catalog_sha256" in capture:
                session_tree.verify(receipt_path.parent, capture["session_catalog_sha256"])
                session_tree.publish_verified(staging, snapshot, receipt_path.parent, capture["session_catalog_sha256"])
        if config.get("publish_verification"):
            publish_verification(config, snapshot, receipt)
        with tempfile.NamedTemporaryFile(mode="w", dir=staging, delete=False) as pointer:
            path = Path(pointer.name)
            try:
                pointer.write(snapshot + "\n")
                pointer.flush()
                os.fsync(pointer.fileno())
                path.replace(staging / "committed-snapshot")
                (staging / "failed-attempt").unlink(missing_ok=True)
                fd = os.open(staging, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                path.unlink(missing_ok=True)
    print(f"Committed successful session snapshot {snapshot[:12]}", file=sys.stderr, flush=True)


def mark_failed(staging: Path) -> None:
    if (staging.is_symlink() or staging.stat().st_mode & 0o077
            or (staging / ".session-capture-staging").read_bytes() != b"session-capture-v1\n"):
        raise ValueError("Use a private session staging directory")
    (staging / "failed-attempt").touch()


def check(config: dict, staging: Path, max_age_hours: int) -> None:
    if (staging / "failed-attempt").exists():
        raise RuntimeError("The latest archive attempt failed before committing a verified snapshot")
    if max_age_hours <= 0:
        raise ValueError("Maximum archive age must be positive")
    snapshot = (staging / "committed-snapshot").read_text().strip()
    receipt_path = staging / "current" / "capture.json"
    receipt = json.loads(snapshot_file(config, snapshot, receipt_path))
    if receipt["schema"] != 1 or receipt["archive"] != config["archive_id"]:
        raise ValueError("The checkpoint belongs to a different session archive")
    raw = subprocess.check_output([*config["restic_command"], "cat", "snapshot", snapshot],
                                  timeout=600)
    timestamp = datetime.fromisoformat(json.loads(raw)["time"])
    age = (datetime.now(timezone.utc) - timestamp).total_seconds() / 3600
    if not 0 <= age <= max_age_hours:
        raise RuntimeError(f"Last verified capture is outside the {max_age_hours}-hour freshness window")
    problems = []
    if "producer_inventory" in config:
        import fleet_inventory
        problems.extend(fleet_inventory.problems(fleet_inventory.discover(config["producer_inventory"]), receipt["sources"]))
    expected = set(config.get("expected_source_ids", ()))
    for name in sorted(expected - receipt["sources"].keys()):
        problems.append(f"{name} is missing from the independently expected source inventory")
    for source in config["sources"]:
        name = source["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError("Invalid configured backup source ID")
        archived = receipt["sources"].get(name)
        if not archived or (archived["kind"], archived["scope"]) != (source["kind"], source.get("scope")):
            problems.append(f"{name} has no capture for its current scope")
            continue
        payload = snapshot_file(config, snapshot, receipt_path.parent / name / "manifest.json")
        if checksum(payload) != archived["sha256"]:
            problems.append(f"{name} manifest differs from the capture receipt")
        else:
            manifest = json.loads(payload)
            coverage = manifest.get("coverage", {})
            if any(profile["status"] in ("inaccessible", "symlink") for profile in coverage.get("agent_profiles", [])):
                problems.append(f"{name} has inaccessible agent profiles")
            if any(not location["enrolled"] for location in coverage.get("gas_city_observe_paths", [])):
                problems.append(f"{name} has unenrolled Gas City transcript directories")
            if "enrolled_provider_ids" in source:
                if "server_provider_threads" not in coverage:
                    problems.append(f"{name} has no provider inventory")
                elif set(coverage["server_provider_threads"]) - set(source["enrolled_provider_ids"]):
                    problems.append(f"{name} has unenrolled providers")
            retention = coverage.get("native_retention")
            if retention is not None:
                if not retention["present"]:
                    problems.append(f"{name} native retention spool is missing")
                if retention["free_bytes"] < retention["minimum_free_bytes"]:
                    problems.append(f"{name} native retention spool is below its free-space threshold")
                gaps = sum(row["status"] != "continuous" for row in retention["journals"].values())
                if gaps:
                    problems.append(f"{name} has {gaps} native journals with unverified continuity")
                interrupted = sum((row["watermark"] or {}).get("unfinished_hooks", 0)
                                  for row in retention["journals"].values())
                incomplete = sum((row["watermark"] or {}).get("incomplete_observations", 0)
                                 for row in retention["journals"].values())
                if interrupted or incomplete:
                    problems.append(f"{name} has {interrupted} unfinished hooks and {incomplete} incomplete native observations")
            runs = coverage.get("worker_runs", {})
            partial = sum(run["status"] != "sealed" for run in runs.values())
            if partial:
                problems.append(f"{name} has {partial} incomplete worker journals")
            if manifest.get("deferred"):
                problems.append(f"{name} has deferred inputs")
            if manifest.get("missing_attachments"):
                problems.append(f"{name} has {manifest['missing_attachments']} missing attachments")
    if problems:
        raise RuntimeError(", ".join(problems))
    print(f"Verified freshness for {len(config['sources'])} sources ({age:.1f} hours old)")


def collect_one(source: dict, incoming: Path, checkpoint: bytes | None) -> None:
    name, kind, argv = (source[key] for key in ("id", "kind", "command"))
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("Invalid configured backup source ID")
    if kind not in {"bb", "native"} or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("Invalid configured backup source")
    destination = incoming / name
    destination.mkdir()
    with tempfile.TemporaryFile(dir=incoming) as stream:
        if source.get("incremental"):
            result = subprocess.run(argv, input=checkpoint or b'{"schema":1,"revisions":{}}',
                                    stdout=stream, timeout=3600)
        else:
            result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=stream, timeout=3600)
        if result.returncode:
            raise RuntimeError(f"Capture failed for {name} with exit {result.returncode}")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:*") as archive:
            seen = set()
            for entry in archive:
                relative = Path(entry.name)
                if (
                    relative.is_absolute()
                    or ".." in relative.parts
                    or relative in seen
                    or not (entry.isfile() or entry.isdir())
                ):
                    raise ValueError(f"Invalid archive entry in capture from {name}")
                seen.add(relative)
                archive.extract(entry, destination, filter="data")
    with redirect_stdout(sys.stderr):
        if kind == "bb":
            bb_history.verify(destination)
        else:
            session_files.verify(destination, scratch=incoming)


def prepare(config: dict, staging: Path) -> None:
    sources = config["sources"]
    if not sources or len({source["id"] for source in sources}) != len(sources):
        raise ValueError("Distinct, non-empty source inventory required")
    for source in sources:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", source["id"]):
            raise ValueError("Invalid configured backup source ID")
        if source.get("incremental") and (not config.get("restic_command") or not source.get("scope")):
            raise ValueError("Incremental sources require a stable scope and a restic checkpoint command")
    if config.get("restic_command") and not config.get("archive_id"):
        raise ValueError("Checkpointed archives require an archive ID")
    inventory = None
    if "producer_inventory" in config:
        import fleet_inventory
        inventory = fleet_inventory.discover(config["producer_inventory"])
        fleet_inventory.validate_sources(inventory, (source["id"] for source in sources))
    marker = staging / ".session-capture-staging"
    try:
        staging.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        if marker.is_symlink() or not marker.is_file() or marker.read_bytes() != b"session-capture-v1\n":
            raise ValueError("Refusing to reuse a directory owned by another workflow") from None
    else:
        marker.write_bytes(b"session-capture-v1\n")
    if staging.is_symlink() or staging.stat().st_mode & 0o077:
        raise ValueError("Use a private session staging directory")
    with (staging / "prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = staging / "current"
        previous = staging / "previous"
        for path in (current, previous):
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ValueError("Invalid session capture generation")
        # Recover the previous complete capture if the publisher was interrupted.
        if previous.exists() and not current.exists():
            previous.rename(current)
        layout = any(source.get("session_layout") for source in sources)
        if layout and not config.get("restic_command"):
            raise ValueError("Session layout requires verified snapshot checkpoints")
        if (current / "session-catalog.json").exists() and not layout:
            raise ValueError("Refusing to discard the cumulative session tree")
        checkpoints = read_checkpoint(config, staging)
        pointer = staging / "committed-snapshot"
        if layout and pointer.exists():
            prior = json.loads(snapshot_file(config, pointer.read_text().strip(), current / "capture.json"))
            if expected := prior.get("session_catalog_sha256"):
                # An uncommitted retry can contain additional observations. Only accept a
                # different local generation if it names this verified catalog as its base.
                local = json.loads((current / "capture.json").read_bytes())
                if local.get("session_catalog_sha256") != expected and local.get("parent_session_catalog") != expected:
                    raise ValueError("Recover the cumulative tree from the verified snapshot before capture")
                session_tree.verify(current, local["session_catalog_sha256"])
        else:
            prior = {}
        with tempfile.TemporaryDirectory(prefix="incoming-", dir=staging) as directory:
            incoming = Path(directory)
            for i, source in enumerate(sources, 1):
                print(f"[{i}/{len(sources)}] collecting {source['id']}", file=sys.stderr, flush=True)
                collect_one(source, incoming, checkpoints.get(source["id"]))
            if config.get("restic_command"):
                receipt = {
                    "schema": 1,
                    "archive": config["archive_id"],
                    "generation": uuid.uuid4().hex,
                    "sources": {
                        source["id"]: {
                            "kind": source["kind"],
                            "scope": source.get("scope"),
                            "sha256": checksum((incoming / source["id"] / "manifest.json").read_bytes()),
                        }
                        for source in sources
                    },
                }
                if inventory is not None:
                    receipt["producer_inventory"] = inventory
                if layout:
                    receipt["parent_session_catalog"] = prior.get("session_catalog_sha256")
                    receipt["session_catalog_sha256"] = session_tree.build(
                        incoming, current, sources, datetime.now(timezone.utc).date().isoformat(),
                        config.get("session_layout_seed"), config.get("expected_source_ids", ()), receipt.get("producer_inventory"))
                    receipt["session_coverage_sha256"] = session_tree.digest(incoming / "session-coverage.json")
                (incoming / "capture.json").write_text(json.dumps(receipt) + "\n")
            if previous.exists():
                shutil.rmtree(previous)
            if current.exists():
                current.rename(previous)
            incoming.rename(current)
            if previous.exists():
                shutil.rmtree(previous)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--staging", type=Path, required=True)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--mark-failed", action="store_true", help="record an unsuccessful Backrest attempt")
    operation.add_argument("--commit", metavar="SNAPSHOT", help="acknowledge a successful Backrest snapshot")
    operation.add_argument("--check-max-age-hours", type=int, metavar="HOURS", help="check the archived capture freshness")
    args = parser.parse_args()
    os.umask(0o077)
    config = json.loads(args.config.read_bytes())
    staging = args.staging.absolute()
    if args.mark_failed:
        mark_failed(staging)
    elif args.check_max_age_hours is not None:
        check(config, staging, args.check_max_age_hours)
    else:
        try:
            if args.commit:
                commit(config, staging, args.commit)
            else:
                prepare(config, staging)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, tarfile.TarError, subprocess.SubprocessError):
            if (staging / ".session-capture-staging").is_file():
                try:
                    mark_failed(staging)
                except (OSError, ValueError) as error:
                    print(f"Could not record the failed archive attempt: {error}", file=sys.stderr)
            raise
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"Session plan failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
