"""Turn postings for session exports. The immutable stream holds the text."""
import hashlib
import json
from pathlib import Path
import re

RANGE = re.compile(r"(.+/streams/[0-9a-f]{64})-([0-9a-f]{16})-([0-9a-f]{16})\.jsonl")


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS turn_gaps(
        source TEXT PRIMARY KEY, reason TEXT NOT NULL)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS retire_gap AFTER DELETE ON search_files BEGIN
        DELETE FROM turn_gaps WHERE source=OLD.path;
        END""")
    db.execute("""CREATE TABLE IF NOT EXISTS turn_ranges(
        source TEXT PRIMARY KEY, stream TEXT, pin TEXT, last_turn TEXT, model TEXT, effort TEXT,
        message_format INTEGER NOT NULL DEFAULT 0)""")
    if "message_format" not in {row[1] for row in db.execute("PRAGMA table_info(turn_ranges)")}:
        db.execute("ALTER TABLE turn_ranges ADD COLUMN message_format INTEGER NOT NULL DEFAULT 0")
    db.execute("CREATE INDEX IF NOT EXISTS by_stream ON turn_ranges(stream)")
    db.execute("""CREATE TABLE IF NOT EXISTS turn_events(
        id INTEGER PRIMARY KEY, source TEXT, offset INTEGER, turn_id TEXT, model TEXT, effort TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS event_source ON turn_events(source)")
    db.execute("CREATE INDEX IF NOT EXISTS event_turn ON turn_events(turn_id,model,effort)")
    db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS turn_terms USING fts5(
        words, content='', contentless_delete=1)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS retire_events AFTER DELETE ON turn_ranges BEGIN
        DELETE FROM turn_terms WHERE rowid IN (SELECT id FROM turn_events WHERE source=OLD.source);
        DELETE FROM turn_events WHERE source=OLD.source;
        DELETE FROM turn_settings WHERE source=OLD.source;
        END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS retire_stream AFTER DELETE ON search_files BEGIN
        DELETE FROM turn_ranges WHERE source=OLD.path;
        END""")


def searchable(payload):
    if payload.get("type") == "message":
        return "\n".join(item["text"] for item in payload.get("content", [])
                         if isinstance(item, dict) and isinstance(item.get("text"), str))
    return "\n".join(payload[k] for k in ("name", "arguments", "input", "output")
                     if isinstance(payload.get(k), str))


def index_span(db, path, local, prior):
    turn, model, effort = prior
    with Path(local).open("rb") as stream:
        offset = 0
        for line in stream:
            event = json.loads(line)
            kind, data = event["type"], event["payload"]
            if kind == "turn_context":
                turn, model = data.get("turn_id"), data.get("model")
                effort = data.get("effort", data.get("reasoning_effort"))
                db.execute("INSERT INTO turn_settings VALUES(?,?,?,?,?)", (path, offset, turn, model, effort))
            elif kind == "event_msg" and data.get("type") == "task_started":
                turn, model, effort = data.get("turn_id"), None, None
            elif kind == "event_msg" and data.get("type") in ("task_complete", "turn_aborted"):
                turn = model = effort = None
            elif kind == "response_item" and turn and data.get("turn_id", turn) == turn:
                words = searchable(data)
                if words:
                    row = db.execute("INSERT INTO turn_events(source,offset,turn_id,model,effort) VALUES(?,?,?,?,?)",
                                     (path, offset, turn, model, effort))
                    db.execute("INSERT INTO turn_terms(rowid,words) VALUES(?,?)", (row.lastrowid, words))
            offset += len(line)
    return turn, model, effort


def message_words(application, content):
    """Only visible text and native assistant tool calls belong to this posting."""
    if isinstance(content, str):
        return content
    words = []
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            words.append(block["text"])
        elif (application, kind) in (("pi", "toolCall"), ("claude-code", "tool_use")):
            if isinstance(block.get("name"), str):
                words.append(block["name"])
            args = block.get("arguments" if application == "pi" else "input")
            if isinstance(args, (dict, list, str)):
                words.append(json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args)
    return "\n".join(words)


def index_messages(db, row, local):
    """Follow Pi branch ancestry. Never attach a sibling's settings to a message."""
    from archive_index import session_key
    path = row["path"]
    application = path.split("/")[2]
    if db.execute("SELECT 1 FROM turn_ranges WHERE source=? AND pin=?", (path, row["hash"])).fetchone():
        return
    db.execute("DELETE FROM turn_ranges WHERE source=?", (path,))
    branches = {}
    settings = set()
    with Path(local).open("rb") as stream:
        offset = 0
        for line in stream:
            start = offset
            offset += len(line)
            event = json.loads(line)
            level = None
            if application == "pi" and isinstance(event.get("id"), str):
                level = branches.get(event.get("parentId"))
                if event.get("type") == "thinking_level_change":
                    level = event.get("thinkingLevel")
                branches[event["id"]] = level
            message = event.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            content = message_words(application, message.get("content"))
            model = message.get("model")
            effort = message.get("thinkingLevel", message.get("reasoning_effort", level))
            turn = event.get("turnId")
            for field, value in (("model_provider", message.get("provider")), ("model", model),
                                 ("reasoning_effort", effort)):
                if isinstance(value, str) and value:
                    settings.add((field, value))
            if not content or not isinstance(model, str) or not model:
                continue
            result = db.execute("INSERT INTO turn_events(source,offset,turn_id,model,effort) VALUES(?,?,?,?,?)",
                                (path, start, turn if isinstance(turn, str) else None, model,
                                 effort if isinstance(effort, str) else None))
            db.execute("INSERT INTO turn_terms(rowid,words) VALUES(?,?)", (result.lastrowid, content))
    db.executemany("INSERT OR IGNORE INTO session_fields VALUES(?,?,?,?)",
                   ((path, session_key(path), field, value) for field, value in settings))
    db.execute("INSERT INTO turn_ranges(source,stream,pin,message_format) VALUES(?,?,?,1)",
               (path, path, row["hash"]))


def upgrade_messages(db, by_hash):
    """Explicit frozen-catalog migration. Never scan old payloads during a purge."""
    from archive_index import HEX
    if not db.in_transaction:
        raise ValueError("Require an atomic message upgrade")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='turn_ranges'").fetchone():
        return 0
    schema(db)
    pending = list(db.execute("""
        SELECT r.source,r.pin,f.hash FROM turn_ranges r
        LEFT JOIN search_files f ON f.path=r.source
        WHERE r.message_format=0 AND r.stream=r.source"""))
    upgraded = 0
    for path, pin, current in pending:
        if path.split("/")[2] not in {"pi", "claude-code"}:
            continue
        if current != pin:
            raise ValueError("Message index points to a different revision")
        file = Path(by_hash[pin])
        if not HEX.fullmatch(pin) or file.is_symlink() or not file.is_file():
            raise ValueError("Invalid message object")
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                raise ValueError("Message pin changed")
        db.execute("DELETE FROM turn_ranges WHERE source=?", (path,))
        index_messages(db, {"path": path, "hash": pin}, file)
        upgraded += 1
    return upgraded


def rollout_settings(db, path):
    """Expose the settings recorded in a verified native rollout at session scope."""
    from archive_index import session_key

    owner = session_key(path)
    fields = {(path, owner, key, value)
              for model, effort in db.execute("SELECT DISTINCT model,effort FROM turn_settings WHERE source=?", (path,))
              for key, value in (("model", model), ("reasoning_effort", effort))
              if isinstance(value, str) and value and "\x00" not in value}
    db.executemany("INSERT OR IGNORE INTO session_fields VALUES(?,?,?,?)", sorted(fields))


def native_rollout(db, row, local):
    from archive_index import session_key
    from thread_purge import identity

    path = row["path"]
    if db.execute("SELECT 1 FROM turn_ranges WHERE source=? AND pin=?", (path, row["hash"])).fetchone():
        return
    with Path(local).open("rb") as source:
        first = json.loads(source.readline())
    meta = first.get("payload")
    if first.get("type") == "thread.started" and ("codex", first.get("thread_id")) == identity(path):
        db.execute("INSERT OR REPLACE INTO turn_gaps VALUES(?,?)", (path, "settings_unavailable"))
        return
    if (first.get("type") != "session_meta" or not isinstance(meta, dict)
            or ("codex", meta.get("id")) != identity(path)):
        db.execute("INSERT OR REPLACE INTO turn_gaps VALUES(?,?)", (path, "unverified_header"))
        return
    owner = session_key(path)
    fields = [(path, owner, k, meta[k]) for k in ("model_provider", "agent_role", "project_id")
              if isinstance(meta.get(k), str) and meta[k]]
    for key, forward, inverse in (("parent_thread_id", "parent_thread_id", "child_thread_id"),
                                  ("forked_from_id", "source_thread_id", "fork_thread_id")):
        parent = meta.get(key)
        if isinstance(parent, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", parent):
            scope, child = owner.rsplit("/", 1)
            prefix = child[:-len(meta["id"])]
            fields.extend([(path, owner, forward, prefix + parent), (path, scope + "/" + prefix + parent, inverse, child)])
    db.executemany("INSERT OR IGNORE INTO session_fields VALUES(?,?,?,?)", fields)
    last = index_span(db, path, local, (None, None, None))
    rollout_settings(db, path)
    db.execute("INSERT INTO turn_ranges(source,stream,pin,last_turn,model,effort) VALUES(?,?,?,?,?,?)",
               (path, path, row["hash"], *last))


def publish(db, heads, by_hash):
    groups = {}
    messages = []
    for row in heads:
        parts = row["path"].split("/")
        if ("session_export" in row.keys() and row["session_export"] and len(parts) >= 5
                and parts[2] in {"pi", "claude-code", "codex"} and row["path"].endswith(".jsonl")
                and (len(parts) == 5 or parts[5:] in (["current", "session.jsonl"], ["current", "rollout.jsonl"]))):
            messages.append(row)
        if "/codex-projection/" not in row["member"] or "/streams/" not in row["member"]:
            continue
        match = RANGE.fullmatch(row["path"])
        if not match:
            raise ValueError("Invalid exported rollout range")
        key, start, end = match.groups()
        groups.setdefault(key, []).append((int(start, 16), int(end, 16), row))
    if not groups and not messages:
        return
    schema(db)
    for row in messages:
        db.execute("SAVEPOINT native_messages")
        try:
            indexer = native_rollout if row["path"].split("/")[2] == "codex" else index_messages
            indexer(db, row, by_hash[row["hash"]])
        except (ValueError, KeyError, AttributeError, TypeError, RecursionError):
            db.execute("ROLLBACK TO native_messages")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='seed'").fetchone():
                raise
            # Preserve historical bytes and full text without attributing
            # settings across a malformed record or an incomplete final line.
            db.execute("INSERT OR REPLACE INTO turn_gaps VALUES(?,?)", (row["path"], "unparsed_stream"))
        db.execute("RELEASE native_messages")
    for key, ranges in groups.items():
        prior = (None, None, None)
        position = 0
        changed = False
        for start, end, row in sorted(ranges, key=lambda r: r[:2]):
            path = row["path"]
            if start != position or end - start != row["bytes"]:
                raise ValueError("Incomplete or overlapping rollout ranges")
            position = end
            saved = db.execute("SELECT last_turn,model,effort FROM turn_ranges WHERE source=? AND pin=?",
                               (path, row["hash"])).fetchone()
            if not changed and saved:
                prior = tuple(saved)
                continue
            changed = True
            db.execute("DELETE FROM turn_ranges WHERE source=?", (path,))
            db.execute("DELETE FROM turn_settings WHERE source=?", (path,))
            prior = index_span(db, path, by_hash[row["hash"]], prior)
            db.execute("INSERT INTO turn_ranges(source,stream,pin,last_turn,model,effort) VALUES(?,?,?,?,?,?)",
                       (path, key, row["hash"], *prior))
