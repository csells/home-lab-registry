"""Bind search metadata to the retained publication that witnessed each pin."""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from archive_index import session_key, session_day
from exporters.session_tree import timestamp_day

FORMAT = 2


def up_to_date(db):
    return (db.execute("SELECT 1 FROM sqlite_master WHERE name='revision_stream_inputs'").fetchone()
            and db.execute("SELECT 1 FROM sqlite_master WHERE name='revision_format'").fetchone()
            and [v for v, in db.execute("SELECT version FROM revision_format")] == [FORMAT])


def provider_document(path, data, agent):
    """Verify the native identity before attributing provider-specific fields."""
    from exporters.t3_sessions import folder_name
    from thread_purge import identity

    _, native_id = identity(path)
    if agent == "t3-code":
        thread = data["thread_id"]
        payload = json.loads(data["payload_json"])
        if folder_name(thread) != native_id or payload["id"] != thread:
            raise ValueError("T3 metadata owner mismatch")
        selection = payload.get("modelSelection")
        return dict(model=selection.get("model") if isinstance(selection, dict) else None,
                    project_id=data.get("project_id"), created_at=data.get("created_at"),
                    updated_at=data.get("updated_at"))
    if agent == "vscode-chat":
        if data["sessionId"] != native_id:
            raise ValueError("VS Code metadata owner mismatch")
        return dict(created_at=data.get("creationDate"), updated_at=data.get("lastMessageDate"))
    if agent == "gas-city" and data["id"] == native_id:
        return dict(application=data.get("provider"))
    raise ValueError("Session metadata owner mismatch")


def native(path, data, agent):
    owner = session_key(path)
    identity = path.split("/")[4]
    if agent == "bb":
        record = data["thread"]
        prefix = ""
        fields = {"providerId": "application", "modelOverride": "model",
                  "reasoningLevelOverride": "reasoning_effort", "projectId": "project_id"}
        links = {"parentThreadId": ("parent_thread_id", "child_thread_id"),
                 "lifecycleOwnerThreadId": ("lifecycle_owner_thread_id", "owned_thread_id"),
                 "sourceThreadId": ("source_thread_id", "fork_thread_id")}
    else:
        record = data["session"]
        # Early Goose exports kept the model name inside a JSON column.
        # Index only the same settings exposed by the current exporter.
        if isinstance(record.get("model_config_json"), str) and record["model_config_json"]:
            config = json.loads(record["model_config_json"])
            if isinstance(config, dict):
                for field in ("model_name", "reasoning_effort"):
                    if isinstance(config.get(field), str):
                        record.setdefault(field, config[field])
        prefix = identity[:-len(identity.split(".")[-1])]
        fields = {"provider_name": "model_provider", "model_name": "model",
                  "reasoning_effort": "reasoning_effort", "project_id": "project_id",
                  "working_dir": "working_dir"}
        links = {"parent_session_id": ("parent_thread_id", "child_thread_id")}
    if prefix + record["id"] != identity:
        raise ValueError("Session metadata owner mismatch")
    values = [(path, owner, target, record[key]) for key, target in fields.items()
              if isinstance(record.get(key), str) and record[key]]
    for key, (forward, inverse) in links.items():
        parent = record.get(key)
        if parent is None:
            continue
        if not isinstance(parent, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", parent):
            raise ValueError("Invalid related session ID")
        parent = prefix + parent
        values.extend([(path, owner, forward, parent),
                       (path, owner.rsplit("/", 1)[0] + "/" + parent, inverse, identity)])
    return values


def codex(path, data):
    parts = path.strip("/").split("/")
    owner = session_key(path)
    thread = data.get("thread", {})
    if thread and thread["id"] != parts[3]:
        raise ValueError("Session metadata has a different owner")
    fields = [(path, owner, key, str(thread[key])) for key in
              ("model_provider", "model", "reasoning_effort", "project_id", "agent_role")
              if thread.get(key) is not None]
    for edge in data.get("parents", []):
        if edge["child_thread_id"] != parts[3]:
            raise ValueError("Session edge has a different child")
        parent = edge["parent_thread_id"]
        fields.extend([(path, owner, "parent_thread_id", parent),
                       (path, owner.rsplit("/", 1)[0] + "/" + parent, "child_thread_id", parts[3])])
    return fields


def metadata(path, file, agent, *, revision=False):
    if agent in ("t3-code", "vscode-chat", "gas-city"):
        try:
            record = provider_document(path, json.loads(file.read_bytes()), agent)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            # An empty projection, unreadable schema or mismatched identity
            # cannot supply settings for other files in the session.
            return []
        values = []
        for name, value in record.items():
            if name in ("created_at", "updated_at"):
                if not timestamp_day(value):
                    continue
                if type(value) in (int, float):
                    value = datetime.fromtimestamp(value / 1000 if abs(value) >= 10**11 else value, timezone.utc).isoformat()
            if isinstance(value, str) and value and "\x00" not in value:
                values.append((path, session_key(path), name, value))
        return values
    data = json.loads(file.read_bytes())
    values = codex(path, data) if agent == "codex" else native(path, data, agent)
    if not revision:
        return values
    owner = session_key(path)
    record = data.get("session" if agent == "goose" else "thread") or {}
    for field, key in (("created_at", "createdAt"), ("updated_at", "updatedAt")):
        raw = record.get(key if agent == "bb" else field)
        if timestamp_day(raw):
            if type(raw) in (float, int):
                raw = datetime.fromtimestamp(raw / 1000 if abs(raw) >= 10**11 else raw, timezone.utc).isoformat()
            values.append((path, owner, field, raw))
    environment = data.get("environment")
    cwd = (environment.get("path") if agent == "bb" and isinstance(environment, dict)
           else record.get("cwd") if agent == "codex" else None)
    if isinstance(cwd, str) and cwd and "\x00" not in cwd:
        values.append((path, owner, "working_dir", cwd))
    return values


def document(row):
    parts = row["path"].strip("/").split("/")
    exported = "session_export" in row.keys() and row["session_export"]
    if len(parts) == 4 and exported and parts[1] == "vscode-chat" and parts[3].endswith(".json"):
        return True
    if len(parts) == 7 and parts[4] == "versions":
        parts = parts[:4] + ["current", parts[6]]
    if len(parts) != 6 or parts[4] != "current":
        return False
    if (parts[1], parts[5]) == ("codex", "metadata.json"):
        return True
    return exported and (parts[1], parts[5]) in {
        ("bb", "thread.json"), ("goose", "session.json"), ("t3-code", "threads.jsonl"),
        ("vscode-chat", "session.json"), ("gas-city", "raw.json")}


def version(path):
    parts = path.strip("/").split("/")
    return parts[5] if len(parts) > 6 and parts[4] == "versions" else None


def stream_settings(path, file, evidence, *, continuation=None):
    """Read settings only in the provider's own event slots, never in quoted text."""
    from thread_purge import identity
    from exporters.session_tree import member_start, stream_identity, UUID
    from session_context import directory
    agent, native_id = identity(path)
    owner = f"{agent}:{native_id}"
    if not evidence or any(key != owner or raw is None for key, raw in evidence):
        return []
    links = [edge for _, raw in evidence for edge in json.loads(raw)]
    aliases = {edge["native"] for edge in links if agent == "pi" and edge["relation"] == "bridge-alias"
               and edge["owner"] == owner and edge["native"].startswith("pi:")}
    fields = set()
    declared = set()
    scoped = session_key(path).split("/", 2)[2]
    prefix = scoped[:-len(native_id)]
    for edge in links:
        name = {"started-by": "parent_thread_id", "copied-from": "source_thread_id"}.get(edge["relation"])
        if name and edge["child"] in aliases | {owner}:
            app, parent = edge["parent"].split(":", 1)
            if app == agent and re.fullmatch(UUID, parent):
                fields.add((name, prefix + parent))
    # A bounded reader can append verified bytes to the same private file.
    # Never reuse a partial JSON line or settings from another ownership claim.
    offset = count = 0
    if continuation is not None:
        past = continuation.pop("prefix", None)
        if past and past[:3] == (path, file, evidence):
            offset, count, fields, declared = past[3:]
    with file.open("rb") as stream:
        stream.seek(offset)
        line = None
        for i, line in enumerate(stream, count):
            event = json.loads(line)
            if found := stream_identity(event):
                if ":".join(found) not in aliases | {owner}:
                    return []
                declared.add(found)
            if agent == "codex":
                item = event.get("payload")
                if i == 0 and event.get("type") == "session_meta":
                    if item["id"] != native_id:
                        raise ValueError("Wrong rollout owner")
                    for key in ("model_provider", "agent_role", "project_id"):
                        fields.add((key, item.get(key)))
                    fields.add(("working_dir", item.get("cwd")))
                if event.get("type") != "turn_context":
                    continue
                fields.add(("model", item.get("model")))
                fields.add(("reasoning_effort", item.get("effort", item.get("reasoning_effort"))))
            else:
                item = event.get("message")
                if not isinstance(item, dict) or item.get("role") != "assistant":
                    continue
                fields.add(("model_provider", item.get("provider")))
                fields.add(("model", item.get("model")))
                fields.add(("reasoning_effort", item.get("thinkingLevel", item.get("reasoning_effort"))))
        if continuation is not None and line and line.endswith(b"\n"):
            continuation["prefix"] = (path, file, evidence, stream.tell(), i + 1, fields.copy(), declared.copy())
    if not declared:
        return []
    fields.add(("working_dir", directory(agent, native_id, file, aliases)))
    if len(declared) == 1:
        _, recorded_id = next(iter(declared))
        if day := member_start(file, agent, "session.jsonl", recorded_id):
            fields.add(("started_day", day))
    return [(path, session_key(path), name, value) for name, value in fields
            if isinstance(value, str) and value and "\x00" not in value]


def schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS revision_format(version INTEGER PRIMARY KEY)")
    versions = [v for v, in db.execute("SELECT version FROM revision_format")]
    if versions not in ([], [1], [FORMAT]):
        raise ValueError("Unsupported revision metadata format")
    if versions != [FORMAT]:
        db.execute("DELETE FROM revision_format")
        db.execute("INSERT INTO revision_format VALUES(?)", (FORMAT,))
    db.execute("""CREATE TABLE IF NOT EXISTS revision_info(
        path TEXT, pin TEXT, observed TEXT, started_day TEXT,
        PRIMARY KEY(path,pin)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS revision_facts(
        source TEXT, digest TEXT, owner TEXT, field TEXT, value TEXT,
        PRIMARY KEY(source,digest,owner,field,value)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS revision_links(
        path TEXT, pin TEXT, source TEXT, digest TEXT, owner TEXT,
        PRIMARY KEY(path,pin,source,digest,owner)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS revision_stream_inputs(
        path TEXT, pin TEXT, snapshot TEXT, proof TEXT,
        PRIMARY KEY(path,pin)) WITHOUT ROWID""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS retire_stream_input AFTER DELETE ON search_versions BEGIN
        DELETE FROM revision_stream_inputs WHERE path=OLD.path AND pin=OLD.hash;
        END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS retire_head_input AFTER DELETE ON search_files BEGIN
        DELETE FROM revision_stream_inputs WHERE path=OLD.path AND pin=OLD.hash;
        END""")
    db.execute("CREATE INDEX IF NOT EXISTS revision_lookup ON revision_facts(field,value,owner)")
    db.execute("CREATE INDEX IF NOT EXISTS revision_origin ON revision_links(source,digest)")
    db.execute("""CREATE VIEW IF NOT EXISTS revision_fields AS
        SELECT path,pin,source,digest,field,value
        FROM revision_links JOIN revision_facts USING(source,digest,owner) WHERE field<>''""")
    for table in ("search_files", "search_versions"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS retire_revision_{table} AFTER DELETE ON {table} BEGIN
            DELETE FROM revision_info WHERE path=OLD.path AND pin=OLD.hash;
            DELETE FROM revision_links WHERE path=OLD.path AND pin=OLD.hash;
            DELETE FROM revision_links WHERE source=OLD.path AND digest=OLD.hash;
            DELETE FROM revision_facts WHERE source=OLD.path AND digest=OLD.hash;
            END""")


def publish(db, observations, heads, historical, by_hash, *, input_files=None):
    """Use the last observation of each pin. Sparse receipts do not imply sibling metadata.

    Retain document evidence once, including inverse edges. On subsequent
    updates only parse new inputs. An empty field marks an examined input.
    """
    from latest_search import reconcile_catalog
    if not db.in_transaction:
        raise ValueError("Revision fields require the publication transaction")
    schema(db)
    indexed = set(historical) | {(row["path"], row["hash"]) for row in heads}
    latest = {}
    sources = defaultdict(set)
    streams = set()
    bridges = set(map(tuple, db.execute("""SELECT DISTINCT path,hash FROM session_objects
        WHERE owner LIKE 'pi:%' AND links LIKE '%bridge-alias%'""")))
    for row in observations:
        path, pin = key = row["path"], row["hash"]
        if key not in indexed:
            continue
        stamp = row["stamp"], row["snapshot"]
        if key not in latest or stamp > latest[key]:
            latest[key] = stamp
        if document(row):
            sources[stamp].add(key)
        elif (key in historical or key in bridges) and row["session_export"] and path.endswith(".jsonl"):
            parts = path.strip("/").split("/")
            if parts[1] in ("codex", "claude-code", "pi") and (
                    len(parts) == 4 or parts[4:] in (["current", "session.jsonl"], ["current", "rollout.jsonl"])):
                streams.add(key)
    cache = defaultdict(set)
    for source, digest, owner, field, value in db.execute("SELECT * FROM revision_facts"):
        cache[source, digest].add((owner, field, value))
    # A new observation of identical bytes may have different ownership evidence.
    # Bind the cache to the same publication used to describe the retained result.
    prior = {(p, h): (s, v) for p, h, s, v in db.execute("SELECT * FROM revision_stream_inputs")}
    stream_evidence = {}
    bindings = []
    for path, digest in streams:
        sid = latest[path, digest][1]
        evidence = db.execute("""SELECT DISTINCT owner,links FROM session_objects
            WHERE path=? AND snapshot=? AND hash=? ORDER BY owner,links""", (path, sid, digest)).fetchall()
        stream_evidence[path, digest] = list(map(tuple, evidence))
        proof = hashlib.sha256(b"stream-v2\0" + json.dumps(stream_evidence[path, digest]).encode()).hexdigest()
        bindings.append((path, digest, sid, proof))
        if prior.get((path, digest)) != (sid, proof):
            cache.pop((path, digest), None)
            db.execute("DELETE FROM revision_facts WHERE source=? AND digest=?", (path, digest))
    reconcile_catalog(db, "revision_stream_inputs", bindings)
    inputs = streams.union(*sources.values())
    pending = inputs - cache.keys()
    files = (input_files(frozenset(pending), streams) if input_files else
             ((key, Path(by_hash[key[1]]), None) for key in tuple(pending)))
    for (source, digest), file, continuation in files:
        pending.remove((source, digest))
        if (source, digest) in streams:
            try:
                values = stream_settings(source, file, stream_evidence[source, digest], continuation=continuation)
            except (ValueError, KeyError, AttributeError, TypeError, RecursionError):
                # No partial attribution for malformed or unowned streams.
                values = []
        else:
            values = metadata(source, file, source.split("/")[2], revision=True)
        facts = {(owner, field, value) for _, owner, field, value in values} or {(session_key(source), "", "")}
        cache[source, digest] = facts
        db.executemany("INSERT INTO revision_facts VALUES(?,?,?,?,?)",
                       ((source, digest, *fact) for fact in sorted(facts)))
    if pending:
        raise ValueError("Incomplete revision inputs")
    db.executemany("DELETE FROM revision_facts WHERE source=? AND digest=?", cache.keys() - inputs)

    related = defaultdict(set)
    for stamp, documents in sources.items():
        for source, digest in documents:
            for owner, field, value in cache[source, digest]:
                # A version directory is local to one owner. Its name does
                # not identify the corresponding revision of another thread.
                if version(source) is None or owner == session_key(source):
                    related[stamp, owner, version(source)].add((source, digest))
    info, links = [], set()
    for (path, pin), stamp in latest.items():
        owner = session_key(path)
        days = set()
        evidence = related.get((stamp, owner, version(path)), set())
        if (path, pin) in streams:
            evidence = evidence | {(path, pin)}
        for source, digest in evidence:
            if source == path and digest != pin:
                continue
            links.add((path, pin, source, digest, owner))
            for target, field, value in cache[source, digest]:
                if target == owner and field in ("created_at", "started_day"):
                    days.add(timestamp_day(value))
        day = next(iter(days)) if len(days) == 1 else session_day(path)
        info.append((path, pin, stamp[0], day))
    reconcile_catalog(db, "revision_info", info)
    reconcile_catalog(db, "revision_links", links)
