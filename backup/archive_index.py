"""Resolve Recoll search hits to immutable members of the encrypted archive."""

import fcntl
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from browse import PAGE, BrowseError, absolute

REPO = "agent-conversation-archive"
FOLDED = ".folded-segments"
HEX = re.compile(r"[0-9a-f]{64}")


def register(database, snapshot, manifest, stamp, members, mounted_snapshot, indexed_locations=None, proof="legacy"):
    """Store file locations and receipt metadata only. Recoll owns all text indexing."""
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
        args = [prefix, prefix]
        where = "substr(f.path,1,length(?))=?"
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
                db.execute("CREATE TEMP TABLE matches(ordinal INTEGER PRIMARY KEY, local TEXT UNIQUE)")
                db.executemany(
                    "INSERT OR IGNORE INTO matches(local) VALUES(?)", search_paths(confdir, query, segments(db))
                )
            # search_files has one row per path. Shared content may have several
            # paths at the same rank, so break only those ties by path.
            sql = f"""SELECT f.path, f.hash AS pin, f.bytes, 'file' AS kind,
                substr(f.path,{len(prefix) + 1}) AS name FROM matches JOIN search_files f USING(local) WHERE {where}"""
            order = "matches.ordinal, f.path"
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
            if req["op"] == "collection-search" and (req.get("include_providers") or req.get("provider") is not None):
                # Count paths across machines before narrowing or paging.
                def provider_of(member):
                    parts = member.split("/", 3)
                    return parts[2] if len(parts) == 4 else "unknown"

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
            return {**metadata, "entries": [dict(row) for row in rows], "total": total}
