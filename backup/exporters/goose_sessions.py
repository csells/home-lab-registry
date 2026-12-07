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
import tempfile

from session_files import sqlite_source_copy


def encoded(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def export_message(folder: Path, row: sqlite3.Row, transcript: list[str]) -> dict:
    message = dict(row)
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
        elif kind == "toolResponse":
            relative = Path("outputs") / f"{message['id']}-{index}.json"
            (folder / relative).parent.mkdir(exist_ok=True)
            (folder / relative).write_text(encoded(block) + "\n", encoding="utf-8")
            transcript.append(f"[Tool output]({relative.as_posix()})")
        else:
            transcript.append(encoded(block))
    return {"id": message["message_id"] or str(message["id"]), "role": message["role"],
            "created_at": message["created_timestamp"], "content": content, "source": message}


def capture(db_path: Path, output: Path, prefix: Path, previous: dict) -> tuple:
    if db_path.resolve(strict=True) != db_path or not db_path.is_file():
        raise ValueError("Goose input must be a regular database without symlink traversal")
    files, revisions, folders = [], {}, {}
    prefix_parts = len(prefix.parts)
    previous_sizes = Counter(
        Path(key).parts[prefix_parts]
        for key in previous
        if Path(key).is_relative_to(prefix) and len(Path(key).parts) > prefix_parts + 1
    )
    with (sqlite_source_copy(db_path, output) as source,
          closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db):
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        sessions = db.execute("SELECT * FROM sessions ORDER BY id").fetchall()
        if db.execute("SELECT 1 FROM messages m LEFT JOIN sessions s ON m.session_id = s.id "
                      "WHERE s.id IS NULL LIMIT 1").fetchone():
            raise ValueError("Goose database contains messages without a session")
        with tempfile.TemporaryDirectory(dir=output, prefix=".goose-") as scratch:
            for number, session in enumerate(sessions, 1):
                identity = session["id"]
                if not re.fullmatch(r"[A-Za-z0-9_-]+", identity):
                    raise ValueError("Invalid Goose session ID")
                relative = prefix / identity
                folder = Path(scratch) / identity
                folder.mkdir()
                transcript = [f"# {session['name'] or identity}", f"Goose session `{identity}`"]
                source = db.execute("SELECT * FROM messages WHERE session_id = ? "
                                    "ORDER BY created_timestamp, id", (identity,))
                with (folder / f"{identity}.jsonl").open("w", encoding="utf-8") as events:
                    count = 0
                    for row in source:
                        events.write(encoded(export_message(folder, row, transcript)) + "\n")
                        count += 1
                (folder / "session.json").write_text(
                    encoded({"session": dict(session), "message_count": count}) + "\n", encoding="utf-8")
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
                    continue
                destination = output / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                folder.rename(destination)
                files.extend(entries)
                folders[(relative / f"{identity}.jsonl").as_posix()] = relative.as_posix()
                if number % 25 == 0 or number == len(sessions):
                    print(f"[{number}/{len(sessions)}] Goose sessions checked", file=sys.stderr, flush=True)
    return files, revisions, folders, len(sessions)
