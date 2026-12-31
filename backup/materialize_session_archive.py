"""Move a frozen session inventory to independent storage and rebuild from its exports."""
import argparse
from contextlib import ExitStack, chdir, closing, contextmanager
from collections import Counter
import fcntl
import hashlib
from itertools import zip_longest
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import traceback

import archive_index
import merge_session_archive as merge
import prepare_session_archive as seed
import session_fleet as fleet
import session_seed
import thread_purge
from receive_search_receipt import save


def turn_inventory(db):
    """Compare logical turn locations. Row numbers can differ after rebuilding."""
    tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"turn_ranges", "turn_events", "turn_terms", "turn_gaps"}
    if not tables & required:
        if db.execute("SELECT 1 FROM turn_settings LIMIT 1").fetchone():
            raise ValueError("Missing turn index")
        return {}
    if not required <= tables:
        raise ValueError("Incomplete turn index")
    events = db.execute("SELECT id FROM turn_events ORDER BY id")
    postings = db.execute("SELECT rowid FROM turn_terms ORDER BY rowid")
    if any(a != b for a, b in zip_longest(events, postings)):
        raise ValueError("Turn posting identifiers differ from events")
    if db.execute("""SELECT 1 FROM turn_ranges r LEFT JOIN search_files f
            ON r.source=f.path AND r.pin=f.hash WHERE f.path IS NULL LIMIT 1""").fetchone():
        raise ValueError("Stream no longer points at the indexed revision")
    if db.execute("""SELECT 1 FROM turn_events e LEFT JOIN turn_ranges r USING(source)
            WHERE r.source IS NULL LIMIT 1""").fetchone():
        raise ValueError("Orphaned turn event")
    result = {}
    for table, columns in (("turn_ranges", "*"), ("turn_gaps", "*"),
                           ("turn_events", "source,offset,turn_id,model,effort")):
        order = columns if table == "turn_events" else "source"
        digest = hashlib.sha256()
        for row in db.execute(f"SELECT {columns} FROM {table} ORDER BY {order}"):
            digest.update(json.dumps(tuple(row), ensure_ascii=False).encode() + b"\n")
        result[table] = digest.hexdigest()
    return result


def inventory(db, *, indexed=False):
    """Compare logical content independently of machine paths or index batches."""
    projections = {
        "publications": "*", "origins": "*", "attestations": "*",
        "files": "path,hash,bytes,snapshot,member", "session_objects": "*",
        "fleet_sources": "source,binding,receipt,stamp,hex(manifest)",
        "thread_exclusions": "*",
    }
    result = {}
    if indexed:
        projections.update(revision_format="*", revision_info="*", revision_links="*", revision_facts="*", revision_stream_inputs="*",
                           search_files="path,hash,bytes", search_versions="path,hash,bytes",
                           session_fields="*", turn_settings="*", session_context_inputs="*", session_media="*")
        result.update(turn_inventory(db))
    for table, columns in projections.items():
        order = {
            "origins": "snapshot,member", "attestations": "snapshot,proof",
            "files": "path,snapshot,member", "session_objects": "path,snapshot,member",
            "fleet_sources": "source", "search_versions": "path,hash",
            "revision_info": "path,pin", "revision_links": "path,pin,source,digest,owner",
            "revision_facts": "source,digest,owner,field,value",
            "revision_stream_inputs": "path,pin",
            "session_fields": "source,owner,field,value", "turn_settings": "source,offset",
        }.get(table, "1")
        digest = hashlib.sha256()
        for row in db.execute(f"SELECT {columns} FROM {table} ORDER BY {order}"):
            digest.update(json.dumps(tuple(row), ensure_ascii=False).encode() + b"\n")
        result[table] = digest.hexdigest()
    return result


def verify(source, target, policy):
    with verified_handoff(source, target, policy) as result:
        return result


@contextmanager
def verified_handoff(source, target, policy):
    """Check the frozen handoff after rebuilding. qualify_session_cutover hashes all pins."""
    source, target = source.resolve(strict=True), target.resolve(strict=True)
    if (target.is_relative_to(source) or source.is_relative_to(target)
            or (target / ".shared-rehearsal").exists() or (target / ".materializing").exists()):
        raise ValueError("Expected an independent published archive")
    with ExitStack() as stack:
        databases = []
        profiles = []
        for root in (source, target):
            config = json.loads((root / "receiver.json").read_bytes())
            if any(Path(config[k]) != root / k or (root / k).resolve(strict=True) != root / k
                   for k in ("work", "library")):
                raise ValueError("Unexpected receiver paths")
            profiles.append(config["sources"])
            db = merge.inputs(stack, root / "work", root / "library")
            if (thread_purge.exclusions(db) != set(json.loads(policy.read_bytes()))
                    or thread_purge.indexed_scope(db, set()) is None):
                raise ValueError("Unverified policy or ownership")
            databases.append(inventory(db, indexed=True))
        if profiles[0] != profiles[1] or set(json.loads((target / "policy.json").read_bytes())) != thread_purge.exclusions(db):
            raise ValueError("Changed source settings or exclusions")
        if databases[0].keys() != databases[1].keys():
            raise ValueError("Changed handoff tables")
        for table, digest in databases[0].items():
            if digest != databases[1][table]:
                raise ValueError("Changed handoff table", table)
        # Count every internal hard link, including the retained pins, browse
        # tree and index inputs. An external link can outlive an erasure.
        links = Counter()
        for directory, _, files in os.walk(target):
            for name in files:
                info = (Path(directory) / name).lstat()
                if stat.S_ISREG(info.st_mode):
                    links[info.st_dev, info.st_ino] += 1
        checked = 0
        for pin, in db.execute("SELECT DISTINCT hash FROM files"):
            if not archive_index.HEX.fullmatch(pin):
                raise ValueError("Invalid pin")
            obj = target / "library/objects" / pin
            info = obj.lstat()
            if (obj.resolve(strict=True) != obj or not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != links[info.st_dev, info.st_ino]
                    or obj.samefile(source / "library/objects" / pin)):
                raise ValueError("External link to retained object")
            checked += 1
        # A reader handoff must happen before releasing either catalog lock.
        yield dict(verified_objects=checked, matched_tables=len(databases[0]), sources=len(profiles[0]))


def copy_verified(src, dst, pin, size):
    # One private scratch slot per locked migration. A SIGKILL leaves the
    # partial file outside the inventory and the next run safely reuses it.
    partial = dst.parent / ".transfer"
    if partial.exists() or partial.is_symlink():
        info = partial.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("Unsafe transfer scratch file")
        partial.unlink()
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as tmp, src.open("rb") as stream:
        digest = hashlib.sha256()
        while chunk := stream.read(1024**2):
            digest.update(chunk)
            tmp.write(chunk)
        if digest.hexdigest() != pin or tmp.tell() != size:
            raise ValueError("Unverified source bytes")
        tmp.flush()
        os.fchmod(fd, 0o440)
        os.fsync(fd)
        partial.replace(dst)


def transfer(objects, destination, pin, size):
    src, dst = objects / pin, destination / pin
    if (not archive_index.HEX.fullmatch(pin) or not src.is_file() or src.resolve(strict=True) != src
            or src.stat().st_mode & 0o222 or src.stat().st_size != size):
        raise ValueError("Invalid source object")
    if dst.exists() or dst.is_symlink():
        if (dst.resolve(strict=True) != dst or not dst.is_file() or dst.samefile(src)
                or dst.stat().st_nlink != 1 or dst.stat().st_mode & 0o222 or dst.stat().st_size != size):
            raise ValueError("Unsafe restart object")
        with dst.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                raise ValueError("Restart object differs from pin")
        return
    copy_verified(src, dst, pin, size)


def materialize(source, target, policy, *, resume=False):
    source = source.resolve(strict=True)
    target = target.absolute()
    if (target.resolve() != target or target.is_relative_to(source)
            or source.is_relative_to(target) or target.is_symlink()):
        raise ValueError("Require separate archive roots")
    config = json.loads((source / "receiver.json").read_bytes())
    work, library = target / "work", target / "library"
    if (Path(config["work"]) != source / "work" or Path(config["library"]) != source / "library"
            or any(p.resolve(strict=True) != p for p in (source / "work", source / "library"))):
        raise ValueError("Source binding mismatch")
    with ExitStack() as stack:
        src = merge.inputs(stack, source / "work", source / "library")
        denied = set(json.loads(policy.read_bytes()))
        if denied != thread_purge.exclusions(src) or thread_purge.indexed_scope(src, set()) is None:
            raise ValueError("Unconfirmed policy or ownership")
        sources = list(src.execute("SELECT source,binding,receipt,stamp,manifest FROM fleet_sources ORDER BY source"))
        if {row[0] for row in sources} != config["sources"].keys():
            raise ValueError("Missing source checkpoint")
        for name, binding, _, _, raw in sources:
            profile = fleet.binding(config, name)
            if fleet.digest(profile) != binding:
                raise ValueError("Invalid source binding")
            fleet.verify_idle(source / "work/locations.db", source / "library", name, profile["kind"], json.loads(raw))
        snapshot = source / "library/current/manifest.jsonl"
        with snapshot.open("rb") as stream:
            identity = dict(manifest=hashlib.file_digest(stream, "sha256").hexdigest(),
                            catalog=inventory(src), receiver=fleet.digest(config),
                            policy=fleet.digest(sorted(denied)))
        marker = target / ".materializing"
        objects = library / "objects"
        if not resume:
            target.mkdir(mode=0o700)
            work.mkdir()
            library.mkdir()
            objects.mkdir()
            save(marker, identity)
        if (any(p.resolve(strict=True) != p for p in (marker, work, library, objects))
                or json.loads(marker.read_bytes()) != identity or (target / "receiver.json").exists()
                or (library / "current").is_symlink() or (library / "current").exists()):
            raise ValueError("Destination or frozen input changed")
        lock = stack.enter_context(marker.open("rb"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samefile(marker, lock.fileno()) or (target / "receiver.json").exists():
            raise ValueError("Migration already finished")
        manifest = library / "manifest.jsonl"
        if not manifest.exists():
            copy_verified(snapshot, manifest, identity["manifest"], snapshot.stat().st_size)
        with manifest.open("rb") as stream:
            if manifest.is_symlink() or hashlib.file_digest(stream, "sha256").hexdigest() != identity["manifest"]:
                raise ValueError("Destination manifest mismatch")
        with chdir(library):
            sizes = session_seed.members()
        total = 0
        for count, (pin, size) in enumerate(sorted(sizes.items(), key=lambda p: p[1]), 1):
            transfer(source / "library/objects", objects, pin, size)
            total += size
            if count % 2000 == 0 or count == len(sizes):
                print(json.dumps(dict(copied=count, total=len(sizes), bytes=total)), flush=True)
        if set(p.name for p in objects.iterdir()) != sizes.keys():
            raise ValueError("Unexpected files in private object directory")
        with chdir(library):
            # All member names already belong to the new namespace. Preserve
            # which observations were imported and which came from later deltas.
            database = seed.catalog(work, direct_snapshots={sid for sid, in src.execute("SELECT snapshot FROM publications")})
        with closing(sqlite3.connect(database)) as db, db:
            if db.execute("SELECT count(*) FROM files").fetchone() != src.execute("SELECT count(*) FROM files").fetchone():
                raise ValueError("Observation count mismatch")
            for table in ("origins", "attestations"):
                db.execute(f"DELETE FROM {table}")
                db.executemany(f"INSERT INTO {table} VALUES(?,?,?)", src.execute(f"SELECT * FROM {table}"))
        save(target / "policy.json", sorted(denied))
        seed.import_exclusions(work, target / "policy.json")
        for name, *_ in sources:
            fleet.checkpoint(database, name, fleet.binding(config, name))
        with closing(sqlite3.connect(database)) as db, db:
            db.executemany("INSERT OR REPLACE INTO fleet_sources VALUES(?,?,?,?,?)", sources)
        save(target / "receiver.json", dict(work=str(work), library=str(library), sources=config["sources"],
                                           minimum_free_bytes=config.get("minimum_free_bytes", 2**30)))
        marker.unlink()
        print(json.dumps(dict(independent_objects=len(sizes), checkpoints=len(sources))), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("policy", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume", action="store_true")
    mode.add_argument("--verify", action="store_true")
    os.umask(0o077)
    try:
        args = parser.parse_args()
        if args.verify:
            print(json.dumps(verify(args.source, args.target, args.policy)))
        else:
            materialize(args.source, args.target, args.policy, resume=args.resume)
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        sys.exit(1)
