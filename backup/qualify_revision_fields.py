"""Compare indexed fields and both readers with retained native metadata, without logging content."""
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import traceback

from archive_index import session_key
from archive_query import query
from exporters.session_tree import timestamp_day


def require(ok):
    if not ok:
        raise ValueError("Revision evidence mismatch")


def qualify_policy(work, policy):
    """Audit a private revision index against an independent exclusion set."""
    from archive_index import HEX
    from prepare_session_archive import verify_exclusions
    from thread_purge import exclusions, require_idle

    initial = policy.read_bytes()
    tokens = json.loads(initial)
    require(isinstance(tokens, list) and tokens and all(isinstance(t, str) and HEX.fullmatch(t) for t in tokens))
    blocked = set(tokens)
    require(len(tokens) == len(blocked))
    require_idle(work)
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        require(exclusions(db) == blocked)
        verify_exclusions(db, blocked)
        eligible = set(db.execute("SELECT path,hash FROM files"))
        observations, = db.execute("SELECT count(*) FROM files").fetchone()
        heads = set(db.execute("SELECT path,hash FROM search_files"))
        history = set(db.execute("SELECT path,hash FROM search_versions"))
        visible = set(db.execute("SELECT path,pin FROM revision_info"))
        require(heads and history and heads.isdisjoint(history))
        require(visible == heads | history and visible <= eligible)
        for table, columns in (("revision_links", "path,pin"), ("revision_links", "source,digest"),
                               ("revision_facts", "source,digest"), ("revision_stream_inputs", "path,pin")):
            require(all(pair in visible for pair in db.execute(f"SELECT DISTINCT {columns} FROM {table}")))
        require_idle(work)
        require(initial == policy.read_bytes())
        return dict(exclusions=len(blocked), observations=observations, current=len(heads), historical=len(history))


def original(app, data):
    if app == "bb":
        t = data["thread"]
        return t.get("modelOverride"), t.get("createdAt"), t.get("updatedAt"), [t.get("parentThreadId")]
    if app == "codex":
        t = data.get("thread") or {}
        return t.get("model"), t.get("created_at"), t.get("updated_at"), [
            edge["parent_thread_id"] for edge in data.get("parents", [])]
    t = data["session"]
    cfg = json.loads(t["model_config_json"]) if t.get("model_config_json") else {}
    return (t.get("model_name", cfg.get("model_name") if isinstance(cfg, dict) else None),
            t.get("created_at"), t.get("updated_at"), [t.get("parent_session_id")])


def check_rollout_settings(db, work, library, counts, compare):
    rows = db.execute("""SELECT f.path,f.hash FROM search_files f JOIN turn_ranges r
                         ON r.source=f.path AND r.pin=f.hash WHERE r.stream=r.source""")
    for path, pin in rows:
        machine, agent, identity = session_key(path).split("/", 2)
        if agent != "codex":
            continue
        raw = (library / "objects" / pin).read_bytes()
        require(hashlib.sha256(raw).hexdigest() == pin)
        models = set()
        for line in raw.splitlines():
            item = json.loads(line)
            if item["type"] == "turn_context" and item["payload"].get("model"):
                models.add(item["payload"]["model"])
        for model in sorted(models):
            req = dict(op="collection-search", path="/", query="mime:*", session_id=identity,
                       provider=agent, machine=machine, model=model)
            result = query(work, dict(req, include_sessions=True))
            matched = [hit for hit in result["entries"] if (hit["path"], hit["pin"]) == (path, pin)]
            require(len(matched) == 1 and models <= set(matched[0]["session"]["current_fields"]["model"]))
            counts["rollout_models"] += 1
            if compare:
                compare(req, result)
                counts["browser"] += 1


def qualify_streams(work, library, compare=None):
    """Check retained event text and model filters against the same native bytes."""
    from datetime import date, timedelta
    from exporters.session_tree import stream_identity
    counts = Counter()
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        check_rollout_settings(db, work, library, counts, compare)
        models = {v for v, in db.execute("SELECT DISTINCT value FROM revision_fields WHERE field='model'")}
        day, = db.execute("SELECT min(started_day) FROM revision_info").fetchone()
        rows = db.execute("""SELECT i.path,i.pin,i.started_day FROM revision_info i
            JOIN search_versions v ON i.path=v.path AND i.pin=v.hash WHERE i.path LIKE '%.jsonl'""")
        for path, pin, started in rows:
            machine, app, identity = session_key(path).split("/", 2)
            if app not in ("pi", "claude-code", "codex"):
                continue
            actual_models = set()
            parents = set()
            native_dates = set()
            digest = hashlib.sha256()
            contains = False
            with (library / "objects" / pin).open("rb") as stream:
                for line in stream:
                    digest.update(line)
                    event = json.loads(line)
                    contains |= b'"message"' in line
                    if app == "pi" and stream_identity(event):
                        native_dates.add(timestamp_day(event.get("timestamp")))
                    if app == "codex":
                        if event.get("type") == "session_meta" and event["payload"].get("parent_thread_id"):
                            parents.add(event["payload"]["parent_thread_id"])
                        if event.get("type") != "turn_context":
                            continue
                        record = event["payload"]
                    else:
                        record = event.get("message")
                        if not isinstance(record, dict) or record.get("role") != "assistant":
                            continue
                    if isinstance(record.get("model"), str) and record["model"]:
                        actual_models.add(record["model"])
            require(digest.hexdigest() == pin)
            if not contains:
                continue
            base = dict(op="collection-search", path="/", query="message", history=True, provider=app,
                        machine=machine, session_id=identity)
            if started:
                base.update(started_from=started, started_through=started)
            if app == "pi" and len(native_dates) == 1:
                require(started in native_dates)
            if actual_models:
                base["model"] = min(actual_models)
            if parents:
                base["parent_thread_id"] = min(parents)
            cases = [(base, True)]
            if models - actual_models:
                cases.append((dict(base, model=min(models - actual_models)), False))
            if not started and day:
                cases.append((dict(base, started_from=day), False))
            if started:
                tomorrow = (date.fromisoformat(started) + timedelta(days=1)).isoformat()
                cases.append((dict(base, started_from=tomorrow, started_through=tomorrow), False))
            for request, positive in cases:
                result = query(work, dict(request, include_providers=True))
                require(result["total"] == len(result["entries"]))
                hits = [e for e in result["entries"] if (e["path"], e["pin"]) == (path, pin)]
                require(len(hits) == int(positive))
                if positive:
                    session = hits[0]["session"]
                    require(session["metadata_scope"] == "revision" and session["started_day"] == started)
                    require(set(session["revision_fields"].get("model", ())) == actual_models)
                    counts[app] += 1
                else:
                    counts["negative"] += 1
                if compare:
                    compare(request, result)
                    counts["browser"] += 1
    require(all(counts[k] for k in ("pi", "claude-code", "codex", "negative")))
    return dict(counts)


def qualify_providers(work, library, compare=None):
    """Cross-check the smaller providers using native IDs and settings."""
    from datetime import date, timedelta
    from thread_purge import identity

    counts = Counter()
    checks = []
    providers = {"t3-code", "vscode-chat", "spork", "worker-recorder", "gas-city"}
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        fields = defaultdict(set)
        for owner, field, value in db.execute("SELECT owner,field,value FROM session_fields"):
            fields[owner, field].add(value)
        current = defaultdict(set)
        for path, pin in db.execute("SELECT path,hash FROM search_files"):
            current[session_key(path)].add((path, pin))
        for owner, members in current.items():
            machine, agent, scoped = owner.split("/", 2)
            if agent not in providers:
                continue
            req = dict(op="collection-search", path="/", query="mime:*", machine=machine,
                       provider=agent, session_id=scoped)
            if agent in ("spork", "vscode-chat"):
                require(len(members) == 1)
            selected = False
            for path, pin in members:
                raw = (library / "objects" / pin).read_bytes()
                require(hashlib.sha256(raw).hexdigest() == pin)
                _, native_id = identity(path)
                if agent == "t3-code" and path.endswith("/threads.jsonl"):
                    row = json.loads(raw)
                    payload = json.loads(row["payload_json"])
                    encoded = "encoded-" + row["thread_id"].encode().hex()
                    require(payload["id"] == row["thread_id"] and native_id in (row["thread_id"], encoded))
                    counts["encoded"] += int(native_id == encoded)
                    model = payload["modelSelection"]["model"]
                    require(fields[owner, "model"] == {model})
                    require(fields[owner, "project_id"] == {row["project_id"]})
                    req.update(model=model, project_id=row["project_id"])
                    day = timestamp_day(row["created_at"])
                    selected = True
                elif agent == "gas-city":
                    record = json.loads(raw)
                    require(record["id"] == native_id)
                    value = record.get("provider")
                    require(fields[owner, "application"] == ({value} if value else set()))
                    if value:
                        req.update(application=value)
                        selected = True
                    continue
                elif agent == "vscode-chat":
                    record = json.loads(raw)
                    require(record["sessionId"] == native_id)
                    day = timestamp_day(record["creationDate"])
                    require({timestamp_day(v) for v in fields[owner, "updated_at"]} ==
                            {timestamp_day(record["lastMessageDate"])})
                    selected = True
                else:
                    continue
                require(day and {timestamp_day(v) for v in fields[owner, "created_at"]} == {day})
                req.update(started_from=day, started_through=day)
            counts[agent] += 1
            if agent == "t3-code":
                require(selected)
            elif counts[agent + "_control"] or (agent == "gas-city" and not selected):
                continue
            counts[agent + "_control"] += 1
            checks.append((req, members))
            if "started_from" in req:
                tomorrow = (date.fromisoformat(req["started_from"]) + timedelta(days=1)).isoformat()
                checks.append((dict(req, started_from=tomorrow, started_through=tomorrow), set()))
            if agent == "t3-code":
                other = next((v for (_, f), values in fields.items() if f == "model"
                              for v in values if v != req["model"]), None)
                if other:
                    checks.append((dict(req, model=other), set()))
    require(all(counts[k + "_control"] for k in providers) and counts["encoded"])
    for req, expected in checks:
        result = query(work, dict(req, include_sessions=True))
        require(result["total"] == len(expected))
        require({(hit["path"], hit["pin"]) for hit in result["entries"]} == expected)
        for hit in result["entries"]:
            session = hit["session"]
            require(session["metadata_scope"] == "current" and session["provider"] == req["provider"])
            for field in ("model", "application", "project_id"):
                if field in req:
                    require(session["current_fields"][field] == [req[field]])
        counts["positive" if expected else "negative"] += 1
        if compare:
            compare(req, result)
            counts["browser"] += 1
    return dict(counts)


def sample_metadata(dated, current, retained, facts, receipt, per_group=12):
    """Supplement the main session draw with provider and metadata-change checks."""
    import random
    from hourly_recovery import pin

    rng = random.Random("revision-controls-v1/" + pin(receipt))
    groups = defaultdict(list)
    for pair in sorted(dated):
        path, digest = pair
        parts = path.split("/")
        if len(parts) != 7 or parts[5] != "current" or (parts[2], parts[6]) not in (
                ("bb", "thread.json"), ("codex", "metadata.json"), ("goose", "session.json")):
            continue
        groups[parts[2], pair in retained, ""].append(pair)
        if pair not in retained or path not in current:
            continue
        for key in ("model", "parent_thread_id", "reasoning_effort"):
            old = facts[path, digest, key]
            new = facts[path, current[path], key]
            if new - old:
                groups[parts[2], True, key, bool(old - new)].append(pair)
    chosen = set()
    for key, members in sorted(groups.items()):
        chosen.update(rng.sample(members, min(1 if key[2] else per_group, len(members))))
    # Verify both sides of each selected change against their own immutable bytes.
    chosen.update((path, current[path]) for path, _ in list(chosen) if path in current)
    require(chosen)
    return chosen


def qualify(work, library, compare=None, *, receipt=None, guard=None):
    counts = Counter()
    controls = {}
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        current = dict(db.execute("SELECT path,hash FROM search_files"))
        retained = set(db.execute("SELECT path,hash FROM search_versions"))
        dated = {(p, h): day for p, h, day in db.execute("SELECT path,pin,started_day FROM revision_info")}
        require(set(dated) == retained | set(current.items()))
        facts = defaultdict(set)
        for p, h, k, v in db.execute("SELECT path,pin,field,value FROM revision_fields WHERE path=source AND pin=digest"):
            facts[p, h, k].add(v)
        selected = dated if receipt is None else sample_metadata(dated, current, retained, facts, receipt)
        for path, pin in sorted(selected):
            day = dated[path, pin]
            parts = path.split("/")
            if len(parts) != 7 or parts[5] != "current" or (parts[2], parts[6]) not in (
                    ("bb", "thread.json"), ("codex", "metadata.json"), ("goose", "session.json")):
                continue
            app = parts[2]
            if guard:
                guard()
            raw = (library / "objects" / pin).read_bytes()
            require(hashlib.sha256(raw).hexdigest() == pin)
            data = json.loads(raw)
            model, start, end, parents = original(app, data)
            prefix = parts[4].rpartition(".")[0] + "." if "." in parts[4] else ""
            require(facts[path, pin, "parent_thread_id"] == {prefix + p for p in parents if p})
            require(facts[path, pin, "model"] == ({model} if model else set()))
            if app == "bb":
                provider = data["thread"].get("providerId")
                require(facts[path, pin, "application"] == ({provider} if provider else set()))
            for field, stamp in (("created_at", start), ("updated_at", end)):
                if timestamp_day(stamp):
                    require({timestamp_day(v) for v in facts[path, pin, field]} == {timestamp_day(stamp)})
                    if field == "created_at":
                        require(day == timestamp_day(stamp))
            counts[app] += 1
            if (path, pin) not in retained or path not in current:
                continue
            counts["historical"] += 1
            for field in ("model", "parent_thread_id", "reasoning_effort"):
                old, new = facts[path, pin, field], facts[path, current[path], field]
                if new - old:
                    counts["different_" + field] += 1
                    controls.setdefault((app, field, bool(old - new)), (path, pin, old - new, new - old, day))
    require(controls and counts["historical"])
    for (app, field, changed), (path, pin, older, newer, day) in controls.items():
        machine, _, identity = session_key(path).split("/", 2)
        base = dict(op="collection-search", path="/", history=True, query="mime:*", provider=app,
                    machine=machine, session_id=identity)
        if day:
            base.update(started_from=day, started_through=day)
        for positive, values in ((True, older), (False, newer)):
            if guard:
                guard()
            request = dict(base)
            if values:
                request["effort" if field == "reasoning_effort" else field] = min(values)
            actual = query(work, dict(request, include_providers=True))
            require(len(actual["entries"]) == actual["total"])
            matching = [e for e in actual["entries"] if (e["path"], e["pin"]) == (path, pin)]
            require(len(matching) == int(positive))
            if positive:
                metadata = matching[0]["session"]
                require(metadata["metadata_scope"] == "revision")
                require(set(metadata["revision_fields"].get(field, [])) == facts[path, pin, field])
            counts["positive" if positive else "negative"] += 1
            if compare:
                compare(request, actual)
                counts["browser"] += 1
    if guard:
        guard()
    return dict(counts)


if __name__ == "__main__":
    try:
        print(json.dumps(qualify(*(Path(arg).resolve() for arg in sys.argv[1:]))))
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)])
        sys.exit(1)
