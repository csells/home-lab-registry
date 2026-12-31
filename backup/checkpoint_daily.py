"""Bind a private checkpoint audit to an independently verified daily cut.

Receipts contain hashes only. Never treat a membership declaration as a
successful read or use this audit to admit an object into an archive.
"""
from collections import defaultdict
import os

from checkpoint_batches import canonical, decode
from checkpoint_prefixes import candidates, checked, measure, select
from checkpoint_proofs import compare, policy_digest, read
from drive_inventory import pin, receipts, require, timestamp


def inventory(repository, listing, dump, policy, expected, ids):
    """Use the immutable listing from the original comparison, including markers."""
    initial = policy.read_bytes()
    tokens = set(map(pin, decode(initial)))
    require(tokens and policy_digest(tokens) == pin(expected))
    snapshots = listing()
    ids = sorted(map(pin, ids))
    require(ids and sorted(item["id"] for item in snapshots) == ids)

    def guarded(*args):
        require(policy.read_bytes() == initial)
        data = dump(*args)
        require(policy.read_bytes() == initial)
        return data

    count = 0
    for row in receipts(snapshots, guarded, repository):
        require(row["kind"] == "daily")
        yield row
        count += 1
    require(count and ids == sorted(item["id"] for item in listing()))
    require(policy.read_bytes() == initial)
    yield dict(complete=count, policy=expected, ids=ids)


def reconcile(published, archived, direct, checkpoint, stream, baseline):
    """Recover the exact daily gap set, including direct-only observations."""
    compare(published, archived, checkpoint)
    published.seek(0)
    archived.seek(0)
    live, imports = read(published)
    saved, historical = read(archived)
    extra, observations = read(direct)
    require(extra["policy"] == live["policy"] and not extra["snapshot"] and not extra["inventory"])
    ids = saved["inventory"]["listed"]
    require(all(s == m for s, m in extra["heads"].items()))
    require(extra["heads"].keys().isdisjoint(live["heads"].keys() | set(ids)))
    require(len(imports) + len(observations) == baseline["observations"])
    require(len(live["heads"]) + len(extra["heads"]) == baseline["publications"])
    require(len(extra["heads"]) == baseline["direct_publications"])
    require(len(ids) == baseline["snapshots"] and baseline["hourly_references"] == 0)
    objects, imported = {}, set()
    for rows in (imports, observations):
        for _, _, h, n, _ in rows:
            require(objects.setdefault(h, n) == n)
            if rows is imports:
                imported.add(h)

    captures, files, declared = {}, {}, {}
    end = last = None
    for line in stream:
        require(end is None)
        row = decode(line)
        if "complete" in row:
            end = row
            continue
        sid = pin(row["snapshot"])
        require(row["kind"] == "daily" and sid not in captures and sid in ids)
        captures[sid] = pin(row["receipt"])
        declared[sid] = row["files"]
        stamp = timestamp(row["stamp"])
        last = max(last or stamp, stamp)
        for h, n in row["files"].items():
            require(type(n) is int and n >= 0 and files.setdefault(pin(h), n) == n)
            require(objects.get(h, n) == n)
    require(end == dict(complete=len(captures), policy=live["policy"], ids=sorted(ids)))
    require(type(end["complete"]) is int and len(captures) == baseline["daily"])
    require(last == timestamp(baseline["last_daily"]))
    require(captures.keys() == saved["heads"].keys() & set(saved["inventory"]["daily"]))

    def count(keys):
        return dict(objects=len(keys), bytes=sum(objects[h] for h in keys))

    gaps = objects.keys() - files.keys()
    require(count(objects) == baseline["eligible"] and count(gaps) == baseline["unmatched"])
    known = {h for _, _, h, _, _ in historical}
    current = {h for sid, _, h, _, _ in historical if sid in captures}
    proofs = {(sid, v) for sid, kind, v in saved["inventory"]["proofs"] if kind == "capture"}
    bound = {s: h for s, h in captures.items() if saved["heads"].get(s) == h and (s, h) in proofs}
    summary = dict(eligible=count(objects), daily_gap=count(gaps),
                   daily_only=count((objects.keys() - current) - gaps),
                   checkpoint_daily_only=count(current & gaps),
                   local_without_locator=count((gaps & imported) - known),
                   direct_without_locator=count((gaps - imported) - known),
                   captures=len(captures), bound_captures=len(bound), restore_verified=False)
    return summary, bound, gaps, declared


def projections(published, archived, direct, checkpoint, stream, baseline, *, primary=None):
    """Select a single authenticated source for each candidate in the original gap."""
    summary, bound, gaps, declared = reconcile(published, archived, direct, checkpoint, stream, baseline)
    for source in (published, archived, direct):
        source.seek(0)
    policy, options = candidates(published, archived, checkpoint, direct=direct, captures=bound)
    eligible = {}
    for h in options.keys() & gaps:
        choices = {row for row in options[h] if row[2] in bound and declared[row[2]].get(row[1]) == row[0]}
        if choices:
            eligible[h] = choices
    groups = select(eligible)
    if primary is not None:
        groups = alternatives(eligible, groups, policy, primary)
    return summary, policy, groups


def alternatives(options, groups, policy, journal):
    """Try only unresolved targets against distinct alternate source bytes.

    A physical input can serve many earlier revisions. Read it once for
    all still untested pairs. Never use two copies of the same content.
    """
    completed, hits = verified(groups, policy, journal)
    require(completed == groups.keys())
    attempted = {(target, key[2]) for key, members in groups.items() for target in members}
    result = defaultdict(dict)
    for target in options.keys() - hits.keys():
        for length, source, sid, key, path, size, owner, member in sorted(options[target]):
            if (target, source) not in attempted:
                result[sid, key, source, length][target] = (size, path, owner, member)
                attempted.add((target, source))
    return result


def batches(groups, policy, completed):
    """Batch one snapshot at a time and keep repeated revisions in one read."""
    require(completed <= groups.keys())
    remaining = defaultdict(list)
    for key in groups.keys() - completed:
        remaining[key[0]].append(key)
    for sid in sorted(remaining, key=lambda s: (-len(remaining[s]), s)):
        plans, size = {}, 0
        for key in sorted(remaining[sid], key=lambda t: (-t[3], t[1])):
            _, member, source, n = key
            require(0 < n <= 1 << 30)
            if len(plans) == 64 or size + n > 1 << 30:
                yield dict(snapshot=sid, policy=policy, plans=plans)
                plans, size = {}, 0
            require(member not in plans)
            plans[member] = [source, n, {h: v[0] for h, v in groups[key].items()}]
            size += n
        yield dict(snapshot=sid, policy=policy, plans=plans)


def controller(repo, policy, requests):
    """Only return results after each complete encrypted input matched."""
    require(0 < len(requests) <= 8)
    expected = requests[0]["policy"]
    seen = set()
    for request in requests:
        sid = request["snapshot"]
        require(request["policy"] == expected)
        for key in request["plans"]:
            require((sid, key) not in seen)
            seen.add((sid, key))
        yield from measure(repo, policy, expected, sid, request["plans"])
    yield dict(complete=len(seen))


def verified(groups, policy, journal):
    completed, hits = set(), {}
    for line in journal:
        row = decode(line)
        key = row["snapshot"], row["member"], row["source"], row["length"]
        require(key in groups and key not in completed)
        result = checked({key: groups[key]}, policy, [row])
        # Multiple independent versions can reproduce the same prefix.
        # Keep a single match per exact target digest.
        for target, method in result.items():
            hits.setdefault(target, method)
        completed.add(key)
    return completed, hits


def record(groups, policy, requests, stream, journal):
    """Preserve independently checked reads on interruption, reject incomplete runs."""
    from itertools import islice
    journal.seek(0)
    completed, _ = verified(groups, policy, journal)
    require(0 < len(requests) <= 8)
    require(requests == list(islice(batches(groups, policy, completed), len(requests))))
    stream = iter(stream)
    count = 0
    for request in requests:
        pending = set(request["plans"])
        while pending:
            row = decode(next(stream, b"{}"))
            key = row.get("snapshot"), row.get("member"), row.get("source"), row.get("length")
            require(key[0] == request["snapshot"] and key[1] in pending and key in groups)
            checked({key: groups[key]}, policy, [row])
            pending.remove(key[1])
            journal.write(canonical(row) + b"\n")
            journal.flush()
            os.fsync(journal.fileno())
            count += 1
    end = decode(next(stream, b"{}"))
    require(end == dict(complete=count) and type(end["complete"]) is int and next(stream, None) is None)
    return count
