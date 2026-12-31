"""Project a consistent Goose history into standalone session folders."""

import base64
from collections import Counter
from contextlib import nullcontext
import hashlib
import json
import marshal
from pathlib import Path
import re
import sqlite3
import sys
import shutil
import tempfile

if __package__:
    from .session_files import read_exact, readonly_store, require_space, settled_store, sqlite_source_copy, states
    from .mac_conversations import secret
else:
    from session_files import read_exact, readonly_store, require_space, settled_store, sqlite_source_copy, states
    from mac_conversations import secret


def encoded(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def copy_asset(data, block, destination, captured, reserve):
    """Only a typed, direct child of the store's own attachment directory."""
    name = block.get("path")
    if not isinstance(name, str) or not re.fullmatch(r"attachments/[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):
        return False
    path = Path(name)
    if secret(path.name) or re.search(r"\.(?:db|sqlite\d*)(?:-wal|-shm|-journal)?$", path.name, re.I):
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


def check_message_counts(db, store, observed):
    """Compare each session, including empty sessions and reused revisions."""
    prefix = hashlib.sha256(store.encode()).hexdigest() + "." if store else ""
    expected = {prefix + row[0]: 0 for row in db.execute("SELECT id FROM sessions")}
    for owner, count in db.execute("SELECT session_id, count(*) FROM messages GROUP BY session_id"):
        if not isinstance(owner, str) or prefix + owner not in expected:
            raise ValueError("Goose message without a session")
        expected[prefix + owner] = count
    if expected != observed or any(type(count) is not int for count in observed.values()):
        raise ValueError("Goose per-session message counts differ from the source")


def capture(db_path: Path, output: Path, prefix: Path, previous: dict, *, store=None, census=None,
            continuity=None, reserve=0, sparse=False, checkpoint=None, metrics=None) -> tuple:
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
    snapshot = nullcontext(db_path) if sparse else sqlite_source_copy(db_path, output, reserve=reserve)
    with (snapshot as source,
          readonly_store(source) as db):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        if sparse:
            if __package__:
                from .session_files import check_store_schema
            else:
                from session_files import check_store_schema
            check_store_schema(db, "goose")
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
                sql = "SELECT * FROM messages WHERE session_id = ? ORDER BY created_timestamp, id"
                old = continuity[1].get("rows", {}).get(identity) if continuity else None
                revision = None
                if sparse and continuity:
                    # A write to a different session invalidates the database
                    # generation. Compare typed source values without rendering
                    # unchanged transcripts, messages or tool results.
                    digest = hashlib.sha256(b"goose-session-v2")
                    digest.update(marshal.dumps((session.keys(), tuple(session)), 2))
                    cursor = db.execute(sql, (native_id,))
                    digest.update(marshal.dumps(tuple(c[0] for c in cursor.description), 2))
                    count = 0
                    for count, row in enumerate(cursor, 1):
                        payload = marshal.dumps(tuple(row), 2)
                        digest.update(payload)
                        if metrics is not None:
                            metrics["verified_rows"] += 1
                            metrics["verified_row_bytes"] += len(payload)
                    revision = digest.hexdigest()
                    if checkpoint and old and old.get("revision") == revision and old["count"] == count:
                        pins = checkpoint.get(identity, {})
                        # External file contents can change independently of SQLite.
                        if (str(relative / "session.json") in pins and pins.items() <= previous.items()
                                and not any("/attachments/" in name for name in pins)):
                            revisions.update(pins)
                            continuity[0]["rows"][identity] = old
                            census[identity] = count
                            observed += count
                            continue
                folder = Path(scratch) / identity
                folder.mkdir()
                transcript = [f"# {session['name'] or native_id}", f"Goose session `{native_id}`"]
                source = db.execute(sql, (native_id,))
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
                    if revision:
                        current["rows"][identity]["revision"] = revision
                    replaced = f"{identity} after {old['count']} {old['sha256'][:12]}" if old else None
                    if not intact and replaced not in current["rewritten"]:
                        current["rewritten"].append(replaced)
                observed += count
                metadata = dict(session)
                if census is not None or sparse:
                    if census is not None:
                        census[identity] = count
                    # Recipe parameters, model settings and extension state are
                    # not conversation rows. Never enroll them by discovery.
                    metadata = {k: metadata[k] for k in (
                        "id", "name", "created_at", "updated_at", "archived_at",
                        "session_type", "parent_session_id") if k in metadata}
                if sparse:
                    for key in ("working_dir", "project_id"):
                        if key in session.keys() and isinstance(session[key], str) and session[key]:
                            metadata[key] = session[key]
                    if "provider_name" in session.keys() and session["provider_name"]:
                        metadata["provider_name"] = session["provider_name"]
                    if "model_config_json" in session.keys() and session["model_config_json"]:
                        config = json.loads(session["model_config_json"])
                        if isinstance(config, dict):
                            for key in ("model_name", "reasoning_effort"):
                                if isinstance(config.get(key), str):
                                    metadata[key] = config[key]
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
                if sparse:
                    for item in entries:
                        if previous.get(item["path"]) == item["sha256"]:
                            continue
                        target = output / item["path"]
                        target.parent.mkdir(parents=True, exist_ok=True)
                        (folder / Path(item["path"]).relative_to(relative)).rename(target)
                        files.append(item)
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
        if sparse:
            check_message_counts(db, store, census)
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

def generation(path):
    state = settled_store(path)
    if not state:
        return None
    root = path.parent.parent
    directory = root / "attachments"
    if directory.is_symlink():
        return None
    assets = {}
    if directory.is_dir():
        names = {item.relative_to(root) for item in directory.iterdir()}
        if any(not (root / name).is_file() for name in names):
            return None
        assets = states(root, names, set())
    return hashlib.sha256(repr((state, sorted(assets.items()))).encode()).hexdigest()


def incremental(path, output, previous, store, census, current, prior, coverage, checkpoint, reserve):
    """Only trust settled, fully reconciled stores. A missing member requests repair."""
    key = store or "default"
    prefix = Path("goose/sessions")
    metrics = coverage.setdefault("verification", dict(verified_rows=0, verified_row_bytes=0, reused_stores=0))
    before = generation(path)
    old = checkpoint.get("goose_stores", {}).get(key)
    receipts = coverage.setdefault("goose_stores", {})
    if (before and coverage["member_pass"] and old and old.get("format") == 2 and old["generation"] == before
            and old["members"].items() <= previous.items() and generation(path) == before):
        counts = {owner: item["count"] for owner, item in old["rows"].items()}
        with readonly_store(path) as db:
            check_message_counts(db, store, counts)
        metrics["reused_stores"] += 1
        receipts[key] = old
        current["rows"].update(old["rows"])
        census.update(counts)
        return [], old["members"], {}, len(census)
    issues = len(current["issues"])
    per_owner = {}
    if old and coverage["member_pass"]:
        for name, digest in old["members"].items():
            owner = Path(name).relative_to(prefix).parts[0]
            per_owner.setdefault(owner, {})[name] = digest
        prior = dict(prior, rows=old["rows"])
    result = capture(path, output, prefix, previous, sparse=True, store=store, census=census,
                     continuity=(current, prior), reserve=reserve, checkpoint=per_owner, metrics=metrics)
    if before and len(current["issues"]) == issues and before == generation(path):
        receipts[key] = dict(format=2, generation=before, members=result[1],
                             rows={k: current["rows"][k] for k in census})
    return result
