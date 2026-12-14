#!/usr/bin/env python3
"""Stream exact session files and coordinated SQLite file sets as a verified tar."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib


class Changed(RuntimeError):
    """The live store moved while we were reading it."""


@dataclass(frozen=True)
class FileState:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def from_stat(cls, info):
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Session inputs must be regular files")
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def relative_path(value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or not path.parts or path == Path("manifest.json"):
        raise ValueError("Expected a relative session path")
    return path


def states(root: Path, required: set[Path], optional: set[Path]) -> dict:
    result = {}
    for rel in sorted(required | optional):
        path = root / rel
        if path.resolve() != path:
            raise ValueError("Session inputs must not traverse symlinks")
        try:
            result[rel] = FileState.from_stat(path.lstat())
        except FileNotFoundError:
            if rel in required:
                raise
    return result


def read_exact(source: Path, expected: FileState, destination: Path | None = None) -> str:
    digest = hashlib.sha256()
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if FileState.from_stat(os.fstat(stream.fileno())) != expected:
            raise Changed("Source identity changed before reading")
        if destination is None:
            digest = hashlib.file_digest(stream, digest.copy)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as out:
                remaining = expected.size
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise Changed("Source was truncated during capture")
                    digest.update(chunk)
                    out.write(chunk)
                    remaining -= len(chunk)
        if FileState.from_stat(os.fstat(stream.fileno())) != expected:
            raise Changed("Source changed while being read")
    return digest.hexdigest()


def profile_matches(parent, parts, inaccessible):
    """Match a scoped glob without hiding unreadable subdirectories."""
    if not parts:
        yield parent
        return
    head, *tail = parts
    if head == "**":
        yield from profile_matches(parent, tail, inaccessible)
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                path = Path(entry.path)
                if head == "**":
                    if entry.is_dir(follow_symlinks=False):
                        yield from profile_matches(path, parts, inaccessible)
                    elif not tail:
                        yield path
                elif fnmatchcase(entry.name, head):
                    if not tail:
                        yield path
                    elif entry.is_dir(follow_symlinks=False):
                        yield from profile_matches(path, tail, inaccessible)
    except (FileNotFoundError, NotADirectoryError):
        return
    except PermissionError:
        inaccessible.add(parent)


def discover_profiles(root, profiles, files, databases):
    report = []
    for profile in profiles:
        pattern = relative_path(profile["root"])
        inaccessible = set()
        if any(c in str(pattern) for c in "*?["):
            directories = sorted(set(profile_matches(root, pattern.parts, inaccessible)))
        else:
            directories = [root / pattern]
        if not directories and not inaccessible:
            report.append({"agent": profile["agent"], "root": str(pattern), "status": "absent"})
        for directory in directories:
            item = {"agent": profile["agent"], "root": str(directory.relative_to(root))}
            report.append(item)
            try:
                if directory.resolve() != directory:
                    item["status"] = "symlink"
                    continue
                with os.scandir(directory) as children:
                    next(children, None)
                matched = set()
                for name, dest in (("files", files), ("databases", databases)):
                    for glob in profile.get(name, []):
                        for path in profile_matches(directory, relative_path(glob).parts, inaccessible):
                            if not path.is_symlink() and path.is_file():
                                relative = path.relative_to(root)
                                matched.add(relative)
                                dest.add(relative)
                item.update(status="readable" if matched else "no-matches", matched_paths=len(matched))
            except (FileNotFoundError, NotADirectoryError):
                item["status"] = "absent"
            except PermissionError:
                item["status"] = "inaccessible"
        report.extend({"agent": profile["agent"], "root": str(path.relative_to(root)),
                       "status": "inaccessible"} for path in sorted(inaccessible))
    return report


def discover(root: Path, rules: dict) -> tuple[set[Path], set[Path], dict]:
    for directory in rules.get("required_directories", []):
        path = root / relative_path(directory)
        if path.resolve() != path or not path.is_dir():
            raise ValueError(f"Required source directory is unavailable: {directory}")
        with os.scandir(path) as entries:
            next(entries, None)
    files = {relative_path(path) for path in rules.get("files", [])}
    databases = {relative_path(path) for path in rules.get("sqlite", [])}
    coverage = {}
    for key, paths in (("file_globs", files), ("sqlite_globs", databases)):
        for pattern in rules.get(key, []):
            relative_path(pattern)
            matches = {path.relative_to(root) for path in root.glob(pattern) if path.is_file()}
            paths.update(matches)
            coverage[pattern] = len(matches)
    if "agent_profiles" in rules:
        coverage["agent_profiles"] = discover_profiles(root, rules["agent_profiles"], files, databases)
    if "gas_city_configs" in rules:
        enrolled = {root / item["root"] for item in coverage.get("agent_profiles", [])
                    if item["status"] in ("readable", "no-matches")}
        observations = []
        for name in rules["gas_city_configs"]:
            config = root / relative_path(name)
            if config.resolve() != config:
                raise ValueError("Gas City configuration must not traverse symlinks")
            with config.open("rb") as stream:
                paths = tomllib.load(stream).get("daemon", {}).get("observe_paths", [])
            if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
                raise ValueError("Expected a list of Gas City transcript search paths")
            for path in sorted(set(paths)):
                location = root / path[2:] if path.startswith("~/") else Path(path)
                # A relative runtime path depends on the supervisor's working directory.
                # Only match an explicitly enrolled absolute directory.
                observations.append({"config": name, "path": path, "enrolled": location in enrolled})
        coverage["gas_city_observe_paths"] = observations
    return files | databases, databases, coverage


def capture_cloned_group(root: Path, output: Path, before: dict, previous: dict,
                         required: set[Path], optional: set[Path]) -> tuple[list[dict], dict]:
    # APFS clones reduce the time the live SQLite file set must stay unchanged.
    with tempfile.TemporaryDirectory(dir=output, prefix=".sqlite-clone-") as directory:
        scratch = Path(directory)
        for rel in before:
            clone = scratch / rel
            clone.parent.mkdir(parents=True, exist_ok=True)
            result = subprocess.run(["/bin/cp", "-cP", root / rel, clone], capture_output=True)
            if result.returncode:
                if before != states(root, required, optional):
                    raise Changed("SQLite file set changed while creating filesystem copies")
                raise OSError("Could not copy the SQLite file set")
        if before != states(root, required, optional):
            raise Changed("SQLite file set changed while creating filesystem copies")
        files = []
        revisions = {}
        for rel, state in before.items():
            clone = scratch / rel
            captured_state = FileState.from_stat(clone.lstat())
            if captured_state.size != state.size:
                raise Changed("Filesystem copy differs from the SQLite source size")
            checksum = read_exact(clone, captured_state)
            revisions[rel.as_posix()] = checksum
            files.append({"path": rel.as_posix(), "bytes": state.size, "sha256": checksum})
        if revisions == previous:
            return [], revisions
        for rel in before:
            (output / rel).parent.mkdir(parents=True, exist_ok=True)
            (scratch / rel).replace(output / rel)
        return files, revisions


def capture_group(root: Path, output: Path, required: set[Path], optional: set[Path], previous: dict,
                  clone: bool, *, force=False):
    previous = {rel.as_posix(): previous[rel.as_posix()] for rel in required | optional
                if rel.as_posix() in previous}
    for attempt in range(3):
        try:
            before = states(root, required, optional)
            if clone:
                files, revisions = capture_cloned_group(root, output, before, {} if force else previous,
                                                       required, optional)
                return files, revisions, False
            revisions = {rel.as_posix(): read_exact(root / rel, state) for rel, state in before.items()}
            changed = force or revisions != previous
            files = []
            for rel, state in before.items():
                checksum = read_exact(root / rel, state, output / rel if changed else None)
                if checksum != revisions[rel.as_posix()]:
                    raise Changed("The source hash changed during capture")
                if changed:
                    files.append({"path": rel.as_posix(), "bytes": state.size, "sha256": checksum})
            if before != states(root, required, optional):
                raise Changed("Source file set changed during verification")
            return files, revisions, False
        except (Changed, FileNotFoundError):
            for rel in required | optional:
                (output / rel).unlink(missing_ok=True)
            if attempt < 2:
                time.sleep(0.2)
    return [], previous, True


@contextmanager
def sqlite_source_copy(source: Path, scratch: Path | None = None):
    """Copy a stable SQLite file set without opening the source with SQLite."""
    with tempfile.TemporaryDirectory(dir=scratch, prefix="sqlite-source-") as directory:
        output = Path(directory)
        database = Path(source.name)
        journals = {Path(source.name + suffix) for suffix in ("-wal", "-journal")}
        _, _, deferred = capture_group(
            source.parent, output, {database}, journals, {}, sys.platform == "darwin",
        )
        if deferred:
            raise Changed("SQLite source changed while copying its database and journal")
        yield output / database


def capture(root: Path, output: Path, rules: dict, previous: dict | None = None, *,
            prior_retention=None, retry=()) -> dict:
    required, databases, coverage = discover(root, rules)
    projection = rules.get("codex_projection_database")
    projection = relative_path(projection) if projection is not None else None
    if projection is not None:
        if projection.parts[0] == "codex-projection":
            raise ValueError("Codex input conflicts with the generated conversation directory")
        required.add(projection)
        databases.add(projection)
    previous = previous or {}
    prior_projection = {file: digest for file, digest in previous.items()
                        if Path(file).is_relative_to("codex-projection")}
    goose = {relative_path(path) for path in rules.get("goose_databases", [])}
    if len({path.parent for path in goose}) != len(goose):
        raise ValueError("Goose databases must have distinct session directories")
    for db in goose:
        required.difference_update({db, *(Path(f"{db}{suffix}") for suffix in ("-wal", "-shm", "-journal"))})
    if projection in goose:
        raise ValueError("A database cannot be exported by both Goose and Codex")
    databases -= goose
    t3 = rules.get("t3_database")
    if t3 is not None:
        t3 = relative_path(t3)
        if t3 == projection or t3 in goose:
            raise ValueError("Conflicting T3 database selector")
        databases.discard(t3)
        required.difference_update({t3, *(Path(f"{t3}{suffix}") for suffix in ("-wal", "-shm", "-journal"))})
        if any(path.is_relative_to("t3-code/threads") for path in required):
            raise ValueError("T3 generated paths overlap native inputs")
    groups = {
        db: {Path(f"{db}{suffix}") for suffix in ("-wal", "-journal")}
        for db in databases
    }
    normal = required - databases - set().union(*groups.values())
    manifest = {"schema": 1, "sqlite_databases": [], "files": [], "revisions": {},
                "coverage": coverage, "deferred": []}
    explicit = set(rules.get("files", [])) | set(rules.get("sqlite", []))
    if projection is not None:
        explicit.add(projection.as_posix())
    for rel in sorted(normal | databases):
        clone = sys.platform == "darwin" and rel in databases
        # A deferred input needs a fresh receipt even if it settled back
        # to the same bytes. Compare the whole SQLite group together.
        force = rel.as_posix() in retry or (rel == projection and not prior_projection)
        files, revisions, deferred = capture_group(root, output, {rel}, groups.get(rel, set()), previous, clone,
                                                  force=force)
        if deferred:
            if rel.as_posix() in explicit:
                raise Changed(f"Required input could not be captured consistently: {rel}")
            manifest["deferred"].append(rel.as_posix())
        if files and rel in databases:
            manifest["sqlite_databases"].append(rel.as_posix())
        manifest["files"].extend(files)
        manifest["revisions"].update(revisions)
    if "native_retention_spool" in rules:
        import native_watermarks
        manifest["coverage"]["native_retention"] = native_watermarks.measure(
            root, output, relative_path(rules["native_retention_spool"]), manifest, previous,
            prior_retention or {}, rules.get("native_retention_min_free_bytes", 0))
    worker = rules.get("worker_journal")
    if worker is not None:
        import worker_journal
        directory = relative_path(worker)
        if any(path.is_relative_to(directory) for path in required):
            raise ValueError("Worker journal overlaps a native input")
        worker_journal.capture(root, directory, output, previous, manifest)
    if t3 is not None:
        import t3_sessions
        files, revisions, counts, missing = t3_sessions.capture(root / t3, output, previous, root, manifest["revisions"])
        manifest["missing_attachments"] = missing
        manifest["files"].extend(files)
        manifest["revisions"].update(revisions)
        manifest["coverage"]["t3_v2_rows"] = counts
    if goose:
        import goose_sessions
    for db in sorted(goose):
        files, revisions, folders, count = goose_sessions.capture(root / db, output, db.parent, previous or {})
        manifest["files"].extend(files)
        manifest["revisions"].update(revisions)
        manifest.setdefault("conversation_folders", {}).update(folders)
        manifest["coverage"][db.as_posix()] = count
    if projection is not None:
        if projection.as_posix() in manifest["sqlite_databases"]:
            from codex_projection import export

            with (sqlite_source_copy(output / projection, output) as source,
                  closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db):
                projected = export(db, output, prior_projection)
            manifest["files"].extend(projected["files"])
            manifest["revisions"].update(projected["revisions"])
            manifest["coverage"].update(projected["coverage"])
        else:
            manifest["revisions"].update(prior_projection)
            manifest["coverage"]["codex-projection"] = sum(
                Path(file).name == "projection.jsonl" for file in prior_projection
            )
    if manifest["deferred"]:
        print(f"Deferred {len(manifest['deferred'])} changing native inputs for retry", file=sys.stderr)
    return manifest


REPORT_TYPES = {"agent_profiles": list, "gas_city_observe_paths": list, "native_retention": dict,
                "server_provider_threads": dict, "worker_runs": dict}
COVERAGE_METRICS = REPORT_TYPES.keys()
ROLE_REPORTS = {
    "cli": {"agent_profiles", "native_retention"},
    "bb": {"server_provider_threads"},
    "worker": {"worker_runs"},
}


def required_reports(source):
    role = source.get("coverage_role")
    required = set(source.get("required_coverage", []))
    if role is not None:
        if role not in ROLE_REPORTS:
            raise ValueError("Unknown producer coverage role")
        required.update(ROLE_REPORTS[role])
    if required - COVERAGE_METRICS:
        raise ValueError("Unknown required producer coverage metric")
    return required


def coverage_problems(source, manifest):
    """Producer warnings are independent of archive byte integrity."""
    name = source["id"]
    problems = []
    coverage = {key: value for key, value in manifest.get("coverage", {}).items()
                if key in COVERAGE_METRICS and value is not None}
    for key, value in coverage.items():
        if not isinstance(value, REPORT_TYPES[key]):
            raise ValueError(f"Invalid {key} coverage report")
    required = required_reports(source)
    for metric in sorted(required):
        if coverage.get(metric) is None:
            problems.append(f"{name} has no {metric} coverage report")
    if any(profile["status"] in ("inaccessible", "symlink") for profile in coverage.get("agent_profiles", [])):
        problems.append(f"{name} has inaccessible agent profiles")
    if any(not location["enrolled"] for location in coverage.get("gas_city_observe_paths", [])):
        problems.append(f"{name} has unenrolled Gas City transcript directories")
    if "enrolled_provider_ids" in source:
        if "server_provider_threads" not in coverage and "server_provider_threads" not in required:
            problems.append(f"{name} has no provider inventory")
        elif set(coverage.get("server_provider_threads", {})) - set(source["enrolled_provider_ids"]):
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
    return problems


def require_space(directory, reserve, additional=0):
    """Check the operator's reserve before a known allocation."""
    if type(reserve) is not int or reserve < 0:
        raise ValueError("Invalid free-space reserve")
    if reserve and shutil.disk_usage(directory).free < reserve + additional:
        raise ValueError("Archive write would breach the free-space reserve")


def verify(root: Path, *, scratch: Path | None = None, reserve=0) -> None:
    if (root / "manifest.json").is_symlink():
        raise ValueError("The manifest must be a regular file")
    manifest = json.loads((root / "manifest.json").read_bytes())
    if manifest["schema"] != 1:
        raise ValueError("Unrecognized manifest schema")
    entries = {}
    for entry in manifest["files"]:
        path = relative_path(entry["path"])
        if path in entries:
            raise ValueError("Duplicate manifest path")
        if "revisions" in manifest and manifest["revisions"].get(path.as_posix()) != entry["sha256"]:
            raise ValueError("Manifest revision differs from the file digest")
        entries[path] = entry
    for entry, folder in manifest.get("conversation_folders", {}).items():
        if relative_path(entry) not in entries or relative_path(entry).parent != relative_path(folder):
            raise ValueError("Invalid indexed conversation folder")
        if relative_path(folder) / "transcript.md" not in entries:
            raise ValueError("Indexed conversation is missing its transcript")
    found = {
        path.relative_to(root) for path in root.rglob("*")
        if path.is_file() or path.is_symlink()
    }
    if found != set(entries) | {Path("manifest.json")}:
        raise ValueError("Restored file set differs from the manifest")
    for rel, entry in entries.items():
        path = root / rel
        expected = FileState.from_stat(path.lstat())
        if (
            path.resolve() != path
            or expected.size != entry["bytes"]
            or read_exact(path, expected) != entry["sha256"]
        ):
            raise ValueError("Restored bytes differ from the capture")
    retention = manifest.get("coverage", {}).get("native_retention", {})
    for name, row in retention.get("journals", {}).items():
        rel = relative_path(name)
        if row["status"] != "continuous":
            if row["previous_verified"] != row["watermark"]:
                raise ValueError("An incomplete native journal advanced its watermark")
            continue
        watermark = row["watermark"]
        if watermark["sha256"] != manifest["revisions"].get(name) or rel.name != "hooks.jsonl":
            raise ValueError("Journal watermark differs from captured revision")
        if rel in entries:
            import native_watermarks
            status, observed = native_watermarks.inspect_journal(root / rel, watermark["sha256"], row["previous_verified"])
            if status != "continuous" or observed != watermark:
                raise ValueError("Restored journal differs from its watermark")
    for item in manifest["sqlite_databases"]:
        rel = relative_path(item)
        if rel not in entries:
            raise ValueError("Manifest database is missing")
        # Opening a WAL store may create shared-memory files. Use a scratch copy.
        with tempfile.TemporaryDirectory(dir=scratch, prefix="sqlite-check-") as directory:
            target = Path(directory) / rel.name
            size = sum(entries[p]["bytes"] for p in (rel, Path(f"{rel}-wal"), Path(f"{rel}-journal"))
                       if p in entries)
            require_space(directory, reserve, size)
            shutil.copyfile(root / rel, target)
            for suffix in ("-wal", "-journal"):
                journal = Path(f"{rel}{suffix}")
                if journal in entries:
                    shutil.copyfile(root / journal, Path(f"{target}{suffix}"))
            with closing(sqlite3.connect(target)) as db:
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("The archived SQLite file set failed integrity_check")
    print(f"Verified {len(entries)} files, including {len(manifest['sqlite_databases'])} SQLite stores")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--file", action="append", type=relative_path, default=[])
    parser.add_argument("--sqlite", action="append", type=relative_path, default=[])
    parser.add_argument("--config", type=Path, help="private JSON with explicit files and discovery globs")
    parser.add_argument("--since", type=Path, help="previous durable manifest, or - for stdin")
    parser.add_argument("--verify", type=Path, help="verify an extracted capture")
    parser.add_argument("--scratch", type=Path, help="existing disk-backed directory for SQLite verification")
    args = parser.parse_args()
    os.umask(0o077)
    if args.scratch is not None and args.verify is None:
        parser.error("--scratch requires --verify")
    if args.verify:
        if args.root or args.file or args.sqlite or args.config or args.since:
            parser.error("--verify cannot be combined with capture options")
        verify(args.verify.resolve(strict=True), scratch=args.scratch)
        return 0
    if not args.root or not (args.file or args.sqlite or args.config):
        parser.error("capture requires --root and a file, SQLite or discovery selection")
    if args.config and (args.file or args.sqlite):
        parser.error("use --config or explicit input paths")
    rules = json.loads(args.config.read_bytes()) if args.config else {
        "files": [str(path) for path in args.file], "sqlite": [str(path) for path in args.sqlite],
    }
    previous = None
    prior_retention = None
    retry = set()
    if args.since is not None:
        checkpoint = json.load(sys.stdin) if args.since == Path("-") else json.loads(args.since.read_bytes())
        if checkpoint.get("schema") != 1 or not isinstance(checkpoint.get("revisions"), dict):
            raise ValueError("Expected a previous capture manifest with revision digests")
        previous = checkpoint["revisions"]
        retry = set(checkpoint.get("deferred", []))
        prior_retention = checkpoint.get("coverage", {}).get("native_retention")
    root = args.root.resolve(strict=True)
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory)
        manifest = capture(root, output, rules, previous, prior_retention=prior_retention, retry=retry)
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
            for entry in manifest["files"]:
                archive.add(output / entry["path"], arcname=entry["path"], recursive=False)
            archive.add(output / "manifest.json", arcname="manifest.json", recursive=False)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (Changed, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        print(f"Session file export failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
