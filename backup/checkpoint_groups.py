"""Read exact, fully eligible folders in one restic session per directory.

The planner sees only hashes of paths, parent chains and sizes. The controller
must resolve the entire selection again before opening a single directory.
"""
from collections import defaultdict
import hashlib
from pathlib import PurePosixPath
import tarfile

from checkpoint_batches import DEFAULT_BYTES, canonical, check_row, decode, verified
from checkpoint_proofs import digest, policy_digest
from drive_inventory import pin, require

MAX_FILES = 512


def topology(repo, sid):
    from browse import complete, restic

    with restic(repo, "ls", "--json", pin(sid)) as proc:
        for line in proc.stdout:
            row = decode(line)
            if row.get("type") == "dir" or row.get("struct_type") == "snapshot":
                continue
            if "path" not in row:
                require("id" in row)
                continue
            path = PurePosixPath(row["path"])
            require(path.is_absolute() and ".." not in path.parts and str(path) == row["path"])
            yield path, row["size"] if row.get("type") == "file" else None
        complete(proc)


def inventory(repo, sid):
    return [[digest(str(path)), size, [digest(str(d)) for d in path.parents]]
            for path, size in topology(repo, sid)]


def inventories(repo, plan, policy):
    """List only the requested snapshot set and never return clear paths."""
    initial = policy.read_bytes()
    tokens = set(map(pin, decode(initial)))
    require(tokens and policy_digest(tokens) == plan["policy"])
    require(0 < len(plan["scope"]) <= 4)
    for sid, wanted in plan["scope"].items():
        require(policy.read_bytes() == initial and wanted)
        rows = inventory(repo, sid)
        available = {key: size for key, size, _ in rows}
        require(len(available) == len(rows))
        require(all(available.get(pin(k)) == size and type(size) is int and pin(h)
                    for k, (h, size) in wanted.items()))
        require(policy.read_bytes() == initial)
        yield [sid, rows]


def pending(scope, completed):
    result = {}
    for sid, members in scope["scope"].items():
        wanted = {k: pair for k, pair in members.items() if pair[0] not in completed}
        if wanted:
            result[sid] = wanted
    return result


def groups(scope, listing, completed):
    """Prefer larger sets of unique objects per read. Never include a bystander."""
    eligible = []
    for sid, rows in listing.items():
        pending = scope["scope"][sid]
        directories = defaultdict(list)
        rejected = set()
        for key, size, parents in rows:
            if key not in pending or pending[key][0] in completed or pending[key][1] != size:
                rejected.update(parents)
            else:
                for d in parents:
                    directories[d].append(key)
        for directory, keys in directories.items():
            if directory in rejected or not 2 <= len(keys) <= MAX_FILES:
                continue
            members = {k: pending[k] for k in keys}
            size = sum(n for _, n in members.values())
            sums = {h for h, _ in members.values()}
            if len(sums) >= 2 and size <= DEFAULT_BYTES:
                eligible.append((-len(sums), size, sid, directory, members))
    seen = set(completed)
    for _, size, sid, directory, members in sorted(eligible, key=lambda x: x[:4]):
        if any(h in seen for h, _ in members.values()):
            continue
        yield dict(policy=scope["policy"], scope={sid: members}, directory=directory)
        seen.update(h for h, _ in members.values())


def validate(group):
    require(set(group) == {"scope", "policy", "directory"})
    sid, = group["scope"]
    members = group["scope"][sid]
    require(pin(sid) and pin(group["policy"]) and pin(group["directory"]))
    require(2 <= len(members) <= MAX_FILES)
    require(all(pin(k) and pin(h) and type(n) is int and n >= 0 for k, (h, n) in members.items()))
    lengths = {}
    for checksum, n in members.values():
        require(lengths.setdefault(checksum, n) == n)
    require(len(lengths) >= 2)
    require(sum(n for _, n in members.values()) <= DEFAULT_BYTES)
    return sid, members


def folders(listing, requested):
    """Resolve the full contents of selected directories in a single pass."""
    result = defaultdict(list)
    for path, size in listing:
        for parent in path.parents:
            key = digest(str(parent))
            if key in requested:
                result[key].append((parent, path, size))
    return result


def resolve(repo, group, tokens, *, files=None):
    from exporters.purge_filter import observation_token, source_token
    sid, members = validate(group)
    names = {}
    folder = None
    if files is None:
        files = folders(topology(repo, sid), {group["directory"]})
    for parent, path, size in files.get(group["directory"], []):
        require(folder is None or folder == parent)
        folder = parent
        key = digest(str(path))
        require(key in members and key not in names and size == members[key][1])
        checksum = members[key][0]
        require(source_token(checksum) not in tokens and observation_token(str(path), checksum) not in tokens)
        names[key] = path
    require(folder is not None and names.keys() == members.keys())
    return folder, names


def measure(repo, group, policy, *, files=None):
    from browse import complete, restic
    initial = policy.read_bytes()
    tokens = set(map(pin, decode(initial)))
    sid, wanted = validate(group)
    require(tokens and policy_digest(tokens) == group["policy"])
    folder, names = resolve(repo, group, tokens, files=files)
    require(policy.read_bytes() == initial)
    seen = set()
    with restic(repo, "dump", sid, "--", str(folder)) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|", bufsize=131072) as archive:
            for item in archive:
                if item.isdir():
                    continue
                require(item.isfile() and ".." not in PurePosixPath(item.name).parts)
                leaf = item.name.lstrip("/")
                candidates = {base / leaf for base in (PurePosixPath("/"), folder, folder.parent)}
                matches = [digest(str(p)) for p in candidates if digest(str(p)) in names]
                require(len(matches) == 1 and matches[0] not in seen)
                key = matches[0]
                checksum, size = wanted[key]
                require(item.size == size and policy.read_bytes() == initial)
                actual = hashlib.sha256()
                with archive.extractfile(item) as src:
                    while block := src.read(1 << 20):
                        require(policy.read_bytes() == initial)
                        actual.update(block)
                require(actual.hexdigest() == checksum)
                seen.add(key)
        while proc.stdout.read(1 << 20):
            pass
        complete(proc)
    require(seen == wanted.keys() and policy.read_bytes() == initial)
    return [dict(snapshot=sid, member=k, checksum=h, size=n, policy=group["policy"])
            for k, (h, n) in wanted.items()]


def record(scope, group, response, journal, excluded):
    """Append only after the whole directory passed, including restic exit."""
    import os
    sid, members = validate(group)
    require(response["plan"] == hashlib.sha256(canonical(group)).hexdigest())
    require(len(response["rows"]) == len(members))
    journal.seek(0)
    seen = verified(scope, journal).keys() | excluded
    # Every physical path must pass, even if two files share content.
    # Keep one witness per distinct object in the resumable journal.
    paths, witnesses = set(), {}
    for row in response["rows"]:
        check_row(scope, row)
        check_row(group, row)
        require(row["member"] not in paths and row["checksum"] not in seen)
        paths.add(row["member"])
        witnesses.setdefault(row["checksum"], row)
    journal.write(b"".join(canonical(row) + b"\n" for row in witnesses.values()))
    journal.flush()
    os.fsync(journal.fileno())
    return len(witnesses), sum(row["size"] for row in witnesses.values())


def measure_groups(repo, plans, policy):
    """One reader, bounded work and at most one listing per immutable snapshot."""
    require(0 < len(plans) <= 256)
    seen = set()
    budget = 8 << 30
    for group in plans:
        sid, members = validate(group)
        for h, size in members.values():
            require(h not in seen)
            budget -= size
        seen.update(h for h, _ in members.values())
        require(budget >= 0)
    require(len({next(iter(g["scope"])) for g in plans}) <= 4)
    files = {}
    for group in plans:
        sid = next(iter(group["scope"]))
        if sid not in files:
            requested = {g["directory"] for g in plans if sid in g["scope"]}
            files[sid] = folders(topology(repo, sid), requested)
        rows = measure(repo, group, policy, files=files[sid])
        yield dict(plan=hashlib.sha256(canonical(group)).hexdigest(), rows=rows)


def main():
    import argparse
    import fcntl
    import json
    from pathlib import Path
    import sys
    from checkpoint_batches import compare, deferred

    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("controller", "inventory"):
        modes.add_parser(mode).add_argument("policy", type=Path)
    for mode in ("pending", "select", "record"):
        cmd = modes.add_parser(mode)
        for key in ("published", "archived", "request", "journal"):
            cmd.add_argument(key, type=Path)
        if mode != "pending":
            cmd.add_argument("inventory" if mode == "select" else "plan", type=Path)
    args = parser.parse_args()
    if args.mode in ("controller", "inventory"):
        from archive_index import REPO
        from browse import CONFIG
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        require(not sys.stdout.isatty())
        repo, = [r for r in decode(CONFIG.read_bytes())["repos"] if r["id"] == REPO]
        require(repo["uri"].startswith("rclone:"))
        limit = (8 if args.mode == "inventory" else 2) << 20
        raw = sys.stdin.buffer.read(limit + 1)
        require(len(raw) <= limit)
        measure_plan = inventories if args.mode == "inventory" else measure_groups
        for row in measure_plan(repo, decode(raw), args.policy):
            print(json.dumps(row), flush=True)
        return
    req = decode(args.request.read_bytes())
    with args.published.open("rb") as live, args.archived.open("rb") as saved:
        scope = compare(live, saved, req["checkpoint"], select=req["select"])
    with args.journal.open("r+b") as journal:
        fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)
        excluded = deferred(scope, req)
        done = verified(scope, journal)
        require(excluded.isdisjoint(done))
        if args.mode in ("pending", "select"):
            require(not sys.stdout.isatty())
            remaining = pending(scope, done.keys() | excluded)
            if args.mode == "pending":
                require(remaining and len(remaining) <= 4)
                print(json.dumps(dict(policy=scope["policy"], scope=remaining)))
                return
            with args.inventory.open("rb") as stream:
                listing = unique_inventory(stream)
            require(remaining.keys() <= listing.keys() <= scope["scope"].keys())
            chosen = []
            budget = 8 << 30
            for group in groups(scope, listing, done.keys() | excluded):
                size = sum(n for _, n in validate(group)[1].values())
                if size <= budget:
                    chosen.append(group)
                    budget -= size
                if len(chosen) == 256:
                    break
            require(chosen)
            print(json.dumps(chosen))
        else:
            plans = decode(args.plan.read_bytes())
            require(plans)
            for group, response in zip(plans, sys.stdin.buffer, strict=True):
                record(scope, group, decode(response), journal, excluded)
            journal.seek(0)
            results = verified(scope, journal)
            print(json.dumps(dict(objects=len(results), bytes=sum(results.values()), restore_verified=False)))


def unique_inventory(stream):
    result = {}
    for line in stream:
        sid, rows = decode(line)
        require(pin(sid) not in result)
        result[sid] = rows
    return result


if __name__ == "__main__":
    import sys
    try:
        main()
    except Exception as exc:
        sys.exit("Grouped readback stopped (" + type(exc).__name__ + ")")
