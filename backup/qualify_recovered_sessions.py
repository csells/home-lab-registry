"""Bounded semantic checks against a policy-guarded, independently restored reader.

These targeted cases test what survived publication. They cannot attest an
original producer database. Return aggregate measurements only.
"""
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import json
import re

from archive_index import session_key
from browse import BrowseError
from hourly_recovery import check, pin
from local_archive import serve
from qualify_archive_sample import check_search


def hit(work, item, word, guard, *, history):
    """Find an exact historical pin or any current hit at the selected path."""
    from archive_query import query

    path, digest, _ = item
    machine, provider, identity = session_key(path).split("/", 2)
    request = dict(op="collection-search", machine=machine, provider=provider, session_id=identity,
                   path=path.rsplit("/", 1)[0], query=f'"{word.decode("ascii")}"',
                   history=history, include_sessions=True)
    offset = 0
    while True:
        guard()
        response = query(work, dict(request, offset=offset))
        for entry in response["entries"]:
            if entry["path"] == path and (not history or entry["pin"] == digest):
                info = entry["session"]
                check((info["machine"], info["provider"], info["id"]) == (machine, provider, identity),
                      "wrong-hit-owner")
                return True
        offset += len(response["entries"])
        if offset >= response["total"]:
            return False
        check(response["entries"], "empty-page")


def goose(work, groups, read, guard):
    candidates = []
    for root, files in groups.items():
        stream = root.rsplit("/", 1)[0].rsplit("/", 1)[1] + ".jsonl"
        if "session.json" in files and stream in files and files[stream][2] <= 8 << 20:
            tools = sum(name.startswith("outputs/") for name in files)
            candidates.append((-tools, root, stream))
    for _, root, stream in sorted(candidates)[:8]:
        files = groups[root]
        events = [json.loads(line) for line in read(files[stream]).splitlines()]
        metadata = [json.loads(row["source"].get("metadata_json") or "{}") for row in events]
        summary = next((i for i, m in enumerate(metadata) if m.get("compactionSummary")), None)
        if summary is None or not any(m.get("agentVisible") is False for m in metadata[:summary]):
            continue
        session = json.loads(read(files["session.json"]))
        check(session["message_count"] == len(events), "goose-count")
        seen = set()
        tool_count = hidden_tools = hidden = 0
        match = None
        for i, (event, meta) in enumerate(zip(events, metadata, strict=True)):
            source = event["source"]
            check(source["session_id"] == session["session"]["id"] and source["id"] not in seen,
                  "goose-owner")
            seen.add(source["id"])
            check(event["role"] == source["role"] and event["content"] == json.loads(source["content_json"]),
                  "goose-content")
            before = i < summary and meta.get("agentVisible") is False
            hidden += before
            if not isinstance(event["content"], list):
                continue
            for j, block in enumerate(event["content"]):
                if block.get("type") != "toolResponse":
                    continue
                name = f'outputs/{source["id"]}-{j}.json'
                check(name in files, "goose-missing-output")
                body = read(files[name])
                check(body == (json.dumps(block, ensure_ascii=False, sort_keys=True) + "\n").encode(),
                      "goose-output-content")
                tool_count += 1
                if before:
                    hidden_tools += 1
                    words = re.findall(rb"(?<!\S)[A-Za-z]{8,22}(?!\S)", body)
                    if match is None and words:
                        check(hit(work, files[name], max(words, key=len), guard, history=True),
                              "hidden-output-unsearchable")
                        match = files[name]
        check(match is not None, "no-hidden-tool-hit")
        return dict(goose_rows=len(events), pre_summary_hidden=hidden, tools=tool_count,
                    pre_summary_hidden_tools=hidden_tools), [files[stream], match]
    raise ValueError("no-compacted-goose-case")


def bb(groups, read):
    candidates = []
    for root, files in groups.items():
        if ({"thread.json", "events.json", "assets.json"} <= files.keys()
                and any(k.startswith("attachments/") for k in files)
                and files["events.json"][2] <= 8 << 20):
            candidates.append((files["events.json"][2], root))
    for _, root in sorted(candidates)[:16]:
        files = groups[root]
        assets = json.loads(read(files["assets.json"]))
        linked = [a for a in assets if a["path"].startswith("attachments/") and "sha256" in a]
        if not linked:
            continue
        thread = json.loads(read(files["thread.json"]))["thread"]["id"]
        events = json.loads(read(files["events.json"]))
        check(thread == root.split("/")[4] and events and all(e["threadId"] == thread for e in events),
              "bb-thread")
        check(len({e["id"] for e in events}) == len(events)
              and all(a["seq"] < b["seq"] for a, b in zip(events, events[1:])), "bb-event-order")
        for link in linked:
            item = files.get(link["path"])
            check(item and item[1] == pin(link["sha256"]), "bb-attachment-pin")
            read(item)
        return dict(bb_events=len(events), bb_attachments=len(linked)), [files["events.json"]]
    raise ValueError("no-linked-bb-attachment")


def bb_edit(work, db, read, guard):
    """An edit can leave every event ID and sequence number intact."""
    rows = db.execute("""
        SELECT a.path,a.hash,a.bytes,b.hash,b.bytes
        FROM search_files a JOIN search_versions b ON a.path=b.path
        WHERE a.path LIKE '/%/bb/%/current/events.json' AND a.hash<>b.hash
              AND a.bytes+b.bytes<=524288
        ORDER BY abs(a.bytes-b.bytes) DESC,a.hash,b.hash,a.path LIMIT 24""")
    for path, digest, size, old, length in rows:
        current, prior = (path, digest, size), (path, old, length)
        now, then = read(current), read(prior)
        after, before = json.loads(now), json.loads(then)
        if [(e["id"], e["seq"]) for e in before] != [(e["id"], e["seq"]) for e in after]:
            continue
        changed = [a for a, b in zip(before, after, strict=True) if a["data"] != b["data"]]
        if not changed:
            continue
        latest, earlier = now.lower(), then.lower()
        words = {word for event in changed for word in re.findall(
            rb"(?<!\S)[a-z]{7,24}(?!\S)", json.dumps(event["data"]).lower().encode())
            if word not in latest and word in earlier}
        if not words:
            continue
        owner = session_key(path).split("/", 2)[2]
        check(all(e["threadId"] == owner for e in before + after), "bb-edit-thread")
        word = max(words, key=lambda w: (len(w), w))
        check(hit(work, prior, word, guard, history=True), "missing-historical-term")
        check(not hit(work, current, word, guard, history=False), "stale-current-term")
        return dict(bb_equal_sequence=len(before), bb_edited_events=len(changed)), [prior, current]
    raise ValueError("no-distinct-bb-edit")


def protected_reader(work, library, db, guard):
    """Probe a private files-only restore before serving its pinned reads."""
    import receive_search_receipt as receiver
    import session_fleet as fleet

    config = dict(work=str(work), library=str(library))
    guard()
    # Do not attempt a legacy request against an enrolled writer.
    check(db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' "
                     "AND name GLOB 'prevent_admission_*'").fetchone() == (3,)
          and not db.execute("SELECT 1 FROM fleet_sources").fetchone(), "expected-files-only")
    check(not any((work / name).exists() for name in
                  ("pending", "fleet-pending", "drive-pending.json")), "unexpected-pending")

    def state():
        return [(p.name, p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns)
                for p in sorted(work.iterdir()) if not p.name.endswith("-shm")]

    before = state()
    attempts = (lambda: receiver.require_legacy_catalog(db),
                lambda: fleet.collect(config, "bb"),
                lambda: fleet.collect(config, "native"),
                lambda: fleet.finish(work, library, config),
                lambda: receiver.apply(config, BytesIO()))
    for attempt in attempts:
        guard()
        try:
            attempt()
        except receiver.ProtectedReceiver:
            continue
        raise ValueError("accepted-legacy-writer")
    guard()
    check(state() == before, "reader-changed")
    return len(attempts)


def qualify(work, library, db, guard):
    guard()
    check(db.in_transaction and db.execute("PRAGMA query_only").fetchone() == (1,), "read-only")
    groups = {"bb": defaultdict(dict), "goose": defaultdict(dict)}
    for path, digest, size in db.execute("""
            SELECT path,hash,bytes FROM files JOIN publications USING(snapshot)
            WHERE path LIKE '/%/bb/%/current/%' OR path LIKE '/%/goose/%/current/%'
            ORDER BY stamp,snapshot"""):
        parts = path.split("/", 6)
        if len(parts) == 7 and parts[2] in groups and parts[5] == "current":
            groups[parts[2]]["/".join(parts[:6])][parts[6]] = path, digest, size
    objects = library / "objects"
    checked = {}
    consumed = 0

    def read(item):
        nonlocal consumed
        guard()
        path, digest, size = item
        file = objects / pin(digest)
        check(file.resolve(strict=True) == file and file.is_file() and not file.stat().st_mode & 0o222
              and file.stat().st_size == size and consumed + size <= 64 << 20, "member-bound")
        with BytesIO() as out:
            serve(library, dict(op="collection-read", path=path, pin=digest), out)
            data = out.getvalue()
        check(len(data) == size and sha256(data).hexdigest() == digest, "member-digest")
        consumed += size
        checked[digest] = size
        guard()
        return data

    native, targets = goose(work, groups["goose"], read, guard)
    threads, logs = bb(groups["bb"], read)
    edits, versions = bb_edit(work, db, read, guard)
    hits = check_search(work, db, targets + logs + versions, guard)
    check(hits["historical"] >= 1, "missing-history")
    # Real digests with the wrong path must fail before returning any bytes.
    for path, digest in ((versions[0][0], targets[1][1]), (targets[1][0], versions[0][1])):
        guard()
        with BytesIO() as out:
            try:
                serve(library, dict(op="collection-read", path=path, pin=digest), out)
            except BrowseError:
                check(not out.getvalue(), "partial-disclosure")
            else:
                raise ValueError("accepted-wrong-owner")
    guard()
    return dict(**native, **threads, **edits, objects=len(checked), checked_bytes=sum(checked.values()),
                served_bytes=consumed, wrong_pins_refused=2, **hits)
