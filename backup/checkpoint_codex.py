"""Verify session indexes and rollout spans directly from encrypted daily files.

Only content hashes and lengths cross the controller boundary. Never open
provider stores. A selected span must have its original recorded offsets.
"""
from collections import defaultdict
import hashlib
import io
import json
import re

from checkpoint_groups import topology
from checkpoint_proofs import digest, policy_digest
from drive_inventory import pin, require, unique


def targets(rows, observed, outstanding):
    indexes, spans = {}, defaultdict(dict)
    for row in rows:
        sid, member, checksum, length, path, owner, stream, start, end = row
        if checksum not in outstanding:
            continue
        require(tuple(row[:5]) in observed and pin(owner) and type(length) is int and length > 0)
        if stream is None:
            require(type(start) is int and type(end) is int and start == end == 0)
            require(indexes.setdefault(checksum, [length, owner]) == [length, owner])
        else:
            require(type(end) is int and type(start) is int and start >= 0 and end - start == length)
            value = [length, owner, start, end]
            require(spans[pin(stream)].setdefault(checksum, value) == value)
    return indexes, dict(spans)


def parts(raw, tokens):
    """Preserve the producer's byte order and line endings for each session."""
    from exporters import purge_filter, session_tree
    groups = defaultdict(bytearray)
    for line in io.BytesIO(raw):
        row = json.loads(line, object_pairs_hook=unique)
        owner = row["id"]
        require(isinstance(owner, str) and re.fullmatch(session_tree.UUID, owner))
        if purge_filter.session_token("codex", owner) not in tokens:
            groups[digest(owner)].extend(line)
    for key, data in groups.items():
        value = hashlib.sha256(data).hexdigest()
        if (purge_filter.source_token(value) not in tokens
                and not purge_filter.mentions_in(io.BytesIO(data), tokens)):
            yield value, len(data), key


def inspect(repo, policy, expected, snapshots, streams):
    """List just the aggregate indexes and requested native rollout paths."""
    from exporters import purge_filter, session_tree
    initial = policy.read_bytes()
    tokens = set(map(pin, json.loads(initial)))
    require(tokens and policy_digest(tokens) == pin(expected))
    wanted = set(map(pin, streams))
    rules = session_tree.matchers({}, "native")
    for sid in snapshots:
        require(policy.read_bytes() == initial)
        selected = []
        for path, length in topology(repo, sid):
            if length is None or ".codex" not in path.parts:
                continue
            name = "/".join(path.parts[path.parts.index(".codex"):])
            stream, owner = None, None
            if name != ".codex/session_index.jsonl":
                stream = digest(name)
                if stream not in wanted:
                    continue
                match = session_tree.identify(rules, name, session_tree.UNKNOWN_START)
                require(match and match[0] == "codex" and match[3] == "rollout.jsonl")
                if purge_filter.session_token("codex", match[1]) in tokens:
                    continue
                owner = digest(match[1])
            require(policy.read_bytes() == initial)
            selected.append((sid, path, length, stream, owner))
        # Reap the listing before opening a dump. Otherwise its output pipe
        # can remain blocked for the entire duration of a large read.
        require(policy.read_bytes() == initial)
        yield from selected
    require(policy.read_bytes() == initial)


def measure(repo, policy, expected, snapshots, indexes, streams):
    """Compute in memory. The verifier checks each source against the daily manifest."""
    from browse import restic, complete
    from exporters import purge_filter
    initial = policy.read_bytes()
    tokens = set(map(pin, json.loads(initial)))
    require(tokens and policy_digest(tokens) == pin(expected))
    for sid, path, length, stream, owner in inspect(repo, policy, expected, snapshots, streams):
        require(policy.read_bytes() == initial)
        with restic(repo, "dump", sid, "--", str(path)) as proc:
            full = hashlib.sha256()
            if stream is None:
                require(0 < length <= 16 << 20)
                raw = proc.stdout.read(length + 1)
                require(len(raw) == length)
                full.update(raw)
            else:
                spans = streams[stream]
                require(spans and len(spans) <= 512)
                active = {}
                for h, (n, who, start, end) in spans.items():
                    require(pin(h) and who == owner and 0 <= start < end and end - start == n)
                    if end <= length and purge_filter.source_token(h) not in tokens:
                        active[h] = hashlib.sha256()
                offset = 0
                while block := proc.stdout.read(1 << 20):
                    require(policy.read_bytes() == initial and offset + len(block) <= length)
                    full.update(block)
                    for h, part in active.items():
                        _, _, start, end = spans[h]
                        if start < offset + len(block) and end > offset:
                            part.update(memoryview(block)[max(0, start - offset):end - offset])
                    offset += len(block)
                require(offset == length)
            complete(proc)
        source = full.hexdigest()
        require(policy.read_bytes() == initial)
        if (purge_filter.source_token(source) in tokens
                or purge_filter.observation_token(str(path), source) in tokens):
            continue
        if stream is None:
            outputs = [r for r in parts(raw, tokens) if r[0] in indexes]
        else:
            outputs = [(h, spans[h][0], owner) for h, part in active.items() if part.hexdigest() == h]
        require(policy.read_bytes() == initial)
        yield dict(snapshot=sid, member=digest(str(path)), source=source, length=length,
                   stream=stream, outputs=outputs, policy=expected)


def verify(rows, expected, declared, indexes, spans):
    seen, hits = set(), {}
    end = None
    for row in rows:
        require(end is None)
        if "complete" in row:
            end = row
            continue
        require(set(row) == {"snapshot", "member", "source", "length", "stream", "outputs", "policy"})
        require(row["policy"] == pin(expected))
        sid, member = pin(row["snapshot"]), pin(row["member"])
        require((sid, member) not in seen and sid in declared)
        require(type(row["length"]) is int and declared[sid].get(pin(row["source"])) == row["length"])
        seen.add((sid, member))
        stream = row["stream"]
        choices = indexes if stream is None else spans[pin(stream)]
        for checksum, n, owner in row["outputs"]:
            require(pin(checksum) and type(n) is int and pin(owner))
            if checksum in choices:
                require(choices[checksum][:2] == [n, owner])
                if stream is not None:
                    require(choices[checksum][3] <= row["length"])
                require(hits.setdefault(checksum, n) == n)
    require(seen and end == dict(complete=len(seen)) and type(end["complete"]) is int)
    return hits
