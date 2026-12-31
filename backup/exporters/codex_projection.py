#!/usr/bin/env python3
"""Export a captured Codex thread history and its journal to conversation folders."""

import argparse
import base64
from collections import Counter
from contextlib import closing
import hashlib
import json
import marshal
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile

from session_files import UnsupportedStore, verify

TABLE_ORDER = {
    "thread_history_projection_state": "thread_id",
    "thread_turns": "rollout_ordinal, turn_id",
    "thread_items": "rollout_ordinal, turn_id, item_id",
    "thread_realtime_items": "rollout_ordinal, item_id",
}

# These tables are serialized in full. Unknown columns need review before
# a session export can include them, even if every thread looks unchanged.
PROJECTION_FIELDS = {
    "thread_history_projection_state": "thread_id next_rollout_byte_offset next_rollout_ordinal "
                                       "items_revision items_revision_byte_offset",
    "thread_turns": "thread_id turn_id rollout_ordinal status error_json started_at completed_at duration_ms "
                    "first_user_item_id final_agent_item_id rollout_byte_offset rollout_end_ordinal "
                    "rollout_end_byte_offset root_turn_id client_turn_id",
    "thread_items": "thread_id turn_id item_id rollout_ordinal created_at_ms item_json item_type "
                    "updated_at_ordinal started_at_ms completed_at_ms",
    "thread_realtime_items": "thread_id item_id rollout_ordinal created_at_ms item_type item_json",
}


def check_schema(db):
    for table, fields in PROJECTION_FIELDS.items():
        actual = {r[1] for r in db.execute(f"PRAGMA table_xinfo({table})")}
        if actual != set(fields.split()):
            raise UnsupportedStore(f"Unreviewed Codex {table} schema")


def encode_blob(value):
    if isinstance(value, bytes):
        return {"base64": base64.b64encode(value).decode("ascii")}
    raise TypeError(f"Unsupported SQLite value type: {type(value).__name__}")


def json_line(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=encode_blob) + "\n"


def add_message(transcript, row):
    kind = row["item_type"]
    if kind not in ("userMessage", "agentMessage"):
        return
    item = json.loads(row["item_json"])
    if kind == "userMessage":
        text = "\n\n".join(part["text"] for part in item.get("content", []) if part.get("type") == "text")
        role = "User"
    else:
        text = item["text"]
        role = "Assistant"
    transcript.write(f"\n## {role}\n\n{text}\n")


def fingerprint(db, thread, counts):
    """Hash typed SQLite values before expanding JSON or writing transcripts.

    Even an edit that preserves every timestamp, offset and row count must
    invalidate the previous export. Only the digest leaves the producer.
    """
    digest = hashlib.sha256(b"codex-projection-v1")
    cursor = db.cursor()
    cursor.row_factory = None
    for table, order in TABLE_ORDER.items():
        cursor.execute(f"SELECT * FROM {table} WHERE thread_id = ? ORDER BY {order}", (thread,))
        digest.update(marshal.dumps((table, tuple(col[0] for col in cursor.description)), 2))
        for row in cursor:
            digest.update(marshal.dumps(row, 2))
            counts[table] += 1
    return digest.hexdigest()


def source_counts(db):
    """Independent of the per-thread cursors used for hashing and serialization."""
    identities = {}
    expected = {}
    for table in TABLE_ORDER:
        expected[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for thread, count in db.execute(f"SELECT thread_id, count(*) FROM {table} GROUP BY thread_id"):
            if not isinstance(thread, str):
                raise ValueError("Unassigned Codex projection row")
            identities.setdefault(thread, Counter())[table] = count
    if not identities:
        raise ValueError("The captured Codex projection contains no conversations")
    return identities, expected


def census_digest(identities):
    return hashlib.sha256(json.dumps(identities, sort_keys=True).encode()).hexdigest()


def export(db, output, previous=None, *, prior_fingerprints=None):
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    if prior_fingerprints is not None:
        check_schema(db)
    identities, expected = source_counts(db)
    files, revisions, counts = [], {}, Counter()
    fingerprints = {}
    for number, thread in enumerate(sorted(identities), 1):
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", thread):
            raise ValueError("Invalid Codex projection thread ID")
        folder = output / "codex-projection" / thread
        if prior_fingerprints is not None:
            key = (folder / "projection.jsonl").relative_to(output).as_posix()
            sibling = (folder / "transcript.md").relative_to(output).as_posix()
            scanned = Counter()
            fingerprints[key] = fingerprint(db, thread, scanned)
            if scanned != identities[thread]:
                raise ValueError("Codex thread fingerprint count differs from the source")
            counts.update(scanned)
            if (prior_fingerprints.get(key) == fingerprints[key] and previous
                    and key in previous and sibling in previous):
                revisions.update({key: previous[key], sibling: previous[sibling]})
                continue
        # The rollout exporter can already own a streams/ subdirectory.
        # Create only our two members and never traverse or replace its data.
        folder.mkdir(parents=True, exist_ok=prior_fingerprints is not None)
        if folder.resolve() != folder.absolute():
            raise ValueError("Unexpected linked projection directory")
        written = Counter()
        with ((folder / "projection.jsonl").open("x", encoding="utf-8") as events,
              (folder / "transcript.md").open("x", encoding="utf-8") as transcript):
            transcript.write(f"# Codex conversation {thread}\n\n"
                             "[Structured history and tool results](projection.jsonl)\n")
            for table, order in TABLE_ORDER.items():
                rows = db.execute(f"SELECT * FROM {table} WHERE thread_id = ? ORDER BY {order}", (thread,))
                for row in rows:
                    events.write(json_line({"table": table, "row": dict(row)}))
                    if table == "thread_items":
                        add_message(transcript, row)
                    written[table] += 1
        if written != identities[thread]:
            raise ValueError("Codex projection row counts differ from the source scan")
        if prior_fingerprints is None:
            counts.update(written)
        entries = []
        for path in (folder / "projection.jsonl", folder / "transcript.md"):
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            relative = path.relative_to(output).as_posix()
            entries.append({"path": relative, "bytes": path.stat().st_size, "sha256": digest})
            revisions[relative] = digest
        if prior_fingerprints is not None:
            for entry in entries:
                if previous and previous.get(entry["path"]) == entry["sha256"]:
                    (output / entry["path"]).unlink()
                else:
                    files.append(entry)
        elif previous is not None and all(previous.get(item["path"]) == item["sha256"] for item in entries):
            shutil.rmtree(folder)
        else:
            files.extend(entries)
        if number % 200 == 0 or number == len(identities):
            print(f"[{number}/{len(identities)}] Codex conversations exported", file=sys.stderr, flush=True)
    if any(counts[table] != count for table, count in expected.items()):
        raise ValueError("Exported Codex history count differs from the captured database")
    coverage = {"codex-projection": len(identities)}
    if prior_fingerprints is not None:
        coverage["codex_fingerprints"] = fingerprints
        coverage["codex_row_census"] = census_digest(identities)
    return {"schema": 1, "files": files, "sqlite_databases": [],
            "revisions": revisions,
            "coverage": coverage, "projection_rows": expected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, required=True, help="verified native capture directory")
    parser.add_argument("--database", required=True, help="database path in the capture manifest")
    parser.add_argument("--output", type=Path, required=True, help="new private output directory")
    args = parser.parse_args()
    os.umask(0o077)
    root = args.capture.resolve(strict=True)
    output = args.output.parent.resolve(strict=True) / args.output.name
    if output.exists() or output.is_symlink() or output.is_relative_to(root):
        raise ValueError("Choose a new output directory outside the captured source")
    capture = json.loads((root / "manifest.json").read_bytes())
    if args.database not in capture["sqlite_databases"]:
        raise ValueError("Codex database is not a captured SQLite file set")
    verify(root, scratch=output.parent)
    with tempfile.TemporaryDirectory(prefix="codex-projection-", dir=output.parent) as scratch:
        work = Path(scratch)
        sqlite = work / "history.sqlite"
        source = root / args.database
        shutil.copyfile(source, sqlite)
        for suffix in ("-wal", "-journal"):
            journal = source.with_name(source.name + suffix)
            if journal.is_file():
                shutil.copyfile(journal, sqlite.with_name(sqlite.name + suffix))
        candidate = work / "export"
        candidate.mkdir()
        with closing(sqlite3.connect(sqlite.as_uri() + "?mode=ro", uri=True)) as db:
            manifest = export(db, candidate)
        (candidate / "manifest.json").write_text(json_line(manifest), encoding="utf-8")
        verify(candidate)
        candidate.rename(output)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        print(f"Codex projection export failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
