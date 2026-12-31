"""Extend an existing recovery comparison with one later scheduled daily backup.

Only whole-file matches confirmed by the controller's readback count here.
These records cannot establish how a member was produced or admit a restore.
"""
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import json
import sys

import checkpoint_batches as batches
import checkpoint_proofs
import daily_witness
from drive_inventory import pin, receipts, repository_reader, require, timestamp


def controller(operation, policy, expected):
    """Run on the controller. Send only the requested authenticated increment."""
    initial = policy.read_bytes()
    tokens = set(map(pin, batches.decode(initial)))
    require(tokens and checkpoint_proofs.policy_digest(tokens) == pin(expected))
    proof = daily_witness.controller(operation)
    daily_witness.validate(proof, operation, datetime.now(timezone.utc))
    repository, listing, dump = repository_reader()

    def pair():
        ids = {proof["snapshot"], proof["marker"]}
        return sorted((row for row in listing() if row["id"] in ids), key=lambda r: r["id"])

    def guarded(*args):
        require(policy.read_bytes() == initial)
        raw = dump(*args)
        require(policy.read_bytes() == initial)
        return raw

    rows = pair()
    require(len(rows) == 2)
    capture, = receipts(rows, guarded, repository, provenance=True)
    require(capture["kind"] == "daily" and capture["snapshot"] == proof["snapshot"])
    require(capture["receipt"] == proof["receipt"] and capture["stamp"] == proof["cut"])
    require(pair() == rows and policy.read_bytes() == initial)
    return dict(verified=proof, policy=expected, capture=capture)


def select(package, previous, policy, remaining, proof):
    """Bind a separately signed observation and deduplicate actual delivered bytes."""
    require(package["verified"] == proof and package["policy"] == pin(policy))
    daily = package["capture"]
    require(daily["kind"] == "daily" and daily["receipt"] == proof["receipt"])
    require(daily["stamp"] == proof["cut"] and timestamp(proof["cut"]) > timestamp(previous))
    sid = pin(proof["snapshot"])
    require(daily["snapshot"] == sid and set(daily["files"]) == set(daily["members"].values()))
    members, seen = {}, set()
    for key, h in sorted(daily["members"].items()):
        pin(key)
        size = daily["files"][pin(h)]
        require(type(size) is int and size >= 0)
        if h in remaining and h not in seen:
            require(remaining[h] == size)
            members[key] = [h, size]
            seen.add(h)
    return dict(policy=policy, scope={sid: members})


def confirm(scope, plans, response, remaining):
    """Never credit a partial batch, a duplicate claim, or a reference without bytes."""
    if not plans:
        require(not any(scope["scope"].values()) and not response.read(1))
        return {}
    sid, wanted = batches.combine(plans, scope["policy"])
    require(scope["scope"] == {sid: wanted})
    verified = {}
    for plan in plans:
        _, members = batches.validate(plan)
        pending = set(members)
        for _ in members:
            row = batches.decode(response.readline(4096))
            batches.check_row(plan, row)
            h = row["checksum"]
            require(row["member"] in pending and h not in verified and remaining[h] == row["size"])
            pending.remove(row["member"])
            verified[h] = row["size"]
        end = batches.decode(response.readline(4096))
        require(not pending and end == {"complete": hashlib.sha256(batches.canonical(plan)).hexdigest()})
    require(not response.read(1))
    return verified


def compare(folder, witness, operation, now, *, evidence=None):
    import checkpoint_summary

    summary, remaining = checkpoint_summary.reconcile(folder, evidence=evidence)
    baseline = batches.decode((folder / "dailyBaseline").read_bytes())
    proof = daily_witness.verify((witness / "published").read_bytes(), (witness / "watcher.pub").read_bytes(),
                                 operation, now)
    with (folder / "dailyVerified").open("rb") as f:
        for line in f:
            prior = batches.decode(line)
    require(proof["snapshot"] not in prior["ids"] and proof["marker"] not in prior["ids"])
    package = batches.decode((folder / f"refresh{operation}").read_bytes())
    scope = select(package, baseline["last_daily"], prior["policy"], remaining, proof)
    plans = batches.decode((folder / "freshPlans").read_bytes())
    with (folder / "freshResult").open("rb") as f:
        hits = confirm(scope, plans, f, remaining)
    outstanding = {k: n for k, n in remaining.items() if k not in hits}
    require(len(outstanding) + len(hits) == len(remaining))
    if evidence is not None:
        require(evidence["policy"] == package["policy"] and proof["snapshot"] not in evidence["declarations"])
        evidence["declarations"][proof["snapshot"]] = package["capture"]["files"]
        evidence["witnessed"].update(hits)
        evidence["stamp"] = proof["cut"]
        evidence["refresh_digest"] = hashlib.sha256(batches.canonical(package)).hexdigest()
    return dict(operation=operation, previous=summary["remaining"],
                additional=dict(objects=len(hits), bytes=sum(hits.values())),
                remaining=dict(objects=len(outstanding), bytes=sum(outstanding.values())),
                restore_verified=False), outstanding


if __name__ == "__main__":
    try:
        result, _ = compare(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), datetime.now(timezone.utc))
        print(json.dumps(result))
    except Exception as exc:
        sys.exit(f"Daily comparison refused ({type(exc).__name__})")
