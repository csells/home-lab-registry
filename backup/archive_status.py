"""Read the writer's pointers without exposing its private paths or source commands."""
import fcntl
import json
from pathlib import Path
import sqlite3
import sys
from contextlib import closing


def legacy_unknowns(head):
    """Counts without recoverable path identities need an explicit migration audit."""
    legacy = dict(head.get("legacy_unclassified", {}))
    for source, count in head.get("unclassified", {}).items():
        known = len(set(head.get("unknown_members", {}).get(source, [])))
        if count > known:
            legacy[source] = max(legacy.get(source, 0), count - known)
    return legacy


def session_status(db):
    """Report measured scope without exposing identities or inferring fleet completeness."""
    tables = {t for t, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "session_objects" not in tables:
        return None
    from archive_index import turn_coverage
    observations, sessions, unknown, unchecked = db.execute("""
        SELECT count(*), count(DISTINCT owner), count(*)-count(owner), count(*)-count(links)
        FROM session_objects""").fetchone()
    report = dict(observations=observations, sessions=sessions, unassigned=unknown,
                  uncached_evidence=unchecked, turns=None, events=None, turn_coverage=turn_coverage(db, tables))
    if "turn_events" in tables:
        report["turns"], report["events"] = db.execute(
            "SELECT count(DISTINCT turn_id),count(*) FROM turn_events").fetchone()
    if "turn_gaps" in tables:
        report["turn_gaps"] = dict(db.execute("SELECT reason,count(*) FROM turn_gaps GROUP BY reason"))
    if "session_media" in tables:
        report["supplemental_text"], report["non_text"] = db.execute(
            "SELECT count(*) FILTER (WHERE plain_text=1),count(*) FILTER (WHERE plain_text=0) FROM session_media"
        ).fetchone()
    return report


def status(work):
    def receipt(name):
        path = work / f"local-{name}.json"
        if not path.exists():
            return None
        data = json.loads(path.read_bytes())
        fields = ("stamp", "capture")
        if name == "capture":
            fields += ("unclassified", "sources")
        result = {k: data[k] for k in fields}
        if name == "index" and "maintenance" in data:
            result["maintenance"] = data["maintenance"]["state"]
        if name in ("backup", "verified-restore"):
            protected = db.execute("""
                SELECT p.stamp FROM publications p JOIN attestations a USING(snapshot)
                WHERE a.proof='local' AND p.snapshot=? AND a.manifest=p.snapshot
            """, (data["capture"],)).fetchone()
            if not protected:
                raise ValueError("Protection receipt references an unknown capture")
            result["capture_stamp"] = protected[0]
        return result

    with (work / "locations.lock").open("r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            busy = False
        except BlockingIOError:
            busy = True
        pending = any((work / name).exists() for name in ("pending", "drive-pending.json", "thread-purge.pending", "fleet-pending"))
        delivery = None
        path = work / "drive-index.json"
        if path.exists():
            head = json.loads(path.read_bytes())
            delivery = dict(snapshot=head["snapshot"], stamp=head["stamp"],
                            unclassified=head["unclassified"], legacy_unclassified=legacy_unknowns(head),
                            session_delivery=head.get("session_delivery"),
                            maintenance=head.get("maintenance", {}).get("state", "idle"))
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            captured = receipt("capture")
            indexed = receipt("index")
            return dict(session_index=session_status(db), indexed_files=db.execute("SELECT count(*) FROM search_files").fetchone()[0],
                        observations=db.execute("SELECT count(*) FROM files").fetchone()[0],
                        logical_paths=db.execute("SELECT count(distinct path) FROM files").fetchone()[0],
                        last_observed=dict(db.execute("""SELECT CASE WHEN EXISTS(
                        SELECT 1 FROM attestations a WHERE a.snapshot=p.snapshot AND a.proof='local')
                        THEN 'review_only' ELSE 'imported' END, max(stamp) FROM publications p GROUP BY 1""")),
                        writer_busy=busy, pending=pending, delivery=delivery, capture=captured, index=indexed,
                        index_matches_capture=None if captured is None else bool(
                            not busy and not pending and indexed and indexed["capture"] == captured["capture"]),
                        backup=receipt("backup"), verified_restore=receipt("verified-restore"))


def mark_dashboard(work, result):
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        seeded = db.execute("SELECT 1 FROM sqlite_master WHERE name='origins'").fetchone()
        order = ("coalesce((SELECT original FROM origins o WHERE o.snapshot=f.snapshot "
                 "AND o.member=f.member),f.member)" if seeded else "f.member")
        for hit in result["entries"]:
            # Match local_archive.populate. A new capture can advance the
            # file tree before its index is published.
            path, pin = hit["path"], hit["pin"]
            current, = db.execute(f"""SELECT f.hash FROM files f JOIN publications p USING(snapshot)
                WHERE f.path=? ORDER BY p.stamp DESC,f.snapshot DESC,{order} LIMIT 1""", (path,)).fetchone()
            hit["file"] = ("agent-sessions" if current == pin else "history/" + pin) + path
            hit["dashboard"] = bool(db.execute("""SELECT 1 FROM files f WHERE path=? AND hash=?
                AND NOT EXISTS(SELECT 1 FROM attestations a WHERE a.snapshot=f.snapshot AND a.proof='local')
                LIMIT 1""", (path, pin)).fetchone())


if __name__ == "__main__":
    work = Path(json.loads(Path(sys.argv[1]).read_bytes())["work"])
    if sys.argv[2:] == ["search"]:
        result = json.load(sys.stdin)
        mark_dashboard(work, result)
    else:
        result = status(work)
    print(json.dumps(result))
