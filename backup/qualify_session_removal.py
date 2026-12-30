"""Time a real family removal exclusively inside a disposable staging snapshot."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import subprocess
import sys
import time
import traceback

import archive_index
import latest_search
import qualify_session_cutover as cutover
from test_session_family import family, watch_payloads
import thread_purge


def require(condition, message):
    if not condition:
        raise ValueError(message)


def isolated_archive(base):
    """Absolute index paths must resolve *only* to the private writable clone."""
    clone = os.environ.get("SESSION_DRILL", "")
    require(os.getuid() and re.fullmatch(r"removal-drill-[0-9a-f]{32}", clone), "Missing drill identity")
    root = base / "standalone/archive"
    require(root.resolve(strict=True) == root and not (base / "unified").exists()
            and not (base / "standalone.disk").exists()
            and not (root / ".shared-rehearsal").exists()
            and (root / ".drill").read_text().strip() == clone, "Expected private mount namespace")
    require(os.stat("/proc/self/ns/net").st_ino != int(os.environ["SESSION_HOST_NET"]),
            "Expected isolated network")
    mount = subprocess.check_output(["findmnt", "-n", "-M", str(root), "-o", "FSTYPE,FSROOT"], text=True)
    require(mount.split() == ["btrfs", f"/{clone}/archive"], "Expected disposable Btrfs snapshot")
    config = json.loads((root / "receiver.json").read_bytes())
    for name in ("work", "library"):
        path = root / name
        require(path == Path(config[name]) == path.resolve(strict=True)
                and path.stat().st_dev == root.stat().st_dev, "Receiver points outside snapshot")
    require(not any(path.startswith(str(root) + "/") for path in subprocess.check_output(
        ["findmnt", "-rn", "-o", "TARGET"], text=True).splitlines()), "Unexpected nested mount")
    return root


def catalog(db):
    require(thread_purge.indexed_scope(db, set()) is not None, "Incomplete ownership")
    return set(db.execute("""SELECT path,member,hash,snapshot,bytes,owner,links
        FROM files JOIN session_objects USING(path,member,hash,snapshot)"""))


def verify_survivors(db, library, kept):
    require(catalog(db) == kept, "Survivor catalog changed")
    cutover.check_text_inventory(db)
    cutover.check_search_heads(db, set())
    require(not db.execute("""SELECT 1 FROM origins LEFT JOIN files USING(snapshot,member)
                              WHERE files.path IS NULL LIMIT 1""").fetchone(), "Orphaned origin")
    heads = {}
    list(cutover.observations(db, heads=heads))
    objects = library / "objects"
    pins = {row[2] for row in kept}
    require({p.name for p in objects.iterdir() if p.name != ".verified.json"} == pins,
            "Unexpected object inventory")
    published = set()
    with (library / "current/manifest.jsonl").open() as manifest:
        for line in manifest:
            row = json.loads(line)
            published.add((row["path"], row["member"], row["hash"], row["snapshot"], row["bytes"]))
    require(published == {row[:5] for row in kept}, "Browse manifest differs")
    for path, pin in {(row[0], row[2]) for row in kept}:
        folder = Path("agent-sessions") if pin == heads[path][2] else Path("history") / pin
        link = library / "current" / folder / path.lstrip("/")
        require(not link.is_symlink() and link.samefile(objects / pin), "Survivor link changed")
    for pin in pins:
        obj = objects / pin
        require(archive_index.HEX.fullmatch(pin) and obj.resolve(strict=True) == obj, "Invalid pin")
        with obj.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == pin, "Survivor bytes changed")
    return len(pins)


def drill(base):
    root = isolated_archive(base)
    work, library = root / "work", root / "library"
    config = dict(work=str(work), library=str(library))
    # Use the same bounded, real family as the smaller drill. No live operator,
    # sender or backup repository is accessible inside this namespace.
    with closing(sqlite3.connect((base / "replacement/locations.db").as_uri() + "?mode=ro&immutable=1",
                                 uri=True)) as source:
        parent, group, neighbor, mirror = family(source)
    database = (work / "locations.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(database, uri=True)) as db:
        before = catalog(db)
        excluded = thread_purge.exclusions(db)
    kept = {row for row in before if row[5] not in group}
    removed = before - kept
    require(group == {r[5] for r in removed} and any(r[5] == neighbor for r in kept),
            "Missing family or neighbor")
    touched = {row[2] for row in removed}
    shared = touched & {row[2] for row in kept}
    unrelated = {row[2] for row in kept} - touched
    require(unrelated and shared and mirror in group, "Need shared content and independent survivors")
    request = dict(root=parent, sessions=sorted(group), kept=[neighbor], include_history=True)
    watched = watch_payloads(library / "objects", unrelated)
    try:
        start = time.monotonic()
        preview = thread_purge.purge(config, request)
        require(preview["state"] == "preview" and preview["observations"] == len(removed)
                and preview["shared_files_kept"] == len(shared)
                and set(preview["files"]) == {(r[0], r[2]) for r in removed}, "Unexpected review scope")
        duration = time.monotonic() - start
        require(not select.select([watched], [], [], 0)[0], "Preview read another conversation")
        start = time.monotonic()
        result = thread_purge.purge(config, dict(request, apply=preview["digest"]))
        elapsed = time.monotonic() - start
        require(result["state"] == "purged" and result["digest"] == preview["digest"],
                "Unconfirmed removal")
        require(not select.select([watched], [], [], 0)[0], "Removal read another conversation")
        # Positive control, intentionally outside the measured interval.
        control = next(library / "objects" / r[2] for r in kept if r[2] in unrelated and r[4])
        with control.open("rb") as stream:
            require(stream.read(1) and select.select([watched], [], [], 1)[0], "Observer missed a read")
    finally:
        os.close(watched)
    print(json.dumps(dict(sessions=len(group), observations=len(removed), shared=len(shared),
                          preview_seconds=round(duration, 2), removal_seconds=round(elapsed, 2),
                          watched=len(unrelated), unrelated_reads=0)), flush=True)
    require(thread_purge.purge(config, request)["state"] == "already_purged", "Missing receipt")
    with closing(sqlite3.connect(database, uri=True)) as db:
        require(excluded | set(result["scope"]["tokens"]) == thread_purge.exclusions(db),
                "Unexpected exclusion changes")
        require(archive_index.published_locations(db) == latest_search.recoll_files(
            work / "config", archive_index.segments(db)), "Unexpected postings")
        pins = verify_survivors(db, library, kept)
    print(json.dumps(dict(verified_survivors=pins, retained_observations=len(kept))), flush=True)
    require(elapsed <= 300, "Exceeded removal budget")


if __name__ == "__main__":
    try:
        drill(Path.cwd())
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        sys.exit(1)
