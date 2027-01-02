#!/usr/bin/env python3
"""Stream exact session files and coordinated SQLite file sets as a verified tar."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
import gzip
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


def profile_matches(parent, parts, inaccessible, block=None, skipped=None):
    """Match a scoped glob without hiding unreadable subdirectories."""
    if not parts:
        yield parent
        return
    head, *tail = parts
    if block and not any(c in head for c in "*?["):
        if block(head):
            if skipped is not None and (parent / head).exists():
                skipped.add(parent / head)
            return
        path = parent / head
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                inaccessible.add(path)
            elif not tail or stat.S_ISDIR(mode):
                yield from profile_matches(path, tail, inaccessible, block, skipped)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except PermissionError:
            inaccessible.add(path)
        return
    if head == "**":
        yield from profile_matches(parent, tail, inaccessible, block, skipped)
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if block and block(entry.name):
                    folder = entry.is_dir(follow_symlinks=False)
                    if skipped is not None and (folder and head == "**" or fnmatchcase(entry.name, head) and folder == bool(tail)):
                        skipped.add(Path(entry.path))
                    continue
                path = Path(entry.path)
                if entry.is_symlink() and (head == "**" or fnmatchcase(entry.name, head)):
                    inaccessible.add(path)
                    continue
                if head == "**":
                    if entry.is_dir(follow_symlinks=False):
                        yield from profile_matches(path, parts, inaccessible, block, skipped)
                    elif not tail:
                        yield path
                elif fnmatchcase(entry.name, head):
                    if not tail:
                        yield path
                    elif entry.is_dir(follow_symlinks=False):
                        yield from profile_matches(path, tail, inaccessible, block, skipped)
    except (FileNotFoundError, NotADirectoryError):
        return
    except PermissionError:
        inaccessible.add(parent)


def inventory_stamp(provider, root, members):
    """Compare exact profile membership across captures without sending names."""
    body = [provider, str(root), sorted(map(str, members))]
    return hashlib.sha256(json.dumps(body, separators=(",", ":")).encode()).hexdigest()


def discover_profiles(root, profiles, files, databases, block=None, skipped=None):
    report = []
    for profile in profiles:
        pattern = relative_path(profile["root"])
        inaccessible = set()
        if block and (any(block(p) for p in pattern.parts) or any(c in pattern.parts[0] for c in "*?[")):
            raise ValueError("Protected or unbounded profile")
        if not profile.get("literal_root") and any(c in str(pattern) for c in "*?["):
            directories = sorted(set(profile_matches(root, pattern.parts, inaccessible, block)))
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
                        for path in profile_matches(directory, relative_path(glob).parts, inaccessible, block, skipped):
                            if not path.is_symlink() and path.is_file():
                                relative = path.relative_to(root)
                                matched.add(relative)
                                dest.add(relative)
                item.update(status="readable" if matched else "no-matches", matched_paths=len(matched))
                if matched:
                    item["inventory_stamp"] = inventory_stamp(item["agent"], item["root"], matched)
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
    block = None
    if rules.get("mac_conversations"):
        from mac_conversations import secret as block
        if any(block(part) for rel in files | databases for part in rel.parts):
            raise ValueError("Protected explicit input")
    for key, paths in (("file_globs", files), ("sqlite_globs", databases)):
        for pattern in rules.get(key, []):
            parts = relative_path(pattern).parts
            if block:
                if any(block(part) for part in parts):
                    coverage.setdefault("excluded_selectors", []).append(pattern)
                if any(c in parts[0] for c in "*?["):
                    raise ValueError("Unbounded Mac selector")
                denied, skipped = set(), set()
                matches = {path.relative_to(root) for path in profile_matches(root, parts, denied, block, skipped)
                           if path.is_file()}
                if denied:
                    coverage.setdefault("blocked_selectors", []).append(pattern)
                protected = coverage.setdefault("protected_files", [])
                protected.extend(sorted({str(p.relative_to(root)) for p in skipped} - set(protected)))
            else:
                matches = {path.relative_to(root) for path in root.glob(pattern) if path.is_file()}
            paths.update(matches)
            coverage[pattern] = len(matches)
    if "agent_profiles" in rules:
        profiles = list(rules["agent_profiles"])
        if block and rules.get("native_retention_spool") == ".local/share/agent-archive/native-retention":
            # This explicit spool lives beneath an otherwise protected root.
            # Allow only its two recorder layouts, never the parent tree.
            for agent in ("claude-code", "codex"):
                item = dict(agent=agent, root=rules["native_retention_spool"] + "/" + agent, files=["**/*.jsonl"])
                if item in profiles:
                    profiles.remove(item)
                    coverage.setdefault("agent_profiles", []).extend(discover_profiles(root, [item], files, databases))
        coverage.setdefault("agent_profiles", []).extend(discover_profiles(root, profiles, files, databases, block))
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
                  clone: bool, *, force=False, reserve=0):
    previous = {rel.as_posix(): previous[rel.as_posix()] for rel in required | optional
                if rel.as_posix() in previous}
    for attempt in range(3):
        try:
            before = states(root, required, optional)
            if clone or force:
                require_space(output, reserve, sum(v.size for v in before.values()))
            if clone:
                files, revisions = capture_cloned_group(root, output, before, {} if force else previous,
                                                       required, optional)
                return files, revisions, False
            revisions = {rel.as_posix(): read_exact(root / rel, state) for rel, state in before.items()}
            changed = force or revisions != previous
            if changed:
                require_space(output, reserve, sum(v.size for v in before.values()))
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


def sqlite_state(source):
    names = {Path(source.name + suffix) for suffix in ("-wal", "-journal")}
    return states(source.parent, {Path(source.name)}, names)


@contextmanager
def readonly_store(source):
    # SQLite can require write access to create WAL sidecars even for mode=ro.
    # Use the main file alone only when there is no journal. Reject an
    # overlapping writer, including a WAL created and removed during the read.
    before = sqlite_state(source)
    directory = source.parent.stat().st_ctime_ns
    standalone = len(before) == 1 and before == sqlite_state(source)
    uri = source.as_uri() + "?mode=ro" + ("&immutable=1" if standalone else "")
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        yield db
    if standalone and (before != sqlite_state(source) or directory != source.parent.stat().st_ctime_ns):
        raise Changed("Database or journal changed during a standalone read")


class UnsupportedStore(ValueError):
    """A provider changed its conversation schema. Do not serialize unknown fields."""


# Only the private fleet transport opts into typed exit codes. Diagnostics
# can contain filenames, source text or credentials. Never relay stderr.
EXPORT_ERRORS = {
    40: ("changed", Changed), 41: ("unsupported_schema", UnsupportedStore),
    42: ("permission", PermissionError), 43: ("missing", FileNotFoundError),
    44: ("sqlite", sqlite3.Error), 45: ("invalid_json", json.JSONDecodeError),
    46: ("io", OSError), 47: ("invalid_data", (ValueError, TypeError, KeyError)),
    48: ("runtime", RuntimeError),
}


def export_exit(error):
    # The collector's environment stops at SSH. Fixed remote commands take
    # the checkpoint on stdin and return only a class code across that hop.
    remote_stream = os.environ.get("SSH_CONNECTION") and (
        "--since=-" in sys.argv or any(arg == "--since" and value == "-"
                                       for arg, value in zip(sys.argv, sys.argv[1:])))
    if os.environ.get("SESSION_EXPORT_STATUS") == "1" or remote_stream:
        return next((n for n, (_, cls) in EXPORT_ERRORS.items() if isinstance(error, cls)), 1)
    return 1


# Keep optional columns from older installations distinct from unknown new
# fields. In particular, Goose message rows become part of the export.
STORE_FIELDS = {
    "bb": {
        "threads": ("id project_id provider_id title created_at updated_at environment_id archived_at deleted_at visibility",
                    "model_override reasoning_level_override title_fallback section_id status status_changed_at "
                    "failure_kind startup_context parent_thread_id lifecycle_owner_thread_id source_thread_id "
                    "origin_kind origin_plugin_id created_by_user_id parent_notifications pinned_at pin_sort_key "
                    "storage_deleted_at last_read_at latest_attention_at"),
        "events": ("id thread_id environment_id scope_kind turn_id provider_thread_id sequence type item_id "
                   "item_kind data created_at parent_tool_call_id", ""),
        "project_attachment_threads": ("attachment_id thread_id", ""),
        "project_attachments": ("id project_id stored_path original_name size_bytes ready_at deletion_claimed_at",
                                "mime_type created_at"),
        "retained_event_outputs": ("event_id value", "output_path expires_at"),
    },
    "goose": {
        "sessions": ("id name", "description user_set_name session_type working_dir created_at updated_at extension_data "
                     "total_tokens input_tokens output_tokens cache_read_tokens cache_write_tokens "
                     "accumulated_total_tokens accumulated_input_tokens accumulated_output_tokens "
                     "accumulated_cache_read_tokens accumulated_cache_write_tokens accumulated_cost schedule_id "
                     "recipe_json user_recipe_values_json provider_name model_config_json goose_mode archived_at "
                     "project_id parent_session_id system_prompt_override system_prompt_extras_json container_id"),
        "messages": ("id message_id session_id role content_json created_timestamp timestamp", "tokens metadata_json"),
    },
}


def check_store_schema(db, provider):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    optional = {"project_attachments", "project_attachment_threads", "retained_event_outputs"}
    if ("project_attachments" in tables) != ("project_attachment_threads" in tables) and provider == "bb":
        raise UnsupportedStore("Incomplete BB attachment schema")
    for table, (required, allowed) in STORE_FIELDS[provider].items():
        if table in optional and table not in tables:
            continue
        columns = {row[1] for row in db.execute(f"PRAGMA table_xinfo({table})")}
        if table not in tables or set(required.split()) - columns or columns - set((required + " " + allowed).split()):
            raise UnsupportedStore(f"Unreviewed {provider} {table} schema")


def settled_store(source):
    observed = sqlite_state(source)
    if any(item.changed_ns >= time.time_ns() - 2_000_000_000 for item in observed.values()):
        return None
    return hashlib.sha256(repr(sorted(observed.items())).encode()).hexdigest()


@contextmanager
def sqlite_source_copy(source: Path, scratch: Path | None = None, *, reserve=0):
    """Copy a stable SQLite file set without opening the source with SQLite."""
    with tempfile.TemporaryDirectory(dir=scratch, prefix="sqlite-source-") as directory:
        output = Path(directory).resolve()
        database = Path(source.name)
        journals = {Path(source.name + suffix) for suffix in ("-wal", "-journal")}
        _, _, deferred = capture_group(
            source.parent, output, {database}, journals, {}, sys.platform == "darwin", reserve=reserve,
        )
        if deferred:
            raise Changed("SQLite source changed while copying its database and journal")
        yield output / database


def capture(root: Path, output: Path, rules: dict, previous: dict | None = None, *,
            prior_retention=None, retry=(), prior_mac=None, prior_coverage=None) -> dict:
    mac = rules.get("mac_conversations", False)
    reserve = rules.get("minimum_free_bytes", 1024**3 if mac else 0)
    if mac and rules.get("goose_databases"):
        # Its sessions would move to another folder and look lost.
        raise ValueError("The Mac scan finds Goose stores itself")
    if mac:
        import mac_conversations
        import session_tree
        history = session_tree.CLAUDE_HISTORY
        stores, profiles, issues, aliases, skipped, odd = mac_conversations.inventory(root, rules)
        # Keep this census independent of the broad legacy file selectors.
        matched, hidden = set(), set()
        observed = discover_profiles(root, profiles, matched, set(), mac_conversations.secret, hidden)
    required, databases, coverage = discover(root, rules)
    if mac:
        coverage["protected_files"] = sorted(set(coverage.get("protected_files", ()))
                                             | {str(p.relative_to(root)) for p in hidden})
        coverage.setdefault("agent_profiles", []).extend(observed)
        required.update(matched)
    projection = rules.get("codex_projection_database")
    projection = relative_path(projection) if projection is not None else None
    if projection is not None:
        if projection.parts[0] == "codex-projection":
            raise ValueError("Codex input conflicts with the generated conversation directory")
        if mac and any(mac_conversations.secret(part) for part in projection.parts):
            raise ValueError("Protected projection source")
        required.add(projection)
        databases.add(projection)
    previous = previous or {}
    prior_projection = {file: digest for file, digest in previous.items()
                        if Path(file).is_relative_to("codex-projection")}
    goose = {relative_path(path) for path in rules.get("goose_databases", [])}
    if mac:
        goose.update(stores)
        if any(mac_conversations.protected(part) for path in goose for part in path.parts):
            raise ValueError("Protected Goose store")
        prior_mac = prior_mac or {}
        report = coverage["mac_conversations"] = {
            "stores": {}, "issues": issues, "aliases": aliases, "rows": {},
            "rewritten": list(prior_mac.get("rewritten", [])), "skipped": skipped,
            "unmatched": sorted(map(str, mac_conversations.unmatched(root, profiles, required, issues) | (odd - required))),
            "reviewed": mac_conversations.validate_reviewed(rules.get("reviewed", {})),
        }
        if any(path.is_relative_to("goose/sessions") for path in required):
            raise ValueError("Goose projection overlaps native files")
        active = {p["root"] for p in coverage["agent_profiles"] if p["status"] == "readable"}
        observed_stores = mac_store_pins(root, goose)
        report.update(mac_preflight(active, observed_stores, prior_mac, rules.get("expected_mac", {})))
        report["issues"].extend(report["changed_stores"])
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
    sessions = None
    if "codex_sessions" in rules:
        import codex_sessions
        if projection is not None:
            raise ValueError("Choose either session-only or raw Codex history")
        sessions = codex_sessions.select(root, rules, required, databases)
    sparse = rules.get("session_members") is True
    if sparse:
        if __package__:
            from . import session_members, session_tree, mac_conversations
        else:
            import session_members, session_tree, mac_conversations
        if databases or t3 or projection or any(
                mac_conversations.secret(part) for path in required for part in path.parts):
            raise ValueError("Session members require mapped, credential-free inputs")
        if mac and (root / session_tree.CLAUDE_HISTORY).is_file():
            required.add(Path(session_tree.CLAUDE_HISTORY))
        prompts = Path(session_tree.CLAUDE_HISTORY) in required
        required.discard(Path(session_tree.CLAUDE_HISTORY))
        coverage["session_members"] = True
        coverage["member_generations"] = {}
        coverage["member_pass"] = ((prior_coverage or {}).get("member_pass", -1) + 1) % 24
    groups = {
        db: {Path(f"{db}{suffix}") for suffix in ("-wal", "-journal")}
        for db in databases
    }
    normal = required - databases - set().union(*groups.values())
    manifest = {"schema": 1, "sqlite_databases": [], "files": [], "revisions": {},
                "coverage": coverage, "deferred": []}
    replay = set(rules.get("replay_paths", ()))
    if sparse and replay:
        previous = {name: pin for name, pin in previous.items() if name not in replay}
    if sparse and prompts:
        session_members.claude_prompts(root, output, previous, manifest, reserve, prior_coverage or {})
    explicit = set(rules.get("files", [])) | set(rules.get("sqlite", []))
    if projection is not None:
        explicit.add(projection.as_posix())
    for rel in sorted(normal | databases):
        clone = sys.platform == "darwin" and rel in databases
        # A deferred input needs a fresh receipt even if it settled back
        # to the same bytes. Compare the whole SQLite group together.
        force = rel.as_posix() in replay or rel.as_posix() in retry or (rel == projection and not prior_projection)
        if mac and str(rel) == history:
            # Re-deliver legacy aggregates once, even if the bytes are unchanged.
            force |= prior_mac.get("claude_history", {}).get("sha256") != previous.get(history)
        if mac and rel in matched and not prior_mac:
            from session_tree import scoped_identity
            # The earlier release mapped only the two default profiles. Its
            # receiver may hold no posting for any other stream.
            force |= (scoped_identity(str(rel), "id") != "id"
                      or not str(rel).startswith((".codex/", ".claude/")))
        if sessions and rel in normal and codex_sessions.rollout(
                root, output, rel, manifest, previous, prior_coverage or {}, reserve, force, replay):
            continue
        if sparse:
            files, revisions, deferred = session_members.capture_file(
                root, output, rel, previous, prior_coverage or {}, manifest, reserve, force)
        else:
            files, revisions, deferred = capture_group(root, output, {rel}, groups.get(rel, set()), previous, clone,
                                                      force=force, reserve=reserve)
        if deferred:
            if rel.as_posix() in explicit:
                raise Changed(f"Required input could not be captured consistently: {rel}")
            manifest["deferred"].append(rel.as_posix())
        if files and rel in databases:
            manifest["sqlite_databases"].append(rel.as_posix())
        manifest["files"].extend(files)
        manifest["revisions"].update(revisions)
    # Only a positive transfer retires a deferral, even if the selector
    # stopped matching or a sibling kept the parent profile readable.
    delivered = {e["path"] for e in manifest["files"]}
    manifest["deferred"] = sorted(set(manifest["deferred"]) | (set(retry) - delivered))
    if "native_retention_spool" in rules:
        import native_watermarks
        manifest["coverage"]["native_retention"] = native_watermarks.measure(
            root, output, relative_path(rules["native_retention_spool"]), manifest, previous,
            prior_retention or {}, rules.get("native_retention_min_free_bytes", 0))
    worker = rules.get("worker_journal")
    if worker is not None:
        if __package__:
            from . import worker_journal
        else:
            import worker_journal
        directory = relative_path(worker)
        if any(path.is_relative_to(directory) for path in required):
            raise ValueError("Worker journal overlaps a native input")
        worker_journal.capture(root, directory, output, previous, manifest)
        if sparse:
            runs = coverage["worker_runs"]
            coverage["worker_stamp"] = inventory_stamp("pi-worker", directory, runs)
            # A disappearing, unfinished run has no final receipt. Carry the
            # gap until its journal returns or a reviewed exclusion retires it.
            for run, row in (prior_coverage or {}).get("worker_runs", {}).items():
                if row["status"] != "sealed" and run not in runs:
                    runs[run] = {"status": "missing-before-seal"}
    if t3 is not None:
        import t3_sessions
        files, revisions, counts, missing = t3_sessions.capture(root / t3, output, previous, root, manifest["revisions"])
        manifest["missing_attachments"] = missing
        manifest["files"].extend(files)
        manifest["revisions"].update(revisions)
        manifest["coverage"]["t3_v2_rows"] = counts
    if goose:
        if __package__:
            from . import goose_sessions
        else:
            import goose_sessions
    for db in sorted(goose):
        if mac and not mac_store_allowed(root, db, report):
            continue
        if sparse:
            census = {}
            if mac:
                report["stores"][db.as_posix()] = census
            current = report if mac else dict(issues=[], rows={}, rewritten=[])
            store = None if db == mac_conversations.STANDARD else db.as_posix()
            files, revisions, folders, count = goose_sessions.incremental(
                root / db, output, previous, store, census, current, prior_mac or {},
                coverage, prior_coverage or {}, reserve)
            if not mac and current["issues"]:
                raise ValueError("Unresolved Goose attachments")
        elif mac:
            census = report["stores"][db.as_posix()] = {}
            store = None if db == mac_conversations.STANDARD else db.as_posix()
            files, revisions, folders, count = goose_sessions.capture(
                root / db, output, Path("goose/sessions"), previous, store=store, census=census,
                continuity=(report, prior_mac), reserve=reserve, sparse=sparse)
        else:
            files, revisions, folders, count = goose_sessions.capture(root / db, output, db.parent, previous)
        manifest["files"].extend(files)
        manifest["revisions"].update(revisions)
        manifest.setdefault("conversation_folders", {}).update(folders)
        if not mac:
            manifest["coverage"][db.as_posix()] = count
    if sessions:
        prior = {name: pin for name, pin in prior_projection.items() if name not in replay}
        projected = codex_sessions.capture(root, output, sessions, prior, prior_coverage or {}, reserve)
        manifest["files"].extend(projected["files"])
        manifest["revisions"].update(projected["revisions"])
        coverage.update(projected["coverage"])
    if mac:
        report["profiles"] = sorted(active)
        matchers = session_tree.matchers({}, "native")
        report["unclassified"] = []
        report["streams"] = []
        report["members"] = sorted(name for name in manifest["revisions"] if name.startswith(("goose/sessions/", "claude-prompts/"))
                                   or name.startswith("codex-projection/") and "/streams/" in name)
        report["streams"].extend(name for name in report["members"] if name.endswith(".jsonl"))
        classified = set()
        if sessions:
            report["members"].extend(sorted(projected["revisions"].keys() - set(report["members"])))
            classified.update(map(str, sessions[1]))
        changed = {entry["path"] for entry in manifest["files"]}
        # An unchanged legacy selector may have never been indexed. Include
        # all ordinary files, except the separately verified recorder spool.
        spool = rules.get("native_retention_spool")
        matched.update(path for path in normal if not spool or not path.is_relative_to(spool))
        # On a busy input capture_group returns the previous digest. It
        # proves neither delivery nor a census, especially during migration.
        # Drop any cached census until a retry actually sends the bytes.
        if sparse and prompts and history in previous:
            classified.add(history)
        if history in manifest["deferred"]:
            report["unclassified"].append(history)
        elif history in manifest["revisions"]:
            pin = manifest["revisions"][history]
            census = (session_tree.claude_census(output / history, pin) if history in changed
                      else prior_mac["claude_history"])
            report["claude_history"] = census
            if census["valid"] and not census["invalid"]:
                classified.add(history)
            else:
                report["unclassified"].append(history)
        elif not sparse and (history in previous or "claude_history" in prior_mac):
            report["unclassified"].append(history)
        for path in sorted(matched):
            name = path.as_posix()
            if name == history or name not in manifest["revisions"]:
                continue
            session = session_tree.identify(matchers, name, session_tree.UNKNOWN_START)
            if session is None and (name in changed or name not in prior_mac.get("streams", [])):
                # An unchanged file is not sent again. Read its first record in
                # place, or a renamed transcript would look like an unknown file.
                try:
                    session = session_tree.identify_stream(
                        name, (output if name in changed else root) / path, session_tree.UNKNOWN_START)
                except FileNotFoundError:
                    pass
            if session is None and name not in changed and name in prior_mac.get("streams", []):
                report["members"].append(name)
                report["streams"].append(name)
                continue
            if session is None:
                report["unclassified"].append(name)
            else:
                report["members"].append(name)
                if session_tree.primary_stream(session[0], session[1], session[3]):
                    report["streams"].append(name)
        report["unclassified"] = sorted(set(report["unclassified"]) |
                                        (set(prior_mac.get("unclassified", ())) - set(report["members"]) - classified))
        baseline = prior_mac or {}
        if mac_store_pins(root, goose) != observed_stores:
            raise ValueError("Goose store changed during export")
        counts = {key: n for sessions in report["stores"].values() for key, n in sessions.items()}
        peaks = dict(baseline.get("message_peaks", {}))
        for key, count in counts.items():
            peaks[key] = max(peaks.get(key, 0), count)
        present = set(report["members"])
        # A removed stream can be absent even on the first upgraded scan.
        # Use previously known producer paths, including legacy selectors.
        prior_members = set(baseline.get("members", []))
        if not prior_mac:
            for name in previous:
                if name in present or name.startswith("codex-projection/"):
                    continue
                if session_tree.identify(matchers, name, session_tree.UNKNOWN_START) and name not in manifest["revisions"]:
                    prior_members.add(name)
        # Archiving a Codex thread moves its transcript. The same conversation
        # under another captured path is not a loss.
        held = {session_tree.identify(matchers, name, session_tree.UNKNOWN_START) for name in present} - {None}
        absent = (prior_members | set(baseline.get("lost_members", []))) - present
        report["lost_members"] = sorted(name for name in absent if session_tree.identify(
            matchers, name, session_tree.UNKNOWN_START) not in held)
        # Keep the previous digest if a store disappears and later returns.
        report["rows"] = baseline.get("rows", {}) | report["rows"]
        report["message_peaks"] = peaks
        report["regressed"] = sorted(f"{key} below {n}" for key, n in peaks.items() if counts.get(key, -1) < n)
    if projection is not None:
        if projection.as_posix() in manifest["sqlite_databases"]:
            from codex_projection import export

            with (sqlite_source_copy(output / projection, output, reserve=reserve) as source,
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
    if sparse:
        session_members.inventory(manifest)
    if sessions:
        coverage["codex_inventory"] = codex_inventory(manifest["revisions"])
    if manifest["deferred"]:
        print(f"Deferred {len(manifest['deferred'])} changing native inputs for retry", file=sys.stderr)
    return manifest


REPORT_TYPES = {"mac_conversations": dict, "agent_profiles": list, "gas_city_observe_paths": list, "native_retention": dict,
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


def mac_store_pins(root, paths):
    pins = {}
    for path in paths:
        info = (root / path).lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Goose store is no longer a regular file")
        pins[path.as_posix()] = [info.st_dev, info.st_ino]
    return pins


def mac_store_allowed(root, path, report):
    """Skip known replacements and stop on a swap since discovery."""
    name = path.as_posix()
    if name in report["changed_stores"]:
        return False
    if mac_store_pins(root, [path])[name] != report["store_pins"][name]:
        raise ValueError("Goose store changed during discovery")
    return True


def mac_preflight(active, stores, baseline, enrollment):
    """Keep observed roots separate from an independently reviewed enrollment."""
    profiles = enrollment.get("profiles", [])
    enrolled = enrollment.get("stores", {})
    if (not isinstance(enrolled, dict) or not isinstance(profiles, list)
            or not all(isinstance(p, str) and str(relative_path(p)) == p for p in profiles)
            or len(set(profiles)) != len(profiles) or set(profiles).intersection(enrolled)):
        raise ValueError("Invalid independent Mac inventory")
    for name, pin in enrolled.items():
        if (str(relative_path(name)) != name or relative_path(name).name != "sessions.db"
                or not isinstance(pin, list) or len(pin) != 2 or not all(type(v) is int for v in pin)):
            raise ValueError("Invalid store enrollment")
    # A reviewed replacement supersedes the old pin. Discovery never does.
    pins = stores | baseline.get("store_pins", {}) | enrolled
    present = set(active) | stores.keys()
    expected = set(baseline.get("expected", ())) | set(profiles) | enrolled.keys() | present
    # Temporary absence changes availability, never enrollment. Otherwise a
    # return would send a second discovery alert for the same outstanding root.
    pending = set(baseline.get("unreviewed_roots", ())) - set(profiles) - enrolled.keys()
    unreviewed = pending | (set(active) - set(profiles)) | (stores.keys() - enrolled.keys())
    return dict(preflight=bool(profiles and enrolled), store_pins=pins, expected=sorted(expected),
                changed_stores=sorted(name for name, pin in stores.items() if pins[name] != pin),
                missing=sorted(expected - present), unreviewed_roots=sorted(unreviewed))


class Problem(str):
    """A warning, with a mark for each item behind it. A new gap can be told
    from a known one without its private path leaving the archive."""

    def __new__(cls, text, items=()):
        self = super().__new__(cls, text)
        self.marks = sorted({hashlib.sha256(f"{text.split(' ', 1)[0]}/{item}".encode()).hexdigest()[:12]
                             for item in items or [text]})
        return self


def discovery_gaps(source, gaps):
    # Older reports hold a count where newer ones name each item.
    gaps = {kind: items if isinstance(items, (list, dict)) else [str(items)] for kind, items in gaps.items()}
    counts = ", ".join(f"{kind} {len(items)}" for kind, items in sorted(gaps.items()))
    problem = Problem(f"{source} has unresolved conversation discovery gaps ({counts})",
                      [f"{kind}/{item}" for kind, items in gaps.items() for item in items])
    problem.groups = {kind: Problem(source, [f"{kind}/{item}" for item in items]).marks
                      for kind, items in gaps.items() if items}
    return problem


def coverage_marks(problems):
    return sorted({mark for p in problems if isinstance(p, Problem) for mark in p.marks})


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
    raw = manifest.get("coverage", {})
    gaps = {metric: raw[metric] for metric in ("missing_threads", "event_gaps", "missing_assets", "orphan_events")
            if raw.get(metric)}
    reviewed = source.get("reviewed", {})
    if set(reviewed) - {"missing_threads", "event_gaps", "missing_assets"}:
        raise ValueError("Invalid reviewed BB coverage list")
    deleted = set(reviewed.get("missing_threads", ())) - set(manifest.get("event_ledgers", {}))
    for metric in reviewed.keys() & gaps.keys():
        gaps[metric] = sorted(set(gaps[metric]) - set(reviewed[metric]))
    if "missing_assets" in gaps:
        gaps["missing_assets"] = [asset for asset in gaps["missing_assets"] if asset.split("/")[0] not in deleted]
    gaps = {metric: items for metric, items in gaps.items() if items}
    if gaps:
        problems.append(discovery_gaps(name, gaps))
    if "mac_conversations" in coverage:
        if __package__:
            from . import mac_conversations
        else:
            import mac_conversations
        report = coverage["mac_conversations"]
        gaps = mac_conversations.outstanding(report | {"protected_files": raw.get("protected_files", [])})
        for metric in ("blocked_selectors", "excluded_selectors"):
            if raw.get(metric):
                gaps[metric] = raw[metric]
        if not report["preflight"] or not report["expected"]:
            gaps["enrollment"] = ["missing"]
        if report.get("unreviewed_roots"):
            gaps["unreviewed_roots"] = report["unreviewed_roots"]
        if gaps:
            problems.append(discovery_gaps(name, gaps))
    closed = [profile["root"] for profile in coverage.get("agent_profiles", [])
              if profile["status"] in ("inaccessible", "symlink")]
    if closed:
        problems.append(Problem(f"{name} has inaccessible agent profiles", closed))
    if any(not location["enrolled"] for location in coverage.get("gas_city_observe_paths", [])):
        problems.append(f"{name} has unenrolled Gas City transcript directories")
    if source.get("require_thread_census"):
        observed = set(manifest.get("event_ledgers", {}))
        absent = set(source.get("expected_threads", [])) - observed - deleted
        if absent:
            problems.append(discovery_gaps(name, {"missing_threads": sorted(absent)}))
        if (not observed or observed != set(manifest.get("event_pins", {}))
                or "attachment_associations" not in manifest or "missing_threads" not in raw):
            problems.append(f"{name} has incomplete BB coverage report")
    if "enrolled_provider_ids" in source:
        if "server_provider_threads" not in coverage and "server_provider_threads" not in required:
            problems.append(f"{name} has no provider inventory")
        elif set(coverage.get("server_provider_threads", {})) != set(source["enrolled_provider_ids"]):
            problems.append(Problem(f"{name} has unenrolled providers", [
                f"provider/{p}" for p in set(coverage.get("server_provider_threads", {})) ^ set(source["enrolled_provider_ids"])]))
    retention = coverage.get("native_retention")
    if retention is not None:
        if not retention["journals"] and "native_retention" in required:
            problems.append(f"{name} native retention has no observed hooks")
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
        problems.append(Problem(f"{name} has deferred inputs", [f"deferred/{p}" for p in manifest["deferred"]]))
    if manifest.get("missing_attachments"):
        problems.append(f"{name} has {manifest['missing_attachments']} missing attachments")
    return [p if isinstance(p, Problem) else Problem(p) for p in problems]


def require_space(directory, reserve, additional=0):
    """Check the operator's reserve before a known allocation."""
    if type(reserve) is not int or reserve < 0:
        raise ValueError("Invalid free-space reserve")
    location = Path(directory)
    if reserve and shutil.disk_usage(location if location.exists() else location.parent).free < reserve + additional:
        raise ValueError("Archive write would breach the free-space reserve")


def codex_inventory(pins):
    return hashlib.sha256(json.dumps(sorted((name, pin) for name, pin in pins.items()
                                           if name.startswith("codex-projection/"))).encode()).hexdigest()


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
    coverage = manifest.get("coverage", {})
    if coverage.get("session_members"):
        if __package__:
            from . import session_members
        else:
            import session_members
        session_members.inventory(manifest)
    if "codex_fingerprints" in coverage:
        pins = manifest["revisions"]
        if "codex_inventory" in coverage and codex_inventory(pins) != coverage["codex_inventory"]:
            raise ValueError("Codex inventory differs from producer checkpoint")
        fingerprints = coverage["codex_fingerprints"]
        projections = {name for name in pins if name.startswith("codex-projection/")
                       and name.endswith("/projection.jsonl")}
        if (manifest["sqlite_databases"] or projections != fingerprints.keys()
                or len(projections) != coverage["codex-projection"]
                or any(str(Path(name).with_name("transcript.md")) not in pins for name in projections)):
            raise ValueError("Inconsistent Codex session inventory")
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
    mac = manifest.get("coverage", {}).get("mac_conversations")
    if mac is not None:
        import session_tree
        history = session_tree.CLAUDE_HISTORY
        census = mac.get("claude_history")
        if census is not None:
            pin = manifest["revisions"].get(history)
            if (not pin or census["sha256"] != pin or
                    (Path(history) in entries and session_tree.claude_census(root / history, pin) != census)):
                raise ValueError("Invalid Claude history census")
        members = set(mac["members"])
        if not set(mac["streams"]) <= members <= manifest["revisions"].keys():
            raise ValueError("Incomplete Mac member inventory")
        for sessions in mac["stores"].values():
            for identity, count in sessions.items():
                key = relative_path(f"goose/sessions/{identity}/{identity}.jsonl")
                if key.as_posix() not in mac["streams"] or key.as_posix() not in manifest["revisions"]:
                    raise ValueError("Discovered Goose conversation missing from revisions")
                if key in entries:
                    if not coverage.get("session_members") and key.as_posix() not in manifest.get("conversation_folders", {}):
                        raise ValueError("Missing Goose folder mapping")
                    with (root / key).open("rb") as stream:
                        if sum(1 for _ in stream) != count:
                            raise ValueError("Goose row count differs from source census")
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
        # No second multi-GiB database allocation on the controller. A read-only
        # connection can share the verified main inode with a scratch directory.
        # Keep WAL/shm private. Hot rollback recovery requires a writable copy.
        with tempfile.TemporaryDirectory(dir=scratch, prefix="sqlite-check-") as directory:
            target = Path(directory) / rel.name
            size = sum(entries[p]["bytes"] for p in (rel, Path(f"{rel}-wal"), Path(f"{rel}-journal"))
                       if p in entries)
            linked = False
            if scratch is not None and Path(f"{rel}-journal") not in entries:
                try:
                    os.link(root / rel, target)
                    linked = True
                except OSError:
                    pass  # separate scratch filesystem or protected hard links
            require_space(directory, reserve, size - entries[rel]["bytes"] if linked else size)
            if not linked:
                shutil.copyfile(root / rel, target)
            for suffix in ("-wal", "-journal"):
                journal = Path(f"{rel}{suffix}")
                if journal in entries:
                    shutil.copyfile(root / journal, Path(f"{target}{suffix}"))
            uri = target.absolute().as_uri() + ("?mode=ro" if linked else "?mode=rw")
            with closing(sqlite3.connect(uri, uri=True)) as db:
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
    parser.add_argument("--witness-fd", type=int, help="Inherited private session custodian socket")
    args = parser.parse_args()
    if args.witness_fd is not None and (args.verify or not args.config):
        parser.error("Witnessing requires a session export configuration")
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
    delta = False
    previous = None
    prior_retention = prior_mac = prior_coverage = None
    retry = set()
    supports_delta = "codex_sessions" in rules or rules.get("session_members") is True
    if args.witness_fd is not None and rules.get("session_members") is not True:
        parser.error("Witnessing requires session members")
    if args.since is not None:
        if args.since == Path("-") and supports_delta and sys.stdin.buffer.peek(2)[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=sys.stdin.buffer, mode="rb") as stream:
                checkpoint = json.load(stream)
        else:
            checkpoint = json.load(sys.stdin) if args.since == Path("-") else json.loads(args.since.read_bytes())
        if checkpoint.get("schema") != 1 or not isinstance(checkpoint.get("revisions"), dict):
            raise ValueError("Expected a previous capture manifest with revision digests")
        delta = checkpoint.pop("accept_session_delta", False) is True and supports_delta
        previous = checkpoint["revisions"]
        retry = set(checkpoint.get("deferred", []))
        prior_coverage = checkpoint.get("coverage", {})
        prior_mac = prior_coverage.get("mac_conversations")
        prior_retention = prior_coverage.get("native_retention")
    root = args.root.resolve(strict=True)
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory).resolve()
        reserve = rules.get("minimum_free_bytes", 1024**3 if rules.get("mac_conversations") else 0)
        if rules.get("mac_conversations") and not reserve:
            raise ValueError("A positive producer reserve is required")
        require_space(output, reserve)
        io_stats = Path("/proc/self/io")
        def rchar():
            if sys.platform != "linux" or not io_stats.exists():
                return None
            return int(io_stats.read_text().splitlines()[0].split()[1])
        start = rchar() if delta else None
        manifest = capture(root, output, rules, previous, prior_retention=prior_retention, retry=retry,
                           prior_mac=prior_mac, prior_coverage=prior_coverage)
        require_space(output, reserve)
        if args.witness_fd is not None:
            import producer_witness
            if manifest.get("sqlite_databases") or manifest["coverage"].get("session_members") is not True:
                raise ValueError("Only session manifests can be witnessed")
            producer_witness.offer(args.witness_fd, "native", (json.dumps(manifest, indent=2) + "\n").encode())
        offsets = {}
        if delta:
            import session_delta
            offsets = session_delta.append_offsets(output, manifest, checkpoint)
            manifest = session_delta.encode(manifest, checkpoint)
            if offsets:
                manifest["session_delta"]["log_offsets"] = offsets
            manifest["session_delta"]["read_chars"] = rchar() - start if start is not None else None
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
            for entry in manifest["files"]:
                name = entry["path"]
                if name in offsets:
                    info = archive.gettarinfo(output / name, arcname=name)
                    info.size -= offsets[name]
                    with (output / name).open("rb") as src:
                        src.seek(offsets[name])
                        archive.addfile(info, src)
                else:
                    archive.add(output / name, arcname=name, recursive=False)
            archive.add(output / "manifest.json", arcname="manifest.json", recursive=False)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        print(f"Session file export failed: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(export_exit(error)) from None
