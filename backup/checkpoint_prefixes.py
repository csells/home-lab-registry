"""Private comparison of earlier observed bytes with a longer or older export.

No output bytes or guessed metadata. A match requires full source verification
and the exact receipt digest and length. Neither proves delivery of an original.
"""
from collections import defaultdict
import hashlib
import json

from checkpoint_proofs import compare, read
from drive_inventory import pin, require, unique

MAX_LINE = 16 << 20
MAX_THREAD = 1 << 20


def candidates(published, archived, checkpoint, *, direct=None, captures=None):
    """Return hashed same-path sources only after checking both inventories."""
    compare(published, archived, checkpoint)
    published.seek(0)
    archived.seek(0)
    live, observed = read(published)
    saved, records = read(archived)
    # The encrypted locator can list an additional capture that never
    # shared a publication pin with this reader.
    daily = set(saved["inventory"]["daily"]) & live["heads"].keys()
    local = live["heads"].keys() - set(saved["inventory"]["listed"])
    if captures:
        # An additional daily snapshot can only enter with its own verified
        # capture digest, never on the strength of a matching pathname.
        for sid, manifest in captures.items():
            require(pin(sid) in saved["inventory"]["daily"] and saved["heads"].get(sid) == pin(manifest))
            require([sid, "capture", manifest] in saved["inventory"]["proofs"])
            daily.add(sid)
    if direct is not None:
        extra, rows = read(direct)
        require(extra["policy"] == live["policy"] and not extra["snapshot"] and not extra["inventory"])
        require(all(s == m for s, m in extra["heads"].items()))
        require(extra["heads"].keys().isdisjoint(live["heads"].keys() | set(saved["inventory"]["listed"])))
        imported = {r[2] for r in observed}
        local.update(extra["heads"])
        observed.update(r for r in rows if r[2] not in imported)
    inputs = defaultdict(list)
    known = set()
    for sid, member, checksum, size, path in records:
        known.add(checksum)
        if sid in daily:
            inputs[path].append((size, checksum, sid, member))
    eligible = defaultdict(set)
    for sid, member, checksum, size, path in observed:
        if sid not in local or checksum in known:
            continue
        for length, source, remote, key in inputs.get(path, ()):
            # Only the exact two null fields of the BB exporter are added.
            if length >= size or (length <= MAX_THREAD and size == length + 55):
                eligible[checksum].add((length, source, remote, key, path, size, sid, member))
    return live["policy"], eligible


def select(options, attempted=()):
    """Read one candidate per target. Group different revisions of the same input."""
    skip = set(attempted)
    groups = defaultdict(dict)
    for target, choices in options.items():
        for length, source, remote, key, path, size, sid, member in sorted(choices):
            if (target, source) in skip:
                continue
            groups[remote, key, source, length][target] = (size, path, sid, member)
            break
    return groups


def event_line(line, first):
    if first:
        if not line.startswith(b"[{"):
            return None
        line = line[1:]
    if not line.endswith((b"},\n", b"}]\n")):
        return None
    row = line[:-2]
    if b'"provider.env-resolved"' in row[:512]:
        event = json.loads(row, object_pairs_hook=unique)
        if event.get("type") == "provider.env-resolved":
            require("data" in event)
            event["data"] = None
            row = json.dumps(event, ensure_ascii=False).encode()
    return (b"[" if first else b",\n") + row


def project(stream, leaf, source, length, targets, guard):
    """Read a bounded member exactly once, even if a shorter prefix matches."""
    require(pin(source) and type(length) is int and length > 0 and targets)
    sizes = set()
    for target, n in targets.items():
        require(pin(target) and type(n) is int and 0 < n <= length + 55)
        sizes.add(n)
    pending = sorted(sizes, reverse=True)
    hits = {}
    raw, events = hashlib.sha256(), hashlib.sha256()
    offset = written = 0
    metadata = leaf == "thread.json" and length <= MAX_THREAD
    array = leaf == "events.json"
    buf = bytearray()

    def match(checksum, size, method):
        if targets.get(checksum) == size:
            hits[checksum] = method

    while offset < length:
        guard()
        limit = min(MAX_LINE if array else 1 << 20, length - offset)
        line = stream.readline(limit) if array else stream.read(limit)
        require(0 < len(line) <= limit)
        if metadata:
            buf.extend(line)
        if array:
            row = event_line(line, offset == 0)
            if row is None:
                array = False
            else:
                events.update(row)
                written += len(row)
                if written + 2 in sizes:
                    result = events.copy()
                    result.update(b"]\n")
                    match(result.hexdigest(), written + 2, "bb-events")
                array = written + 2 < max(sizes) and line.endswith(b",\n")
        start = 0
        while pending and pending[-1] <= offset + len(line):
            end = pending.pop() - offset
            raw.update(memoryview(line)[start:end])
            match(raw.hexdigest(), offset + end, "prefix")
            start = end
        raw.update(memoryview(line)[start:])
        offset += len(line)
    require(not stream.read(1) and raw.hexdigest() == source)
    guard()
    if metadata:
        obj = json.loads(buf, object_pairs_hook=unique)
        fields = obj.get("thread")
        if isinstance(fields, dict) and fields.keys().isdisjoint({"modelOverride", "reasoningLevelOverride"}):
            fields.update(modelOverride=None, reasoningLevelOverride=None)
            result = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
            match(hashlib.sha256(result).hexdigest(), len(result), "bb-null-overrides")
    return hits


def measure(repo, policy, expected, group, plans):
    """Operator-only controller pipe. Return hashes and classifications, never content."""
    from browse import complete, restic
    from checkpoint_groups import topology
    from checkpoint_proofs import digest, policy_digest
    from exporters.purge_filter import observation_token, source_token
    sid = pin(group)
    initial = policy.read_bytes()
    tokens = set(map(pin, json.loads(initial)))
    require(tokens and policy_digest(tokens) == pin(expected))
    require(0 < len(plans) <= 64)
    for member, (source, length, targets) in plans.items():
        require(pin(member) and pin(source) and type(length) is int and length > 0)
        require(isinstance(targets, dict) and targets and all(
            pin(t) and type(n) is int and 0 < n <= length + 55 for t, n in targets.items()))
    require(sum(v[1] for v in plans.values()) <= 1 << 30)

    def guard():
        require(policy.read_bytes() == initial)

    names = {}
    for path, n in topology(repo, sid):
        key = digest(str(path))
        if key not in plans:
            continue
        source, length, targets = plans[key]
        require(key not in names and n == length and type(n) is int and targets)
        require(source_token(pin(source)) not in tokens)
        require(observation_token(str(path), source) not in tokens)
        require(all(source_token(pin(t)) not in tokens for t in targets))
        names[key] = path
    require(names.keys() == plans.keys())
    for key, path in names.items():
        guard()
        source, length, targets = plans[key]
        with restic(repo, "dump", sid, "--", str(path)) as proc:
            hits = project(proc.stdout, path.name, source, length, targets, guard)
            complete(proc)
        guard()
        yield dict(snapshot=sid, member=key, source=source, length=length,
                   targets=targets, policy=expected, hits=hits)


def checked(plans, expected, rows):
    """Verify a response against the independently recomputed target set."""
    require(plans)
    remaining = dict(plans)
    matches = {}
    for row in rows:
        require(set(row) == {"snapshot", "member", "source", "length", "targets", "policy", "hits"})
        require(row["policy"] == expected and type(row["length"]) is int)
        key = row["snapshot"], row["member"], row["source"], row["length"]
        require(key in remaining)
        targets = {h: v[0] for h, v in remaining.pop(key).items()}
        require(row["targets"] == targets and all(type(n) is int for n in row["targets"].values()))
        require(isinstance(row["hits"], dict))
        for target, method in row["hits"].items():
            require(target in targets and target not in matches)
            require(method in ("bb-null-overrides", "bb-events", "prefix"))
            if method == "bb-null-overrides":
                require(targets[target] == row["length"] + 55)
            elif method == "prefix":
                require(targets[target] <= row["length"])
            matches[target] = method
    require(not remaining)
    return matches
