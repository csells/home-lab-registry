"""Operator-only erasure from the Drive-backed session library and its search index."""
from collections import Counter
from contextlib import closing, redirect_stdout
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile

from archive_index import FOLDED, HEX
from exporters import purge_filter
from exporters.bb_event_ledger import read_events
from exporters.purge_filter import (declared_identity, fingerprint, native_identity, observation_token,
                                    path_identity, rendering_source, session_token, source_token)
from exporters.session_tree import CLAUDE_HISTORY, UUID
from prompt_history import VIRTUAL, location


def identity(path):
    """Match both singleton and directory layouts, across all observation dates."""
    parts = path.strip("/").split("/")
    if len(parts) < 4:
        return None
    provider, name = parts[1], parts[3]
    if len(parts) == 4:
        name = Path(name).stem
    return native_identity(provider, name)


def exclusions(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_exclusions'").fetchone():
        return set()
    return {row[0] for row in db.execute("SELECT token FROM thread_exclusions")}


def excluded(tokens, path, member, checksum):
    """Suppress a purged session, or the exact bytes and place that were reviewed."""
    if not tokens:
        return False
    owner = identity(path)
    prompts = location(member)
    return (bool(owner) and session_token(*owner) in tokens or observation_token(member, checksum) in tokens
            or bool(prompts) and source_token(prompts["source_pin"]) in tokens)


def pending(work):
    return work / "thread-purge.pending"


def require_idle(work):
    if pending(work).exists():
        raise ValueError("Resume the pending thread purge before updating the archive")


PROVIDER_SESSION = re.compile(rb'"providerThreadId"\s*:\s*"([^"\\]+)"')


def recorded_sessions(rows, objects, thread):
    """Every provider session mentioned by other BB threads' events. One pass over the archive."""
    found = {}
    for _, path, _, pin, _ in rows:
        owner = identity(path)
        if not owner or owner[0] != "bb" or owner[1] == thread or not path.endswith("/events.json") or pin in found:
            continue
        source = object_file(objects, pin)
        found[pin] = set()
        if source.stat().st_size:
            with source.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                found[pin] = {value.decode() for value in PROVIDER_SESSION.findall(data)}
    return found


def claimed_sessions(recorded, objects, sessions):
    """Provider sessions that another BB thread also ran, for example after a resume."""
    claimed = set()
    for pin, names in recorded.items():
        if names & (sessions - claimed):
            claimed |= sessions & {event.get("providerThreadId") for event in read_events(object_file(objects, pin))}
    return claimed


def object_file(objects, pin):
    if not HEX.fullmatch(pin):
        raise ValueError("Invalid archive pin")
    return objects / pin


def provider_sessions(rows, objects, thread, recorded):
    """Read the thread's own BB records for the native sessions it ran."""
    providers, sessions, inspected = set(), set(), set()
    for _, path, _, pin, _ in rows:
        leaf = Path(path).name
        if identity(path) != ("bb", thread) or pin in inspected or leaf not in ("thread.json", "events.json"):
            continue
        inspected.add(pin)
        source = object_file(objects, pin)
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                raise ValueError("Corrupt thread metadata")
        if leaf == "thread.json":
            data = json.loads(source.read_bytes())
            metadata = data.get("thread", data)
            if metadata["id"] != thread:
                raise ValueError("Inconsistent thread metadata")
            providers.add(metadata["providerId"])
        else:
            for event in read_events(source):
                if event["threadId"] != thread:
                    raise ValueError("Inconsistent event ownership")
                if event.get("providerThreadId"):
                    sessions.add(event["providerThreadId"])
    targets = set()
    for session in sessions:
        if session.startswith("pi_") and re.fullmatch(UUID, session[3:]):
            targets.add(("pi", session[3:]))
        elif re.fullmatch("spork_" + UUID, session):
            targets.add(("spork", session))
        elif re.fullmatch(UUID, session):
            compatible = providers & set(purge_filter.PROVIDERS)
            if len(compatible) != 1:
                raise ValueError("Ambiguous native session ownership")
            targets.add((compatible.pop(), session))
        else:
            raise ValueError("Unsupported provider session identifier")
    if claimed_sessions(recorded, objects, sessions):
        raise ValueError("Another BB thread uses this provider session")
    return targets


def stored_sessions(rows, objects, thread, targets, recorded):
    """Files captured from this thread's own storage or workspace.

    Agents also keep copies of other sessions there. A session belongs to the
    thread only if it was never seen outside that folder. Otherwise the copy
    goes and the session stays.
    """
    folder = re.compile(rf"/(?:thread-storage|workspaces)/{re.escape(thread)}/")
    inside, outside = {}, set()
    for row in rows:
        owner = identity(row[1])
        if not owner or owner in targets or owner[0] == "bb" or owner[0].endswith("-view"):
            continue
        if folder.search(row[2]):
            inside.setdefault(owner, []).append(row)
        else:
            outside.add(owner)
    names = {("pi_" + name if provider == "pi" else name): (provider, name) for provider, name in inside}
    # Threads can share a workspace. A session another thread ran stays with it.
    for name in claimed_sessions(recorded, objects, set(names)):
        del inside[names[name]]
    exclusive = inside.keys() - outside
    return exclusive, [row for owner in inside.keys() & outside for row in inside[owner]]


def aliases(rows, objects, targets):
    """BB names Pi files with its own ID. Learn the one Pi records inside."""
    inside, elsewhere = set(), set()
    checked = {}
    for _, path, member, pin, _ in rows:
        owner = identity(path)
        if (not owner or owner[0] not in purge_filter.PROVIDERS or not member.endswith(".jsonl") or location(member)
                or Path(path).name == "projection.jsonl"):
            continue
        if pin not in checked:
            checked[pin] = declared_identity(object_file(objects, pin))
        found = checked[pin]
        if found and found != owner:
            if owner in targets and not purge_filter.BRIDGE.fullmatch(member):
                raise ValueError("A native file names a different session than its path")
            (inside if owner in targets else elsewhere).add(found)
    if elsewhere & (targets | inside):
        raise ValueError("Another session's file names a session of this thread")
    return inside


def started_sessions(rows, objects, targets, recorded):
    """Sub-agents and reviewers that the thread's Codex sessions started, at any depth.

    BB does not record these. Each one names its parent in its own header.
    """
    links, checked = {}, {}
    for _, path, member, pin, _ in rows:
        owner = identity(path)
        if (not owner or owner[0] != "codex" or not member.endswith(".jsonl") or location(member)
                or Path(path).name == "projection.jsonl"):
            continue
        if pin not in checked:
            checked[pin] = purge_filter.declared_parent(object_file(objects, pin))
        if checked[pin]:
            links[owner] = checked[pin]
    started = purge_filter.descendants(links, targets)
    # Codex removes a session together with those it spawned, so one that
    # another BB thread took over cannot be kept apart.
    if claimed_sessions(recorded, objects, {name for _, name in started}):
        raise ValueError("Another BB thread continues a session that this one started")
    return started


def without_prompts(source, tokens):
    """The shared Claude history with the thread's prompts removed."""
    with source.open("rb") as stream:
        lines = list(stream)
    kept = [line for line in lines
            if not (owner := purge_filter.history_owner(CLAUDE_HISTORY, line)) or session_token(*owner) not in tokens]
    return None if len(kept) == len(lines) else b"".join(kept)


def remapped(member, histories):
    """Point another session's prompts at the rewritten shared history."""
    prompts = location(member)
    if not prompts or prompts["source_pin"] not in histories:
        return member
    return VIRTUAL + "/".join((prompts["identity"], histories[prompts["source_pin"]],
                               prompts["path"].lstrip("/")))


def plan(db, library, thread):
    rows = list(db.execute("SELECT rowid,path,member,hash,snapshot FROM files ORDER BY path,member,snapshot"))
    objects = library / "objects"
    if not any(identity(row[1]) == ("bb", thread) for row in rows):
        raise ValueError("No archived BB thread with this identifier")
    recorded = recorded_sessions(rows, objects, thread)
    targets = {("bb", thread), ("pi", thread)} | provider_sessions(rows, objects, thread, recorded)
    nested, copies = stored_sessions(rows, objects, thread, targets, recorded)
    targets |= nested
    targets |= aliases(rows, objects, targets)
    started = started_sessions(rows, objects, targets, recorded)
    targets |= started
    sessions = {session_token(*target) for target in targets}

    owned = [row for row in rows if identity(row[1]) in targets]
    native = {row[3] for row in owned if identity(row[1])[0] != "bb"}
    folder = f"/thread-storage/{thread}/"
    renderings = []
    for row in rows:
        owner = identity(row[1])
        if owner and owner[0].endswith("-view") and (source := rendering_source(object_file(objects, row[3]))):
            found = path_identity(source[0])
            if source[1] in native or found and session_token(*found) in sessions or folder in "/" + source[0]:
                renderings.append(row)
    copies = [row for row in copies if identity(row[1]) not in targets]
    removed = owned + renderings + copies
    gone = {row[0] for row in removed}

    histories = {}
    for pin in sorted({prompts["source_pin"] for row in rows if (prompts := location(row[2]))}):
        kept = without_prompts(object_file(objects, pin), sessions)
        if kept is not None:
            histories[pin] = hashlib.sha256(kept).hexdigest()
    survivors = {row[3] for row in rows if row[0] not in gone}
    if not any(path not in {row[1] for row in removed} for path, in db.execute("SELECT path FROM search_files")):
        raise ValueError("Cannot remove the final searchable session")
    tokens = sessions | {observation_token(row[2], row[3]) for row in removed} | {source_token(p) for p in histories}
    # BB stores attachments under names of its own, so look for their bytes.
    attached = {row[3] for row in owned if "/attachments/" in row[1]}
    scope = dict(tokens=sorted(tokens), histories=histories, snapshots=sorted({row[4] for row in removed}),
                 attachments=sorted(fingerprint("attachment", pin) for pin in attached),
                 machines=sorted({row[1].split("/")[1] for row in removed}))
    # A review VM can have byte-identical copies of production observations.
    host = Path("/etc/machine-id").read_text().strip()
    observed = sorted(row[1:] for row in removed)
    return dict(thread=session_token("bb", thread), digest=fingerprint(host, str(library), observed, scope),
                scope=scope, rows=observed, pins=sorted({row[3] for row in removed} | histories.keys()),
                observations=len(removed), paths=len({row[1] for row in removed}),
                snapshots=len(scope["snapshots"]), renderings=len(renderings), stored_sessions=len(nested), started_sessions=len(started), stored_copies=len(copies),
                rewritten_histories=len(histories), shared_files_kept=len({row[3] for row in removed} & survivors),
                providers=sorted({identity(row[1])[0] for row in removed}))


COUNTS = ("digest", "observations", "paths", "snapshots", "providers", "renderings", "stored_sessions", "started_sessions", "stored_copies",
          "rewritten_histories", "shared_files_kept")


def summary(job, state):
    return dict(state=state, encrypted_history="retained", **{key: job[key] for key in COUNTS})


def details(db, work, key, job=None):
    scope = job["scope"] if job else json.loads(
        db.execute("SELECT scope FROM purge_jobs WHERE thread=?", (key,)).fetchone()[0])
    # The pinned catalog of old source names has no safe automatic edit.
    catalog = work / "reference.json"
    return dict(scope={k: scope.get(k, []) for k in ("tokens", "attachments", "machines")},
                catalog_names_thread=catalog.is_file() and purge_filter.mentions(catalog, set(scope["tokens"])))


def survivors_of(job):
    """Map a published observation to what it becomes, or to None if it is removed."""
    removed = set(map(tuple, job["rows"]))

    def after(row):
        if (row["path"], row["member"], row["hash"], row["snapshot"]) in removed:
            return None
        return dict(row, member=remapped(row["member"], job["scope"]["histories"]))
    return after


def discard(db, job, mount):
    """Delete exactly the reviewed observations. Any other difference rolls back."""
    scope = job["scope"]
    tokens = set(scope["tokens"])
    removed = Counter(map(tuple, job["rows"]))
    query = "SELECT path,member,hash,snapshot,bytes FROM files"
    db.execute("PRAGMA secure_delete=ON")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS thread_exclusions(token TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS purge_jobs(thread TEXT PRIMARY KEY, digest TEXT, scope TEXT)")
        db.execute("INSERT OR IGNORE INTO purge_jobs VALUES(?,?,?)",
                   (job["thread"], job["digest"], json.dumps(scope)))
        db.executemany("INSERT OR IGNORE INTO thread_exclusions VALUES(?)", ((t,) for t in tokens))
        before = list(db.execute(query))
        present = Counter(row[:4] for row in before) & removed
        if present and present != removed:
            raise ValueError("Archive changed during purge")
        expected = Counter((path, remapped(member, scope["histories"]), *rest)
                           for path, member, *rest in before if (path, member, *rest[:2]) not in removed)
        locations = {str(mount / sid / member.lstrip("/")) for _, member, _, sid in removed}
        db.executemany("DELETE FROM files WHERE path=? AND member=? AND hash=? AND snapshot=?", removed)
        for rowid, member in db.execute("SELECT rowid,member FROM files WHERE member LIKE ?", (VIRTUAL + "%",)).fetchall():
            if (moved := remapped(member, scope["histories"])) != member:
                db.execute("UPDATE files SET member=? WHERE rowid=?", (moved, rowid))
        # Another session can share the bytes. Index them under its own name.
        for rowid, sid, member, local in db.execute("SELECT rowid,snapshot,member,local FROM files").fetchall():
            if local in locations:
                db.execute("UPDATE files SET local=? WHERE rowid=?", (str(mount / sid / member.lstrip("/")), rowid))
        db.execute("""DELETE FROM search_files WHERE NOT EXISTS (SELECT 1 FROM files
                      WHERE files.path=search_files.path AND files.hash=search_files.hash)""")
        after = list(db.execute(query))
        if Counter(after) != expected or any(excluded(tokens, *row[:3]) for row in after):
            raise ValueError("The purge would change an unrelated observation")


def rewrite_histories(library, job):
    objects = library / "objects"
    for old, new in job["scope"]["histories"].items():
        if (objects / new).exists() or not (objects / old).exists():
            continue
        kept = without_prompts(object_file(objects, old), set(job["scope"]["tokens"]))
        if kept is None or hashlib.sha256(kept).hexdigest() != new:
            raise ValueError("The shared prompt history differs from the review")
        with tempfile.NamedTemporaryFile(dir=objects) as out:
            out.write(kept)
            out.flush()
            os.fsync(out.fileno())
            os.fchmod(out.fileno(), 0o440)
            os.link(out.name, objects / new)


def compact(database):
    """Rebuild the locator. Ordinary updates leave old rows in its unused space."""
    with closing(sqlite3.connect(database, timeout=60)) as db:
        db.execute("VACUUM")
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise ValueError("Close other readers of the locator and retry this purge")


def cleanup(library, work, pins):
    # The caller has drained library readers and published a new generation.
    current = (library / "current").resolve(strict=True)
    if current.parent != library or not (current / ".drive-managed").is_file():
        raise ValueError("Unexpected current generation")
    for folder in library.glob("generation-*"):
        if folder == current or folder.is_symlink():
            continue
        if (folder / ".drive-managed").is_file():
            shutil.rmtree(folder)
    kept = json.loads((library / "objects/.verified.json").read_bytes())
    obsolete = set(pins) - kept.keys()
    for folder in (work / "mount").glob("index-inputs*"):
        if folder.is_symlink() or not re.fullmatch(r"index-inputs(-[0-9]+)?", folder.name):
            continue
        for path in folder.iterdir():
            if path.stem in obsolete and path.samefile(library / "objects" / path.stem):
                path.unlink()
    for pin in obsolete:
        if not HEX.fullmatch(pin):
            raise ValueError("Invalid purge pin")
        obj = library / "objects" / pin
        if obj.exists() and obj.stat().st_nlink > 1:
            raise ValueError("Unmanaged archive links still reference a purged object")
        obj.unlink(missing_ok=True)


def recover_exchange(work, library):
    """Finish an index exchange that was interrupted before this purge.

    Once observations are removed, the switched index no longer matches the
    published locations and neither operation can continue.
    """
    from latest_search import publish_latest
    from receive_search_receipt import save

    if (work / "config/xapiandb" / FOLDED).exists():
        pointer = work / "drive-index.json"
        head = json.loads(pointer.read_bytes())
        head["publication"] = publish_latest(work / "locations.db", work / "config", work / "mount",
                                             objects=library / "objects", segmented=True)
        save(pointer, head)


def finish(work, library, db, job, config):
    import index_maintenance
    from latest_search import publish_latest
    from local_archive import publish
    from receive_search_receipt import save, require_populated_index

    index_maintenance.cleanup(work / "config")
    rewrite_histories(library, job)
    discard(db, job, work / "mount")
    with redirect_stdout(sys.stderr):
        publish(library, work / "locations.db", work / "mount", reuse=True, managed=True,
                purge=survivors_of(job))
    publication = publish_latest(work / "locations.db", work / "config", work / "mount",
                                 objects=library / "objects", segmented=True,
                                 flush_mb=config.get("segment_flush_mb"))
    if publication["hidden_base_locations"] or publication["segments"]:
        result = index_maintenance.consolidate(work, publication, config.get("minimum_free_bytes", 1024**3),
                                               "thread purge")
        if result["state"] != "completed":
            raise ValueError("Free space for index consolidation and retry this purge")
        publication.update(hidden_base_locations=0, segments=0)
    require_populated_index(work)
    cleanup(library, work, job["pins"])
    compact(work / "locations.db")
    pointer = work / "drive-index.json"
    head = json.loads(pointer.read_bytes())
    head.update(publication=publication, maintenance=dict(state="idle"))
    save(pointer, head)
    pending(work).unlink()
    return summary(job, "purged")


def purge(config, thread, apply=None, scope=False):
    """Preview or apply. With SCOPE, also say what the other stores must look for."""
    from receive_search_receipt import local_library, save
    from latest_search import sync_directory

    if not re.fullmatch(r"thr_[a-zA-Z0-9_-]{1,160}", thread):
        raise ValueError("Expected one exact BB thread ID")
    if apply is not None and not HEX.fullmatch(apply):
        raise ValueError("Apply requires the preview digest")
    work = Path(config["work"])
    key = session_token("bb", thread)
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if apply else fcntl.LOCK_SH)
        library = local_library(config)
        if (work / "drive-pending.json").exists():
            raise ValueError("Finish receipt delivery before purge")
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=rw", uri=True)) as db:
            if pending(work).exists():
                job = json.loads(pending(work).read_bytes())
                if job["thread"] != key:
                    raise ValueError("Resume the interrupted purge first")
                state = "pending"
            elif key in exclusions(db):
                digest, = db.execute("SELECT digest FROM purge_jobs WHERE thread=?", (key,)).fetchone()
                if apply is not None and apply != digest:
                    raise ValueError("Purge digest mismatch")
                result = dict(state="already_purged", digest=digest, encrypted_history="unchecked")
                return result | (details(db, work, key) if scope else {})
            else:
                if apply:
                    recover_exchange(work, library)
                job = plan(db, library, thread)
                state = "preview"
            if apply is None:
                return summary(job, state) | (details(db, work, key, job) if scope else {})
            if apply != job["digest"]:
                raise ValueError("Purge scope changed. Review the current preview")
            fd = os.open(library, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                save(pending(work), job)
                with pending(work).open("rb") as record:
                    os.fsync(record.fileno())
                sync_directory(work)
                result = finish(work, library, db, job, config)
                return result | (details(db, work, key) if scope else {})
            finally:
                os.close(fd)


if __name__ == "__main__":
    os.umask(0o027)
    try:
        if len(sys.argv) != 1 or os.environ.get("SSH_ORIGINAL_COMMAND") != "purge":
            raise ValueError("Use the dedicated purge operator")
        request = json.loads(sys.stdin.buffer.readline(1024))
        config = json.loads(Path("/etc/agent-conversation-archive/receiver.json").read_bytes())
        print(json.dumps(purge(config, request["thread"], request.get("apply"), request.get("scope") is True)))
    except Exception as error:
        sys.exit(f"Thread purge failed ({type(error).__name__})")
