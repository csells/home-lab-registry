#!/usr/bin/env python3
"""Publish verified archive files from restored snapshots and serve pinned local reads."""
import argparse
from contextlib import closing
import filecmp
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

from archive_index import HEX
from browse import BrowseError, absolute, preview, project
from prompt_history import location


def file_under(root, name):
    path = root / absolute(name).lstrip("/")
    if path.resolve() != path or not path.is_file():
        raise BrowseError("Archive member is unavailable.")
    return path


def verify(stream, pin):
    if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
        raise BrowseError("Archive member differs from its digest.")
    stream.seek(0)


def signature(path):
    info = path.stat()
    return stat_signature(info)


def stat_signature(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def link_snapshot(library):
    """Start after publish, under the exclusive session writer lock."""
    objects = library / "objects"
    cache = json.loads((objects / ".verified.json").read_bytes())
    counts = {}
    for pin, signature in cache.items():
        if not HEX.fullmatch(pin):
            raise ValueError("Invalid cache key")
        info = (objects / pin).lstat()
        if stat_signature(info) == signature:
            counts[pin] = info.st_nlink
    return cache, counts


def finish_links(library, snapshot):
    """Index hard links and old generation retirement change immutable objects' ctime.

    Carry forward only entries verified immediately before our link operations.
    Invalidate unexpected file changes and retain the full signature for the next run.
    """
    objects = library / "objects"
    cache, counts = snapshot
    for pin, links in counts.items():
        info = (objects / pin).lstat()
        current = stat_signature(info)
        if (links != info.st_nlink and current[:-1] == cache[pin][:-1]
                and info.st_mode & 0o777 == 0o440):
            cache[pin] = current
    with tempfile.NamedTemporaryFile(dir=objects, mode="w", delete=False) as out:
        json.dump(cache, out)
    Path(out.name).replace(objects / ".verified.json")


def import_member(objects, mount, snapshot, member, pin, cache):
    target = objects / pin
    if target.exists():
        obj = file_under(objects, "/" + pin)
        if cache.get(pin) != signature(obj):
            with obj.open("rb") as stream:
                verify(stream, pin)
        return target
    if pin in cache:
        raise ValueError("A previously verified archive object is missing.")
    descriptor = location(member)
    # populate() verifies the aggregate before creating its projections.
    source = (file_under(objects, "/" + descriptor["source_pin"]) if descriptor
              else file_under(mount, "/" + snapshot + absolute(member)))
    with source.open("rb") as stream, tempfile.NamedTemporaryFile(dir=objects) as temp:
        if descriptor:
            project(stream, temp, descriptor["identity"], descriptor["source_pin"], pin)
        else:
            from exporters.session_copy import clone
            if not member.startswith("/sessions/") or not clone(stream, temp):
                shutil.copyfileobj(stream, temp, 1024 * 1024)
        temp.seek(0)
        verify(temp, pin)
        os.fchmod(temp.fileno(), 0o440)
        os.link(temp.name, target)
    return target


def populate(db, mount, objects, generation, cache):
    # Match unpinned browsing in archive_index.indexed. A search hit can
    # select a different revision, which remains available by pin.
    total = db.execute("SELECT count(*) FROM files").fetchone()[0]
    if not total:
        raise ValueError("An empty archive cannot replace the working tree.")
    if db.execute("""SELECT 1 FROM search_files s WHERE NOT EXISTS
            (SELECT 1 FROM files f WHERE f.path=s.path AND f.hash=s.hash) LIMIT 1""").fetchone():
        raise ValueError("A published search hit has no source member.")
    # Multiple historical members may map to the same logical path in a
    # single snapshot. Keep the original tie-break when importing a seed.
    seeded = db.execute("SELECT 1 FROM sqlite_master WHERE name='origins'").fetchone()
    order = ("coalesce((SELECT original FROM origins o WHERE o.snapshot=f.snapshot "
             "AND o.member=f.member),f.member)" if seeded else "f.member")
    rows = db.execute(f"""
        SELECT f.path, f.hash, f.bytes, f.snapshot, f.member, p.stamp,
               p.manifest AS manifest_sha256,
               CASE WHEN EXISTS(SELECT 1 FROM attestations a
                    WHERE a.snapshot=f.snapshot AND a.proof='local')
                    THEN 'local' ELSE 'restic' END AS origin
        FROM files f JOIN publications p USING(snapshot)
        ORDER BY f.path, p.stamp DESC, f.snapshot DESC, {order}
    """)
    reader_group = generation.stat().st_gid
    seen = {}
    originals = set()
    paths = set()
    versions = set()
    stored_bytes = 0
    count = 0
    with (generation / "manifest.jsonl").open("x") as manifest:
        for count, row in enumerate(rows, 1):
            pin = row["hash"]
            if not all(HEX.fullmatch(v) for v in (pin, row["snapshot"], row["manifest_sha256"])):
                raise ValueError("Invalid content or snapshot digest.")
            path = absolute(row["path"])
            projection = location(row["member"])
            if projection and projection["source_pin"] not in originals:
                source_pin = projection["source_pin"]
                fresh = not (objects / source_pin).exists()
                original = import_member(objects, mount, row["snapshot"], projection["path"], source_pin, cache)
                if fresh:
                    stored_bytes += original.stat().st_size
                folder = generation / "sources" / source_pin
                folder.mkdir(parents=True)
                os.link(original, folder / "history.jsonl")
                originals.add(source_pin)
            if pin not in seen:
                if not (objects / pin).exists():
                    stored_bytes += row["bytes"]
                seen[pin] = import_member(objects, mount, row["snapshot"], row["member"], pin, cache)
                stat = seen[pin].stat()
                if stat.st_gid != reader_group or stat.st_mode & 0o777 != 0o440:
                    raise ValueError("Archive object has the wrong reader group or permissions.")
            if seen[pin].stat().st_size != row["bytes"]:
                raise ValueError("Archive size differs from the locator.")
            if (path, pin) not in versions:
                folder = generation / "agent-sessions" if path not in paths else generation / "history" / pin
                dest = folder / path.lstrip("/")
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.link(seen[pin], dest)
                paths.add(path)
                versions.add((path, pin))
            manifest.write(json.dumps(dict(row)) + "\n")
            if count % 500 == 0 or count == total:
                print(f"Verified {count}/{total} observations, {len(seen)} distinct objects", flush=True)
    if count != total:
        raise ValueError("Archive contains observations without a publication.")
    return (dict(observations=count, objects=len(seen), paths=len(paths), versions=len(versions),
                 prompt_sources=len(originals), stored_bytes=stored_bytes), seen.keys() | originals)


def same_tree(current, generation):
    # A manifest match alone would leave a missing link unrepaired on retry.
    old = current / "manifest.jsonl"
    if not old.is_file() or not filecmp.cmp(old, generation / "manifest.jsonl", shallow=False):
        return False
    for directory, _, files in os.walk(generation):
        for name in files:
            path = Path(directory) / name
            if path == generation / "manifest.jsonl":
                continue
            previous = current / path.relative_to(generation)
            if not previous.is_file() or not previous.samefile(path):
                return False
    return True


def check_history(current, db, *, purge=None):
    if not current.is_symlink():
        if current.exists():
            raise ValueError("Expected a generation link.")
        return
    count = 0
    with (current / "manifest.jsonl").open() as manifest:
        for line in manifest:
            row = json.loads(line)
            if purge:
                row = purge(row)
                if row is None:
                    continue
            if not db.execute("""SELECT 1 FROM files JOIN publications USING(snapshot)
                    WHERE path=:path AND snapshot=:snapshot AND member=:member
                      AND hash=:hash AND bytes=:bytes AND stamp=:stamp AND manifest=:manifest_sha256
                      AND EXISTS(SELECT 1 FROM attestations a WHERE a.snapshot=:snapshot
                        AND a.proof='local') = (:origin='local')""", row).fetchone():
                raise ValueError("The locator would discard a retained observation.")
            count += 1
    return count


def retire_generations(root):
    """Only the Drive writer opts in. Leave unmanaged trees and active readers alone."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        current = (root / "current").resolve(strict=True)
        if current.parent != root or not (current / "manifest.jsonl").is_file():
            raise ValueError("Invalid published generation")
        for path in root.glob("generation-*"):
            if path != current and not path.is_symlink() and (path / ".drive-managed").is_file():
                shutil.rmtree(path)
    finally:
        os.close(fd)


def publish(root, database, mount, *, reuse=False, managed=False, purge=None):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "writer.lock").open("a") as lock, closing(
        sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    ) as db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        check_history(root / "current", db, purge=purge)
        objects = root / "objects"
        objects.mkdir(mode=0o700, exist_ok=True)
        generation = Path(tempfile.mkdtemp(dir=root, prefix="generation-"))
        try:
            if managed:
                (generation / ".drive-managed").touch()
            verified = objects / ".verified.json"
            cache = json.loads(verified.read_bytes()) if reuse and verified.exists() else {}
            stats, pins = populate(db, mount, objects, generation, cache)
            if same_tree(root / "current", generation):
                shutil.rmtree(generation)
                changed = False
            else:
                generation.chmod(0o750)
                link = generation / "next"
                link.symlink_to(generation.name)
                link.replace(root / "current")
                changed = True
            # Creating or dropping hard links changes ctime. Record it only
            # after linking, under the sole writer's lock. Never trust this
            # optimization for downloads, independent scrubs or initial imports.
            with tempfile.NamedTemporaryFile(dir=objects, mode="w", delete=False) as out:
                json.dump({pin: signature(objects / pin) for pin in pins}, out)
            Path(out.name).replace(verified)
        except BaseException:
            if (root / "current").resolve() != generation:
                shutil.rmtree(generation)
            raise
        return dict(stats, changed=changed)


def serve(root, request, dest):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        return serve_current(root, request, dest)
    finally:
        os.close(fd)


def serve_current(root, request, dest):
    operation = request["op"]
    if operation not in ("collection-preview", "collection-read"):
        raise BrowseError("Unsupported local archive operation.")
    path = absolute(request["path"])
    pin = request.get("pin", "")
    if (operation == "collection-read" or pin) and not HEX.fullmatch(pin):
        raise BrowseError("A complete file digest is required.")
    generation = (root / "current").resolve(strict=True)
    if generation.parent != root or not generation.name.startswith("generation-"):
        raise BrowseError("Invalid local archive generation.")
    folder = generation / "agent-sessions"
    if pin and (generation / "history" / pin / path.lstrip("/")).is_file():
        folder = generation / "history" / pin
    with file_under(folder, path).open("rb") as stream:
        if pin:
            verify(stream, pin)
        if operation == "collection-read":
            shutil.copyfileobj(stream, dest, 1024 * 1024)
        else:
            page = preview(stream, os.fstat(stream.fileno()).st_size, request.get("chunk", 0))
            dest.write(json.dumps(page).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    ops = parser.add_subparsers(dest="op", required=True)
    build = ops.add_parser("publish", help="Import snapshots from MOUNT/<snapshot>/<member>")
    build.add_argument("database", type=Path)
    build.add_argument("mount", type=Path)
    ops.add_parser("serve", help="Read one dashboard request on stdin")
    args = parser.parse_args()
    root = args.root.resolve()
    if args.op == "publish":
        os.umask(0o027)
        print(json.dumps(publish(root, args.database.resolve(), args.mount.resolve())))
    else:
        raw = sys.stdin.buffer.readline(16385)
        if len(raw) > 16384:
            raise BrowseError("Request too large.")
        serve(root, json.loads(raw), sys.stdout.buffer)


if __name__ == "__main__":
    try:
        main()
    except (BrowseError, ValueError, OSError, sqlite3.Error, KeyError, TypeError) as error:
        sys.exit(f"Local archive: {error}")
