"""Resolve Recoll search hits to immutable members of the encrypted archive."""

import fcntl
import json
import subprocess
import sys
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from browse import PAGE, BrowseError, absolute

REPO = "agent-conversation-archive"
FOLDED = ".folded-segments"
HEX = re.compile(r"[0-9a-f]{64}")


def register(database, snapshot, manifest, stamp, members, mounted_snapshot, indexed_locations=None, proof="legacy", *, session_root=None, sparse_bb=False):
    """Register file locations and receipt metadata before publishing search postings."""
    from thread_purge import excluded, exclusions
    if not HEX.fullmatch(snapshot) or not HEX.fullmatch(manifest):
        raise ValueError("Expected full snapshot and manifest digests")
    moment = datetime.fromisoformat(stamp)
    if not moment.tzinfo:
        raise ValueError("Expected a timezone")
    stamp = moment.astimezone(UTC).isoformat()
    with closing(sqlite3.connect(database, timeout=60)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS publications(snapshot TEXT PRIMARY KEY, manifest TEXT NOT NULL, stamp TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS files(path TEXT NOT NULL, hash TEXT NOT NULL, bytes INTEGER NOT NULL,
                snapshot TEXT NOT NULL, member TEXT NOT NULL, local TEXT NOT NULL, PRIMARY KEY(path,snapshot,member));
            CREATE TABLE IF NOT EXISTS attestations(snapshot TEXT NOT NULL, proof TEXT NOT NULL, manifest TEXT NOT NULL,
                PRIMARY KEY(snapshot,proof));
            CREATE INDEX IF NOT EXISTS by_local ON files(local);
            CREATE INDEX IF NOT EXISTS by_hash ON files(hash);
        """)
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT manifest FROM attestations WHERE snapshot=? AND proof=?", (snapshot, proof)
        ).fetchone()
        if old is None and proof == "legacy":
            old = db.execute("SELECT manifest FROM publications WHERE snapshot=?", (snapshot,)).fetchone()
        if old and old != (manifest,):
            raise ValueError("Conflicting immutable manifest")
        indexed_locations = indexed_locations or {}
        for checksum, location in indexed_locations.items():
            db.execute("UPDATE files SET local=? WHERE hash=? AND local<>?", (location, checksum, location))
        blocked = exclusions(db)
        for path, member, digest in members:
            if (
                absolute(path) == "/"
                or absolute(member) == "/"
                or not HEX.fullmatch(digest)
            ):
                raise ValueError("Invalid archive path or digest")
            local = mounted_snapshot / member.lstrip("/")
            if local.resolve(strict=True) != local or not local.is_file():
                raise ValueError("Expected a regular immutable snapshot member")
            if excluded(blocked, path, member, digest):
                continue
            prior = db.execute(
                "SELECT hash FROM files WHERE path=? AND snapshot=? AND member=?", (path, snapshot, member)
            ).fetchone()
            if prior:
                if prior != (digest,):
                    raise ValueError("Conflicting immutable member")
                continue
            existing = db.execute(
                "SELECT local FROM files WHERE hash=? LIMIT 1", (digest,)
            ).fetchone()
            indexed_path = indexed_locations.get(digest) or (existing[0] if existing else str(local))
            db.execute(
                "INSERT INTO files VALUES(?,?,?,?,?,?)",
                (path, digest, local.stat().st_size, snapshot, member, indexed_path),
            )
        db.execute("INSERT OR IGNORE INTO attestations VALUES(?,?,?)", (snapshot, proof, manifest))
        if session_root:
            db.execute("INSERT OR IGNORE INTO attestations VALUES(?,?,?)",
                       (snapshot, ("bb-delta:" if sparse_bb else "sessions:") + absolute(str(session_root)) + "/", manifest))
        db.execute(
            "INSERT OR IGNORE INTO publications VALUES(?,?,?)", (snapshot, manifest, stamp)
        )


def segments(db):
    """The same SQLite snapshot selects both published pins and their indexes."""
    result = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_segments'").fetchone():
        for key, local in db.execute("SELECT segment,local FROM search_segments ORDER BY segment,local"):
            if not HEX.fullmatch(key):
                raise ValueError("Invalid search segment")
            result.setdefault(key, set()).add(local)
    return result


def extra_indexes(confdir, keys):
    paths = []
    for key in sorted(keys):
        if not HEX.fullmatch(key):
            raise ValueError("Invalid search segment")
        path = Path(confdir).absolute() / "segments" / key / "xapiandb"
        if path.resolve(strict=True) != path or not (path / "iamglass").is_file():
            raise ValueError("Missing published search segment")
        paths.append(str(path))
    return paths


@contextmanager
def index_lock(confdir, *, exclusive=False):
    """Only retirement waits for in-flight queries. Indexing takes no reader lock."""
    fd = os.open(confdir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def search_paths(confdir, text, keys=()):
    # Recoll's Python binding can keep four open Xapian tables per segment
    # after both close() calls. Bound that lifetime to a single query. Keep
    # terms and private locations off the command line and stream large hits.
    with subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve())],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        try:
            child.stdin.write(json.dumps([str(confdir), text, list(keys)]).encode())
            child.stdin.close()
            for line in child.stdout:
                yield (json.loads(line),)
            if child.wait():
                raise BrowseError("Recoll could not execute the query.")
        finally:
            if child.poll() is None:
                child.kill()


def _search(confdir, text, keys):
    from recoll import recoll

    # The replacement base already contains every published segment. This
    # marker travels with it even if the writer dies before SQLite commits.
    if (Path(confdir) / "xapiandb" / FOLDED).exists():
        keys = ()
    with closing(recoll.connect(confdir=str(confdir), extra_dbs=extra_indexes(confdir, keys))) as engine:
        with closing(engine.query()) as query:
            if query.execute(text) < 0:
                raise BrowseError("Recoll could not execute the query.")
            for doc in query:
                url = urlsplit(doc.url)
                if url.scheme == "file" and not url.netloc:
                    yield (unquote(url.path),)



def published_locations(db):
    locations = {r[0] for r in db.execute("SELECT DISTINCT local FROM search_files")}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='search_versions'").fetchone():
        locations.update(r[0] for r in db.execute("SELECT DISTINCT local FROM search_versions"))
    return locations


def session_key(path):
    """Keep machine and profile identity. Dates and flat/folder layouts can change."""
    parts = path.strip("/").split("/")
    if len(parts) < 4:
        return path
    machine, provider, _, name, *tail = parts
    return "/".join((machine, provider, name if tail else Path(name).stem))


def conjunction(db, confdir, query, keys, prefix):
    """Augment simple AND searches. Recoll still owns phrases, OR and field syntax."""
    words = query.split()
    if (not 2 <= len(words) <= 15 or any(not w.isalnum() or w.upper() in ("OR", "NOT", "NEAR")
                                        for w in words) or "AND" in (words[0], words[-1])):
        return
    terms = list(dict.fromkeys(w for w in words if w != "AND"))
    if not 2 <= len(terms) <= 8 or "AND AND" in " ".join(words):
        return
    db.execute("CREATE TEMP TABLE term_hits(term INTEGER, local TEXT, PRIMARY KEY(term,local)) WITHOUT ROWID")
    for index, term in enumerate(terms):
        db.executemany("INSERT OR IGNORE INTO term_hits VALUES(?,?)",
                       ((index, local) for local, in search_paths(confdir, term, keys)))
    # Use paths here. Same bytes at a second location must not inherit a hit.
    db.execute("""
        INSERT INTO session_matches(path)
        WITH hits AS (
            SELECT session_key(f.path) AS owner, f.path, t.term
            FROM term_hits t JOIN search_files f USING(local)
            WHERE substr(f.path,1,length(?))=?
        ), eligible AS (
            SELECT owner FROM hits GROUP BY owner HAVING count(DISTINCT term)=?
            EXCEPT SELECT session_key(f.path) FROM matches JOIN search_files f USING(local)
                   WHERE substr(f.path,1,length(?))=?
        )
        SELECT DISTINCT path FROM hits JOIN eligible USING(owner)
    """, (prefix, prefix, len(terms), prefix, prefix))


def session_day(path):
    parts = path.split("/", 4)
    if len(parts) == 5:
        try:
            if date.fromisoformat(parts[3]).isoformat() == parts[3]:
                return parts[3]
        except ValueError:
            pass
    return None


def turn_coverage(db, tables):
    """Current searchable session locations, before grouping cross-provider mirrors."""
    if not {"search_files", "session_objects"} <= tables:
        return None
    sessions = {session_key(path) for path, in db.execute("SELECT path FROM search_files")}
    supported = set()
    if {"turn_ranges", "turn_events"} <= tables:
        supported = {session_key(path) for path, in db.execute("""
            SELECT r.source FROM turn_ranges r JOIN search_files f ON f.path=r.source AND f.hash=r.pin
            WHERE EXISTS (SELECT 1 FROM turn_events e WHERE e.source=r.source
                          AND (nullif(e.model,'') IS NOT NULL OR nullif(e.effort,'') IS NOT NULL))""")}
    by_provider = {}
    for key in sessions:
        parts = key.split("/", 2)
        if len(parts) != 3 or not re.fullmatch("[a-zA-Z0-9_-]+", parts[1]):
            continue
        counts = by_provider.setdefault(parts[1], dict(locations=0, with_turn_settings=0))
        counts["locations"] += 1
        counts["with_turn_settings"] += int(key in supported)
    return dict(sorted(by_provider.items()))


def limitations(db):
    """Archive-wide coverage limits. Never attribute missing settings to a default."""
    tables = {t for t, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    counts = {}
    if "revision_info" in tables:
        counts["unknown_start_files"], = db.execute(
            "SELECT count(*) FROM revision_info WHERE started_day IS NULL").fetchone()
    coverage = turn_coverage(db, tables)
    if coverage:
        counts["turn_coverage"] = coverage
    if "turn_gaps" in tables:
        counts["turn_streams"] = db.execute("SELECT count(*) FROM turn_gaps").fetchone()[0]
    if "session_media" in tables:
        counts["non_text"] = db.execute("SELECT count(*) FROM session_media WHERE plain_text=0").fetchone()[0]
    return counts


def mirror_pairs(db):
    """Identify one-to-one BB and native pairs without inferring ownership from mentions."""
    from collections import defaultdict
    from exporters.purge_filter import provider_session

    tables = {t for t, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"session_objects", "session_fields"} <= tables:
        raise BrowseError("Publish conversation evidence before grouping sessions")
    providers = defaultdict(set)
    for owner, app in db.execute("SELECT owner,value FROM session_fields WHERE field='application'"):
        providers[owner].add(app)
    owners = {session_key(path) for path, in db.execute("SELECT path FROM search_files")}
    claims = defaultdict(set)
    reverse = defaultdict(set)
    for path, raw in db.execute("""SELECT DISTINCT path,links FROM session_objects
                                   WHERE owner LIKE 'bb:%' AND links LIKE '%provider-claim%'"""):
        key = session_key(path)
        _, _, identity = key.split("/", 2)
        for item in json.loads(raw):
            if item["relation"] == "provider-claim" and identity == item["thread"]:
                claims[key].add(item["session"])
                reverse[item["session"]].add(key)
    pairs = defaultdict(set)
    for key, refs in claims.items():
        if len(refs) != 1 or len(providers[key]) != 1:
            continue
        ref, = refs
        if len(reverse[ref]) != 1:
            continue
        try:
            agent, native = provider_session(providers[key], ref)
        except ValueError:
            continue
        other = "/".join((key.split("/", 1)[0], agent, native))
        if other in owners and key in owners and agent in providers[key]:
            pairs[other].add(key)
    # Never coalesce competing claims, including variants of the same bridge ID.
    return {native: next(iter(keys)) for native, keys in pairs.items() if len(keys) == 1}


def goose_copies(db):
    """Coalesce only identical exports at the same store-scoped Goose identity.

    Include all retained pins, even binary attachments, and compare current
    search heads separately. Divergent revisions keep their own results.
    """
    from collections import defaultdict

    members = defaultdict(set)
    streams, metadata = set(), set()
    for table in ("search_files", "files"):
        for path, pin, size in db.execute(
                f"SELECT path,hash,bytes FROM {table} WHERE path LIKE '/%/goose/%'"):
            parts = path.split("/", 5)
            if len(parts) != 6 or parts[2] != "goose":
                continue
            owner = session_key(path)
            leaf = parts[5]
            members[owner].add((table, leaf, pin, size))
            if table == "search_files" and size > 0:
                if leaf == "current/" + parts[4] + ".jsonl":
                    streams.add(owner)
                elif leaf == "current/session.json":
                    metadata.add(owner)
    groups = defaultdict(list)
    for owner in sorted(streams & metadata):
        groups[owner.split("/", 1)[1], frozenset(members[owner])].append(owner)
    return {copy: group[0] for group in groups.values() for copy in group[1:]}


def grouped_hits(db, req, sql, order, args, offset):
    """Keep the best matching pin per conversation before paging, with both origins."""
    pairs = mirror_pairs(db)
    pairs.update(goose_copies(db))
    inverse = {}
    for copy, original in pairs.items():
        inverse.setdefault(original, []).append(copy)
    db.create_function("conversation", 1, lambda p: pairs.get(key := session_key(p), key))
    db.create_function("app_of", 1, lambda p: p.split("/", 3)[2])
    db.execute(f"""CREATE TEMP TABLE hits AS SELECT *,conversation(path) AS family,
                   app_of(path) AS app FROM ({sql} ORDER BY {order})""", args)
    counts = dict(db.execute("SELECT app,count(DISTINCT family) FROM hits GROUP BY app"))
    provider = req.get("provider")
    if provider is not None and (not isinstance(provider, str) or not provider or "/" in provider):
        raise BrowseError("Use one provider folder name.")
    db.execute("""CREATE TEMP TABLE best AS SELECT min(rowid) AS first,count(*) AS matches
                  FROM hits WHERE ? IS NULL OR app=? GROUP BY family""", (provider, provider))
    total, = db.execute("SELECT count(*) FROM best").fetchone()
    entries = []
    for row in db.execute("""SELECT hits.*,best.matches FROM best JOIN hits ON hits.rowid=best.first
                              ORDER BY best.first LIMIT ? OFFSET ?""", (PAGE, offset)):
        hit = dict(row)
        key = hit.pop("family")
        hit.pop("app")
        origins = [key, *inverse.get(key, [])]
        if len(origins) > 1:
            hit["mirror_evidence"] = "identical-goose-export" if key.split("/")[1] == "goose" else "bb-provider-claim"
        hit["locations"] = [dict(zip(("machine", "provider", "id"), k.split("/", 2))) for k in origins]
        entries.append(hit)
    describe_sessions(db, entries)
    return dict(entries=entries, total=total, providers=counts, provider=provider, conversations=True, limitations=limitations(db))


def describe_sessions(db, entries):
    """Report current metadata separately from evidence about an individual turn."""
    if not entries or not db.execute("SELECT 1 FROM sqlite_master WHERE name='session_fields'").fetchone():
        return
    revisions = db.execute("SELECT 1 FROM sqlite_master WHERE name='revision_info'").fetchone()
    fields = {session_key(row["path"]): {} for row in entries}
    placeholders = ",".join("?" for _ in fields)
    for owner, field, value in db.execute(
            f"SELECT DISTINCT owner,field,value FROM session_fields WHERE owner IN ({placeholders}) "
            "ORDER BY owner,field,value", tuple(fields)):
        fields[owner].setdefault(field, []).append(value)
    for row in entries:
        key = session_key(row["path"])
        parts = key.split("/", 2)
        if len(parts) == 3 and all(parts):
            row["session"] = dict(machine=parts[0], provider=parts[1], id=parts[2],
                                  started_day=session_day(row["path"]), current_fields=fields[key])
            if revisions:
                pair = row["path"], row["pin"]
                info = db.execute("""SELECT observed,started_day,
                    EXISTS(SELECT 1 FROM search_files f WHERE f.path=r.path AND f.hash=r.pin)
                    FROM revision_info r WHERE path=? AND pin=?""", pair).fetchone()
                if not info:
                    raise BrowseError("Missing revision metadata")
                revision = {}
                for field, value in db.execute("""SELECT DISTINCT field,value FROM revision_fields
                        WHERE path=? AND pin=? ORDER BY field,value""", pair):
                    revision.setdefault(field, []).append(value)
                row["session"].update(observed_at=info[0], started_day=info[1], revision_fields=revision,
                                      metadata_scope="current" if info[2] else "revision")


def restrict_sessions(db, req, where, args, *, deferred_dates=None):
    revisions = db.execute("SELECT 1 FROM sqlite_master WHERE name='revision_info'").fetchone()
    for key, op in (("started_from", ">="), ("started_through", "<=")):
        value = req.get(key)
        if value is None:
            continue
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except (TypeError, ValueError):
            raise BrowseError("Use a UTC date in YYYY-MM-DD format.") from None
        if not revisions:
            db.create_function("session_day", 1, session_day, deterministic=True)
        day = ("(SELECT started_day FROM revision_info WHERE path=f.path AND pin=f.hash)"
               if revisions else "session_day(f.path)")
        if deferred_dates is not None:
            deferred_dates.append((day, op, value))
        else:
            where += f" AND {day}{op}?"
            args.append(value)
    fields = ("machine", "model_provider", "model", "effort", "reasoning_effort",
              "parent_thread_id", "child_thread_id", "project_id", "working_dir", "agent_role", "session_id",
              "application", "lifecycle_owner_thread_id", "owned_thread_id", "source_thread_id", "fork_thread_id")
    for field in fields:
        value = req.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or not 0 < len(value) <= 256 or "\x00" in value:
            raise BrowseError("Invalid session filter")
        if field == "machine":
            where += " AND substr(f.path,2,instr(substr(f.path,2),'/')-1)=?"
            args.append(value)
        elif field == "session_id":
            db.create_function("session_id", 1, lambda p: session_key(p).rsplit("/", 1)[-1], deterministic=True)
            where += " AND session_id(f.path)=?"
            args.append(value)
        else:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='session_fields'").fetchone():
                raise BrowseError("Publish the metadata index before using session filters")
            predicate = "session_key(f.path) IN (SELECT owner FROM session_fields WHERE field=? AND value=?)"
            condition = ("reasoning_effort" if field == "effort" else field, value)
            args.extend(condition)
            if req.get("history"):
                if not revisions:
                    raise BrowseError("Publish revision metadata before filtering history")
                predicate = f"""((EXISTS (SELECT 1 FROM search_files h WHERE h.path=f.path AND h.hash=f.hash)
                                   AND {predicate})
                              OR (EXISTS (SELECT 1 FROM search_versions v WHERE v.path=f.path AND v.hash=f.hash)
                                  AND EXISTS (SELECT 1 FROM revision_fields r WHERE r.path=f.path AND r.pin=f.hash
                                              AND r.field=? AND r.value=?)))"""
                args.extend(condition)
            where += " AND " + predicate
    return where


def date_coverage(db, sql, args, day, provider):
    """Count matching pins before date bounds, once per revision even for turn hits."""
    extra = []
    if provider is not None:
        if not isinstance(provider, str) or not provider or "/" in provider:
            raise BrowseError("Use one provider folder name.")
        db.create_function("provider_of", 1, provider_of, deterministic=True)
        sql += " AND provider_of(f.path)=?"
        extra.append(provider)
    total, dated = db.execute(f"""SELECT count(*),count({day}) FROM (
        SELECT DISTINCT path,pin AS hash FROM ({sql})
    ) f""", [*args, *extra]).fetchone()
    return dict(matching_revisions=total, undated_revisions=total - dated)


def provider_of(member):
    parts = member.split("/", 3)
    return parts[2] if len(parts) == 4 else "unknown"


def turn_matches(db, req, query, args, where):
    """Bind all turn predicates and text to the same indexed response item."""
    if req.get("history") or not db.execute("SELECT 1 FROM sqlite_master WHERE name='turn_terms'").fetchone():
        raise BrowseError("Turn filters require a current rollout event index")
    extra = []
    tests = []
    for field, column in (("turn_id", "turn_id"), ("turn_model", "model"), ("turn_effort", "effort")):
        value = req.get(field)
        if value is not None:
            if not isinstance(value, str) or not 0 < len(value) <= 256 or "\x00" in value:
                raise BrowseError("Invalid turn filter")
            tests.append(f"e.{column}=?")
            extra.append(value)
    if query != "mime:*":
        # Do not pass arbitrary Recoll syntax to a different query language.
        words = re.findall(r'"[^"]+"|[^\s"]+', query)
        if (not words or "".join("".join(words).split()) != "".join(query.split())
                or words[0] == "AND" or words[-1] == "AND" or "AND AND" in " ".join(words)
                or any(w in ("OR", "NOT", "NEAR") or ":" in w or "*" in w for w in words)):
            raise BrowseError("Turn search accepts words, quoted phrases and AND")
        terms = [w.strip('"') for w in words if w != "AND"]
        if not all(re.search(r"\w", w) for w in terms):
            raise BrowseError("Empty turn search term")
        tests.append("e.id IN (SELECT rowid FROM turn_terms WHERE turn_terms MATCH ?)")
        extra.append(" AND ".join('"' + w + '"' for w in terms))
    args.extend(extra)
    # Some native messages precede their context record. Only use a unique
    # setting for that turn in this stream, never a thread-level default.
    return f"""WITH settings AS (
                SELECT DISTINCT r.stream,t.turn_id,t.model,t.effort
                FROM turn_settings t JOIN turn_ranges r USING(source)
                JOIN search_files current ON current.path=r.source AND current.hash=r.pin
            ), unambiguous AS (
                SELECT stream,turn_id,min(model) AS model,min(effort) AS effort FROM settings
                GROUP BY stream,turn_id HAVING count(*)=1
            ), resolved AS (
                SELECT a.id,a.source,r.pin,a.offset,a.turn_id,coalesce(a.model,u.model) AS model,
                       coalesce(a.effort,u.effort) AS effort
                FROM turn_events a JOIN turn_ranges r USING(source)
                LEFT JOIN unambiguous u ON u.stream=r.stream AND u.turn_id=a.turn_id
                  AND (a.model IS NULL OR a.model=u.model) AND (a.effort IS NULL OR a.effort=u.effort)
            )
            SELECT f.path, f.hash AS pin, f.bytes, 'file' AS kind,
            substr(f.path,{len(args[0]) + 1}) AS name, e.turn_id, e.offset AS turn_offset,
            e.model AS turn_model, e.effort AS turn_effort
            FROM resolved e JOIN search_files f ON f.path=e.source AND f.hash=e.pin
            WHERE {where} AND {" AND ".join(tests)}"""


def indexed(req, database, reader, confdir=None):
    path = absolute(req.get("path", "/"))
    with closing(
        sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM publications LIMIT 1").fetchone():
            raise BrowseError(
                "The archive search index has no verified publications yet."
            )
        if req["op"] == "collection-preview":
            pin = req.get("pin", "")
            if pin and not HEX.fullmatch(pin):
                raise BrowseError("Invalid file version.")
            row = db.execute(
                """SELECT f.member,f.snapshot,f.hash FROM files f
                JOIN publications p USING(snapshot) WHERE path=? AND (?='' OR hash=?)
                ORDER BY stamp DESC,snapshot DESC LIMIT 1""",
                (path, pin, pin),
            ).fetchone()
            if not row:
                raise BrowseError("This file version is unavailable.")
            from prompt_history import location
            projection = location(row["member"])
            return reader(
                {
                    "op": "preview",
                    "repo": REPO,
                    "snapshot": row["snapshot"],
                    "path": projection["path"] if projection else row["member"],
                    **({"prompt": dict(projection, pin=row["hash"])} if projection else {}),
                    "chunk": req.get("chunk", 0),
                }
            )
        prefix = path.rstrip("/") + "/"
        offset = req.get("offset", 0)
        if type(offset) is not int or not 0 <= offset < 2**60:
            raise BrowseError("Invalid page.")
        # Paths use SQLite's BINARY order. The byte after "/" is "0",
        # so this half-open interval contains exactly the descendants.
        # Both current and historical tables can seek by their path keys.
        args = [prefix, prefix[:-1] + "0"]
        dates = []
        where = "f.path>=? AND f.path<?"
        if req["op"] == "collection-search":
            query = req.get("query")
            if not isinstance(query, str) or not 2 <= len(query.strip()) <= 256:
                raise BrowseError("Enter between 2 and 256 characters of text.")
            if not confdir:
                raise BrowseError("The archive search index is not configured.")
            # Recoll yields hits in relevance order. Preserve the first occurrence
            # of each indexed location even if the query also hits a subdocument.
            with index_lock(confdir):
                db.execute("BEGIN")
                db.create_function("session_key", 1, session_key, deterministic=True)
                prefix_args = len(args)
                where = restrict_sessions(db, req, where, args, deferred_dates=dates)
                turns = any(req.get(k) is not None for k in ("turn_id", "turn_model", "turn_effort"))
                metadata_only = query == "mime:*" and (dates or len(args) > prefix_args or req.get("conversations")
                                                       or req.get("provider") is not None)
                if turns:
                    sql = turn_matches(db, req, query, args, where)
                    order = "f.path, e.offset"
                elif metadata_only:
                    # Metadata predicates apply to the published catalog. Keep
                    # unfiltered inventory checks on the physical posting path.
                    source = "search_files"
                    if req.get("history"):
                        if req["history"] is not True or not db.execute(
                                "SELECT 1 FROM sqlite_master WHERE name='search_versions'").fetchone():
                            raise BrowseError("Historical index unavailable")
                        source = "(SELECT * FROM search_files UNION ALL SELECT * FROM search_versions)"
                    sql = f"""SELECT f.path, f.hash AS pin, f.bytes, 'file' AS kind,
                        substr(f.path,{len(prefix) + 1}) AS name FROM {source} f WHERE {where}"""
                    order = "f.path, f.hash"
                else:
                    db.execute("CREATE TEMP TABLE matches(ordinal INTEGER PRIMARY KEY, local TEXT UNIQUE)")
                    keys = segments(db)
                    db.executemany("INSERT OR IGNORE INTO matches(local) VALUES(?)", search_paths(confdir, query, keys))
                    db.execute("CREATE TEMP TABLE session_matches(path TEXT PRIMARY KEY)")
                    if not req.get("history"):
                        conjunction(db, confdir, query, keys, prefix)
            if not turns and not metadata_only:
                sql = f"""WITH ranked AS (
                    SELECT f.path, matches.ordinal FROM matches JOIN search_files f USING(local)
                    UNION ALL SELECT path, 9223372036854775807 FROM session_matches
                ) SELECT f.path, f.hash AS pin, f.bytes, 'file' AS kind,
                    substr(f.path,{len(prefix) + 1}) AS name FROM ranked JOIN search_files f USING(path) WHERE {where}"""
                if req.get("history"):
                    if req["history"] is not True or not db.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='search_versions'").fetchone():
                        raise BrowseError("Historical index unavailable")
                    # Preserve file-level conjunctions for each old revision. Never
                    # combine a deleted word with text from a different revision.
                    sql = f"""SELECT f.path, f.hash AS pin, f.bytes, 'file' AS kind,
                        substr(f.path,{len(prefix) + 1}) AS name FROM (
                            SELECT * FROM search_files UNION ALL SELECT * FROM search_versions
                        ) f JOIN matches ranked USING(local) WHERE {where}"""
                # A match-all inventory has no relevance ranking. Recoll's
                # tie order follows segment layout and changes on a rebuild.
                # Still require each physical posting before paging by pin.
                order = "f.path, f.hash" if query == "mime:*" else "ranked.ordinal, f.path, f.hash"
        elif req["op"] == "collection-list":
            sql = f"""WITH descendants AS (SELECT substr(f.path,{len(prefix) + 1}) AS tail,f.bytes,p.stamp,
                f.snapshot FROM files f JOIN publications p USING(snapshot) WHERE {where}),
                items AS (SELECT CASE WHEN instr(tail,'/') THEN substr(tail,1,instr(tail,'/')-1) ELSE tail END AS name,
                CASE WHEN instr(tail,'/') THEN 'dir' ELSE 'file' END AS kind,bytes,stamp,snapshot FROM descendants)
                SELECT name, ?||name AS path,kind, CASE WHEN kind='file' THEN bytes END AS bytes FROM
                (SELECT *,row_number() OVER(PARTITION BY name,kind ORDER BY stamp DESC,snapshot DESC) AS n FROM items) WHERE n=1"""
            args.append(prefix)
            order = "kind, name COLLATE NOCASE, name"
        else:
            raise BrowseError("Unknown index operation.")
        with db:
            if not db.in_transaction:
                db.execute("BEGIN")
            metadata = {}
            coverage = None
            if dates:
                if req.get("include_providers") or req.get("include_sessions") or req.get("conversations") is True:
                    coverage = date_coverage(db, sql, args, dates[0][0], req.get("provider"))
                for day, op, value in dates:
                    sql += f" AND {day}{op}?"
                    args.append(value)
            if req["op"] == "collection-search" and req.get("conversations") is True:
                result = grouped_hits(db, req, sql, order, args, offset)
                if coverage:
                    result["limitations"]["before_date_filter"] = coverage
                return result
            if req["op"] == "collection-search" and (req.get("include_providers") or req.get("provider") is not None):
                # Count paths across machines before narrowing or paging.
                db.create_function("provider_of", 1, provider_of, deterministic=True)
                counts = dict(db.execute(
                    f"SELECT provider_of(path), count(*) FROM ({sql}) GROUP BY 1 ORDER BY 2 DESC, 1", args
                ))
                metadata["providers"] = counts
                provider = req.get("provider")
                if provider is not None:
                    if not isinstance(provider, str) or not provider or "/" in provider:
                        raise BrowseError("Use one provider folder name.")
                    sql += " AND provider_of(f.path)=?"
                    args.append(provider)
                    metadata["provider"] = provider
                    total = counts.get(provider, 0)
                else:
                    total = sum(counts.values())
            else:
                total = db.execute("SELECT count(*) FROM (" + sql + ")", args).fetchone()[0]
            rows = db.execute(
                sql + " ORDER BY " + order + " LIMIT ? OFFSET ?",
                [*args, PAGE, offset],
            )
            entries = [dict(row) for row in rows]
            if req["op"] == "collection-search" and (req.get("include_providers") or req.get("include_sessions")):
                describe_sessions(db, entries)
                limits = limitations(db)
                if coverage:
                    limits["before_date_filter"] = coverage
                if limits:
                    metadata["limitations"] = limits
            return {**metadata, "entries": entries, "total": total}


if __name__ == "__main__":
    directory, term, keys = json.load(sys.stdin)
    for path, in _search(Path(directory), term, keys):
        print(json.dumps(path))
