"""Index recorded working directories and native forks from current, owned exports."""
from collections import defaultdict
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import traceback

from archive_index import HEX, session_key
from exporters import session_tree


def directory(agent, native, file, aliases):
    if agent == "goose":
        record = json.loads(file.read_bytes())["session"]
        if record["id"] != native:
            raise ValueError("Goose metadata owner mismatch")
        return record.get("working_dir")
    if agent == "bb":
        data = json.loads(file.read_bytes())
        if data["thread"]["id"] != native:
            raise ValueError("Workspace metadata owner mismatch")
        env = data.get("environment")
        return env.get("path") if isinstance(env, dict) else None
    # Native headers are sufficient. Do not pick up paths mentioned later
    # in arbitrary messages, tools, attachments or nested transcripts.
    with file.open("rb") as stream:
        limit = 1024 * 1024
        for _ in range(200 if agent == "claude-code" else 1):
            line = stream.readline(limit + 1)
            limit -= len(line)
            if not line or limit < 0:
                break
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                break
            if not isinstance(event, dict):
                break
            owner = session_tree.stream_identity(event)
            if owner is None:
                continue
            if owner != (agent, native) and ":".join(owner) not in aliases:
                break
            if agent == "codex" and event.get("type") == "session_meta":
                return event["payload"].get("cwd")
            if agent == "pi" or agent == "claude-code" and event.get("cwd"):
                return event.get("cwd")
    return None


def publish(db, by_hash):
    """Run inside the publication transaction, or once to upgrade a frozen seed."""
    if not db.in_transaction:
        raise ValueError("Require an atomic metadata update")
    db.execute("""CREATE TABLE IF NOT EXISTS session_context_inputs(
        source TEXT PRIMARY KEY, pin TEXT NOT NULL) WITHOUT ROWID""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS retire_context AFTER DELETE ON search_files BEGIN
        DELETE FROM session_context_inputs WHERE source=OLD.path;
        END""")
    inputs = defaultdict(set)
    # Look up evidence only after eliminating current inputs. Scanning every
    # historical ownership record on a one-session update is unnecessary.
    for path, pin, owner, raw in db.execute("""
        SELECT DISTINCT f.path,f.hash,s.owner,s.links FROM search_files f
        CROSS JOIN session_objects s USING(path,hash)
        WHERE NOT EXISTS (SELECT 1 FROM session_context_inputs i WHERE i.source=f.path AND i.pin=f.hash)
        AND s.owner IS NOT NULL AND s.links IS NOT NULL
        AND (f.path LIKE '%/current/thread.json' OR f.path LIKE '%/current/session.json'
             OR f.path LIKE '%.jsonl')"""):
        agent = owner.partition(":")[0]
        parts = path.strip("/").split("/")
        if agent in ("bb", "goose"):
            if parts[4:] != ["current", "thread.json" if agent == "bb" else "session.json"]:
                continue
        elif (agent not in {"codex", "pi", "claude-code"}
              or parts[4:] not in ([], ["current", "session.jsonl"], ["current", "rollout.jsonl"])):
            continue
        inputs[path, pin, owner].add(raw)
    fields = set()
    for (path, pin, owner), evidence in inputs.items():
        agent, native = owner.split(":", 1)
        key = session_key(path)
        machine, provider, scoped = key.split("/", 2)
        if (agent != provider or not native or not scoped.endswith(native)
                or not re.fullmatch(r"(?:[a-f0-9]{64}\.)?", scoped[:-len(native)])):
            raise ValueError("Unexpected session namespace")
        links = [edge for raw in evidence for edge in json.loads(raw)]
        aliases = {e["native"] for e in links if agent == "pi" and e["relation"] == "bridge-alias"
                   and e["owner"] == owner and e["native"].startswith("pi:")}
        file = Path(by_hash[pin])
        if not HEX.fullmatch(pin) or file.is_symlink() or not file.is_file():
            raise ValueError("Missing context input")
        cwd = directory(agent, native, file, aliases)
        if isinstance(cwd, str) and cwd and "\x00" not in cwd:
            fields.add((path, key, "working_dir", cwd))
        if agent in ("claude-code", "pi"):
            for link in links:
                if link["relation"] != "copied-from" or link["child"] not in aliases | {owner}:
                    continue
                app, parent = link["parent"].split(":", 1)
                if app != agent or not re.fullmatch(session_tree.UUID, parent):
                    continue
                source = scoped[:-len(native)] + parent
                fields.add((path, key, "source_thread_id", source))
                fields.add((path, f"{machine}/{agent}/{source}", "fork_thread_id", scoped))
    db.executemany("INSERT OR IGNORE INTO session_fields VALUES(?,?,?,?)", fields)
    db.executemany("INSERT INTO session_context_inputs VALUES(?,?)",
                   ((path, pin) for path, pin, _ in inputs))
    return dict(inspected=len(inputs), directories=sum(k == "working_dir" for _, _, k, _ in fields),
                forks=sum(k == "source_thread_id" for _, _, k, _ in fields))


def upgrade(work, objects):
    import thread_purge
    import turn_index
    with (work / "locations.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        thread_purge.require_idle(work)
        if any((work / p).exists() for p in ("fleet-pending", "pending", "drive-pending.json")):
            raise ValueError("Unfinished receipt")
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if thread_purge.indexed_scope(db, set()) is None:
                raise ValueError("Missing ownership evidence")
            files = {pin: objects / pin for pin, in db.execute("SELECT DISTINCT hash FROM search_files")}
            result = publish(db, files)
            result["message_streams"] = turn_index.upgrade_messages(db, files)
            return result


if __name__ == "__main__":
    os.umask(0o077)
    try:
        root = Path(sys.argv[1]).resolve(strict=True)
        if len(sys.argv) != 2 or any((root / p).resolve(strict=True) != root / p
                                     for p in ("work", "library/objects", "work/locations.db")):
            raise ValueError("Require a published receiver root")
        print(json.dumps(upgrade(root / "work", root / "library/objects")))
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        sys.exit(1)
