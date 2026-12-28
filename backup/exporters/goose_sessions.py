"""Project a consistent Goose history into standalone session folders."""

import base64
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import shutil
import tempfile

from session_files import read_exact, require_space, sqlite_source_copy, states


def encoded(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def copy_asset(data, block, destination, captured, reserve):
    """Only a typed, direct child of the store's own attachment directory."""
    from mac_conversations import secret
    name = block.get("path")
    if not isinstance(name, str) or not re.fullmatch(r"attachments/[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):
        return False
    path = Path(name)
    if secret(path.name):
        return False
    try:
        before = states(data, {path}, set())[path]
    except (FileNotFoundError, PermissionError, ValueError):
        return False
    require_space(destination.parent.parent, reserve, before.size)
    read_exact(data / path, before, destination)
    captured.add(path.name)
    return True


def export_message(folder: Path, row: sqlite3.Row, transcript: list[str], assets=None) -> dict:
    message = dict(row)
    if type(message["id"]) is not int:
        raise ValueError("Unexpected Goose message key")
    content = json.loads(message["content_json"])
    transcript.append(f"\n## {message['role']} · {message['timestamp'] or message['created_timestamp']}\n")
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
    for index, block in enumerate(blocks):
        kind = block.get("type")
        if kind == "text":
            transcript.append(str(block.get("text", "")))
        elif kind == "image" and isinstance(block.get("data"), str):
            extension = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif",
                         "image/webp": "webp"}.get(block.get("mimeType"), "bin")
            relative = Path("attachments") / f"{message['id']}-{index}.{extension}"
            (folder / relative).parent.mkdir(exist_ok=True)
            (folder / relative).write_bytes(base64.b64decode(block["data"], validate=True))
            transcript.append(f"[Image attachment]({relative.as_posix()})")
        elif assets and kind in {"file", "image", "attachment"} and not isinstance(block.get("data"), str):
            data, captured, issues, reserve = assets
            relative = Path("attachments") / f"{message['id']}-{index}.bin"
            if copy_asset(data, block, folder / relative, captured, reserve):
                transcript.append(f"[Attachment]({relative.as_posix()})")
            else:
                issues.append(f"unresolved Goose attachment {folder.name}/{relative.name}")
        elif kind == "toolResponse":
            relative = Path("outputs") / f"{message['id']}-{index}.json"
            (folder / relative).parent.mkdir(exist_ok=True)
            (folder / relative).write_text(encoded(block) + "\n", encoding="utf-8")
            transcript.append(f"[Tool output]({relative.as_posix()})")
        else:
            transcript.append(encoded(block))
    return {"id": message["message_id"] or str(message["id"]), "role": message["role"],
            "created_at": message["created_timestamp"], "content": content, "source": message}


def capture(db_path: Path, output: Path, prefix: Path, previous: dict, *, store=None, census=None, continuity=None, reserve=0) -> tuple:
    if db_path.resolve(strict=True) != db_path or not db_path.is_file():
        raise ValueError("Goose input must be a regular database without symlink traversal")
    files, revisions, folders = [], {}, {}
    assets = None
    if continuity:
        data, captured, issues = db_path.parent.parent, set(), continuity[0]["issues"]
        assets = data, captured, issues, reserve
    prefix_parts = len(prefix.parts)
    previous_sizes = Counter(
        Path(key).parts[prefix_parts]
        for key in previous
        if Path(key).is_relative_to(prefix) and len(Path(key).parts) > prefix_parts + 1
    )
    with (sqlite_source_copy(db_path, output, reserve=reserve) as source,
          closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db):
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
            raise ValueError("Goose integrity check failed")
        expected = db.execute("SELECT count(*) FROM messages").fetchone()[0]
        observed = 0
        sessions = db.execute("SELECT * FROM sessions ORDER BY id").fetchall()
        if db.execute("SELECT 1 FROM messages m LEFT JOIN sessions s ON m.session_id = s.id "
                      "WHERE s.id IS NULL LIMIT 1").fetchone():
            raise ValueError("Goose database contains messages without a session")
        with tempfile.TemporaryDirectory(dir=output, prefix=".goose-") as scratch:
            for number, session in enumerate(sessions, 1):
                require_space(output, reserve)
                identity = session["id"]
                if not re.fullmatch(r"[A-Za-z0-9_-]+", identity):
                    raise ValueError("Invalid Goose session ID")
                # A dot cannot occur in the native ID. Preserve the historic
                # standard-store ID even if a second store appears years later.
                native_id = identity
                if store:
                    identity = hashlib.sha256(store.encode()).hexdigest() + "." + native_id
                relative = prefix / identity
                folder = Path(scratch) / identity
                folder.mkdir()
                transcript = [f"# {session['name'] or native_id}", f"Goose session `{native_id}`"]
                source = db.execute("SELECT * FROM messages WHERE session_id = ? "
                                    "ORDER BY created_timestamp, id", (native_id,))
                old = continuity[1].get("rows", {}).get(identity) if continuity else None
                ledger = hashlib.sha256()
                intact = not old or not old["count"]
                with (folder / f"{identity}.jsonl").open("w", encoding="utf-8") as events:
                    count = 0
                    for row in source:
                        events.write(encoded(export_message(folder, row, transcript, assets)) + "\n")
                        count += 1
                        # Visibility metadata changes during compaction. Keep
                        # it in source, but compare the immutable row prefix.
                        ledger.update((encoded([row[key] for key in (
                            "id", "message_id", "role", "created_timestamp", "content_json")]) + "\n").encode())
                        if old and count == old["count"]:
                            intact = ledger.hexdigest() == old["sha256"]
                if continuity:
                    current = continuity[0]
                    current["rows"][identity] = dict(count=count, sha256=ledger.hexdigest())
                    replaced = f"{identity} after {old['count']} {old['sha256'][:12]}" if old else None
                    if not intact and replaced not in current["rewritten"]:
                        current["rewritten"].append(replaced)
                observed += count
                metadata = dict(session)
                if census is not None:
                    census[identity] = count
                    # Recipe parameters, model settings and extension state are
                    # not conversation rows. Never enroll them by discovery.
                    metadata = {k: metadata[k] for k in (
                        "id", "name", "created_at", "updated_at", "archived_at",
                        "session_type", "parent_session_id") if k in metadata}
                (folder / "session.json").write_text(
                    encoded({"session": metadata, "message_count": count}) + "\n", encoding="utf-8")
                (folder / "transcript.md").write_text("\n\n".join(transcript) + "\n", encoding="utf-8")
                entries = []
                for path in sorted(folder.rglob("*")):
                    if path.is_file():
                        key = (relative / path.relative_to(folder)).as_posix()
                        with path.open("rb") as stream:
                            digest = hashlib.file_digest(stream, "sha256").hexdigest()
                        entries.append({"path": key, "bytes": path.stat().st_size, "sha256": digest})
                        revisions[key] = digest
                if previous_sizes[identity] == len(entries) and all(
                    previous.get(item["path"]) == item["sha256"] for item in entries
                ):
                    shutil.rmtree(folder)
                    continue
                destination = output / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                folder.rename(destination)
                files.extend(entries)
                folders[(relative / f"{identity}.jsonl").as_posix()] = relative.as_posix()
                if number % 25 == 0 or number == len(sessions):
                    print(f"[{number}/{len(sessions)}] Goose sessions checked", file=sys.stderr, flush=True)
        if observed != expected:
            raise ValueError("Goose source message count differs from export")
    if assets:
        directory = data / "attachments"
        try:
            present = {p.name for p in directory.iterdir()} - {".DS_Store"}
            if directory.is_symlink():
                issues.append(f"linked Goose attachment directory {store or prefix}")
            issues.extend(f"unclassified Goose attachment {store or prefix} {name}" for name in sorted(present ^ captured))
        except FileNotFoundError:
            if captured:
                issues.append(f"vanished Goose attachments {store or prefix}")
        except (PermissionError, NotADirectoryError):
            issues.append(f"inaccessible Goose attachments {store or prefix}")
    return files, revisions, folders, len(sessions)
