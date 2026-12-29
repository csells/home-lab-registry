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
from exporters import purge_filter, session_links
from exporters.bb_event_ledger import read_events
from exporters.purge_filter import (declared_identity, fingerprint, native_identity, observation_token,
                                    path_identity, rendering_source, session_token, source_token)
from exporters.session_tree import CLAUDE_HISTORY, extends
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


def exclusion_tokens(path, member, checksum):
    """Every predicate that could exclude this observation, including virtual prompts."""
    if owner := identity(path):
        yield session_token(*owner)
    yield observation_token(member, checksum)
    if prompts := location(member):
        yield source_token(prompts["source_pin"])


def excluded(tokens, path, member, checksum):
    """Suppress a purged session, or the exact bytes and place that were reviewed."""
    return bool(tokens) and any(t in tokens for t in exclusion_tokens(path, member, checksum))


def pending(work):
    return work / "thread-purge.pending"


def require_idle(work):
    if pending(work).exists():
        raise ValueError("Resume the pending thread purge before updating the archive")


PROVIDER_SESSION = re.compile(rb'"providerThreadId"\s*:\s*"([^"\\]+)"')


def recorded_sessions(rows, objects, threads):
    """Every provider session mentioned by other BB threads' events. One pass over the archive."""
    found = {}
    for _, path, _, pin, _ in rows:
        owner = identity(path)
        if not owner or owner[0] != "bb" or owner in threads or not path.endswith("/events.json") or pin in found:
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


def provider_sessions(rows, objects, threads):
    """Read the threads' own BB records for the native sessions they ran."""
    providers, sessions, inspected = {}, {}, set()
    for _, path, _, pin, _ in rows:
        leaf, owner = Path(path).name, identity(path)
        if owner not in threads or pin in inspected or leaf not in ("thread.json", "events.json"):
            continue
        inspected.add(pin)
        source = object_file(objects, pin)
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                raise ValueError("Corrupt thread metadata")
        if leaf == "thread.json":
            data = json.loads(source.read_bytes())
            metadata = data.get("thread", data)
            if metadata["id"] != owner[1]:
                raise ValueError("Inconsistent thread metadata")
            providers.setdefault(owner, set()).add(metadata["providerId"])
        else:
            for event in read_events(source):
                if event["threadId"] != owner[1]:
                    raise ValueError("Inconsistent event ownership")
                if event.get("providerThreadId"):
                    sessions.setdefault(owner, set()).add(event["providerThreadId"])
    return {purge_filter.provider_session(providers.get(owner, ()), value)
            for owner, values in sessions.items() for value in values}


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


def recorded_links(rows, objects):
    """Every link between sessions that a captured file records."""
    found, checked = [], {}
    for _, path, member, pin, _ in rows:
        owner, leaf = identity(path), Path(member).name
        if (not owner or location(member) or leaf == "projection.jsonl" or owner[0].endswith("-view")
                or leaf not in ("thread.json", "metadata.json") and not leaf.endswith(".jsonl")):
            continue
        if leaf == "metadata.json" and (owner[0] != "codex" or
                Path(member).parts[-3:] != ("codex-projection", owner[1], leaf)):
            continue
        if (pin, leaf, owner) not in checked:
            checked[pin, leaf, owner] = session_links.links(object_file(objects, pin), leaf)
            if leaf == "metadata.json" and any(row["child"] != ":".join(owner)
                                               for row in checked[pin, leaf, owner]):
                raise ValueError("Codex lineage has the wrong owner")
            found += checked[pin, leaf, owner]
    return found


def covered(row, survivors, objects):
    """Whether what stays still holds everything in this copy."""
    return any(row[3] == other or extends(object_file(objects, row[3]), object_file(objects, other))
               for other in survivors.get(identity(row[1]), ()))


class Incomplete(ValueError):
    def __init__(self, missing):
        super().__init__("Sessions recorded as part of this one are not in the list")
        self.missing = sorted(missing)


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


def index_owners(db, rows, by_hash):
    """Bind every retained observation to its session, including superseded pins."""
    db.execute("""CREATE TABLE IF NOT EXISTS session_objects(
        path TEXT, member TEXT, hash TEXT, snapshot TEXT, owner TEXT, links TEXT,
        PRIMARY KEY(path,snapshot,member)) WITHOUT ROWID""")
    db.execute("CREATE INDEX IF NOT EXISTS by_owner ON session_objects(owner,hash)")
    db.execute("CREATE INDEX IF NOT EXISTS shared_object ON session_objects(hash,owner)")
    db.execute("""CREATE TRIGGER IF NOT EXISTS remove_owner AFTER DELETE ON files BEGIN
        DELETE FROM session_objects WHERE path=OLD.path AND snapshot=OLD.snapshot AND member=OLD.member;
        END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS invalidate_owner AFTER UPDATE OF path,member,hash,snapshot ON files BEGIN
        DELETE FROM session_objects WHERE path=OLD.path AND snapshot=OLD.snapshot AND member=OLD.member;
        END""")
    # Retained exports can have more than one pin for a member. Cache evidence
    # only for self-contained Codex exports with a verifiable owner.
    for row in rows:
        path, member, pin, sid = (row[k] for k in ("path", "member", "hash", "snapshot"))
        if db.execute("SELECT 1 FROM session_objects WHERE path=? AND snapshot=? AND member=? AND hash=?",
                      (path, sid, member, pin)).fetchone():
            continue
        owner = identity(path)
        links = None
        if owner and owner[0] == "codex" and f"/codex-projection/{owner[1]}/" in member:
            leaf = Path(member).name
            if leaf in ("projection.jsonl", "transcript.md"):
                links = []
            elif pin in by_hash and (leaf == "metadata.json" or leaf.endswith(".jsonl")):
                source = Path(by_hash[pin])
                if leaf.endswith(".jsonl") and declared_identity(source) not in (None, owner):
                    raise ValueError("Exported stream disagrees with its session")
                links = session_links.links(source, leaf)
                if any(link["child"] != ":".join(owner) for link in links):
                    raise ValueError("Exported relationship disagrees with its session")
        db.execute("INSERT INTO session_objects VALUES(?,?,?,?,?,?)",
                   (path, member, pin, sid, ":".join(owner) if owner else None,
                    json.dumps(links, sort_keys=True) if links is not None else None))


def indexed_scope(db, targets):
    """Use precomputed evidence only when the entire library is covered."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='session_objects'").fetchone():
        return None
    if db.execute("""SELECT 1 FROM files f LEFT JOIN session_objects s USING(path,member,hash,snapshot)
                     WHERE s.links IS NULL OR s.owner IS NULL LIMIT 1""").fetchone():
        return None
    if db.execute("SELECT count(*) FROM files").fetchone()[0] != db.execute(
            "SELECT count(*) FROM session_objects").fetchone()[0]:
        return None
    links = [link for raw, in db.execute("SELECT DISTINCT links FROM session_objects WHERE links<>'[]'")
             for link in json.loads(raw)]
    rows = []
    for owner in sorted(targets):
        rows.extend(db.execute("""SELECT f.rowid,s.path,s.member,s.hash,s.snapshot FROM session_objects s
            JOIN files f USING(path,snapshot,member,hash) WHERE s.owner=?""", (":".join(owner),)))
    return rows, links


def plan(db, library, root, sessions, kept=(), observations=(), *, include_history=False):
    """Resolve an approved list to exact rows. Report whatever it leaves out, and add nothing."""
    objects = library / "objects"
    listed = {purge_filter.session(value) for value in sessions}
    spared = {purge_filter.session(value) for value in kept}
    if purge_filter.session(root) not in listed or listed & spared:
        raise ValueError("Inconsistent session list")
    threads = {target for target in listed if target[0] == "bb"}
    # A few old Pi files use the BB thread ID as their own.
    targets = listed | {("pi", name) for _, name in threads}

    indexed = indexed_scope(db, targets) if not observations else None
    if indexed is None:
        rows = list(db.execute("SELECT rowid,path,member,hash,snapshot FROM files ORDER BY path,member,snapshot"))
        links = recorded_links(rows, objects)
    else:
        rows, links = indexed
    names = [":".join(target) for target in listed]
    fixed = [row for row in links if row["evidence"] != "launch-environment"]
    inseparable = session_links.below(fixed, *names) & {":".join(target) for target in spared}
    if inseparable:
        raise ValueError("Its own program would delete a session you decided to keep")
    related = session_links.below(links, *names, stop=[":".join(target) for target in spared])
    ran = provider_sessions(rows, objects, threads)
    known = targets | spared
    extra = aliases(rows, objects, targets | ran) if indexed is None else set()
    missing = ({name for name in related if tuple(name.split(":", 1)) not in known}
               | {":".join(target) for target in (ran | extra) - known})
    if missing:
        raise Incomplete(missing)
    recorded = recorded_sessions(rows, objects, threads)
    if claimed_sessions(recorded, objects, {("pi_" if agent == "pi" else "") + name for agent, name in listed - threads}):
        raise ValueError("Another BB thread uses a listed session")

    tokens = {session_token(*target) for target in targets}
    owned = [row for row in rows if identity(row[1]) in targets]
    native = {row[3] for row in owned if identity(row[1])[0] != "bb"}
    renderings = []
    for row in rows:
        owner = identity(row[1])
        if owner and owner[0].endswith("-view") and (source := rendering_source(object_file(objects, row[3]))):
            found = path_identity(source[0])
            if source[1] in native or found and session_token(*found) in tokens:
                renderings.append(row)
    wanted = {tuple(value) for value in observations}
    taken = {row[0] for row in owned + renderings}
    copies = [row for row in rows if row[1:4] in wanted and row[0] not in taken]
    if wanted - {row[1:4] for row in rows}:
        raise ValueError("A listed archive file is not in the archive")
    if any(identity(row[1]) and identity(row[1])[0] == "bb" for row in copies):
        raise ValueError("List a BB thread as a session and not by file")
    removed = owned + renderings + copies
    gone = {row[0] for row in removed}
    if not removed and not include_history:
        raise LookupError("Nothing in the archive belongs to this list")
    staying = {}
    for row in rows:
        if row[0] not in gone and (owner := identity(row[1])):
            staying.setdefault(owner, set()).add(row[3])
    only = sorted({row[1:4] for row in copies if not covered(row, staying, objects)})
    sessions = tokens

    histories = {}
    for pin in sorted({prompts["source_pin"] for row in rows if (prompts := location(row[2]))}):
        kept = without_prompts(object_file(objects, pin), sessions)
        if kept is not None:
            histories[pin] = hashlib.sha256(kept).hexdigest()
    survivors = {row[3] for row in rows if row[0] not in gone}
    if indexed is not None:
        survivors.update(pin for pin in {r[3] for r in removed}
                         if any(tuple(owner.split(":", 1)) not in targets for owner, in db.execute(
                             "SELECT owner FROM session_objects WHERE hash=?", (pin,))))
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
    return dict(thread=session_token(*purge_filter.session(root)), digest=fingerprint(host, str(library), observed, scope),
                scope=scope, rows=observed, pins=sorted({row[3] for row in removed} | histories.keys()),
                observations=len(removed), paths=len({row[1] for row in removed}),
                snapshots=len(scope["snapshots"]), renderings=len(renderings), sessions=len(listed), copies=len(copies),
                only_copies=only, rewritten_histories=len(histories), shared_files_kept=len({row[3] for row in removed} & survivors),
                providers=sorted({identity(row[1])[0] for row in removed}))


COUNTS = ("digest", "observations", "paths", "snapshots", "providers", "renderings", "sessions", "copies",
          "only_copies", "rewritten_histories", "shared_files_kept")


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
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='search_versions'").fetchone():
            db.execute("""DELETE FROM search_versions WHERE NOT EXISTS (SELECT 1 FROM files
                          WHERE files.path=search_versions.path AND files.hash=search_versions.hash)""")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='turn_terms'").fetchone():
            db.execute("INSERT INTO turn_terms(turn_terms) VALUES('optimize')")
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


def unmanaged(library, current):
    return [folder for folder in library.glob("generation-*")
            if folder != current and not folder.is_symlink() and not (folder / ".drive-managed").is_file()]


def withdraw(folder, removed):
    """Take the thread's files out of an older tree and its manifest."""
    for path, _, pin, _ in removed:
        for name in (folder / "agent-sessions" / path.lstrip("/"), folder / "history" / pin / path.lstrip("/")):
            if name.is_file() and not name.is_symlink():
                with name.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                        continue
                name.unlink()
                parent = name.parent
                while parent != folder and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
    manifest = folder / "manifest.jsonl"
    if manifest.is_file():
        gone = {(path, pin) for path, _, pin, _ in removed}
        lines = manifest.read_bytes().splitlines(keepends=True)
        kept = [line for line in lines if (row := json.loads(line)) and (row.get("path"), row.get("hash")) not in gone]
        if len(kept) != len(lines):
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
                out.writelines(kept)
                os.fchmod(out.fileno(), manifest.stat().st_mode & 0o7777)
            os.replace(out.name, manifest)


def extra_links(library, pins):
    """Names an interrupted import left beside the objects."""
    held = {(info.st_dev, info.st_ino) for pin in pins if (info := stat_of(library / "objects" / pin))}
    return [path for path in (library / "objects").iterdir()
            if path.name.startswith("tmp") and not path.is_symlink()
            and (info := stat_of(path)) and (info.st_dev, info.st_ino) in held]


def stat_of(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def require_removable(library, work, job):
    """Account for every hard link before the first change, so cleanup cannot stop halfway."""
    if not job["pins"]:
        return
    names = Counter()
    pins = {(info.st_dev, info.st_ino): info.st_nlink for pin in job["pins"]
            if (info := stat_of(library / "objects" / pin))}
    places = [library, *(f for f in (work / "mount").glob("index-inputs*") if not f.is_symlink())]
    for place in places:
        for folder, _, leaves in os.walk(place):
            for leaf in leaves:
                info = stat_of(Path(folder, leaf))
                if info and (info.st_dev, info.st_ino) in pins:
                    names[info.st_dev, info.st_ino] += 1
    if any(names[key] != count for key, count in pins.items()):
        raise ValueError("Something outside the archive links to these files. Settle that first")


def cleanup(library, work, pins, removed=()):
    # The caller has drained library readers and published a new generation.
    current = (library / "current").resolve(strict=True)
    if current.parent != library or not (current / ".drive-managed").is_file():
        raise ValueError("Unexpected current generation")
    for folder in library.glob("generation-*"):
        if folder != current and not folder.is_symlink() and (folder / ".drive-managed").is_file():
            shutil.rmtree(folder)
    kept = json.loads((library / "objects/.verified.json").read_bytes())
    obsolete = set(pins) - kept.keys()
    # A tree that someone else keeps loses only the thread.
    for folder in unmanaged(library, current):
        withdraw(folder, removed)
    for path in extra_links(library, obsolete):
        path.unlink()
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

    if not job["rows"] and not job["scope"]["histories"]:
        # An approved live-only or history-only case still needs durable
        # exclusions and a receiver-authenticated digest for encrypted review.
        discard(db, job, work / "mount")
        pending(work).unlink()
        return summary(job, "purged")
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
    cleanup(library, work, job["pins"], job["rows"])
    compact(work / "locations.db")
    pointer = work / "drive-index.json"
    head = json.loads(pointer.read_bytes())
    head.update(publication=publication, maintenance=dict(state="idle"))
    save(pointer, head)
    pending(work).unlink()
    return summary(job, "purged")


def purge(config, request):
    """Preview or apply one approved list. The preview says what the other stores must look for."""
    from receive_search_receipt import local_library, save
    from latest_search import sync_directory

    apply = request.get("apply")
    root = purge_filter.session(request["root"])
    if apply is not None and not HEX.fullmatch(apply):
        raise ValueError("Apply requires the preview digest")
    work = Path(config["work"])
    key = session_token(*root)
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
                return result | details(db, work, key)
            else:
                if apply:
                    recover_exchange(work, library)
                try:
                    job = plan(db, library, request["root"], request["sessions"], request.get("kept", ()),
                               request.get("observations", ()), include_history=request.get("include_history") is True)
                except Incomplete as gap:
                    if apply:
                        raise
                    return dict(state="incomplete", missing=gap.missing)
                except LookupError:
                    if apply:
                        raise
                    return dict(state="absent")
                state = "preview"
            if apply is None:
                # The owner approves these, so name them.
                files = sorted({(row[0], row[2]) for row in job["rows"]})
                return summary(job, state) | details(db, work, key, job) | dict(files=files)
            if apply != job["digest"]:
                raise ValueError("Purge scope changed. Review the current preview")
            if state == "preview":
                require_removable(library, work, job)
            fd = os.open(library, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                save(pending(work), job)
                with pending(work).open("rb") as record:
                    os.fsync(record.fileno())
                sync_directory(work)
                result = finish(work, library, db, job, config)
                return result | details(db, work, key)
            finally:
                os.close(fd)


if __name__ == "__main__":
    os.umask(0o027)
    try:
        if len(sys.argv) != 1 or os.environ.get("SSH_ORIGINAL_COMMAND") != "purge":
            raise ValueError("Use the dedicated purge operator")
        request = json.loads(sys.stdin.buffer.read(16 * 1024**2))
        config = json.loads(Path("/etc/agent-conversation-archive/receiver.json").read_bytes())
        print(json.dumps(purge(config, request)))
    except Exception as error:
        sys.exit(f"Thread purge failed ({type(error).__name__})")
