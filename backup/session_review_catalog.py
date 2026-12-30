"""Keep SQLite's WAL sidecars present without keeping a read transaction open."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import socket
import sqlite3
import sys
import time


@contextmanager
def keep_open(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        if db.execute("PRAGMA journal_mode").fetchone() != ("wal",):
            raise ValueError("Expected a WAL catalog")
        db.execute("SELECT 1 FROM publications LIMIT 1").fetchall()
        yield


def serve(database):
    identity = database.stat()
    with keep_open(database):
        endpoint = os.environ["NOTIFY_SOCKET"]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            notify.sendto(b"READY=1", "\0" + endpoint[1:] if endpoint.startswith("@") else endpoint)
        while True:
            time.sleep(5)
            if not os.path.samestat(identity, database.stat()):
                raise RuntimeError("Catalog replaced")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--unified"], ["--independent"]):
        raise ValueError("Invalid catalog mode")
    target = "standalone/archive" if sys.argv[1:] == ["--independent"] else "unified"
    serve(Path(__file__).resolve().parents[1] / target / "work/locations.db")
