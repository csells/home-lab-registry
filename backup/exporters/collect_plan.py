#!/usr/bin/env python3
"""Prepare a complete verified session capture for one Backrest run."""

import argparse
from contextlib import contextmanager, redirect_stdout, ExitStack
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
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
            if "additive_predecessor" in source:
                raise ValueError("Additive migration requires the verified checkpoint")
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
        same = saved and saved["scope"] == source["scope"] and saved["kind"] == source["kind"]
        if not same and "additive_predecessor" in source:
            # Preserve comparison hashes for unchanged files only on a reviewed
            # expansion of the same native source. Never silently cold-start.
            predecessor = source["additive_predecessor"]
            if (not saved or saved["kind"] != "native" or source["kind"] != "native"
                    or not predecessor["scope"] or saved["scope"] != predecessor["scope"]
                    or saved["sha256"] != predecessor["sha256"]):
                raise ValueError("Additive migration differs from the pinned source manifest")
        if same or "additive_predecessor" in source:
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


def scratch_bytes(directory):
    manifest = json.loads((directory / "manifest.json").read_bytes())
    sizes = {f["path"]: f["bytes"] for f in manifest["files"]}
    return max((sum(sizes.get(db + suffix, 0) for suffix in ("-wal", "-journal"))
                + (sizes[db] if db + "-journal" in sizes else 0)
                for db in manifest.get("sqlite_databases", [])), default=0)


def start_attempt(staging):
    validate_staging(staging)
    (staging / "active-attempt").write_text("working")
    for directory in staging.iterdir():
        if re.fullmatch(r"\.archive-(incoming|readback)-[a-z0-9_]{8}", directory.name):
            if directory.is_symlink() or not directory.is_dir() or directory.stat().st_mode & 0o077:
                raise ValueError("Unexpected archive scratch ownership")
            shutil.rmtree(directory)


def reserve_bytes(config):
    reserve = config.get("minimum_free_bytes", 1024**3)
    if type(reserve) is not int or reserve <= 0:
        raise ValueError("A positive free-space reserve is required")
    return reserve


def commit(config: dict, staging: Path, snapshot: str) -> None:
    receipt_path = staging / "current" / "capture.json"
    with (staging / "prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        start_attempt(staging)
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
        reserve = reserve_bytes(config)
        if reserve:
            # Budget the entire restore even if a session delta will be smaller.
            required = sum(p.stat().st_size for p in receipt_path.parent.rglob("*") if p.is_file())
            extra = max(scratch_bytes(receipt_path.parent / name) for name in capture["sources"])
            session_files.require_space(staging, reserve, required + extra)
        with tempfile.TemporaryDirectory(prefix=".archive-readback-", dir=staging) as directory:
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
                    session_files.verify(folder, scratch=Path(directory), reserve=reserve)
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
                (staging / "active-attempt").unlink(missing_ok=True)
                fd = os.open(staging, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                path.unlink(missing_ok=True)
    print(f"Committed successful session snapshot {snapshot[:12]}", file=sys.stderr, flush=True)


def validate_staging(staging: Path) -> None:
    if (staging.is_symlink() or staging.stat().st_mode & 0o077
            or (staging / ".session-capture-staging").read_bytes() != b"session-capture-v1\n"):
        raise ValueError("Use a private session staging directory")


def mark_failed(staging: Path) -> None:
    validate_staging(staging)
    (staging / "failed-attempt").touch()
    (staging / "active-attempt").unlink(missing_ok=True)


def check(config: dict, staging: Path, max_age_hours: int, *, coverage_state=None, seeds=()) -> None:
    # The producer and readback hold the exclusive lock. Backrest runs
    # between hooks without the lock, so only that handoff gets a grace period.
    in_progress = False
    with (staging / "prepare.lock").open("r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            in_progress = True
        else:
            active = staging / "active-attempt"
            if active.exists():
                in_progress = (active.read_text() == "upload" and
                               0 <= time.time() - active.stat().st_mtime < config.get("upload_grace_seconds", 3600))
                if not in_progress:
                    raise RuntimeError("Archive attempt failed or was interrupted")
            if not in_progress and (staging / "failed-attempt").exists():
                raise RuntimeError("The latest archive attempt failed before committing a verified snapshot")
    # Read the atomic pointer once. An ongoing attempt proves nothing about
    # the age, scope or coverage of the last independently verified snapshot.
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
    import daily_coverage
    exclusions = daily_coverage.policy(config)
    history = (daily_coverage.History(config, receipt_path.parent, snapshot, coverage_state, seeds, in_progress=in_progress)
               if coverage_state else None)
    retained = excluded = 0
    complete = True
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
            complete = False
            problems.append(f"{name} has no capture for its current scope")
            continue
        payload = snapshot_file(config, snapshot, receipt_path.parent / name / "manifest.json")
        if checksum(payload) != archived["sha256"]:
            raise RuntimeError("Manifest differs from the capture receipt")
        manifest = json.loads(payload)
        effective, report, removed, protected = daily_coverage.reconcile(source, manifest, exclusions, history)
        excluded += removed
        retained += protected
        problems.extend(session_files.coverage_problems(effective, report))
    if history:
        if daily_coverage.policy(config) != exclusions:
            raise ValueError("Exclusion policy changed during check")
        issues = [p if isinstance(p, session_files.Problem) else session_files.Problem(p) for p in problems]
        result = daily_coverage.summary(issues, retained, excluded, in_progress)
        if complete:
            history.commit(result)
        print(json.dumps(result))
        return
    if problems:
        marks = sorted({mark for p in problems for mark in
                        (p if isinstance(p, session_files.Problem) else session_files.Problem(p)).marks})
        raise RuntimeError(" ".join([", ".join(problems), *("#" + mark for mark in marks)]))
    if in_progress:
        print("Archive attempt in progress")
        return
    print(f"Verified freshness for {len(config['sources'])} sources ({age:.1f} hours old)")


def legacy_export_reason(data):
    """Older fixed SSH exporters report a single class line and exit 1."""
    for prefix in (b"Session file export failed: ", b"Historical BB export failed: "):
        if data.startswith(prefix):
            for reason, classes in session_files.EXPORT_ERRORS.values():
                for cls in classes if isinstance(classes, tuple) else (classes,):
                    if data == prefix + cls.__name__.encode("ascii") + b"\n":
                        return reason
            if data == prefix + b"OperationalError\n":
                return "sqlite"
    return "unknown"


@contextmanager
def capture_stream(argv, incoming, checkpoint, reserve, name, timeout=3600, *, typed_status=False,
                   witness=None, diagnostic=None):
    """Read directly into the unpublished generation. Bound even a stalled pipe."""
    with tempfile.TemporaryFile(dir=incoming) as previous, selectors.DefaultSelector() as ready, ExitStack() as stack:
        if checkpoint is not None:
            session_files.require_space(incoming, reserve, len(checkpoint))
            previous.write(checkpoint)
            previous.seek(0)
        deadline = time.monotonic() + timeout
        options = {}
        if witness is not None:
            # Local producer only. An SSH command cannot inherit this socket.
            import socket
            sender, receiver = socket.socketpair()
            stack.enter_context(sender)
            stack.enter_context(receiver)
            options["pass_fds"] = (sender.fileno(),)
            argv = [*argv, "--witness-fd", str(sender.fileno())]
        # Never surface the producer command, its diagnostics or private paths.
        # The legacy fallback is only for the relay. Drain both pipes under
        # the same deadline. Never retain a transcript, even on exceptions.
        classify = typed_status and diagnostic is not None and witness is None
        with subprocess.Popen(argv, stdin=previous, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE if classify else subprocess.DEVNULL,
                              env=dict(os.environ, SESSION_EXPORT_STATUS="1") if typed_status else None,
                              start_new_session=True, **options) as process:
            class Reader:
                total = last_data = 0
                diagnostic_line = b""

                def read(self, size):
                    if size == 0:
                        return b""
                    while ready.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not (events := ready.select(remaining)):
                            raise subprocess.TimeoutExpired([name], timeout)
                        for key, _ in events:
                            stream = key.fileobj
                            if stream is process.stderr:
                                data = stream.read1(65536)
                                if not data:
                                    ready.unregister(stream)
                                elif self.diagnostic_line is not None:
                                    self.diagnostic_line = (self.diagnostic_line + data
                                        if len(self.diagnostic_line) + len(data) <= 96 else None)
                                continue
                            block = stream.read1(size)
                            if not block:
                                ready.unregister(stream)
                                continue
                            if data := block.rstrip(b"\0"):
                                self.last_data = self.total + len(data)
                            self.total += len(block)
                            return block
                    return b""

            try:
                if witness is not None:
                    sender.close()
                    ready.register(receiver, selectors.EVENT_READ)
                    ready.register(process.stdout, selectors.EVENT_READ)
                    events = ready.select(max(0, deadline - time.monotonic()))
                    if not events:
                        raise subprocess.TimeoutExpired([name], timeout)
                    if any(event.fileobj is process.stdout for event, _ in events):
                        raise ValueError("Producer returned data before independent custody")
                    ready.unregister(receiver)
                    ready.unregister(process.stdout)
                    if not witness(receiver):
                        raise ValueError("Independent custody failed")
                ready.register(process.stdout, selectors.EVENT_READ)
                if classify:
                    ready.register(process.stderr, selectors.EVENT_READ)
                reader = Reader()
                try:
                    yield reader
                except tarfile.TarError:
                    # An early SSH/export failure can look like malformed tar.
                    # Never forward its command line or stderr.
                    try:
                        status = process.wait(timeout=max(0, min(1, deadline - time.monotonic())))
                    except subprocess.TimeoutExpired:
                        status = None
                    if status:
                        raise subprocess.CalledProcessError(status, [name]) from None
                    raise
                # tarfile may stop before padding and the producer's final exit.
                while reader.read(1024 * 1024):
                    pass
                try:
                    status = process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    raise subprocess.TimeoutExpired([name], timeout) from None
                if status:
                    if classify and status == 1:
                        diagnostic["reason"] = legacy_export_reason(reader.diagnostic_line or b"")
                    raise subprocess.CalledProcessError(status, [name])
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        # macOS reports a group whose leader just exited this way.
                        pass


def verify_delta(manifest, previous, kind):
    """Every newly claimed revision must have bytes in this transfer."""
    if not ({"mac_conversations", "codex_fingerprints", "session_members"} & manifest.get("coverage", {}).keys()
            or "event_ledgers" in manifest):
        return
    baseline = json.loads(previous) if previous else {}
    if kind == "bb" and "member_pins" in manifest:
        delivered = {entry["path"]: entry["sha256"] for entry in manifest["files"]}
        for thread, pins in manifest["member_pins"].items():
            old = baseline.get("member_pins", {}).get(thread, {})
            if manifest["sparse"] and old.keys() - pins.keys():
                raise ValueError("Sparse BB export dropped a prior member")
            for leaf, digest in pins.items():
                if delivered.get(f"{thread}/{leaf}", old.get(leaf)) != digest:
                    raise ValueError("BB member changed without a payload")
            if (f"{thread}/events.json" not in delivered and
                    manifest["event_ledgers"][thread] != baseline.get("event_ledgers", {}).get(thread)):
                raise ValueError("BB event ledger changed without a payload")
        return
    prior = baseline.get("revisions", {})
    files = {entry["path"] for entry in manifest["files"]}
    for key, digest in manifest["revisions"].items():
        path = f"{key}/events.json" if kind == "bb" else key
        if prior.get(key) != digest and path not in files:
            raise ValueError("Changed conversation revision lacks a payload")


def collect_one(source: dict, incoming: Path, checkpoint: bytes | None, *, reserve=0,
                objects=None, transport=capture_stream, inspect_manifest=None) -> dict:
    name, kind, argv = (source[key] for key in ("id", "kind", "command"))
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("Invalid configured backup source ID")
    if kind not in {"bb", "native"} or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("Invalid configured backup source")
    destination = incoming / name
    session_files.require_space(incoming, reserve)
    destination.mkdir()
    previous = (checkpoint or b'{"schema":1,"revisions":{}}') if source.get("incremental") else None
    request = previous
    offers = None
    if source.get("bb_suffixes"):
        if kind != "bb" or not previous or objects is None:
            raise ValueError("BB suffixes require a local object library and incremental BB exporter")
        baseline = json.loads(previous)
        offers = bb_history.prefix_offer(baseline, objects)
        request = json.dumps(dict(baseline, accept_prefix=offers, accept_event_blocks=True),
                             separators=(",", ":")).encode()
    delta = source.get("session_delta", False)
    if delta:
        import session_delta
        if kind != "native" or not previous:
            raise ValueError("Session delta requires an incremental native producer")
        base = json.loads(previous)
        if objects is not None and base.get("coverage", {}).get("session_members"):
            base["accept_log_prefix"] = session_delta.offer_logs(base, objects)
        request = gzip.compress(json.dumps(dict(base, accept_session_delta=True),
                                           separators=(",", ":")).encode(), compresslevel=3, mtime=0)
    with transport(argv, incoming, request, reserve, name) as stream:
        with tarfile.open(fileobj=stream, mode="r|", bufsize=128 * 1024) as archive:
            seen = set()
            for entry in archive:
                relative = Path(entry.name)
                if (
                    not relative.parts or relative.is_absolute()
                    or ".." in relative.parts
                    or relative in seen
                    or not (entry.isfile() or entry.isdir())
                ):
                    raise ValueError(f"Invalid archive entry in capture from {name}")
                seen.add(relative)
                session_files.require_space(incoming, reserve, entry.size)
                archive.extract(entry, destination, filter="data", set_attrs=False)
    # All three producers emit plain tar. tarfile accepts an EOF without
    # the two end blocks and would otherwise ignore concatenated data.
    if stream.total % 512 or stream.total < archive.offset + 1024 or stream.last_data > archive.offset:
        raise ValueError("Incomplete or trailing archive data")
    path = destination / "manifest.json"
    transmitted = path.read_bytes()
    if inspect_manifest is not None:
        # Inspect the exact wire document before delta reconstruction rewrites it.
        inspect_manifest(transmitted)
    manifest = json.loads(transmitted)
    del transmitted
    skipped = 0
    reused_blocks = 0
    if offers is not None:
        import bb_blocks
        if "bb_suffixes" not in manifest:
            raise ValueError("Missing BB append proof")
        if "event_blocks" in manifest:
            raise ValueError("Only the receiver can issue BB event hints")
        reused_blocks = bb_blocks.restore(destination, manifest, baseline, objects, offers, reserve)
        skipped = bb_history.restore_suffixes(destination, manifest, baseline, objects, offers, reserve)
        path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n")
    elif "bb_suffixes" in manifest or "bb_splices" in manifest:
        raise ValueError("Unrequested BB append proof")
    reads = None
    if delta:
        if "session_delta" not in manifest:
            raise ValueError("Expected a session export delta")
        reads = manifest["session_delta"].get("read_chars")
        if reads is not None and (type(reads) is not int or reads < 0):
            raise ValueError("Invalid producer read count")
        offsets = manifest["session_delta"].get("log_offsets", {})
        manifest = session_delta.decode(manifest, base)
        skipped = session_delta.restore_logs(destination, manifest, base, objects, offsets, reserve)
        path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n")
    elif "session_delta" in manifest:
        raise ValueError("Unrequested session export delta")
    with redirect_stdout(sys.stderr):
        if kind == "bb":
            bb_history.verify(destination)
        else:
            session_files.verify(destination, scratch=incoming, reserve=reserve)
    verify_delta(manifest, previous, kind)
    if offers is not None:
        manifest["event_blocks"] = bb_blocks.checkpoint(destination, manifest, baseline)
        path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n")
    return dict(read_chars=reads, transfer_bytes=stream.total, checkpoint_bytes=len(request or b""),
                payload_bytes=sum((destination / item["path"]).stat().st_size for item in manifest["files"])
                              - skipped - reused_blocks,
                **({"reused_block_bytes": reused_blocks} if offers is not None else {}),
                **({"reused_prefix_bytes": skipped} if offers is not None or delta else {}),
                files=len(manifest["files"]))


def prepare(config: dict, staging: Path) -> None:
    sources = config["sources"]
    if not sources or len({source["id"] for source in sources}) != len(sources):
        raise ValueError("Distinct, non-empty source inventory required")
    for source in sources:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", source["id"]):
            raise ValueError("Invalid configured backup source ID")
        if "additive_predecessor" in source and not source.get("incremental"):
            raise ValueError("Additive migration requires an incremental source")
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
        start_attempt(staging)
        current = staging / "current"
        previous = staging / "previous"
        for path in (current, previous):
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ValueError("Invalid session capture generation")
        # Recover the previous complete capture if the publisher was interrupted.
        if previous.exists() and not current.exists():
            previous.rename(current)
        layout = any(source.get("session_layout") for source in sources)
        exclusions = set()
        if "purge_policy" in config:
            if layout:
                raise ValueError("Thread purge requires raw receipt delivery")
            exclusions = set(json.loads(Path(config["purge_policy"]).read_bytes()))
            if any(not re.fullmatch("[0-9a-f]{64}", token) for token in exclusions):
                raise ValueError("Invalid purge policy")
        if layout and not config.get("restic_command"):
            raise ValueError("Session layout requires verified snapshot checkpoints")
        if (current / "session-catalog.json").exists() and not layout:
            raise ValueError("Refusing to discard the cumulative session tree")
        checkpoints = read_checkpoint(config, staging)
        # A crash after the second rename leaves two complete generations.
        # The verified copy is independently recoverable from the repository.
        # Keep the newer complete local tree, including cumulative observations.
        if previous.exists() and current.exists():
            if config.get("restic_command"):
                for generation in (previous, current):
                    receipt = json.loads((generation / "capture.json").read_bytes())
                    if receipt["archive"] != config["archive_id"] or receipt["schema"] != 1:
                        raise ValueError("Unexpected interrupted generation")
                if (current / "session-catalog.json").exists():
                    session_tree.verify(current, receipt["session_catalog_sha256"])
            shutil.rmtree(previous)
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
        with tempfile.TemporaryDirectory(prefix=".archive-incoming-", dir=staging) as directory:
            incoming = Path(directory)
            measurements = {}
            for i, source in enumerate(sources, 1):
                print(f"[{i}/{len(sources)}] collecting {source['id']}", file=sys.stderr, flush=True)
                started = datetime.now(timezone.utc).isoformat()
                measured = collect_one(source, incoming, checkpoints.get(source["id"]), reserve=reserve_bytes(config))
                if source.get("session_delta"):
                    measurements[source["id"]] = dict(measured, capture_started=started,
                                                       received=datetime.now(timezone.utc).isoformat())
                coverage = json.loads((incoming / source["id"] / "manifest.json").read_bytes()).get("coverage", {})
                if {"codex_inventory", "session_members", "session_export"} & coverage.keys():
                    import fleet_inventory
                    if not config.get("producer_inventory", {}).get("all_machines"):
                        raise ValueError("Session exports require all-machine discovery")
                    fleet_inventory.require_fleet(inventory, (s["id"] for s in sources))
                if exclusions:
                    import purge_filter
                    folder = incoming / source["id"]
                    if purge_filter.filter_source(folder, current / source["id"], source["kind"], exclusions):
                        with redirect_stdout(sys.stderr):
                            if source["kind"] == "bb":
                                bb_history.verify(folder)
                            else:
                                session_files.verify(folder, scratch=incoming, reserve=reserve_bytes(config))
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
                if any(source.get("session_delta") for source in sources):
                    receipt["transfer"] = measurements
                if inventory is not None:
                    receipt["producer_inventory"] = inventory
                if layout:
                    receipt["parent_session_catalog"] = prior.get("session_catalog_sha256")
                    receipt["session_catalog_sha256"] = session_tree.build(
                        incoming, current, sources, datetime.now(timezone.utc).date().isoformat(),
                        config.get("session_layout_seed"), config.get("expected_source_ids", ()), receipt.get("producer_inventory"))
                    receipt["session_coverage_sha256"] = session_tree.digest(incoming / "session-coverage.json")
                (incoming / "capture.json").write_text(json.dumps(receipt) + "\n")
            # Reject a generation that will not fit restore plus SQLite scratch
            # before displacing current. Credit only exclusively owned blocks.
            if config.get("restic_command"):
                freed = sum(info.st_blocks * 512 for path in current.rglob("*") if path.is_file()
                            and not path.is_symlink() and (info := path.stat()).st_nlink == 1)
                restore = sum(path.stat().st_size for path in incoming.rglob("*") if path.is_file())
                extra = max(scratch_bytes(incoming / source["id"]) for source in sources)
                session_files.require_space(staging, reserve_bytes(config), max(0, restore + extra - freed))
            if previous.exists():
                shutil.rmtree(previous)
            if current.exists():
                current.rename(previous)
            incoming.rename(current)
            if previous.exists():
                shutil.rmtree(previous)
            (staging / "active-attempt").write_text("upload")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--staging", type=Path, required=True)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--mark-failed", action="store_true", help="record an unsuccessful Backrest attempt")
    operation.add_argument("--commit", metavar="SNAPSHOT", help="acknowledge a successful Backrest snapshot")
    operation.add_argument("--check-max-age-hours", type=int, metavar="HOURS", help="check the archived capture freshness")
    parser.add_argument("--coverage-state", type=Path, help="save verified member pins and print a private JSON report")
    parser.add_argument("--coverage-seed", action="append", default=[], help="read back an earlier full snapshot by ID")
    args = parser.parse_args()
    if ((args.coverage_seed and not args.coverage_state)
            or (args.coverage_state and args.check_max_age_hours is None)):
        parser.error("Coverage history requires --check-max-age-hours and --coverage-state")
    os.umask(0o077)
    config = json.loads(args.config.read_bytes())
    staging = args.staging.absolute()
    if args.mark_failed:
        mark_failed(staging)
    elif args.check_max_age_hours is not None:
        if args.coverage_state:
            with args.coverage_state.with_name(args.coverage_state.name + ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                check(config, staging, args.check_max_age_hours, coverage_state=args.coverage_state,
                      seeds=args.coverage_seed)
        else:
            check(config, staging, args.check_max_age_hours)
    else:
        try:
            if args.commit:
                commit(config, staging, args.commit)
            else:
                prepare(config, staging)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error, tarfile.TarError, subprocess.SubprocessError):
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
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"Session plan failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
