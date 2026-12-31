"""Compare independent before/after member fingerprints and published receipts.

The observer gets no names, messages or store contents. Only opaque whole
member fingerprints cross this boundary. A disappearance requires separate
reconciliation even if the remaining census is healthy.
"""
from collections import Counter
from datetime import UTC, datetime
import hashlib
import json

from drive_inventory import pin, require, unique


def projection(record):
    require(set(record) == {"all", "delta"})
    for section in record.values():
        require(isinstance(section, dict))
        for member, version in section.items():
            pin(member)
            pin(version)
    require(record["delta"].items() <= record["all"].items())
    return record["all"]


def timestamp(value):
    result = datetime.fromisoformat(value)
    require(result.utcoffset() is not None)
    return result


def compare(before, after, published, files):
    old, new = projection(before), projection(after)
    delta = after["delta"]
    require(type(files) is int and files == len(delta))
    require(published == delta)
    changed = new.items() - old.items()
    require(changed <= delta.items())
    removed = len(old.keys() - new.keys())
    return dict(previous=len(old), current=len(new), added=len(new.keys() - old.keys()),
                changed_or_added=len(changed), disappeared=removed, delivered=len(delta),
                repeated=len(delta) - len(changed), reconciled=not removed)


def membership(census):
    detail = census["summary"]
    require(all(detail[k] == 0 for k in ("issues", "unmatched", "skipped")))
    require(set(detail["states"]) <= {"observed", "no-matches"})
    require(detail["states"]["observed"] == len(census["stamps"]) > 0)
    require(all(type(v) is int and v > 0 for v in census["profiles"].values()))
    return Counter(map(pin, census["stamps"]))


def profile_growth(root, rules, evidence):
    """On the enrolled producer, recreate both profile stamps from real membership.

    Inspect creation times only for newly published paths. Never export paths.
    An edited, renamed or removed predecessor cannot pass as an addition.
    """
    from exporters import mac_conversations, session_files

    prior = membership(evidence["census"])
    changed = membership(evidence["followup"]) - prior
    new = evidence["after"]["native"]["all"].keys() - evidence["before"]["native"]["all"].keys()
    transitions = []
    for profile in mac_conversations.inventory(root, rules)[1]:
        agent, base = profile["agent"], profile["root"]
        if evidence["followup"]["profiles"].get(agent, 0) <= evidence["census"]["profiles"].get(agent, 0):
            continue
        paths = set()
        reports = session_files.discover_profiles(root, [profile], paths, set(), mac_conversations.secret)
        require(not any(row["status"] in ("inaccessible", "symlink") for row in reports))
        current = session_files.inventory_stamp(agent, base, paths)
        if current not in changed:
            continue
        births, added = {}, set()
        for path in paths:
            name = hashlib.sha256(str(path).encode()).hexdigest()
            if name in new:
                file = root / path
                require(file.is_relative_to(root) and file.resolve(strict=True) == file and file.is_file())
                births[name] = datetime.fromtimestamp(file.stat().st_birthtime, UTC).isoformat()
                added.add(path)
        previous = session_files.inventory_stamp(agent, base, paths - added)
        require(previous in prior and added)
        transitions.append(dict(provider=agent, before=previous, after=current, births=births))
    return transitions


def additions(census, report, before, after, published, followup, transitions):
    """Allow a growing file profile only with independent before and after evidence."""
    prior = membership(census)
    counts = Counter(census["profiles"])
    added = set()
    if transitions:
        require(timestamp(report["finished"]) <= timestamp(followup["start"]) <= timestamp(followup["finish"]))
        require((timestamp(followup["finish"]) - timestamp(report["finished"])).total_seconds() <= 120)
        require(membership(followup) == Counter(report["stamps"]) and
                followup["profiles"] == report["profiles"])
        for change in transitions:
            old, new = pin(change["before"]), pin(change["after"])
            require(old != new and prior[old] == 1 and new not in prior and change["births"])
            require(old not in report["stamps"] and new in report["stamps"])
            prior[old] -= 1
            prior[new] += 1
            for name, birth in change["births"].items():
                require(pin(name) not in before["native"]["all"] and name not in added)
                require(name in published["native"] and name in after["native"]["delta"])
                require(timestamp(census["finish"]) < timestamp(birth) <=
                        timestamp(report["receipts"]["native"]["observed"]))
                added.add(name)
                counts[change["provider"]] += 1
    require(prior == Counter(map(pin, report["stamps"])) and counts == report["profiles"])
    return len(added)


def delivery(receipt, published, links):
    """Join physical observations to the exact delivered members, including old versions."""
    require(links.keys() == published.keys())
    totals = Counter(current=0, historical=0, binary=0, empty=0, logical_bytes=0)
    for name, (version, size, role) in links.items():
        require(version == published[name] and type(size) is int and size >= 0)
        require(role in ("current", "historical", "binary", "empty") and (size == 0) == (role == "empty"))
        totals[role] += 1
        totals["logical_bytes"] += size
    payload = receipt["payload_bytes"]
    prefix = receipt.get("reused_prefix_bytes", 0)
    blocks = receipt.get("reused_block_bytes", 0)
    require(all(type(value) is int and value >= 0 for value in (payload, prefix, blocks)))
    require(payload + prefix + blocks == totals["logical_bytes"])
    # Stored bytes and new index locations can be smaller after deduplication.
    require(type(receipt["stored_bytes"]) is int and 0 <= receipt["stored_bytes"] <= totals["logical_bytes"])
    return dict(totals, payload_bytes=payload, reused_bytes=prefix + blocks)


def verify(census, report, before, after, published, followup=None, transitions=(), links=None):
    """Compare one finished round to a separately acquired, immediately prior census."""
    start, finish = (timestamp(report[k]) for k in ("started", "finished"))
    observed, ended = (timestamp(census[k]) for k in ("start", "finish"))
    require(observed <= ended <= start <= finish and (start - observed).total_seconds() <= 120)
    require((finish - start).total_seconds() <= 900)
    require(report["reachable_fresh"] is True and report["failures"] == 0)
    require(type(report["gaps"]) is int and report["gaps"] >= 0)
    require(report["accepted"] is True and report["ready"] is (report["gaps"] == 0))
    receipts = report["receipts"]
    require(before.keys() == after.keys() == published.keys() == receipts.keys() == {"bb", "native"})
    if links is not None:
        require(links.keys() == receipts.keys())
    result = {}
    for kind, row in receipts.items():
        sampled, received, searchable = (timestamp(row[k]) for k in ("observed", "received", "searchable"))
        require(start <= sampled <= received <= searchable <= finish)
        require(all(row[k] == 0 for k in ("missing", "issues", "deferred")))
        result[kind] = compare(before[kind], after[kind], published[kind], row["files"])
        if links is not None:
            result[kind]["physical"] = delivery(row, published[kind], links[kind])
    arrived = additions(census, report, before, after, published, followup, transitions)
    return dict(sources=len(census["stamps"]), gaps=report["gaps"], members=result, arrivals=arrived,
                all_reconciled=all(r["reconciled"] for r in result.values()))


def consecutive(previous, current):
    """Prove continuity of two adjacent scheduled hours, including across midnight."""
    first = verify(**previous)
    require(first["all_reconciled"])
    require(current.get("links") is not None and previous["after"] == current["before"])
    start = timestamp(previous["report"]["started"]).astimezone(UTC)
    next_start = timestamp(current["report"]["started"]).astimezone(UTC)
    require(timestamp(previous["report"]["finished"]) <= timestamp(current["census"]["start"]))
    require(int(next_start.timestamp() // 3600) == int(start.timestamp() // 3600) + 1)
    result = verify(**current)
    require(result["all_reconciled"])
    members = result["members"].values()
    return dict(result, adjacent_hours=True, retransmitted_members=sum(v["repeated"] for v in members),
                payload_bytes=sum(v["physical"]["payload_bytes"] for v in members),
                reused_bytes=sum(v["physical"]["reused_bytes"] for v in members))


if __name__ == "__main__":
    import sys
    try:
        evidence = json.load(sys.stdin, object_pairs_hook=unique)
        print(json.dumps(verify(**evidence)))
    except Exception:
        raise SystemExit("Incomplete or inconsistent hourly receipt evidence") from None
