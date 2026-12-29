"""Turn postings for session exports. The immutable stream holds the text."""
import json
from pathlib import Path
import re

RANGE = re.compile(r"(.+/streams/[0-9a-f]{64})-([0-9a-f]{16})-([0-9a-f]{16})\.jsonl")


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS turn_ranges(
        source TEXT PRIMARY KEY, stream TEXT, pin TEXT, last_turn TEXT, model TEXT, effort TEXT)""")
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


def publish(db, heads, by_hash):
    groups = {}
    for row in heads:
        if "/codex-projection/" not in row["member"] or "/streams/" not in row["member"]:
            continue
        match = RANGE.fullmatch(row["path"])
        if not match:
            raise ValueError("Invalid exported rollout range")
        key, start, end = match.groups()
        groups.setdefault(key, []).append((int(start, 16), int(end, 16), row))
    if not groups:
        return
    schema(db)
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
            db.execute("INSERT INTO turn_ranges VALUES(?,?,?,?,?,?)", (path, key, row["hash"], *prior))
