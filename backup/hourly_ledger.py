"""Independent hourly controller record for use over a private operator channel.

Store only repository identities, policy and receipt digests. The operator
creates a separate ledger for a new pair. Missing storage, stale writers and
a changed policy require reconciliation. Never bootstrap from a listing.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile

from hourly_inventory import advance_chain, canonical, pin, require, start_chain, unique


def private(path):
    parent = path.parent
    require(path.is_absolute() and parent.resolve(strict=True) == parent)
    info = parent.stat()
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)


def connect(path, *, read=False):
    private(path)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    db = sqlite3.connect(path.as_uri() + ("?mode=ro" if read else "?mode=rw"),
                         timeout=0, uri=True, isolation_level=None)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    if not read:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA fullfsync=ON")
    return db


def initialize(path, policy):
    private(path)
    pin(policy)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    with closing(connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE authority(singleton INTEGER PRIMARY KEY CHECK(singleton=1),policy TEXT NOT NULL)")
        db.execute("INSERT INTO authority VALUES(1,?)", (policy,))
        db.execute("""CREATE TABLE receipts(
            generation INTEGER PRIMARY KEY, payload TEXT NOT NULL, witness TEXT NOT NULL,
            previous TEXT NOT NULL UNIQUE, snapshot TEXT NOT NULL UNIQUE, marker TEXT NOT NULL UNIQUE,
            receipt TEXT NOT NULL UNIQUE, chain TEXT NOT NULL UNIQUE)""")
        db.commit()
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify(db, policy):
    require(db.execute("SELECT policy FROM authority").fetchall() == [(pin(policy),)])
    last = None
    for seq, row in enumerate(db.execute("SELECT * FROM receipts ORDER BY generation"), 1):
        generation, payload, witness, prior, snapshot, marker, receipt, chain = row
        require(generation == seq and snapshot != marker)
        if last is None:
            require(prior == start_chain(payload, witness, policy))
        else:
            require(row[1:3] == last[1:3] and prior == last[-1])
        require(advance_chain(prior, snapshot, marker, receipt) == chain)
        last = row
    return last


def _pending(db):
    # A pre-upgrade ledger can be read without modifying it.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending'").fetchone():
        return None
    rows = db.execute("SELECT payload,witness,previous,snapshot,marker,receipt,chain FROM pending").fetchall()
    require(len(rows) <= 1)
    return rows[0] if rows else None


def prepare(path, authority, previous, snapshot, marker, receipt):
    """Pin a verified payload and its marker before the final repository checks."""
    return _advance(path, authority, previous, snapshot, marker, receipt, prepare_only=True)


def commit(path, authority, previous, snapshot, marker, receipt):
    """Commit only a prepared pair. A lost response may replay only the exact head."""
    return _advance(path, authority, previous, snapshot, marker, receipt, prepare_only=False)


def _advance(path, authority, previous, snapshot, marker, receipt, *, prepare_only):
    payload, witness, policy = authority
    initial = start_chain(payload, witness, policy)
    require(snapshot != marker)
    chain = advance_chain(previous, snapshot, marker, receipt)
    record = (payload, witness, previous, snapshot, marker, receipt, chain)
    with closing(connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        last = verify(db, policy)
        pending = _pending(db)
        if last is not None and last[1:] == record:
            require(pending is None)
            db.rollback()
            return chain
        require(previous == (last[-1] if last else initial))
        if last:
            require(record[:2] == last[1:3])
        if prepare_only:
            if pending is not None:
                require(pending == record)
                db.rollback()
                return chain
            require(not db.execute("""SELECT 1 FROM receipts WHERE snapshot IN (?,?)
                                    OR marker IN (?,?) OR receipt=?""",
                                   (snapshot, marker, snapshot, marker, receipt)).fetchone())
            db.execute("""CREATE TABLE IF NOT EXISTS pending(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), payload TEXT NOT NULL, witness TEXT NOT NULL,
                previous TEXT NOT NULL, snapshot TEXT NOT NULL, marker TEXT NOT NULL,
                receipt TEXT NOT NULL, chain TEXT NOT NULL)""")
            db.execute("INSERT INTO pending VALUES(1,?,?,?,?,?,?,?)", record)
        else:
            require(pending == record)
            db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?,?,?)", ((last[0] if last else 0) + 1, *record))
            db.execute("DELETE FROM pending WHERE singleton=1")
        db.commit()
    return chain


def resolution(path, authority, previous, expected):
    """Read a pending pair or the exact acknowledged head after a lost reply."""
    return _resolve(path, authority, previous, expected, allow_new=False)


def scheduled_action(path, authority, previous, expected):
    """Classify one independently pinned request. Never retry on a read failure."""
    result = _resolve(path, authority, previous, expected, allow_new=True)
    if result is None:
        return "append"
    return "reconcile" if result[2] else "confirm"


def _resolve(path, authority, previous, expected, *, allow_new):
    payload, witness, policy = authority
    initial = start_chain(*authority)
    pin(previous)
    pin(expected)
    with closing(connect(path, read=True)) as db:
        db.execute("BEGIN")
        last = verify(db, policy)
        pending = _pending(db)
        require(last is None or last[1:3] == (payload, witness))
        pairs = db.execute("SELECT snapshot,marker,receipt FROM receipts ORDER BY generation").fetchall()
        if pending is not None:
            require(pending[:2] == (payload, witness) and pending[2] == (last[-1] if last else initial))
            require(pending[3] != pending[4] and advance_chain(*pending[2:6]) == pending[-1])
            pairs.append(pending[3:6])
            row = pending
        elif allow_new and previous == (last[-1] if last else initial):
            require(all(receipt != expected for _, _, receipt in pairs))
            return None
        else:
            require(last is not None)
            row = last[1:]
        require(row[2] == pin(previous) and row[5] == pin(expected))
        return pairs, row[-1], pending is not None


def _position(path, authority, *, allow_empty):
    payload, witness, policy = authority
    initial = start_chain(payload, witness, policy)
    with closing(connect(path, read=True)) as db:
        db.execute("BEGIN")
        last = verify(db, policy)
        require(_pending(db) is None)
        if allow_empty and last is None:
            return initial
        require(last is not None and last[1:3] == (payload, witness))
        return last[-1]


def head(path, authority):
    return _position(path, authority, allow_empty=False)


def export_receipts(path, authority, expected):
    """Portable digest triples only. Retain the trusted head separately."""
    payload, witness, policy = authority
    with closing(connect(path, read=True)) as db:
        db.execute("BEGIN")
        last = verify(db, policy)
        require(_pending(db) is None)
        require(last and last[1:3] == (payload, witness) and last[-1] == pin(expected))
        rows = list(db.execute("SELECT snapshot,marker,receipt FROM receipts ORDER BY generation"))
    require(head(path, authority) == expected)
    return canonical(dict(version=1, receipts=rows))


def receipt_rows(raw):
    """Decode the portable format. Caller must still verify independent pins."""
    require(isinstance(raw, bytes) and 0 < len(raw) <= 64 << 20)
    data = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(data, dict) and set(data) == {"version", "receipts"} and canonical(data) == raw)
    require(type(data["version"]) is int and data["version"] == 1)
    require(isinstance(data["receipts"], list) and data["receipts"])
    for row in data["receipts"]:
        require(isinstance(row, list) and len(row) == 3 and row[0] != row[1])
    return data["receipts"]


def restore_receipts(path, raw, authority, expected, current_policy, *, capture):
    """Rebuild from an independently pinned chain, never from a repository listing.

    The chain head, approved capture, repository identities and policy must
    come from trusted custody outside raw. Never replace an existing ledger.
    """
    private(path)
    payload, witness, policy = authority
    require(current_policy() == pin(policy))
    prior = start_chain(payload, witness, policy)
    rows = receipt_rows(raw)
    # A correctly pinned earlier history can still predate the approved cut.
    require(rows[-1][2] == pin(capture))
    with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
        candidate = Path(scratch) / "ledger"
        initialize(candidate, policy)
        with closing(connect(candidate)) as db:
            db.execute("BEGIN IMMEDIATE")
            for seq, (snapshot, marker, receipt) in enumerate(rows, 1):
                chain = advance_chain(prior, snapshot, marker, receipt)
                db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?,?,?)",
                           (seq, payload, witness, prior, snapshot, marker, receipt, chain))
                prior = chain
            require(prior == pin(expected) and verify(db, policy)[-1] == expected)
            db.commit()
        require(export_receipts(candidate, authority, expected) == raw and current_policy() == policy)
        os.link(candidate, path, follow_symlinks=False)
        candidate.unlink()
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    require(current_policy() == policy and head(path, authority) == expected)


def exchange(path, request):
    op, *values = request
    if op == "prepare" and len(values) == 7:
        return prepare(path, values[:3], *values[3:])
    if op == "commit" and len(values) == 7:
        return commit(path, values[:3], *values[3:])
    if op == "head" and len(values) == 3:
        return head(path, values)
    if op == "basis" and len(values) == 3:
        return _position(path, values, allow_empty=True)
    raise ValueError("invalid-ledger-request")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        path = Path(sys.argv[1])
        message = json.loads(sys.stdin.buffer.read(1025), object_pairs_hook=unique)
        require(isinstance(message, list) and all(isinstance(v, str) for v in message))
        if sys.argv[2:] == ["init"]:
            policy, = message
            initialize(path, policy)
        else:
            require(len(sys.argv) == 2)
            # Send only over the private reply descriptor. No access data.
            print(exchange(path, message))
    except Exception:
        raise SystemExit("hourly ledger unavailable or mismatched") from None
