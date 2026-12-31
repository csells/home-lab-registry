"""Rehearse revision metadata from an admitted publication in private memory.

The caller supplies the reconstructed catalog, independent policy guard and
an authenticated read-only member stream. Never expose this as a text index.
"""
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from hourly_recovery import check, pin
import latest_search
import revision_fields
from session_seed import check_header


def cached_objects(folders, sizes):
    found = {}
    for folder in folders:
        check(folder.is_absolute() and folder.resolve(strict=True) == folder and folder.name == "objects"
              and folder.parent.stat().st_uid == os.geteuid()
              and not folder.parent.stat().st_mode & 0o077, "cache-root")
        for f in folder.iterdir():
            if f.name not in sizes:
                continue
            info = f.lstat()
            # A writable cache entry is a miss. Fetch the authenticated
            # publication instead of changing permissions on another index.
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and not info.st_mode & 0o022 and info.st_size == sizes[f.name]):
                found[f.name] = f
    return found


def blocks(file):
    with file.open("rb") as stream:
        while data := stream.read(1 << 20):
            yield data


def prefixes(source, file, digest, candidates, sizes, guard):
    """Pause only at exact digest boundaries. Divergent revisions need another read."""
    limits = defaultdict(set)
    for h in candidates:
        check(0 < sizes[pin(h)] <= sizes[digest], "revision-size")
        limits[sizes[h]].add(h)
    ends = iter(sorted(limits))
    end = next(ends)
    hashed = hashlib.sha256()
    with file.open("xb") as target:
        for block in source:
            guard()
            check(0 < len(block) <= 1 << 20 and target.tell() + len(block) <= sizes[digest], "block-size")
            data = memoryview(block)
            while data:
                part = data[:end - target.tell()]
                check(target.write(part) == len(part), "short-write")
                hashed.update(part)
                data = data[len(part):]
                if target.tell() == end:
                    actual = hashed.hexdigest()
                    if actual in limits[end]:
                        target.flush()
                        with file.open("rb") as reader:
                            check_header(reader.read(32))
                        guard()
                        yield actual
                        guard()
                    end = next(ends, None)
        check(end is None and hashed.hexdigest() == digest, "unverified-member")


def review(db, sizes, caches, scratch, guard, fetch, progress):
    """Use one bounded stream at a time. All diagnostic tables stay in memory."""
    guard()
    check(not db.execute("PRAGMA database_list").fetchone()[2] and os.geteuid() != 0
          and not Path("/proc/swaps").read_text().splitlines()[1:], "memory-only")
    check(scratch.resolve(strict=True) == scratch and scratch.stat().st_uid == os.geteuid()
          and not scratch.stat().st_mode & 0o077 and not any(scratch.iterdir())
          and subprocess.check_output(["stat", "-f", "-c", "%T", scratch]).strip() == b"tmpfs", "scratch")
    cache = cached_objects(caches, sizes)
    rows = list(latest_search.observations(db))
    stats = Counter()
    small = scratch / "objects"
    small.mkdir(mode=0o700)

    def source(h):
        guard()
        check(shutil.disk_usage(scratch).free > sizes[h] + (256 << 20), "short-scratch")
        if h in cache:
            stats["cached"] += 1
            return blocks(cache[h])
        stats["requested"] += 1
        stats["wire_input_bytes"] += sizes[h]
        return fetch(h, sizes[h])

    def materialize(h):
        path = small / pin(h)
        if not path.exists():
            with closing(source(h)) as incoming:
                check(list(prefixes(incoming, path, h, [h], sizes, guard)) == [h], "member")
        return path

    def inputs(pending, streams):
        groups = defaultdict(dict)
        for key in sorted(pending):
            path, h = key
            if key in streams:
                groups[path][h] = sizes[h]
            else:
                yield key, materialize(h), None
                stats["documents"] += 1
        progress(**stats)
        for index, (path, members) in enumerate(sorted(groups.items()), 1):
            while members:
                largest = max(members, key=members.get)
                state = {}
                with tempfile.TemporaryDirectory(dir=scratch) as directory, closing(source(largest)) as feed:
                    file = Path(directory) / "revision"
                    for h in prefixes(feed, file, largest, members, sizes, guard):
                        check(members.pop(h) == file.stat().st_size, "wrong-prefix")
                        yield (path, h), file, state
                        stats["streams"] += 1
                        stats["prefixes"] += int(h != largest)
                        stats["reused_bytes"] += sizes[h] if h != largest else 0
            if index % 20 == 0:
                progress(**stats)

    for row in rows:
        if latest_search.exported(row) and row["bytes"] and not latest_search.searchable(row):
            materialize(row["hash"])
    db.execute("BEGIN")
    latest_search.classify_extras(db, rows, small)
    heads = list(latest_search.search_members(rows))
    current = {(r["path"], r["hash"]) for r in heads}
    history = {(r["path"], r["hash"]) for r in rows if latest_search.searchable(r)
               and (latest_search.exported(r) or "/codex-projection/" in r["member"])} - current
    for table, pairs in (("search_files", current), ("search_versions", history)):
        db.execute(f"CREATE TABLE {table}(path TEXT, hash TEXT, PRIMARY KEY(path,hash))")
        db.executemany(f"INSERT INTO {table} VALUES(?,?)", pairs)
    guard()
    revision_fields.publish(db, rows, heads, history, {}, input_files=inputs)
    check(set(map(tuple, db.execute("SELECT path,pin FROM revision_info"))) == current | history, "coverage")
    check(all(a == b for a, b in db.execute("""SELECT observed,max(stamp) FROM revision_info r
          JOIN files f ON f.path=r.path AND f.hash=r.pin JOIN publications p USING(snapshot)
          GROUP BY r.path,r.pin""")), "last-observation")
    guard()
    before = db.total_changes
    revision_fields.publish(db, rows, heads, history, {})
    check(db.total_changes == before, "non-idempotent")
    stats.update(current=len(current), historical=len(history))
    for field in ("model", "parent_thread_id", "child_thread_id", "reasoning_effort"):
        stats[field] = db.execute("SELECT count(*) FROM revision_fields WHERE field=?", (field,)).fetchone()[0]
    stats["undated"] = db.execute("SELECT count(*) FROM revision_info WHERE started_day IS NULL").fetchone()[0]
    guard()
    return dict(stats)
