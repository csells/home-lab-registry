"""Session-only Codex capture. SQLite stays on the producer."""

from collections import defaultdict
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

import codex_projection
import session_files
import session_tree


STORES = {"history": "thread_history", "state": "state", "goals": "goals"}
HISTORIES = {
    ".codex/history.jsonl": ("session_id", "prompts.jsonl"),
    ".codex/session_index.jsonl": ("id", "session-index.jsonl"),
}


def select(root, rules, required, databases):
    """Take ownership before generic selectors can copy a store or a WAL."""
    config = rules["codex_sessions"]
    if set(config) != STORES.keys():
        raise ValueError("Enroll the Codex history, state and goals databases together")
    stores = {}
    for role, stem in STORES.items():
        name = config[role]
        if not re.fullmatch(rf"\.codex/{stem}_[0-9]+\.sqlite", name):
            raise ValueError("Expected a versioned Codex store")
        rel = Path(name)
        stores[role] = rel
        databases.discard(rel)
        required.difference_update(Path(name + suffix) for suffix in ("", "-wal", "-shm", "-journal"))
    # Refuse a selector that would silently omit an aggregate or rollout.
    for name in HISTORIES:
        if (root / name).exists() and Path(name) not in required:
            raise ValueError("Enroll all present Codex history files")
    for folder in ("sessions", "archived_sessions"):
        denied = set()
        for path in session_files.profile_matches(root, (".codex", folder, "**", "rollout-*.jsonl"), denied):
            if path.is_file() and path.relative_to(root) not in required:
                raise ValueError("Enroll all present Codex rollouts")
        if denied:
            raise ValueError("Cannot verify Codex rollout coverage")
    aggregates = {Path(name) for name in HISTORIES} & required
    required.difference_update(aggregates)
    if databases or any(p.parts[0] == "codex-projection" or
                        re.search(r"\.(?:sqlite3?|db)(?:-(?:wal|shm|journal))?$", p.name) for p in required):
        raise ValueError("Unmapped database or overlapping Codex export directory")
    session_files.states(root, set(stores.values()) | aggregates, set())
    return stores, aggregates


@contextmanager
def reader(root, rel):
    # Reject links in the live file set. SQLite includes committed WAL records
    # in the read transaction, even when the main file has not been checkpointed.
    sidecars = {Path(str(rel) + s) for s in ("-wal", "-shm", "-journal")}
    before = session_files.states(root, {rel}, sidecars)[rel]
    with closing(sqlite3.connect((root / rel).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.row_factory = sqlite3.Row
        yield db
    after = session_files.states(root, {rel}, sidecars)[rel]
    if (before.device, before.inode) != (after.device, after.inode):
        raise session_files.Changed("Codex store replaced during export")


def check_metadata_counts(db, records, fields):
    for table, key in fields.items():
        expected = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        observed = sum((key in r) if key == "thread" else len(r.get(key, ())) for r in records.values())
        if observed != expected:
            raise ValueError(f"Codex {table} count differs from the source")


def metadata(root, stores):
    records = defaultdict(dict)
    with reader(root, stores["state"]) as db:
        db.execute("BEGIN")
        for row in db.execute("""
            SELECT id, title, name, cwd, project_id, created_at, updated_at, archived,
                   archived_at, model_provider, model, reasoning_effort, agent_role, attached_thread_parent_id
            FROM threads ORDER BY id
        """):
            records[row["id"]]["thread"] = dict(row)
        for row in db.execute("""
            SELECT child_thread_id, parent_thread_id, status FROM thread_spawn_edges
            ORDER BY child_thread_id, parent_thread_id
        """):
            records[row["child_thread_id"]].setdefault("parents", []).append(dict(row))
        for row in db.execute("""
            SELECT thread_id, id, attachment_type, identity_key, created_at, payload
            FROM thread_attachments ORDER BY thread_id, id
        """):
            records[row["thread_id"]].setdefault("attachments", []).append(dict(row))
        check_metadata_counts(db, records, {"threads": "thread", "thread_spawn_edges": "parents",
                                            "thread_attachments": "attachments"})
    with reader(root, stores["goals"]) as db:
        db.execute("BEGIN")
        for row in db.execute("""
            SELECT thread_id, goal_id, objective, status, created_at_ms, updated_at_ms
            FROM thread_goals ORDER BY thread_id, goal_id
        """):
            records[row["thread_id"]].setdefault("goals", []).append(dict(row))
        check_metadata_counts(db, records, {"thread_goals": "goals"})
    return records


def split_history(root, rel):
    field, leaf = HISTORIES[str(rel)]
    initial = session_files.states(root, {rel}, set())
    groups = defaultdict(bytearray)
    with (root / rel).open("rb") as stream:
        for line in stream:
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get(field), str):
                raise ValueError("Unassigned Codex history record")
            groups[row[field]].extend(line)
    if session_files.states(root, {rel}, set()) != initial:
        raise session_files.Changed("Codex history changed during export")
    for identity, payload in groups.items():
        yield identity, leaf, payload


def history_generation(root, rel):
    # Include the inode and ctime to detect replacements and restored mtimes.
    # The shared-memory lock file can change on a read and contains no rows.
    sidecars = {Path(str(rel) + s) for s in ("-wal", "-journal")}
    group = session_files.states(root, {rel}, sidecars)
    return hashlib.sha256(repr(sorted(group.items())).encode()).hexdigest()


def verify_history_census(db, checkpoint):
    codex_projection.check_schema(db)
    identities, _ = codex_projection.source_counts(db)
    digest = codex_projection.census_digest(identities)
    keys = {f"codex-projection/{k}/projection.jsonl" for k in identities}
    if digest != checkpoint["codex_row_census"] or keys != checkpoint["codex_fingerprints"].keys():
        raise session_files.Changed("Codex source census differs from the checkpoint")
    return digest


def history(root, output, store, previous, checkpoint):
    before = history_generation(root, store)
    old = checkpoint.get("codex_fingerprints", {})
    members = {name: pin for name, pin in previous.items()
               if Path(name).name in {"projection.jsonl", "transcript.md"}}
    if (old and checkpoint.get("codex_row_census") and before == checkpoint.get("codex_generation")
            and len(members) == 2 * len(old)
            and all(key in members and str(Path(key).with_name("transcript.md")) in members for key in old)):
        with reader(root, store) as db:
            db.execute("BEGIN")
            digest = verify_history_census(db, checkpoint)
        return dict(files=[], revisions=members, coverage={
            "codex-projection": len(old), "codex_fingerprints": old, "codex_generation": before,
            "codex_row_census": digest,
        })
    with reader(root, store) as db:
        result = codex_projection.export(db, output, previous, prior_fingerprints=old)
    # A WAL write during the transaction belongs to the next capture. Never
    # associate its newer file identity with our earlier view of the rows.
    if history_generation(root, store) == before:
        result["coverage"]["codex_generation"] = before
    return result


def capture(root, output, selected, previous, checkpoint, reserve):
    stores, aggregates = selected
    result = history(root, output, stores["history"], previous, checkpoint)

    def emit(identity, leaf, payload):
        if not isinstance(identity, str) or not re.fullmatch(session_tree.UUID, identity):
            raise ValueError("Invalid Codex conversation identity")
        name = f"codex-projection/{identity}/{leaf}"
        digest = hashlib.sha256(payload).hexdigest()
        result["revisions"][name] = digest
        if previous.get(name) == digest:
            return
        session_files.require_space(output, reserve, len(payload))
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as dest:
            dest.write(payload)
        result["files"].append(dict(path=name, sha256=digest, bytes=len(payload)))

    def group(leaf, version, produce):
        # Store only a receipt for these members. An explicit replay, loss of
        # a pin or an exclusion invalidates the entire group.
        prior = {name: pin for name, pin in previous.items() if name.endswith("/" + leaf)}
        proof = [version(), session_files.codex_inventory(prior)]
        saved = result["coverage"].setdefault("codex_groups", {})
        if proof == checkpoint.get("codex_groups", {}).get(leaf):
            result["revisions"].update(prior)
            saved[leaf] = proof
            return
        for record in produce():
            emit(*record)
        if version() == proof[0]:
            current = {name: pin for name, pin in result["revisions"].items() if name.endswith("/" + leaf)}
            saved[leaf] = [proof[0], session_files.codex_inventory(current)]

    def records():
        for identity, record in metadata(root, stores).items():
            yield identity, "metadata.json", codex_projection.json_line(record).encode()

    # Recheck any metadata checkpoint predating the source count comparisons.
    group("metadata.json", lambda: ["counted-v1", history_generation(root, stores["state"]),
                                    history_generation(root, stores["goals"])], records)
    for rel in sorted(aggregates):
        group(HISTORIES[str(rel)][1], lambda: history_generation(root, rel), lambda: split_history(root, rel))
    return result


def rollout(root, output, rel, manifest, previous, checkpoint, reserve, force, replay):
    """Retain complete JSONL spans. Verify previous boundaries before emitting a tail."""
    name = rel.as_posix()
    if not name.startswith((".codex/sessions/", ".codex/archived_sessions/")):
        return False
    match = session_tree.identify(session_tree.matchers({}, "native"), name, session_tree.UNKNOWN_START)
    if not match or match[0] != "codex" or match[3] != "rollout.jsonl":
        return False
    state = session_files.states(root, {rel}, set())[rel]
    version = hashlib.sha256(repr(state).encode()).hexdigest()
    key = hashlib.sha256(name.encode()).hexdigest()
    base = f"codex-projection/{match[1]}/streams/{key}-"
    old = checkpoint.get("codex_rollouts", {}).get(name, {})
    spans = []
    offset = 0
    pins = manifest["revisions"]

    def part(start, end):
        return f"{base}{start:016x}-{end:016x}.jsonl"

    with (root / rel).open("rb") as stream:
        if session_files.FileState.from_stat(os.fstat(stream.fileno())) != state:
            raise session_files.Changed("Rollout replaced before capture")
        for end in old.get("ends", []):
            if force or not (offset < end <= state.size or end == state.size == 0):
                break
            member = part(offset, end)
            if member not in previous or member in replay:
                break
            if old.get("version") != version:
                digest = hashlib.sha256()
                remaining = end - offset
                last = None
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise session_files.Changed("Truncated rollout")
                    digest.update(block)
                    remaining -= len(block)
                    last = block[-1:]
                if digest.hexdigest() != previous[member] or (end < state.size and last != b"\n"):
                    break
            pins[member] = previous[member]
            spans.append(end)
            offset = end
        # A truncation exactly on an old boundary has no changed payload.
        # Emit one empty end marker so search retires the old suffix.
        if spans and offset == state.size and old["ends"][-1] > state.size:
            marker = part(offset, offset)
            path = output / marker
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.touch(exist_ok=False)
            pins[marker] = hashlib.sha256(b"").hexdigest()
            manifest["files"].append(dict(path=marker, bytes=0, sha256=pins[marker]))
        if offset < state.size or not spans:
            member = part(offset, state.size)
            stream.seek(offset)
            path = output / member
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            session_files.require_space(output, reserve, state.size - offset)
            digest = hashlib.sha256()
            remaining = state.size - offset
            with path.open("xb") as out:
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise session_files.Changed("Truncated rollout")
                    digest.update(block)
                    out.write(block)
                    remaining -= len(block)
            pins[member] = digest.hexdigest()
            spans.append(state.size)
            manifest["files"].append(dict(path=member, bytes=state.size - offset, sha256=pins[member]))
    if session_files.states(root, {rel}, set())[rel] != state:
        raise session_files.Changed("Rollout changed during capture")
    manifest["coverage"].setdefault("codex_rollouts", {})[name] = dict(version=version, ends=spans)
    return True
