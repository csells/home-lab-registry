"""Build an isolated session export from the published, content-addressed seed."""
import argparse
import concurrent.futures
from contextlib import closing, redirect_stdout
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

import archive_index
import latest_search
import local_archive
import searchable_text
import session_seed


def catalog(work, *, direct_snapshots=(), origins=None):
    # Preserve timestamps, exact logical names, pins and source proof. Use
    # the per-session members only, never the shared prompt source files.
    database = work / "locations.db"
    with open("manifest.jsonl", "rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    if database.exists():
        with closing(sqlite3.connect(database)) as db:
            if db.execute("SELECT * FROM seed").fetchall() != [(checksum,)]:
                raise ValueError("Different seed")
        return database
    tmp = work / "building.db"
    if tmp.exists():
        raise ValueError("Inspect incomplete catalog")
    snapshots = {}
    with closing(sqlite3.connect(tmp)) as db:
        for row in session_seed.inventory():
            sid = row["snapshot"]
            receipt = (row["manifest_sha256"], row["stamp"])
            if snapshots.setdefault(sid, receipt) != receipt:
                raise ValueError("Inconsistent source receipt")
    for sid, (manifest, stamp) in snapshots.items():
        archive_index.register(tmp, sid, manifest, stamp, [], work, proof="local",
                               session_root=Path("/sessions"), sparse_bb=True)
    with closing(sqlite3.connect(tmp)) as db, db:
        db.execute("CREATE TABLE seed(checksum TEXT)")
        db.execute("INSERT INTO seed VALUES(?)", (checksum,))
        db.execute("CREATE TABLE origins(snapshot TEXT,member TEXT,original TEXT,PRIMARY KEY(snapshot,member))")
        for row in session_seed.inventory():
            name = str(session_seed.checked(row))
            origin = row["member"]
            # Distinct observations can map to the same logical display path.
            prefix = hashlib.sha256(origin.encode()).hexdigest()
            member = f"/sessions/{prefix}/{name}"
            sid = row["snapshot"]
            if sid in direct_snapshots:
                if not origin.startswith("/sessions/") or ".." in Path(origin).parts:
                    raise ValueError("Invalid live export member")
                member = origin
            elif origins is not None:
                origin = origins.get((sid, origin), origin)
            db.execute("INSERT INTO origins VALUES(?,?,?)", (sid, member, origin))
            db.execute("INSERT INTO files VALUES(?,?,?,?,?,?)",
                       (row["path"], row["hash"], row["bytes"], sid, member, ""))
    tmp.replace(database)
    return database


def plan(database, max_members=8000):
    with closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        rows = list(latest_search.observations(db))
    heads = list(latest_search.search_members(rows))
    unique = {}
    for row in heads + rows:
        if latest_search.searchable(row):
            unique.setdefault(row["hash"], row)
    # Splitting by size lets small sessions become ready while larger objects
    # are still arriving. Each segment can be verified and resumed independently.
    batch, size = [], 0
    for row in sorted(unique.values(), key=lambda r: (r["bytes"], r["hash"])):
        batch.append(row)
        size += row["bytes"]
        if size >= 1024**3 or len(batch) >= max_members:
            yield batch
            batch, size = [], 0
    if batch:
        yield batch


def segment(work, batch):
    mount, conf = work / "mount", work / "config"
    paths = {latest_search.index_input(mount, row, Path.cwd() / "objects", fresh="index-inputs")
             for row in batch}
    key = hashlib.sha256(latest_search.path_list(paths)).hexdigest()
    directory = conf / "segments" / key
    if (directory / "xapiandb").exists():
        searchable_text.configure(directory, (conf / "recoll.conf").read_bytes())
        if {p for p, in archive_index.search_paths(directory, searchable_text.COMPLETE)} != paths:
            raise ValueError("Incomplete checkpoint")
    elif (conf / "xapiandb").exists() and latest_search.recoll_files(conf) == paths:
        pass  # The first segment has already become the base.
    else:
        latest_search.build_segment(conf, paths, 96)
    return key, paths


def metadata(work):
    """Prepare ownership and metadata while the independent text index is built."""
    from thread_purge import index_owners
    import session_context
    if Path("current").exists() or not (work / "locations.db").exists():
        raise ValueError("Expected an unpublished seed catalog")
    database = catalog(work)
    if list(session_seed.pending(session_seed.members())):
        raise ValueError("Missing seed objects")
    locations = {}
    for batch in plan(database):
        for row in batch:
            suffix = Path(row["path"]).suffix.lower() or ".txt"
            locations[row["hash"]] = str(work / "mount/index-inputs" / (row["hash"] + suffix))
    objects = {pin: str(Path.cwd() / "objects" / pin) for pin in locations}
    with closing(sqlite3.connect(database)) as db, db:
        db.row_factory = sqlite3.Row
        rows = list(latest_search.observations(db))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='search_segments'").fetchone():
            raise ValueError("Seed already adopted")
        db.execute("BEGIN IMMEDIATE")
        index_owners(db, rows, objects)
        db.commit()
        print(json.dumps(dict(owners=len(rows))), flush=True)
        heads = list(latest_search.search_members(rows))
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS search_files(
            path TEXT PRIMARY KEY,hash TEXT NOT NULL,bytes INTEGER NOT NULL,local TEXT NOT NULL)""")
        db.executemany("INSERT OR IGNORE INTO search_files VALUES(?,?,?,?)",
                       ((r["path"], r["hash"], r["bytes"], locations[r["hash"]]) for r in heads))
        latest_search.publish_fields(db, heads, objects)
        session_context.publish(db, objects)
        db.commit()
        print(json.dumps(dict(heads=len(heads), fields=db.execute("SELECT count(*) FROM session_fields").fetchone()[0])))


def prepare(work, workers, max_members=8000, *, guard=None):
    if guard is not None:
        guard()
    work.mkdir(mode=0o700, exist_ok=True)
    conf = work / "config"
    mount = work / "mount"
    mount.mkdir(exist_ok=True)
    (work / "locations.lock").touch(mode=0o600)
    if not conf.exists():
        shutil.copytree(Path(__file__).parent / "recoll", conf)
    searchable_text.configure(conf, (conf / "recoll.conf").read_bytes().replace(
        b"${ARCHIVE_SNAPSHOT_MOUNT}", bytes(mount)))
    database = catalog(work)
    if Path("current").exists():
        raise ValueError("Seed already published")
    batches = list(plan(database, max_members))
    print(json.dumps(dict(batches=len(batches), objects=sum(map(len,batches)))), flush=True)
    ready = {}
    # The indexer and every query already run in separate processes. Thread
    # coordination survives login session cleanup of named IPC semaphores.
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        running = {}
        while batches or running:
            if guard is not None:
                guard()
            while batches and len(running) < workers:
                batch = batches[0]
                if any(not (Path("objects") / row["hash"]).is_file() for row in batch):
                    break
                running[pool.submit(segment, work, [dict(row) for row in batch])] = batches.pop(0)
            if not running:
                raise ValueError("Incomplete seed, retry after transfer")
            completed, _ = concurrent.futures.wait(
                running, timeout=5 if guard is not None else None,
                return_when=concurrent.futures.FIRST_COMPLETED)
            if guard is not None:
                guard()
            for job in completed:
                key, paths = job.result()
                ready[key] = paths
                batch = running.pop(job)
                print(json.dumps(dict(verified=len(ready), members=len(paths),
                                      bytes=sum(row["bytes"] for row in batch))), flush=True)
    if list(session_seed.pending(session_seed.members())):
        raise ValueError("Missing non-text objects")
    return ready


def verify_exclusions(db, blocked):
    """Verify the imported origin or the authenticated direct member for each observation."""
    from thread_purge import excluded, source_token

    for path, original, member, pin in db.execute("""
            SELECT path,coalesce(original, CASE WHEN EXISTS(
                SELECT 1 FROM attestations a WHERE a.snapshot=files.snapshot
                AND a.manifest=files.snapshot AND substr(a.proof,1,9) IN ('sessions:', 'bb-delta:')
                AND substr(a.proof,10) GLOB '/sessions/?*/'
                AND instr(member,substr(a.proof,10))=1)
                THEN member END),member,hash
            FROM files LEFT JOIN origins USING(snapshot,member)"""):
        if (not original or source_token(pin) in blocked or excluded(blocked, path, original, pin)
                or excluded(blocked, path, member, pin)):
            raise ValueError("Published history conflicts with policy")


def import_exclusions(work, policy):
    """Carry forward the controller's denial set without importing case records."""
    from thread_purge import exclusions

    values = json.loads(policy.read_bytes())
    if not isinstance(values, list) or any(not isinstance(t, str) or not archive_index.HEX.fullmatch(t)
                                           for t in values):
        raise ValueError("Invalid exclusion policy")
    blocked = set(values)
    with closing(sqlite3.connect(work / "locations.db")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if exclusions(db) - blocked:
            raise ValueError("Exclusion policy would regress")
        verify_exclusions(db, blocked)
        db.execute("CREATE TABLE IF NOT EXISTS thread_exclusions(token TEXT PRIMARY KEY)")
        db.executemany("INSERT OR IGNORE INTO thread_exclusions VALUES(?)", ((v,) for v in blocked))


def finish(work, ready):
    """Adopt checked segments and switch the private browser only after verification."""
    conf, mount = work / "config", work / "mount"
    database = work / "locations.db"
    library = Path.cwd()
    # Keep supplemental text separate so previously verified batches stay reusable.
    with closing(sqlite3.connect(database)) as db, db:
        db.row_factory = sqlite3.Row
        rows = list(latest_search.observations(db))
        latest_search.classify_extras(db, rows, library / "objects")
        existing = {Path(p).stem for paths in ready.values() for p in paths}
        extra = {r["hash"]: r for r in rows if "plain_text" in r.keys() and r["hash"] not in existing}
    if extra:
        key, paths = segment(work, extra.values())
        ready = {**ready, key: paths}
    locations = {Path(p).stem: p for paths in ready.values() for p in paths}
    if len(locations) != sum(map(len, ready.values())) or not locations:
        raise ValueError("Ambiguous seed inputs")
    base = conf / "xapiandb"
    if not base.exists():
        first = min(ready, key=lambda key: (-len(ready[key]), key))
        (conf / "segments" / first / "xapiandb").rename(base)
    base_members = latest_search.recoll_files(conf)
    rest = {key: paths for key, paths in ready.items() if paths != base_members}
    if len(rest) != len(ready) - 1:
        raise ValueError("Unexpected base")
    actual = {p for p, in archive_index.search_paths(conf, searchable_text.COMPLETE, rest)}
    if actual != set(locations.values()):
        raise ValueError("Missing index postings")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TRIGGER IF NOT EXISTS retire_origin AFTER DELETE ON files BEGIN
            DELETE FROM origins WHERE snapshot=OLD.snapshot AND member=OLD.member;
            END""")
        db.execute("CREATE TABLE IF NOT EXISTS search_segments(segment TEXT,local TEXT PRIMARY KEY)")
        db.execute("DELETE FROM search_segments")
        db.executemany("INSERT INTO search_segments VALUES(?,?)",
                       ((key, path) for key, paths in rest.items() for path in paths))
        db.executemany("UPDATE files SET local=? WHERE hash=?", ((path, pin) for pin,path in locations.items()))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='session_objects'").fetchone():
            db.execute("DELETE FROM session_objects WHERE links IS NULL OR (owner LIKE '%-view:%' AND links='[]')")
        if (db.execute("SELECT 1 FROM sqlite_master WHERE name='session_fields'").fetchone()
                and not db.execute("SELECT 1 FROM sqlite_master WHERE name='search_versions'").fetchone()):
            # Re-read small metadata members at adoption. Keep the large
            # immutable event indexes built by the independent pass.
            db.execute("DELETE FROM session_fields WHERE source LIKE '%/goose/%/current/session.json'")
    report = latest_search.publish_latest(database, conf, mount, objects=library / "objects", segmented=True)
    if report["indexed_locations"] != len(locations) or report["added_locations"] or report["repacked_locations"]:
        raise ValueError("Unexpected change in index coverage")
    with closing(sqlite3.connect(database)) as db:
        count, gaps = db.execute("SELECT count(*),sum(links IS NULL) FROM session_objects").fetchone()
        if count != db.execute("SELECT count(*) FROM files").fetchone()[0]:
            raise ValueError("Incomplete ownership inventory")
    from receive_search_receipt import save
    with closing(sqlite3.connect(database)) as db:
        sid, stamp = db.execute("SELECT snapshot,stamp FROM publications ORDER BY stamp DESC,snapshot DESC LIMIT 1").fetchone()
    save(work / "drive-index.json", dict(snapshot=sid, stamp=stamp, publication=report, unclassified={},
                                          maintenance=dict(state="idle")))
    with redirect_stdout(io.StringIO()):
        stats = local_archive.publish(library, database, mount, managed=True)
    verify_generation(library, stats)
    # Original names now live solely in the linked, purge-aware origins table.
    (library / "manifest.jsonl").unlink()
    print(json.dumps(dict(current=report["members"], historical=report["revisions"],
                          observations=count, ownership_gaps=gaps)), flush=True)


def verify_generation(library, stats, inventory=None):
    """Independently check every historical pin and each unpinned browse choice."""
    seen, paths = set(), set()
    generation = (library / "current").resolve(strict=True)
    for row in session_seed.inventory() if inventory is None else inventory:
        path, pin = session_seed.checked(row), row["hash"]
        if (path, pin) in seen:
            continue
        folder = generation / "history" / pin if path in paths else generation / "agent-sessions"
        if not (folder / path).samefile(library / "objects" / pin):
            raise ValueError("Source revision or browse head mismatch")
        seen.add((path, pin))
        paths.add(path)
    if len(seen) != stats["versions"] or len(paths) != stats["paths"]:
        raise ValueError("Different historical revision set")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--max-members", type=int, default=8000)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--finish", action="store_true", help="Publish only in this private seed directory")
    mode.add_argument("--metadata-only", action="store_true", help="Prepare metadata for the unpublished seed")
    parser.add_argument("--exclusions", type=Path, help="Current controller denial set, required with --finish")
    args = parser.parse_args()
    os.umask(0o077)
    with open(".metadata.lock" if args.metadata_only else ".prepare.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            if args.metadata_only:
                metadata(args.work.resolve())
                sys.exit(0)
            if args.finish and not args.exclusions:
                raise ValueError("Missing exclusion policy")
            if args.max_members <= 0:
                raise ValueError("Invalid segment size")
            result = prepare(args.work.resolve(), args.workers, args.max_members)
            print(json.dumps(dict(indexed=sum(map(len, result.values())))), flush=True)
            if args.finish:
                with open(".seed.lock", "a") as writer, open(".metadata.lock", "a") as fields:
                    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fields, fcntl.LOCK_EX)
                    import_exclusions(args.work.resolve(), args.exclusions)
                    finish(args.work.resolve(), result)
        except Exception as exc:
            import traceback
            print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
            sys.exit(1)
