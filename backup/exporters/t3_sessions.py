"""Capture T3 v2 conversation rows as deterministic, per-thread JSONL files."""

from contextlib import closing
from itertools import groupby
import hashlib
import json
from pathlib import Path
import re
import sqlite3

if __package__:
    from .session_files import FileState, read_exact, sqlite_source_copy
else:
    from session_files import FileState, read_exact, sqlite_source_copy


def encode(record):
    return (json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def folder_name(thread):
    if re.fullmatch(r"[A-Za-z0-9_-]{1,180}", thread) and not thread.startswith("encoded-"):
        return thread
    name = "encoded-" + thread.encode().hex()
    if len(name) > 239:
        raise ValueError("T3 identity exceeds archive path limit")
    return name


def capture_attachment(ref, folder, paths, root, output, previous, files, revisions):
    identity = ref.get("id") if isinstance(ref, dict) else None
    if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", identity):
        return False
    matches = paths.get(identity, ())
    if len(matches) != 1:
        return False
    source_path, expected = matches[0]
    location = root / source_path
    if location.resolve() != location:
        raise ValueError("Invalid T3 attachment path")
    state = FileState.from_stat(location.lstat())
    if ref.get("sizeBytes", state.size) != state.size or ref.get("sha256", expected) != expected:
        return False
    rel = (folder / "attachments" / source_path.name).as_posix()
    if rel not in revisions and previous.get(rel) != expected:
        if read_exact(location, state, output / rel) != expected:
            raise ValueError("T3 attachment changed during collection")
        files.append(dict(path=rel, bytes=state.size, sha256=expected))
    revisions[rel] = expected
    return True


def capture(source, output, previous, root=None, captured=None):
    if source.resolve(strict=True) != source or not source.is_file():
        raise ValueError("Expected a regular T3 database")
    prefix = Path("t3-code/threads")
    files, revisions, counts = [], {}, {}
    assets = {}
    unresolved = set()
    if root is not None:
        asset_root = source.parent.relative_to(root) / "attachments"
        for path, sha in (captured or {}).items():
            path = Path(path)
            if path.is_relative_to(asset_root):
                assets.setdefault(path.stem, []).append((path, sha))
    with (sqlite_source_copy(source, output) as scratch,
          closing(sqlite3.connect(scratch.as_uri() + "?mode=ro", uri=True)) as db):
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"orchestration_v2_projection_" + t for t in ("threads", "messages", "turn_items")}
        if not required <= tables:
            raise ValueError("Missing T3 v2 conversation projections")
        scoped = sorted(t for t in tables if (t.startswith("orchestration_v2_projection_")
                         and t != "orchestration_v2_projection_metadata")
                        or t in {"orchestration_v2_events", "orchestration_v2_turn_item_positions"})
        threads = {r[0] for r in db.execute("SELECT thread_id FROM orchestration_v2_projection_threads")}
        if any(not isinstance(t, str) or not t for t in threads):
            raise ValueError("Unsafe T3 thread identity")
        for table in scoped:
            if not re.fullmatch(r"[a-z0-9_]+", table):
                raise ValueError("Invalid T3 projection table")
            name = table.removeprefix("orchestration_v2_").removeprefix("projection_")
            fields = list(db.execute(f'PRAGMA table_info("{table}")'))
            columns = {r["name"] for r in fields}
            keys = [r["name"] for r in sorted(fields, key=lambda r: r["pk"]) if r["pk"]]
            if not keys:
                raise ValueError(f"T3 table lacks a stable row key: {table}")
            owner = "thread_id" if "thread_id" in columns else "source_thread_id"
            if owner not in columns:
                raise ValueError(f"Cannot attribute T3 projection: {table}")
            order = list(dict.fromkeys([owner, *(c for c in ("sequence", "ordinal", "created_at") if c in columns), *keys]))
            if any(not re.fullmatch(r"[a-z0-9_]+", field) for field in order):
                raise ValueError("Unexpected T3 ordering column")
            count = 0
            seen = set()
            rows = db.execute(f'SELECT * FROM "{table}" ORDER BY ' + ",".join(order))
            for thread, members in groupby(rows, key=lambda r: r[owner]):
                if thread not in threads:
                    raise ValueError(f"Unattributed T3 rows in {table}")
                rel = (prefix / folder_name(thread) / (name + ".jsonl")).as_posix()
                seen.add(rel)
                target = output / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with target.open("xb") as stream:
                    for row in members:
                        if name == "messages" and "payload_json" in row.keys():
                            refs = json.loads(row["payload_json"]).get("attachments") or []
                            for index, ref in enumerate(refs):
                                if not capture_attachment(ref, prefix / folder_name(thread), assets, root,
                                                          output, previous, files, revisions):
                                    unresolved.add((row["message_id"], index))
                        data = encode(dict(row))
                        stream.write(data)
                        digest.update(data)
                        count += 1
                checksum = revisions[rel] = digest.hexdigest()
                if previous.get(rel) == checksum:
                    target.unlink()
                else:
                    files.append(dict(path=rel, bytes=target.stat().st_size, sha256=checksum))
            # A projection can be rewritten to zero rows between two captures.
            # Emit empty replacement members so the tree retains both versions.
            for thread in threads:
                rel = (prefix / folder_name(thread) / (name + ".jsonl")).as_posix()
                if rel in seen or rel not in previous:
                    continue
                checksum = revisions[rel] = hashlib.sha256(b"").hexdigest()
                if previous[rel] != checksum:
                    target = output / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.touch(exist_ok=False)
                    files.append(dict(path=rel, bytes=0, sha256=checksum))
            if db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] != count:
                raise ValueError(f"Incomplete T3 projection: {table}")
            counts[name] = count
    return files, revisions, counts, len(unresolved)
