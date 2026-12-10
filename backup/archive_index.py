"""Resolve Recoll search hits to immutable members of the encrypted archive."""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from browse import PAGE, BrowseError, absolute

REPO = "agent-conversation-archive"
HEX = re.compile(r"[0-9a-f]{64}")


def register(database, snapshot, manifest, stamp, members, mounted_snapshot):
    """Store file locations and receipt metadata only. Recoll owns all text indexing."""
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
            CREATE INDEX IF NOT EXISTS by_local ON files(local);
            CREATE INDEX IF NOT EXISTS by_hash ON files(hash);
        """)
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT manifest FROM publications WHERE snapshot=?", (snapshot,)
        ).fetchone()
        if old:
            if old != (manifest,):
                raise ValueError("Conflicting immutable manifest")
            return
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
            existing = db.execute(
                "SELECT local FROM files WHERE hash=? LIMIT 1", (digest,)
            ).fetchone()
            indexed_path = existing[0] if existing else str(local)
            db.execute(
                "INSERT INTO files VALUES(?,?,?,?,?,?)",
                (path, digest, local.stat().st_size, snapshot, member, indexed_path),
            )
        db.execute(
            "INSERT INTO publications VALUES(?,?,?)", (snapshot, manifest, stamp)
        )


def search_paths(confdir, text):
    from recoll import recoll

    engine = recoll.connect(confdir=str(confdir))
    query = engine.query()
    query.execute(text)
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
            return reader(
                {
                    "op": "preview",
                    "repo": REPO,
                    "snapshot": row["snapshot"],
                    "path": row["member"],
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
            db.execute("CREATE TEMP TABLE matches(local TEXT PRIMARY KEY)")
            db.executemany(
                "INSERT OR IGNORE INTO matches VALUES(?)", search_paths(confdir, query)
            )
            sql = f"""SELECT DISTINCT f.path, f.hash AS pin, f.bytes, 'file' AS kind,
                substr(f.path,{len(prefix) + 1}) AS name FROM matches JOIN files f USING(local) WHERE {where}"""
        elif req["op"] == "collection-list":
            sql = f"""WITH descendants AS (SELECT substr(f.path,{len(prefix) + 1}) AS tail,f.bytes,p.stamp,
                f.snapshot FROM files f JOIN publications p USING(snapshot) WHERE {where}),
                items AS (SELECT CASE WHEN instr(tail,'/') THEN substr(tail,1,instr(tail,'/')-1) ELSE tail END AS name,
                CASE WHEN instr(tail,'/') THEN 'dir' ELSE 'file' END AS kind,bytes,stamp,snapshot FROM descendants)
                SELECT name, ?||name AS path,kind, CASE WHEN kind='file' THEN bytes END AS bytes FROM
                (SELECT *,row_number() OVER(PARTITION BY name,kind ORDER BY stamp DESC,snapshot DESC) AS n FROM items) WHERE n=1"""
            args.append(prefix)
        else:
            raise BrowseError("Unknown index operation.")
        with db:
            if not db.in_transaction:
                db.execute("BEGIN")
            total = db.execute("SELECT count(*) FROM (" + sql + ")", args).fetchone()[0]
            rows = db.execute(
                "SELECT * FROM ("
                + sql
                + ") ORDER BY kind,name COLLATE NOCASE,name"
                + (",pin" if req["op"] == "collection-search" else "")
                + " LIMIT ? OFFSET ?",
                [*args, PAGE, offset],
            )
            return {"entries": [dict(row) for row in rows], "total": total}
