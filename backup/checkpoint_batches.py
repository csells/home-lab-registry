"""Verify a bounded selection from an authenticated checkpoint comparison.

Operate only over private operator pipes. The journal is a record of reads,
never an input to restore, admission, deletion or publication.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sys

from checkpoint_proofs import compare, digest, policy_digest
from drive_inventory import pin, require, unique

DEFAULT_BYTES = 1 << 30
MAX_BYTES = 1152 << 20
MAX_MEMBERS = 32
MAX_BATCHES = 8


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def decode(data):
    return json.loads(data, object_pairs_hook=unique)


def batch(scope, sid, completed, *, budget=DEFAULT_BYTES, count=MAX_MEMBERS):
    """Schedule each digest once, even across overlapping histories."""
    require(type(count) is int and 0 < count <= MAX_MEMBERS)
    require(type(budget) is int and 0 < budget <= MAX_BYTES)
    chosen = {}
    seen = set(completed)
    items = scope["scope"][pin(sid)].items()
    # Each member requires its own repository read. Prefer the largest that
    # fits, with a deterministic tie break for retries.
    for key, (checksum, size) in sorted(items, key=lambda item: (-item[1][1], item[0])):
        require(pin(key) and pin(checksum) and type(size) is int and size >= 0)
        if checksum not in seen and size <= budget:
            chosen[key] = [checksum, size]
            seen.add(checksum)
            budget -= size
            if len(chosen) == count:
                break
    return dict(policy=pin(scope["policy"]), scope={sid: chosen})


def validate(plan):
    require(set(plan) == {"policy", "scope"} and len(plan["scope"]) == 1)
    sid, = plan["scope"]
    require(plan["scope"][sid] and batch(plan, sid, set(), budget=MAX_BYTES) == plan)
    return sid, plan["scope"][sid]


def series(scope, sid, completed, *, budget=DEFAULT_BYTES, count=MAX_MEMBERS):
    """Amortize one snapshot listing over bounded, non-overlapping batches."""
    plans, seen = [], set(completed)
    for _ in range(MAX_BATCHES):
        plan = batch(scope, sid, seen, budget=budget, count=count)
        if not plan["scope"][sid]:
            break
        plans.append(plan)
        seen.update(h for h, _ in plan["scope"][sid].values())
    require(plans)
    return plans


def measure(repo, plan, policy):
    for row in measure_series(repo, [plan], policy):
        if "complete" not in row:
            yield row


def combine(plans, expected_policy):
    require(isinstance(plans, list) and 0 < len(plans) <= MAX_BATCHES)
    sid, _ = validate(plans[0])
    wanted, seen = {}, set()
    for plan in plans:
        source, members = validate(plan)
        require(source == sid and expected_policy == plan["policy"])
        for key, pair in members.items():
            require(key not in wanted and pair[0] not in seen)
            seen.add(pair[0])
            wanted[key] = pair
    return sid, wanted


def measure_series(repo, plans, policy):
    """Resolve only hashed selections on the controller. Never return paths."""
    from browse import complete, restic
    from exporters.purge_filter import observation_token, source_token
    initial = policy.read_bytes()
    tokens = set(map(pin, decode(initial)))
    require(tokens)
    sid, wanted = combine(plans, policy_digest(tokens))
    names = {}
    with restic(repo, "ls", "--json", sid) as proc:
        for line in proc.stdout:
            row = decode(line)
            if row.get("type") != "file":
                continue
            name = row["path"]
            key = digest(name)
            if key in wanted:
                checksum, size = wanted[key]
                path = PurePosixPath(name)
                require(path.is_absolute() and ".." not in path.parts and str(path) == name)
                require(key not in names and row["size"] == size)
                require(source_token(checksum) not in tokens and observation_token(name, checksum) not in tokens)
                names[key] = name
        complete(proc)
    require(names.keys() == wanted.keys())
    for plan in plans:
        yield from measure_resolved(repo, plan, policy, initial, names)
        yield dict(complete=hashlib.sha256(canonical(plan)).hexdigest())


def measure_resolved(repo, plan, policy, initial, names):
    from browse import complete, restic
    sid, wanted = validate(plan)
    for key, (checksum, size) in wanted.items():
        require(policy.read_bytes() == initial)
        with restic(repo, "dump", sid, "--", names[key]) as proc:
            actual = hashlib.sha256()
            remaining = size
            while remaining:
                block = proc.stdout.read(min(1 << 20, remaining))
                require(block and policy.read_bytes() == initial)
                actual.update(block)
                remaining -= len(block)
            require(not proc.stdout.read(1))
            complete(proc)
        require(actual.hexdigest() == checksum and policy.read_bytes() == initial)
        yield dict(snapshot=sid, member=key, checksum=checksum, size=size, policy=plan["policy"])
    require(policy.read_bytes() == initial)


def check_row(scope, row):
    require(set(row) == {"snapshot", "member", "checksum", "size", "policy"})
    require(row["policy"] == scope["policy"] and type(row["size"]) is int)
    require(scope["scope"].get(row["snapshot"], {}).get(row["member"]) == [row["checksum"], row["size"]])


def verified(scope, journal):
    completed = {}
    for line in journal:
        row = decode(line)
        check_row(scope, row)
        require(row["checksum"] not in completed)
        completed[row["checksum"]] = row["size"]
    return completed


def deferred(scope, request):
    """Do not reread separately checked objects or count them as journal proof."""
    if "defer" not in request:
        return set()
    prior = request["defer"]
    require(prior["policy"] == scope["policy"] and type(prior["objects"]) is list)
    omitted = {pin(value) for value in prior["objects"]}
    require(len(omitted) == len(prior["objects"]))
    require(omitted <= {h for items in scope["scope"].values() for h, _ in items.values()})
    return omitted


def record(scope, plan, stream, journal):
    """Resume only whole, verified members. A partial batch still fails."""
    sid, expected = validate(plan)
    require(scope["policy"] == plan["policy"])
    for key, value in expected.items():
        require(scope["scope"][sid].get(key) == value)
    journal.seek(0)
    done = verified(scope, journal)
    require(done.keys().isdisjoint(v[0] for v in expected.values()))
    seen = set()
    complete = False
    for line in stream:
        require(not complete)
        row = decode(line)
        if "complete" in row:
            require(row == {"complete": hashlib.sha256(canonical(plan)).hexdigest()})
            complete = True
            continue
        check_row(plan, row)
        require(row["member"] not in seen)
        seen.add(row["member"])
        journal.write(canonical(row) + b"\n")
        journal.flush()
        os.fsync(journal.fileno())
    require(complete and seen == expected.keys())
    return dict(verified=len(seen), bytes=sum(n for _, n in expected.values()), restore_verified=False)


def record_series(scope, plans, stream, journal):
    from itertools import islice
    combine(plans, scope["policy"])
    count = size = 0
    stream = iter(stream)
    for plan in plans:
        rows = islice(stream, len(validate(plan)[1]) + 1)
        report = record(scope, plan, rows, journal)
        count += report["verified"]
        size += report["bytes"]
    require(next(stream, None) is None)
    return dict(verified=count, bytes=size, restore_verified=False)


def main():
    import fcntl
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("controller").add_argument("policy", type=Path)
    for mode in ("select", "record", "summary"):
        command = sub.add_parser(mode)
        if mode != "summary":
            command.add_argument("--series", action="store_true")
        for key in ("published", "archived", "request", "journal"):
            command.add_argument(key, type=Path)
        if mode == "record":
            command.add_argument("plan", type=Path)
    args = parser.parse_args()
    if args.mode == "controller":
        import resource
        from browse import CONFIG
        from archive_index import REPO
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        require(not sys.stdout.isatty())
        repo, = [r for r in decode(CONFIG.read_bytes())["repos"] if r["id"] == REPO]
        require(repo["uri"].startswith("rclone:"))
        raw = sys.stdin.buffer.read(65537)
        require(len(raw) <= 65536)
        plan = decode(raw)
        for row in measure_series(repo, plan if isinstance(plan, list) else [plan], args.policy):
            print(json.dumps(row), flush=True)
        return
    request = decode(args.request.read_bytes())
    require(request["select"])
    with args.published.open("rb") as live, args.archived.open("rb") as saved:
        scope = compare(live, saved, request["checkpoint"], select=request["select"])
    omitted = deferred(scope, request)
    with args.journal.open("a+b" if args.mode == "select" else "r+b") as journal:
        fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if getattr(args, "series", False):
            journal.seek(0)
            done = verified(scope, journal)
            require(omitted.isdisjoint(done))
            plans = series(scope, request["snapshot"], done.keys() | omitted,
                           budget=request.get("budget", DEFAULT_BYTES), count=request.get("count", MAX_MEMBERS))
            if args.mode == "select":
                require(not sys.stdout.isatty())
                print(json.dumps(plans))
            else:
                require(decode(args.plan.read_bytes()) == plans)
                print(json.dumps(record_series(scope, plans, sys.stdin.buffer, journal)))
            return
        if args.mode == "record":
            plan = decode(args.plan.read_bytes())
            sid, planned = validate(plan)
            require(sid == request["snapshot"] and omitted.isdisjoint(h for h, _ in planned.values()))
            require(sum(n for _, n in planned.values()) <= request.get("budget", DEFAULT_BYTES))
            require(len(planned) <= request.get("count", MAX_MEMBERS))
            print(json.dumps(record(scope, plan, sys.stdin.buffer, journal)))
            return
        journal.seek(0)
        done = verified(scope, journal)
        require(omitted.isdisjoint(done))
        if args.mode == "summary":
            remaining = {h: n for items in scope["scope"].values() for h, n in items.values()
                         if h not in done and h not in omitted}
            print(json.dumps(dict(objects=len(done), bytes=sum(done.values()), deferred=len(omitted),
                                  remaining=len(remaining), remaining_bytes=sum(remaining.values()),
                                  restore_verified=False)))
            return
        require(not sys.stdout.isatty())
        plan = batch(scope, request["snapshot"], done.keys() | omitted, budget=request.get("budget", DEFAULT_BYTES),
                     count=request.get("count", MAX_MEMBERS))
        validate(plan)
        print(json.dumps(plan))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except Exception as exc:
        sys.exit("Readback unavailable (" + type(exc).__name__ + ")")
