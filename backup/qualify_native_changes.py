"""Compare the latest private native publication to independently read producer bytes."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import traceback

TABLES = {"thread_history_projection_state": "thread_id", "thread_turns": "rollout_ordinal,turn_id",
          "thread_items": "rollout_ordinal,turn_id,item_id", "thread_realtime_items": "rollout_ordinal,item_id"}


def key(name):
    return hashlib.sha256(str(name).encode()).hexdigest()


def line(data):
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def metadata_proof(record):
    timestamp = record["thread"].pop("updated_at")
    return timestamp, hashlib.sha256(line(record)).hexdigest()


def message(row):
    if row["item_type"] not in ("userMessage", "agentMessage"):
        return b""
    item = json.loads(row["item_json"])
    user = row["item_type"] == "userMessage"
    text = "\n\n".join(p["text"] for p in item.get("content", []) if p.get("type") == "text") if user else item["text"]
    return f"\n## {'User' if user else 'Assistant'}\n\n{text}\n".encode()


def heading(identity):
    return (f"# Codex conversation {identity}\n\n"
            "[Structured history and tool results](projection.jsonl)\n").encode()


def progress(row):
    fields = ("next_rollout_byte_offset", "next_rollout_ordinal", "items_revision_byte_offset")
    if set(row) != {*fields, "thread_id", "items_revision"}:
        raise ValueError("Unknown projection state")
    return [row[k] for k in fields]


def open_turn(row):
    # Only the completion of an already open last turn may differ.
    lifecycle = {"status", "completed_at", "duration_ms", "final_agent_item_id",
                 "rollout_end_ordinal", "rollout_end_byte_offset"}
    return line({k: v for k, v in row.items() if k not in lifecycle})


def projection_proof(obj, identity):
    counts = Counter()
    digests = {table: hashlib.sha256() for table in TABLES}
    transcript = hashlib.sha256(heading(identity))
    offsets = last_turn = None
    turns = hashlib.sha256()
    with obj.open("rb") as stream:
        for raw in stream:
            record = json.loads(raw)
            table, row = record["table"], record["row"]
            if row["thread_id"] != identity:
                raise ValueError("Wrong projection owner")
            counts[table] += 1
            digests[table].update(raw)
            if table == "thread_history_projection_state":
                offsets = progress(row)
            if table == "thread_turns":
                if last_turn is not None:
                    turns.update(last_turn)
                last_turn = raw
            if table == "thread_items":
                transcript.update(message(row))
    unfinished = None
    if last_turn:
        row = json.loads(last_turn)["row"]
        if row["completed_at"] is None and row["error_json"] is None:
            turns.update(open_turn(row))
            unfinished = turns.hexdigest()
    return dict(tables={t: (counts[t], d.hexdigest()) for t, d in digests.items()},
                offsets=offsets, unfinished=unfinished), transcript.hexdigest()


def inventory_proof(db, manifest):
    """Group verified pins by producer filename, including split Codex rollouts."""
    sizes = dict(db.execute("SELECT DISTINCT hash,bytes FROM files"))
    members = manifest["revisions"]
    groups = {}
    for name, pin in members.items():
        if not name.startswith(("codex-projection/", "goose/", "claude-prompts/")):
            groups[key(name)] = [(sizes[pin], pin)]
    for name, info in manifest["coverage"]["codex_rollouts"].items():
        identity = Path(name).stem[-36:]
        token = key(name)
        start = 0
        if token in groups or not info["ends"]:
            raise ValueError("Ambiguous rollout")
        groups[token] = []
        for end in info["ends"]:
            member = f"codex-projection/{identity}/streams/{token}-{start:016x}-{end:016x}.jsonl"
            pin = members[member]
            if end < start or sizes[pin] != end - start:
                raise ValueError("Invalid rollout boundary")
            groups[token].append((end - start, pin))
            start = end
    return groups


def guest(root, all_files=False):
    """Send fingerprints, counts, times and cursor positions over a private pipe."""
    import session_fleet
    config = json.loads((root / "receiver.json").read_bytes())
    name, = [s for s, p in config["sources"].items() if p["kind"] == "native"]
    work, library = root / "work", root / "library"
    if any(Path(config[k]) != root / k or (root / k).resolve(strict=True) != root / k
           for k in ("work", "library")):
        raise ValueError("Unexpected receiver paths")
    database = work / "locations.db"
    with (work / "locations.lock").open("rb") as lock, closing(sqlite3.connect(
            database.as_uri() + "?mode=ro", uri=True)) as db:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        session_fleet.thread_purge.require_idle(work)
        if (work / "fleet-pending").exists():
            raise ValueError("Pending publication")
        binding, sid, raw, stamp = db.execute("""SELECT f.binding,f.receipt,f.manifest,p.stamp
            FROM fleet_sources f JOIN publications p ON p.snapshot=f.receipt WHERE f.source=?""", (name,)).fetchone()
        manifest = json.loads(raw)
        cap = dict(stamp=stamp, binding=binding, sources={name: dict(kind="native",
                   sha256=hashlib.sha256(raw).hexdigest())})
        if (binding != session_fleet.digest(session_fleet.binding(config, name))
                or session_fleet.digest(cap) != sid or not manifest["files"] or manifest["deferred"]):
            raise ValueError("No complete changed native publication")
        prefix = "/sessions/" + name + "/"
        expected = {prefix + f["path"]: (f["sha256"], f["bytes"]) for f in manifest["files"]}
        if len(expected) != len(manifest["files"]):
            raise ValueError("Duplicate native change")
        result, renderings = {}, {}
        for member, path, pin, size in db.execute("""
                SELECT f.member,f.path,f.hash,f.bytes FROM files f
                JOIN session_objects o USING(snapshot,path,hash,member)
                WHERE f.snapshot=? AND (
                    EXISTS (SELECT 1 FROM search_files s WHERE s.path=f.path AND s.hash=f.hash)
                    OR (f.member LIKE '%/codex-projection/%/transcript.md'
                        AND EXISTS (SELECT 1 FROM search_versions v WHERE v.path=f.path AND v.hash=f.hash))
                )""", (sid,)):
            if (not re.fullmatch("[a-f0-9]{64}", pin) or not path.startswith("/")
                    or ".." in Path(path).parts or expected.pop(member) != (pin, size)):
                raise ValueError("Unexpected published member")
            obj = library / "objects" / pin
            link = library / "current/agent-sessions" / path.lstrip("/")
            if (obj.is_symlink() or obj.stat().st_size != size
                    or link.is_symlink() or not link.samefile(obj) or session_fleet.file_digest(obj) != pin):
                raise ValueError("Published member differs from receipt")
            rel = member.removeprefix(prefix)
            span = re.fullmatch(r"codex-projection/[^/]+/streams/[a-f0-9]{64}-([a-f0-9]{16})-[a-f0-9]{16}\.jsonl", rel)
            proof = None
            if rel.startswith("codex-projection/"):
                if rel.endswith("/metadata.json"):
                    proof = metadata_proof(json.loads(obj.read_bytes()))
                elif rel.endswith("/projection.jsonl"):
                    proof, transcript = projection_proof(obj, Path(rel).parent.name)
                    renderings[key(Path(rel).with_name("transcript.md"))] = transcript
            result[key(rel)] = [pin, size, int(span[1], 16) if span else None, proof]
        if any(k in result and result[k][0] != digest for k, digest in renderings.items()):
            raise ValueError("Transcript disagrees with pinned projection")
        if expected or len(result) != len(manifest["files"]):
            raise ValueError("Unverified native changes")
        report = dict(changes=result, stamp=stamp, source=key(name), binding=binding)
        if all_files:
            session_fleet.verify_idle(database, library, name, "native", manifest)
            report["inventory"] = inventory_proof(db, manifest)
        return report


def producer(config, report, all_files=False):
    source_config, = [s for s in config["sources"] if s["binding"]["kind"] == "native"]
    health = json.loads((Path(config["state"]) / "fleet-health.json").read_bytes())
    receipt = health["receipts"][source_config["id"]]
    seal = hashlib.sha256(json.dumps(source_config["binding"], sort_keys=True).encode()).hexdigest()
    changes = report["changes"]
    if (report["source"] != key(source_config["id"]) or report["binding"] != seal
            or not health.get("finished") or health["failures"] or receipt["deferred"] or receipt["missing"]
            or receipt["issues"] or all_files != ("inventory" in report)
            or not datetime.fromisoformat(receipt["observed"]) <= datetime.fromisoformat(report["stamp"])
            <= datetime.fromisoformat(receipt["received"])
            or len(changes) != receipt["files"] or len(changes) != receipt["indexed"]
            or sum(value[1] for value in changes.values()) != receipt["indexed_bytes"]):
        raise ValueError("Different publication from sender acknowledgement")
    command = source_config["command"]
    rules = json.loads(Path(command[command.index("--config") + 1]).read_bytes())
    return source(Path.home(), rules, changes, report.get("inventory"),
                  datetime.fromisoformat(receipt["received"]).timestamp())


def compare_ranges(home, rel, before, ranges, start=0):
    """Rehash the exact captured ranges independently of generation shortcuts."""
    from exporters import session_files as files
    with os.fdopen(os.open(home / rel, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if files.FileState.from_stat(os.fstat(stream.fileno())) != before:
            raise ValueError("Native file replaced")
        if start < 0:
            raise ValueError("Invalid native offset")
        stream.seek(start)
        for count, expected in ranges:
            if count < 0 or stream.tell() + count > before.size:
                raise ValueError("Native file truncated")
            digest = hashlib.sha256()
            remaining = count
            while remaining:
                block = stream.read(min(1024**2, remaining))
                if not block:
                    raise ValueError("Short native file")
                remaining -= len(block)
                digest.update(block)
            if digest.hexdigest() != expected:
                return False
        if files.FileState.from_stat(os.fstat(stream.fileno())) != before:
            raise ValueError("Native file changed during comparison")
        return True


def verify_ranges(home, rel, ranges, cutoff, stats):
    from exporters import session_files as files
    before = files.states(home, {rel}, set())[rel]
    if not ranges:
        if getattr((home / rel).stat(), "st_birthtime", 0) > cutoff:
            stats["created_after_receipt"] += 1
        else:
            stats["different_inventory"] += 1
        return
    if not compare_ranges(home, rel, before, ranges):
        stats["different_inventory"] += 1
        return
    size = sum(count for count, _ in ranges)
    stats["inventory_bytes"] += size
    if size == before.size:
        stats["inventory_exact"] += 1
    elif before.changed_ns > cutoff * 1e9:
        stats["inventory_prefix"] += 1
    else:
        stats["different_inventory"] += 1


def source(home, rules, changes, inventory=None, cutoff=None):
    """Discover names locally. A receipt can never direct the producer to open a path."""
    import codex_source_check as codex
    from exporters import mac_conversations as mac, session_files as files
    if not changes or not rules.get("session_members") or not rules.get("mac_conversations"):
        raise ValueError("Expected a changed enrolled session export")
    _, profiles, issues, _, skipped, _ = mac.inventory(home, rules)
    names, stores = set(), set()
    reports = files.discover_profiles(home, profiles, names, stores, mac.secret)
    if issues or skipped or stores or any(p["status"] in ("inaccessible", "symlink") for p in reports):
        raise ValueError("Incomplete profile inventory")
    stats = Counter()

    def check(name, data, kind):
        expected = changes.pop(key(name))
        ok = data.hexdigest() == expected[0]
        stats[kind if ok else "different_" + kind] += 1

    spans = {(offset, size) for _, size, offset, _ in changes.values() if offset is not None}
    for rel in names:
        if (any(mac.secret(part) for part in rel.parts)
                or re.search(r"\.(?:sqlite\d*|db)(?:-wal|-shm|-journal)?$", rel.name, re.I)):
            raise ValueError("Protected input in session inventory")
        if inventory is not None:
            verify_ranges(home, rel, inventory.get(key(rel)), cutoff, stats)
        wanted = [(str(rel), 0, "file")] if key(rel) in changes else []
        if rel.name.startswith("rollout-") and rel.parts[0] == ".codex":
            for start, size in spans:
                name = f"codex-projection/{rel.stem[-36:]}/streams/{key(rel)}-{start:016x}-{start+size:016x}.jsonl"
                if key(name) in changes:
                    wanted.append((name, start, "span"))
        for name, start, kind in wanted:
            before = files.states(home, {rel}, set())[rel]
            pin, count, _, _ = changes.pop(key(name))
            if kind == "file" and before.size > count:
                kind = "prefix"
            ok = compare_ranges(home, rel, before, [(count, pin)], start)
            stats[kind if ok else "different_" + kind] += 1

    records = codex.source_metadata(home)
    with codex.store(home, "thread_history") as db:
        for identity, metadata in records.items():
            folder = f"codex-projection/{identity}/"
            if key(folder + "metadata.json") in changes:
                name = folder + "metadata.json"
                old, stable = changes[key(name)][3]
                digest = hashlib.sha256(line(metadata))
                now, current = metadata_proof(metadata)
                if old is not None and now is not None and now > old and stable == current:
                    stats["newer_timestamp"] += 1
                    changes.pop(key(name))
                else:
                    check(name, digest, "metadata")
            if not any(key(folder + leaf) in changes for leaf in ("projection.jsonl", "transcript.md")):
                continue
            projection = hashlib.sha256()
            transcript = hashlib.sha256()
            remaining = changes.get(key(folder + "transcript.md"), [None, 0])[1]

            def append(data):
                nonlocal remaining
                transcript.update(data[:remaining])
                remaining = max(0, remaining - len(data))

            append(heading(identity))
            name = key(folder + "projection.jsonl")
            proof = changes[name][3] if name in changes else None
            advanced = False
            complete = True
            for table, order in TABLES.items():
                count, pin = proof["tables"][table] if proof else (0, None)
                prefix = hashlib.sha256()
                turns = hashlib.sha256()
                offsets = None
                completed = False
                total = 0
                for total, row in enumerate(db.execute(
                        f"SELECT * FROM {table} WHERE thread_id=? ORDER BY {order}", (identity,)), 1):
                    raw = line(dict(table=table, row={k: codex.value(row[k]) for k in row.keys()}))
                    projection.update(raw)
                    if total <= count:
                        prefix.update(raw)
                        if table == "thread_history_projection_state":
                            offsets = progress(dict(row))
                        if table == "thread_turns":
                            turns.update(raw if total < count else open_turn(dict(row)))
                            completed = row["completed_at"] is not None and row["error_json"] is None
                    if table == "thread_items":
                        append(message(row))
                if proof and (total < count or prefix.hexdigest() != pin):
                    if (table == "thread_history_projection_state" and total == count == 1
                            and offsets != proof["offsets"]
                            and all(a >= b for a, b in zip(offsets, proof["offsets"], strict=True))):
                        stats["newer_offsets"] += 1
                        advanced = True
                    elif (table == "thread_turns" and completed and total >= count
                          and turns.hexdigest() == proof["unfinished"]):
                        stats["completed_turn"] += 1
                        advanced = True
                    else:
                        stats["different_" + table] += 1
                        complete = False
                if proof and total > count:
                    if table == "thread_history_projection_state":
                        raise ValueError("Additional projection state")
                    stats["added_" + table] += total - count
                    advanced = True
            if proof and advanced and complete:
                stats["projection_prefix"] += 1
                changes.pop(name)
            for leaf, digest in (("projection.jsonl", projection), ("transcript.md", transcript)):
                if key(folder + leaf) in changes:
                    check(folder + leaf, digest, "projection" if leaf.endswith(".jsonl") else "transcript_prefix")
    stats["unmatched"] = len(changes)
    return stats


def failed(stats):
    return bool(stats["unmatched"] or any(k.startswith("different_") for k in stats))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-files", action="store_true", help="also read every discovered native file")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--guest", type=Path)
    modes.add_argument("--producer", type=Path)
    args = parser.parse_args()
    try:
        if args.guest:
            mode = os.fstat(sys.stdout.fileno()).st_mode
            if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
                raise ValueError("Private pipe required")
            print(json.dumps(guest(args.guest.resolve(strict=True), args.all_files)))
        else:
            result = producer(json.loads(args.producer.read_bytes()), json.load(sys.stdin), args.all_files)
            print(json.dumps(result))
            sys.exit(int(failed(result)))
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        sys.exit(1)
