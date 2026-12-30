"""Read-only comparison of a replacement index with its verified session bytes."""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys
import traceback

from archive_index import session_key
from archive_query import query
from archive_status import session_status
from turn_index import searchable


def check_context(work, library, db):
    """Read the current exports independently of the metadata publication code."""
    providers = {"bb", "goose", "codex", "pi", "claude-code"}
    actual = set(db.execute("SELECT source,owner,value FROM session_fields WHERE field='working_dir'"))
    expected = set()
    counts = Counter()
    examples = {}
    for path, pin in db.execute("SELECT path,hash FROM search_files"):
        key = session_key(path)
        machine, app, identity = key.split("/", 2)
        if app not in providers:
            continue
        parts = path.split("/")
        if app in ("bb", "goose"):
            if parts[5:] != ["current", "thread.json" if app == "bb" else "session.json"]:
                continue
            data = json.loads((library / "objects" / pin).read_bytes())
            cwd = ((data.get("environment") or {}).get("path") if app == "bb"
                   else data["session"].get("working_dir"))
        else:
            if not path.endswith(".jsonl") or parts[5:] not in (
                    [], ["current", "rollout.jsonl"], ["current", "session.jsonl"]):
                continue
            cwd = None
            with (library / "objects" / pin).open("rb") as stream:
                for position, line in enumerate(stream):
                    if stream.tell() > 1024**2 or position >= 200:
                        break
                    item = json.loads(line)
                    if app == "codex":
                        if item.get("type") == "session_meta":
                            cwd = item["payload"].get("cwd")
                        break
                    if app == "pi":
                        if item.get("type") == "session":
                            cwd = item.get("cwd")
                        break
                    if item.get("type") == "system" and item.get("subtype") == "init":
                        declared = item.get("session_id")
                    elif item.get("type") in ("user", "assistant", "last-prompt", "mode"):
                        declared = item.get("sessionId")
                    else:
                        continue
                    if declared and item.get("cwd"):
                        if re.sub(r"^[a-f0-9]{64}\.", "", identity) != declared:
                            raise ValueError("Unexpected working directory owner")
                        cwd = item["cwd"]
                        break
        if isinstance(cwd, str) and cwd:
            counts[app] += 1
            expected.add((path, key, cwd))
            if len(cwd) <= 220:
                examples.setdefault(app, (machine, identity, cwd, path, pin))
    if actual != expected or examples.keys() != providers:
        raise ValueError("Native directory coverage differs")
    for app, (machine, identity, cwd, path, pin) in examples.items():
        req = dict(op="collection-search", path="/", query="mime:*", machine=machine, provider=app,
                   session_id=identity, working_dir=cwd)
        if not any(row["path"] == path and row["pin"] == pin for row in query(work, req)["entries"]):
            raise ValueError("Missing workspace result")
        if query(work, dict(req, working_dir=cwd + "-mismatch"))["total"]:
            raise ValueError("Unexpected workspace result")
    forks = Counter()
    for path, raw in db.execute("""SELECT DISTINCT s.path,o.links FROM search_files s
            JOIN session_objects o USING(path,hash) WHERE o.links LIKE '%copied-from%'"""):
        key = session_key(path)
        machine, app, identity = key.split("/", 2)
        if app not in ("pi", "claude-code"):
            continue
        for edge in json.loads(raw):
            if edge["relation"] != "copied-from":
                continue
            prefix = identity[:65] if re.match(r"^[a-f0-9]{64}\.", identity) else ""
            parent = prefix + edge["parent"].split(":", 1)[1]
            for owner, field, value in ((key, "source_thread_id", parent),
                    (f"{machine}/{app}/{parent}", "fork_thread_id", identity)):
                if not db.execute("SELECT 1 FROM session_fields WHERE source=? AND owner=? AND field=? AND value=?",
                                  (path, owner, field, value)).fetchone():
                    raise ValueError("Missing fork direction")
            forks[app] += 1
    if set(forks) != {"pi", "claude-code"}:
        raise ValueError("Missing native fork evidence")
    return dict(directories=counts, fork_edges=forks, positive_and_negative=len(examples))


def check_settings(work, library, db, *, compare=None):
    """Cross-check exact byte offsets and two different native settings in one rollout."""
    candidates = db.execute("""
        SELECT source,f.hash FROM turn_settings t JOIN search_files f ON t.source=f.path
        WHERE t.turn_id IS NOT NULL AND t.effort IS NOT NULL GROUP BY source
        HAVING count(DISTINCT t.model)>1 OR count(DISTINCT t.effort)>1 ORDER BY f.bytes""")
    for path, pin in candidates:
        examples = {}
        current = None
        with (library / "objects" / pin).open("rb") as stream:
            for line in stream:
                event = json.loads(line)
                data = event["payload"]
                if event["type"] == "turn_context":
                    current = data
                elif event["type"] == "event_msg" and data.get("type") in ("task_started", "task_complete", "turn_aborted"):
                    current = None
                elif event["type"] == "response_item" and current:
                    turn = current.get("turn_id")
                    model = current.get("model")
                    effort = current.get("effort", current.get("reasoning_effort"))
                    word = re.search(r"\b[A-Za-z]{5,}\b", searchable(data))
                    if turn and model and effort and word and data.get("turn_id", turn) == turn:
                        examples.setdefault((model, effort), (turn, word[0], stream.tell() - len(line)))
                        if len(examples) == 2:
                            break
        if len(examples) != 2:
            continue
        for (model, effort), (turn, word, offset) in examples.items():
            request = dict(op="collection-search", query='"' + word + '"', path="/",
                           session_id=session_key(path).rsplit("/", 1)[1], turn_id=turn,
                           turn_model=model, turn_effort=effort)
            result = query(work, request)
            if not any(r["pin"] == pin and r["turn_offset"] == offset for r in result["entries"]):
                raise ValueError("Missing exact response")
            other = next(k for k in examples if k != (model, effort))
            alternate = dict(request, turn_model=other[0], turn_effort=other[1])
            negative = query(work, alternate)
            if any(r["pin"] == pin and r["turn_offset"] == offset for r in negative["entries"]):
                raise ValueError("Incorrect response attribution")
            if compare:
                compare(request, result)
                compare(alternate, negative)
        return len(examples)
    raise ValueError("Missing real setting change")


def check_retained_text(work, library, db, *, compare=None):
    """Select test terms from real bytes without logging them or relying on search for truth."""
    examples = {
        "attachment": """SELECT path,hash,NULL FROM search_files
                         WHERE path LIKE '%/attachments/%' AND bytes BETWEEN 80 AND 300000
                         ORDER BY bytes""",
        "revision": """SELECT v.path,v.hash,f.hash FROM search_versions v JOIN search_files f USING(path)
                       WHERE v.bytes BETWEEN 100 AND 40000 AND f.bytes<1000000
                         AND v.hash!=f.hash ORDER BY v.bytes""",
    }
    checks = {}
    for kind, sql in examples.items():
        for path, pin, current in db.execute(sql):
            def terms(key):
                data = (library / "objects" / key).read_bytes()
                if b"\0" in data:
                    return set()
                return set(re.findall(r"\b[a-z]{6,24}\b", data.decode("utf-8", "ignore").lower()))

            words = terms(pin) - (terms(current) if current else set())
            if not words:
                continue
            machine, provider, identity = session_key(path).split("/", 2)
            request = dict(op="collection-search", path="/", machine=machine, provider=provider,
                           session_id=identity, query='"' + sorted(words, key=lambda w: (-len(w), w))[0] + '"')
            selection = dict(request, history=bool(current))
            result = query(work, selection)
            if not any(hit["path"] == path and hit["pin"] == pin for hit in result["entries"]):
                raise ValueError("Missing retained text match")
            if compare:
                compare(selection, result)
            if current:
                latest = query(work, request)
                if any(hit["path"] == path for hit in latest["entries"]):
                    raise ValueError("Earlier text attributed to current file")
                if compare:
                    compare(request, latest)
            checks[kind] = True
            break
        else:
            raise ValueError("Missing real text qualification example")
    return checks


def tool_query(app, msg):
    """Pick two native terms in the same call without looking at the index."""
    kind, argument_key = {"pi": ("toolCall", "arguments"), "claude-code": ("tool_use", "input")}[app]
    if not isinstance(msg, dict) or msg.get("role") != "assistant" or not msg.get("model"):
        return None
    blocks = msg.get("content")
    if not isinstance(blocks, list):
        return None
    parts = [b for b in blocks if isinstance(b, dict)]
    if any(b.get("type") == "text" and b.get("text") for b in parts):
        return None
    tool = next((b for b in parts if b.get("type") == kind and b.get("name")
                 and isinstance(b.get(argument_key), dict) and b[argument_key]), None)
    if not tool or not re.fullmatch(r"[\w.-]+", tool["name"]):
        return None
    key = next((k for k in tool[argument_key] if re.fullmatch(r"[a-zA-Z]{3,}", k)
                and k.lower() not in tool["name"].lower()), None)
    if not key:
        return None
    request = dict(turn_model=msg["model"],
                   query=f'"{tool["name"]}" AND "{key}"')
    effort = msg.get("thinkingLevel", msg.get("reasoning_effort"))
    if effort:
        request["turn_effort"] = effort
    if msg.get("provider"):
        request["model_provider"] = msg["provider"]
    return request


def check_native_tools(work, library, db):
    """Start with the source records so missing tool-only postings fail the check."""
    checked = Counter()
    for app in ("pi", "claude-code"):
        for path, pin in db.execute("""
                SELECT f.path,f.hash FROM search_files f JOIN turn_ranges r
                ON r.source=f.path AND r.pin=f.hash WHERE f.path LIKE ? ORDER BY f.bytes""",
                ("%/" + app + "/%",)):
            machine, provider, identity = session_key(path).split("/", 2)
            if provider != app:
                continue
            with (library / "objects" / pin).open("rb") as stream:
                for line in stream:
                    msg = json.loads(line).get("message")
                    filters = tool_query(app, msg)
                    if not filters:
                        continue
                    offset = stream.tell() - len(line)
                    request = dict(op="collection-search", path="/", machine=machine, provider=app,
                                   session_id=identity, **filters)

                    def found(req):
                        return any(r["path"] == path and r["pin"] == pin and r["turn_offset"] == offset
                                   for r in query(work, req)["entries"])
                    if not found(request) or found(dict(request, turn_model=msg["model"] + "-mismatch")):
                        raise ValueError("Tool call attributed to incorrect message or model")
                    checked[app] += 1
                    break
            if checked[app]:
                break
        if not checked[app]:
            raise ValueError("Missing tool-only source evidence")
    return checked


def verify(work, library, metadata_only):
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        summary = session_status(db)
        summary["context"] = check_context(work, library, db)
        summary["changed_settings_checked"] = check_settings(work, library, db)
        summary["native_tools"] = check_native_tools(work, library, db)
        if not metadata_only:
            summary["text_checks"] = check_retained_text(work, library, db)
            from receive_search_receipt import require_populated_index
            from local_archive import check_history
            db.row_factory = sqlite3.Row
            require_populated_index(work)
            if check_history(library / "current", db) != summary["observations"]:
                raise ValueError("Incomplete migrated inventory")
            for history, key in ((False, "current"), (True, "all_revisions")):
                total = db.execute("SELECT count(*) FROM search_files").fetchone()[0]
                if history:
                    total += db.execute("SELECT count(*) FROM search_versions").fetchone()[0]
                results = query(work, dict(op="collection-search", path="/", query="mime:*", history=history))
                if results["total"] != total:
                    raise ValueError("Index inventory differs from query")
                summary[key] = total
        print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("library", type=Path)
    parser.add_argument("--metadata-only", action="store_true")
    args = parser.parse_args()
    try:
        verify(args.work.resolve(strict=True), args.library.resolve(strict=True), args.metadata_only)
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)])
        sys.exit(1)
