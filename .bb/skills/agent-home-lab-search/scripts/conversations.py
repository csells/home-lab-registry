"""Inspect one pinned generation. No external dependencies or persistent derived stores."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys


def inventory():
    files = {}
    with open("manifest.jsonl") as src:
        for line in src:
            row = json.loads(line)
            path, pin = row["path"], row["hash"]
            if path not in files:
                # Manifest order is also the publication order for ties.
                files[path] = dict(current=pin, versions={})
            versions = files[path]["versions"]
            entry = versions.setdefault(pin, dict(bytes=row["bytes"], stamp=row["stamp"], origins=[]))
            if row["origin"] not in entry["origins"]:
                entry["origins"].append(row["origin"])
    for path, info in files.items():
        parts = path.lstrip("/").split("/")
        if len(parts) < 4:
            key = [None, None, path]
        else:
            machine, agent, _, name, *tail = parts
            key = [machine, agent, name if tail else Path(name).stem]
        versions = info["versions"]
        stamp = max(v["stamp"] for v in versions.values())
        yield dict(path=path, identity=key, ambiguous=sum(v["stamp"] == stamp for v in versions.values()) > 1,
                   **info)


def read_kind(provider, name):
    if name == "prompt-history.jsonl":
        return "prompt"
    if name == "transcript.md" or name == "projection.jsonl" or provider.endswith("-view"):
        return "projection"
    if provider == "bb" and name == "events.json":
        return "events"
    if provider == "gas-city" and name == "structured.json":
        return "structured"
    if (provider == "t3-code" and name == "messages.jsonl" or
            provider in ("goose", "codex", "pi", "claude-code", "worker-recorder")
            and name.endswith(".jsonl") and name != "hooks.jsonl"):
        return "stream"
    if name in ("thread.json", "session.json"):
        return "metadata"
    return "unparsed"


def physical(item, pin):
    root = Path("agent-sessions") if pin == item["current"] else Path("history") / pin
    return root / item["path"].lstrip("/")


def bb_events(stream):
    # Large arrays must be consumed a record at a time.
    decoder = json.JSONDecoder()
    buf = ""
    pos = 0
    delimiter = "["
    while True:
        while pos == len(buf) or buf[pos].isspace():
            if pos == len(buf):
                buf, pos = stream.read(262144), 0
                if not buf:
                    raise ValueError("Incomplete event array")
            else:
                pos += 1
        if buf[pos] == "]" and delimiter == ",":
            if buf[pos + 1:].strip() or any(line.strip() for line in stream):
                raise ValueError("Unexpected trailing bytes")
            return
        if buf[pos] != delimiter:
            raise ValueError("Invalid event separator")
        pos += 1
        while True:
            while pos < len(buf) and buf[pos].isspace():
                pos += 1
            if delimiter == "[" and buf.startswith("]", pos):
                delimiter = ","
                break
            try:
                row, pos = decoder.raw_decode(buf, pos)
                yield row
                delimiter = ","
                break
            except json.JSONDecodeError:
                chunk = stream.read(262144)
                if not chunk:
                    raise
                buf, pos = buf[pos:] + chunk, 0


def text_of(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, (text_of(part) for part in value)))
    if isinstance(value, dict):
        return text_of(value.get("text") or value.get("content"))
    return ""


def utc(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
        else:
            dt = datetime.fromisoformat(str(value))
        return dt.astimezone(timezone.utc).isoformat() if dt.tzinfo else None
    except (ValueError, OSError, OverflowError):
        return None


def decode(provider, kind, row):
    stamp = row.get("timestamp", row.get("created_at"))
    event = row.get("type", "message")
    if kind == "prompt":
        yield "user", "prompt-only", stamp, row.get("display"), {}
    elif provider == "bb":
        data = row["data"]
        extra = dict(seq=row["seq"])
        if event == "client/turn/requested":
            who = data.get("initiator")
            extra.update(initiator=who, source=data.get("source"))
            yield who or "unknown", event, row["createdAt"], data.get("input"), extra
        elif event == "item/completed":
            item = data.get("item", {})
            if item.get("type") == "agentMessage":
                yield "assistant", event, row["createdAt"], item.get("text"), extra
            elif item.get("type") not in ("reasoning", "userMessage"):
                extra["item_type"] = item.get("type")
                yield "tool", event, row["createdAt"], json.dumps(item), extra
    elif provider == "codex":
        if event == "item.completed" and row["item"]["type"] == "agent_message":
            yield "assistant", event, stamp, row["item"]["text"], {}
        elif event == "response_item" and row["payload"].get("type") == "message":
            msg = row["payload"]
            yield msg["role"], event, stamp, msg["content"], {}
        elif event == "event_msg" and row["payload"].get("type") in ("user_message", "agent_message"):
            msg = row["payload"]
            yield ("user" if msg["type"] == "user_message" else "assistant"), msg["type"], stamp, msg["message"], {"possible_echo": True}
    elif provider == "t3-code":
        msg = json.loads(row["payload_json"])
        yield row["role"], event, stamp, msg["text"], dict(message_id=row.get("message_id"))
    elif provider == "worker-recorder":
        item = row["row"]
        for field in ("question", "answer"):
            if item.get(field):
                yield "unknown", field, item.get("asked") if field == "question" else None, item[field], {}
    elif provider in ("pi", "claude-code"):
        if provider == "pi" and event in ("message_start", "turn_end"):
            return  # The same message appears at message_end.
        if "message" in row and isinstance(row["message"], dict):
            msg = row["message"]
            body = msg.get("content")
            if isinstance(body, list):
                for part in body:
                    if isinstance(part, dict) and part.get("type") == "tool_result":
                        yield "tool", "tool_result", stamp, part.get("content"), {}
                body = [p for p in body if isinstance(p, str) or isinstance(p, dict) and p.get("type") == "text"]
            yield msg.get("role", "unknown"), event, stamp or msg.get("timestamp"), body, {}
    elif provider in ("goose", "gas-city"):
        if provider == "goose" and ("usage" in row or "model_config" in row):
            return  # Request logs can accompany messages.
        yield row["role"], event, stamp, row.get("content") or row.get("text"), {}


def turns(item, pin, counts):
    path = physical(item, pin)
    provider = item["identity"][1]
    kind = item["kind"]
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
            raise ValueError("Digest mismatch")
    with path.open(encoding="utf-8") as stream:
        if kind == "events":
            records = bb_events(stream)
        elif kind == "structured":
            records = json.load(stream)["structured_messages"] or []
        else:
            records = stream
        for n, record in enumerate(records, 1):
            counts["records"] += 1
            try:
                row = json.loads(record) if isinstance(record, str) else record
                before = counts["turns"]
                for role, event, stamp, payload, extra in decode(provider, kind, row):
                    body = text_of(payload)
                    if body:
                        counts["turns"] += 1
                        yield dict(path=item["path"], pin=pin, position=n, role=role, event=event,
                                   timestamp=stamp, utc=utc(stamp), text=body, **extra)
                if before == counts["turns"]:
                    counts["without_turn"] += 1
            except (AttributeError, KeyError, TypeError, ValueError):
                counts["errors"] += 1
                counts.setdefault("first_error_position", n)


def main(args):
    providers = defaultdict(Counter)
    identities = set()
    found = False
    for item in inventory():
        path = item["path"]
        if args["op"] == "turns" and path != args["path"]:
            continue
        provider = item["identity"][1] or "unknown"
        if args.get("provider") and args["provider"] != provider:
            continue
        found = True
        kind = read_kind(provider, Path(path).name)
        item["kind"] = kind
        summary = providers[provider]
        summary["paths"] += 1
        summary["versions"] += len(item["versions"])
        summary["ambiguous"] += item["ambiguous"]
        summary[kind] += 1
        key = tuple(item["identity"])
        if key not in identities:
            summary["identities"] += 1
            identities.add(key)
        if args["op"] == "turns":
            pin = args["pin"]
            if pin not in item["versions"]:
                raise ValueError("Unknown pin for this path")
            if kind not in ("stream", "structured", "events", "prompt"):
                raise ValueError("Use read for this file format")
            stats = Counter(records=0, turns=0, errors=0)
            for turn in turns(item, pin, stats):
                if not args["role"] or turn["role"] == args["role"]:
                    print(json.dumps(turn))
            print(json.dumps(stats), file=sys.stderr)
            if stats["errors"]:
                sys.exit("Partial parse. Inspect the original.")
            return
        if args["inspect"] and kind in ("stream", "events", "structured", "prompt"):
            stats = Counter(records=0, turns=0, errors=0)
            try:
                for turn in turns(item, item["current"], stats):
                    stats["role_" + str(turn["role"])] += 1
            except (ValueError, OSError, TypeError, KeyError):
                stats["errors"] += 1
            item["inspection"] = stats
            summary["inspected"] += 1
            summary["no_decoded_turns"] += stats["turns"] == 0
            summary["parse_errors"] += stats["errors"]
            summary["decoded"] += stats["turns"]
            if kind == "structured":
                summary["empty_structured"] += not stats["errors"] and not stats["records"]
        elif kind == "structured":
            with physical(item, item["current"]).open() as src:
                try:
                    item["messages"] = len(json.load(src)["structured_messages"] or [])
                    summary["empty_structured"] += item["messages"] == 0
                except (KeyError, TypeError, ValueError):
                    summary["parse_errors"] += 1
                    item["parse_error"] = True
        if not args["summary"]:
            print(json.dumps(item))
    if not found:
        raise ValueError("No manifest match")
    if args["summary"]:
        print(json.dumps(providers, sort_keys=True))


if __name__ == "__main__":
    try:
        main(json.loads(sys.argv[1]))
    except (OSError, TypeError, ValueError, KeyError) as exc:
        sys.exit(f"Archive analysis failed: {exc}")
