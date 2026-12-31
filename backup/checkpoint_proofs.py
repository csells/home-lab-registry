"""Compare historical locator metadata without exporting the database or member names.

A bounded read of the first checkpoint member cannot validate the entire tar.
Use an independently pinned encrypted snapshot. Never restore or publish from
these reports. Keep intermediate streams private and check every exit status.
"""
import argparse
from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path, PurePosixPath
import sqlite3
import sys
import tarfile

from drive_inventory import pin, require, unique


def policy_digest(tokens):
    return hashlib.sha256(json.dumps(sorted(tokens), separators=(",", ":")).encode()).hexdigest()


def digest(name):
    return hashlib.sha256(name.encode()).hexdigest()


def report(heads, tokens, rows, snapshot=None, inventory=None):
    require(not sys.stdout.isatty() and tokens and heads)
    print(json.dumps(dict(heads=heads, policy=policy_digest(tokens), snapshot=snapshot, inventory=inventory)))
    count = 0
    for sid, original, checksum, size, path in rows:
        require(sid in heads and type(size) is int and size >= 0)
        print(json.dumps([sid, digest(original), pin(checksum), size, digest(path)]))
        count += 1
    require(count)
    print(json.dumps(dict(complete=True, count=count)))


def locator(repo, source, policy, snapshots):
    """Inspect only the standalone SQLite backup at the start of a search checkpoint."""
    from browse import restic
    from exporters.purge_filter import source_token
    from thread_purge import excluded, exclusions

    snapshot = pin(source["id"])
    require(source["paths"] == ["/agent-session-search-checkpoint.tar"])
    initial = policy.read_bytes()
    tokens = set(map(pin, json.loads(initial)))
    require(tokens)
    with restic(repo, "dump", snapshot, "--", source["paths"][0]) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            item = archive.next()
            require(item and item.isreg() and item.name == "locations.db" and 0 < item.size <= 160 << 20)
            with archive.extractfile(item) as stream:
                raw = bytearray(stream.read())
            require(len(raw) == item.size and raw[:16] == b"SQLite format 3\x00")
    with closing(sqlite3.connect(":memory:")) as db:
        # The checkpoint writer uses SQLite backup, so no WAL is needed.
        # deserialize requires the rollback flags on its private memory copy.
        require(raw[18:20] in (b"\x01\x01", b"\x02\x02"))
        raw[18:20] = b"\x01\x01"
        db.deserialize(raw)
        del raw
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
        require(exclusions(db) == tokens)
        heads = dict(db.execute("SELECT snapshot,manifest FROM publications"))
        proofs = list(db.execute("SELECT snapshot,proof,manifest FROM attestations"))
        require(heads.items() <= {(s, v) for s, k, v in proofs})
        require(not any(k == "local" for _, k, _ in proofs))
        inventory = dict(checkpoint=snapshot, heads=heads, listed=[s["id"] for s in snapshots],
                         proofs=[[s, k if k in ("legacy", "inventory", "catalog", "capture") else "other", v]
                                 for s, k, v in proofs],
                         daily=[t.removeprefix("archive-capture:") for s in snapshots
                                for t in s.get("tags") or [] if t.startswith("archive-capture:")])

        def allowed():
            for sid, member, checksum, size, path in db.execute("SELECT snapshot,member,hash,bytes,path FROM files"):
                require(not excluded(tokens, path, member, checksum) and source_token(checksum) not in tokens)
                yield sid, member, checksum, size, path
            require(policy.read_bytes() == initial)

        report(heads, tokens, allowed(), snapshot, inventory)


def reader(work, *, direct_through=None):
    import fcntl
    import os
    from thread_purge import exclusions

    with (work / "locations.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        require(not any(os.path.lexists(work / name) for name in
                        ("thread-purge.pending", "fleet-pending", "pending", "drive-pending.json")))
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            if direct_through is not None:
                return direct(db, direct_through)
            tokens = exclusions(db)
            heads = dict(db.execute("SELECT snapshot,manifest FROM publications "
                                    "WHERE snapshot IN (SELECT DISTINCT snapshot FROM origins)"))
            rows = db.execute("SELECT snapshot,original,hash,bytes,path FROM files "
                              "JOIN origins USING(snapshot,member)").fetchall()
    report(heads, tokens, rows)


def direct(db, cutoff):
    """Read non-imported observations inside the caller's locked reader transaction."""
    from drive_inventory import timestamp
    from thread_purge import excluded, exclusions, source_token

    require(db.in_transaction)
    through = timestamp(cutoff)
    tokens = exclusions(db)
    declarations = defaultdict(set)
    for sid, proof, manifest in db.execute("SELECT snapshot,proof,manifest FROM attestations"):
        if sid == manifest:
            declarations[sid].add(proof)
    heads, rows = {}, []
    for sid, stamp, manifest, path, member, checksum, size in db.execute("""
            SELECT snapshot,stamp,manifest,path,member,hash,bytes
            FROM files JOIN publications USING(snapshot)
            LEFT JOIN origins USING(snapshot,member) WHERE original IS NULL"""):
        if timestamp(stamp) > through:
            continue
        require(pin(sid) == manifest and "local" in declarations[sid])
        require(any(proof.startswith(("sessions:", "bb-delta:")) and proof[9:].startswith("/sessions/")
                    and proof[9:].endswith("/") and member.startswith(proof[9:])
                    for proof in declarations[sid]))
        require(not excluded(tokens, path, member, checksum) and source_token(checksum) not in tokens)
        heads[sid] = manifest
        rows.append((sid, member, checksum, size, path))
    report(heads, tokens, rows)


def read(stream):
    header = json.loads(next(stream), object_pairs_hook=unique)
    heads = {pin(k): pin(v) for k, v in header["heads"].items()}
    pin(header["policy"])
    rows = set()
    members = set()
    sizes = {}
    end = None
    for line in stream:
        require(end is None)
        row = json.loads(line, object_pairs_hook=unique)
        if isinstance(row, dict):
            end = row
            continue
        require(type(row) is list and len(row) == 5)
        sid, name, checksum, size, path = row
        require(sid in heads and type(size) is int and size >= 0)
        entry = (sid, pin(name), pin(checksum), size, pin(path))
        # A repeated physical member with a different mapping is still a conflict.
        require((sid, name) not in members and sizes.setdefault(checksum, size) == size)
        members.add((sid, name))
        rows.add(entry)
    require(rows and end and end.get("complete") is True and type(end.get("count")) is int
            and end == dict(complete=True, count=len(rows)))
    require({r[0] for r in rows} == heads.keys())
    return header, rows


def compare(published, archived, checkpoint, *, select=None):
    src, wanted = read(published)
    dst, found = read(archived)
    require(src["policy"] == dst["policy"] and not src.get("snapshot") and not src.get("inventory"))
    inventory = dst["inventory"]
    require(pin(dst["snapshot"]) == pin(inventory["checkpoint"]) == pin(checkpoint))
    live = set(map(pin, inventory["listed"]))
    daily = set(map(pin, inventory["daily"]))
    require(all(kind in {"legacy", "inventory", "catalog", "capture", "other"}
                for _, kind, _ in inventory["proofs"]))
    proofs = {(pin(s), pin(checksum)) for s, kind, checksum in inventory["proofs"]}
    require(dst["heads"].items() <= proofs)
    legacy = {pin(s) for s, kind, checksum in inventory["proofs"]
              if kind == "legacy" and dst["heads"].get(s) == pin(checksum)} - daily
    require(dst["snapshot"] in live and dst["heads"] == inventory["heads"] and dst["heads"].keys() <= live)
    require(len(live) == len(inventory["listed"]) and daily and daily <= live)
    common = live & src["heads"].keys()
    require(common and all(src["heads"][s] == dst["heads"].get(s) for s in common))
    local = src["heads"].keys() - common
    require(all(s == src["heads"][s] for s in local))
    expected = {row for row in wanted if row[0] in common}
    require(expected and expected <= found and {x[0] for x in expected} == common)
    daily_keys = {r[2] for r in found if r[0] in daily}
    extra = {r[2]: r[3] for r in expected if r[0] in legacy and r[2] not in daily_keys}
    if select is not None:
        require(type(select) is list and select and len(set(select)) == len(select)
                and set(select) <= (legacy & common))
        scope = {s: {} for s in select}
        for sid, name, checksum, size, _ in expected:
            if sid in scope and checksum in extra:
                require(scope[sid].setdefault(name, [checksum, size]) == [checksum, size])
        require(all(scope.values()))
        return dict(scope=scope, policy=src["policy"])
    return dict(publications=len(common), imported_members=len(expected), local_receipts=len(local),
                historical_publications=len(legacy & common), additional_objects=len(extra),
                additional_bytes=sum(extra.values()), exclusions_match=True,
                full_checkpoint_verified=False, restore_verified=False)


def readback(repo, snapshots, plan, policy, *, bounded_cut=False):
    """Stream bounded encrypted snapshots on the controller and discard all file bytes."""
    from browse import restic, complete
    from exporters.purge_filter import source_token, observation_token

    initial = policy.read_bytes()
    tokens = set(map(pin, json.loads(initial)))
    require(tokens and policy_digest(tokens) == pin(plan["policy"]))
    entries = {s["id"]: s for s in snapshots}
    require(plan["scope"] and len(entries) == len(snapshots))
    if bounded_cut:
        require(len(plan["scope"]) == 1)
    for sid, wanted in plan["scope"].items():
        source = entries[pin(sid)]
        allowed = {"conversation-provider-backfill"}
        if bounded_cut:
            allowed.add("conversation-rollout-catchup")
        require(wanted and allowed.intersection(source.get("tags") or []))
        limit = source["summary"]["total_bytes_processed"]
        require(type(limit) is int and 0 < limit < (1 << 30 if bounded_cut else 160 << 20))
        for key, (checksum, size) in wanted.items():
            require(pin(key) and type(size) is int and 0 <= size <= limit)
            require(source_token(pin(checksum)) not in tokens)
        require(policy.read_bytes() == initial)
        verified = set()
        total = 0
        with restic(repo, "dump", sid, "--", "/") as proc:
            with tarfile.open(fileobj=proc.stdout, mode="r|", bufsize=131072) as archive:
                for item in archive:
                    if item.isdir():
                        continue
                    require(item.isfile() and item.size >= 0 and ".." not in PurePosixPath(item.name).parts)
                    total += item.size
                    require(total <= limit)
                    name = "/" + item.name.lstrip("/")
                    key = hashlib.sha256(name.encode()).hexdigest()
                    if key not in wanted:
                        continue
                    checksum, size = wanted[key]
                    require(size == item.size and key not in verified)
                    require(source_token(pin(checksum)) not in tokens and
                            observation_token(name, checksum) not in tokens)
                    with archive.extractfile(item) as stream:
                        hashed = hashlib.sha256()
                        while block := stream.read(1 << 20):
                            require(policy.read_bytes() == initial)
                            hashed.update(block)
                        require(hashed.hexdigest() == checksum)
                    verified.add(key)
            while proc.stdout.read(1 << 20):
                pass
            complete(proc)
        require(verified == wanted.keys() and policy.read_bytes() == initial)
        yield dict(snapshot=sid, members=len(verified), objects=len({v[0] for v in wanted.values()}),
                   bytes=sum(v[1] for v in wanted.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    incoming = commands.add_parser("reader")
    incoming.add_argument("work", type=Path)
    incoming.add_argument("--direct-through", help="Only direct receipt observations through an aware timestamp")
    audit = commands.add_parser("compare")
    for key in ("published", "archived", "request"):
        audit.add_argument(key, type=Path)
    for key in ("controller", "readback"):
        sub = commands.add_parser(key)
        sub.add_argument("policy", type=Path)
        if key == "readback":
            sub.add_argument("--bounded-cut", action="store_true",
                             help="Allow one provider backfill or rollout catchup under 1 GiB")
    args = parser.parse_args()
    try:
        if args.mode == "reader":
            reader(args.work, direct_through=args.direct_through)
        elif args.mode == "compare":
            with args.published.open("rb") as current, args.archived.open("rb") as recovered:
                request = json.loads(args.request.read_bytes(), object_pairs_hook=unique)
                require("select" not in request or not sys.stdout.isatty())
                print(json.dumps(compare(current, recovered, request["checkpoint"], select=request.get("select"))))
        else:
            import resource
            from archive_index import REPO
            from browse import CONFIG
            from drive_inventory import repository_reader
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            repo, = [r for r in json.loads(CONFIG.read_bytes())["repos"] if r["id"] == REPO]
            require(repo["uri"].startswith("rclone:") and not sys.stdout.isatty())
            snapshots = repository_reader()[1]()
            request = json.load(sys.stdin, object_pairs_hook=unique)
            if args.mode == "controller":
                selected, = [s for s in snapshots if s["id"] == pin(request["checkpoint"])]
                locator(repo, selected, args.policy, snapshots)
            else:
                for row in readback(repo, snapshots, request, args.policy, bounded_cut=args.bounded_cut):
                    print(json.dumps(row), flush=True)
                print(json.dumps(dict(complete=True)))
    except Exception as exc:
        sys.exit("Checkpoint evidence unavailable (" + type(exc).__name__ + ")")
