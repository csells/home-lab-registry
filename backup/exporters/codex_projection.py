#!/usr/bin/env python3
"""Export a captured Codex thread history and its journal to conversation folders."""

import argparse
import base64
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile

from session_files import verify

TABLE_ORDER = {
    "thread_history_projection_state": "thread_id",
    "thread_turns": "rollout_ordinal, turn_id",
    "thread_items": "rollout_ordinal, turn_id, item_id",
    "thread_realtime_items": "rollout_ordinal, item_id",
}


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


def export(db, output, previous=None):
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    identities = set()
    expected = {}
    for table in TABLE_ORDER:
        expected[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        identities.update(row[0] for row in db.execute(f"SELECT DISTINCT thread_id FROM {table}"))
    if not identities:
        raise ValueError("The captured Codex projection contains no conversations")
    files, revisions, counts = [], {}, Counter()
    for number, thread in enumerate(sorted(identities), 1):
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", thread):
            raise ValueError("Invalid Codex projection thread ID")
        folder = output / "codex-projection" / thread
        folder.mkdir(parents=True)
        with ((folder / "projection.jsonl").open("w", encoding="utf-8") as events,
              (folder / "transcript.md").open("w", encoding="utf-8") as transcript):
            transcript.write(f"# Codex conversation {thread}\n\n"
                             "[Structured history and tool results](projection.jsonl)\n")
            for table, order in TABLE_ORDER.items():
                rows = db.execute(f"SELECT * FROM {table} WHERE thread_id = ? ORDER BY {order}", (thread,))
                for row in rows:
                    events.write(json_line({"table": table, "row": dict(row)}))
                    if table == "thread_items":
                        add_message(transcript, row)
                    counts[table] += 1
        entries = []
        for path in sorted(folder.iterdir()):
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            relative = path.relative_to(output).as_posix()
            entries.append({"path": relative, "bytes": path.stat().st_size, "sha256": digest})
            revisions[relative] = digest
        if previous is not None and all(previous.get(item["path"]) == item["sha256"] for item in entries):
            shutil.rmtree(folder)
        else:
            files.extend(entries)
        if number % 200 == 0 or number == len(identities):
            print(f"[{number}/{len(identities)}] Codex conversations exported", file=sys.stderr, flush=True)
    if any(counts[table] != count for table, count in expected.items()):
        raise ValueError("Exported Codex history count differs from the captured database")
    return {"schema": 1, "files": files, "sqlite_databases": [],
            "revisions": revisions,
            "coverage": {"codex-projection": len(identities)}, "projection_rows": expected}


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
