"""Measure a native recorder spool against its last verified source manifest."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat


def inspect_journal(path, expected, floor):
    digest = hashlib.sha256()
    rows = size = 0
    matched = floor is None or floor["sha256"] == digest.hexdigest()
    valid = True
    open_hooks = set()
    incomplete = 0
    if path.resolve() != path:
        raise ValueError("Native retention journal traverses a symlink")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Expected a regular native journal")
        for line in stream:
            digest.update(line)
            size += len(line)
            rows += 1
            try:
                record = json.loads(line)
                if (not line.endswith(b"\n") or not isinstance(record, dict)
                        or not isinstance(record.get("hook"), dict) or not isinstance(record.get("observations"), dict)):
                    valid = False
                else:
                    phase = record.get("phase")
                    identity = record.get("hook_id")
                    if phase is not None:
                        if not isinstance(identity, str) or not identity:
                            valid = False
                        elif phase == "started" and identity not in open_hooks:
                            open_hooks.add(identity)
                        elif phase == "finished" and identity in open_hooks:
                            open_hooks.remove(identity)
                        else:
                            valid = False
                    incomplete += sum(value == "incomplete" for value in record["observations"].values())
            except (ValueError, UnicodeError, RecursionError):
                valid = False
            if not matched and (floor.get("bytes") in (None, size)):
                matched = floor["sha256"] == digest.hexdigest()
    current = {"records": rows, "bytes": size, "sha256": digest.hexdigest()}
    if open_hooks:
        current["unfinished_hooks"] = len(open_hooks)
    if incomplete:
        current["incomplete_observations"] = incomplete
    if current["sha256"] != expected:
        return "changed-during-read", floor
    if not valid:
        return "invalid-record", floor
    if not matched:
        return "verified-prefix-missing", floor
    return "continuous", current


def measure(root, output, directory, manifest, previous, prior_report, min_free):
    spool = root / directory
    if spool.resolve() != spool:
        raise ValueError("Native retention spool traverses a symlink")
    if type(min_free) is not int or min_free < 0:
        raise ValueError("Expected a nonnegative native spool free-space threshold")
    def is_journal(name):
        return Path(name).is_relative_to(directory) and Path(name).name == "hooks.jsonl"

    present = spool.is_dir()
    used = 0
    discovered = set()
    def fail(error):
        raise error
    for parent, _, files in os.walk(spool, onerror=fail) if present else ():
        for file in files:
            try:
                info = (Path(parent) / file).lstat()
            except FileNotFoundError:
                continue
            if file == "hooks.jsonl":
                discovered.add((Path(parent) / file).relative_to(root).as_posix())
            if stat.S_ISREG(info.st_mode):
                used += info.st_size

    prior = prior_report.get("journals", {})
    current = manifest["revisions"]
    deferred = set(manifest["deferred"])
    names = discovered | set(prior) | {k for k in previous.keys() | current.keys() | deferred if is_journal(k)}
    journals = {}
    for name in sorted(names):
        if not is_journal(name) or ".." in Path(name).parts:
            raise ValueError("Invalid previous journal path")
        floor = prior[name]["watermark"] if name in prior else (
            {"sha256": previous[name]} if name in previous else None)
        watermark = floor
        if name in deferred:
            status = "deferred"
        elif name not in current:
            status = "uncollected" if name in discovered else "missing"
        elif floor and floor.get("bytes") is not None and current[name] == floor["sha256"]:
            status = "continuous"
        else:
            staged = output / name
            try:
                status, watermark = inspect_journal(staged if staged.is_file() else root / name, current[name], floor)
            except FileNotFoundError:
                status = "changed-during-read"
        journals[name] = {"status": status, "previous_verified": floor, "watermark": watermark}
    free = shutil.disk_usage(spool if present else root).free
    return {"present": present, "spool_bytes": used, "free_bytes": free, "minimum_free_bytes": min_free,
            "journals": journals}
