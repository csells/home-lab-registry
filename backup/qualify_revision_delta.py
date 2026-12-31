"""Exercise a real incremental publication and retry in a private diagnostic index.

Use only an admitted catalog and its policy-guarded member reader. Project
the last publications and their displaced heads, keeping companion metadata.
No verification marker, receiver checkpoint or persistent index is produced.
"""
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile

import archive_index
import hourly_cut
from hourly_recovery import canonical, check, pin
import latest_search
from prepare_session_archive import verify_exclusions
from qualify_published_sample import search
from qualify_revision_backfill import prefixes
import revision_fields
import searchable_text
import turn_index


def pair(row):
    return row["path"], row["hash"]


def selection(rows):
    heads = set(map(pair, latest_search.search_members(rows)))
    retained = {pair(r) for r in rows if latest_search.searchable(r)
                and (latest_search.exported(r) or "/codex-projection/" in r["member"])}
    return heads, retained - heads


def project(db, snapshots):
    rows = list(latest_search.observations(db))
    previous = [r for r in rows if r["snapshot"] not in snapshots]
    heads, prior = selection(previous)
    current, history = selection(rows)
    changed = {pair(r) for r in rows if r["snapshot"] in snapshots} | (heads ^ current)
    check(changed and changed <= current | history and heads | prior <= current | history,
          "need-additive-searchable-update")
    owners = {archive_index.session_key(p) for p, h in changed}
    visible = heads | current
    docs = {pair(r) for r in rows if pair(r) in visible and archive_index.session_key(r["path"]) in owners
            and revision_fields.document(r)}
    # Turn settings at the start of a Codex suffix can come from any
    # preceding range. Include both versions of the affected streams.
    streams = {m[1] for p, h in changed if (m := turn_index.RANGE.fullmatch(p))}
    ranges = {(p, h) for p, h in visible if (m := turn_index.RANGE.fullmatch(p)) and m[1] in streams}
    for provider in sorted({p.split("/")[2] for p, h in changed}):
        keep = {k for k in changed | docs | ranges if k[0].split("/")[2] == provider}
        before = heads & keep, prior & keep
        after = current & keep, history & keep
        scoped = [r for r in rows if pair(r) in keep]
        check(before[0] and after[0] and after[1] and selection(scoped) == after and
              selection([r for r in scoped if r["snapshot"] not in snapshots]) == before, "projection")
        yield provider, changed & keep, before, after


def append(source, out, observations, blocked):
    used = set()
    for path, h, n, sid, member, stamp, manifest, origin, owner, links in observations:
        used.add(sid)
        out.execute("INSERT INTO files VALUES(?,?,?,?,?,?)", (path, h, n, sid, member, ""))
        out.execute("INSERT INTO session_objects VALUES(?,?,?,?,?,?)", (path, member, h, sid, owner, links))
        if origin is not None:
            out.execute("INSERT INTO origins VALUES(?,?,?)", (sid, member, origin))
    for table in ("publications", "attestations"):
        out.executemany("INSERT INTO " + table + " VALUES(?,?,?)",
                        (r for r in source.execute("SELECT * FROM " + table) if r[0] in used))
    verify_exclusions(out, blocked)


def inventory(database, expected):
    with closing(sqlite3.connect(database)) as db:
        actual = tuple(set(db.execute("SELECT path,hash FROM " + table))
                       for table in ("search_files", "search_versions"))
        check(actual == expected, "wrong-revisions")
        return dict(db.execute("SELECT hash,local FROM search_files UNION SELECT hash,local FROM search_versions"))


def exercise(work, source, snapshots, before, after, guard):
    database = work / "locations.db"
    objects, mount, conf = work / "objects", work / "mount", work / "config"
    mount.mkdir(mode=0o700)
    shutil.copytree(Path(__file__).parent / "recoll", conf)
    settings = (conf / "recoll.conf").read_bytes().replace(b"${ARCHIVE_SNAPSHOT_MOUNT}", bytes(mount))
    searchable_text.configure(conf, settings + b"\nidxflushmb = 64\n")
    keep = after[0] | after[1]
    base, delta = [], []
    for row in source.execute(hourly_cut.ORDER):
        if (row[0], row[1]) in keep:
            (delta if row[3] in snapshots else base).append(tuple(row))
    blocked = {v for v, in source.execute("SELECT token FROM thread_exclusions")}
    guard()
    with closing(sqlite3.connect(database)) as out, out:
        hourly_cut.schema(out)
        out.executemany("INSERT INTO thread_exclusions VALUES(?)", ((v,) for v in blocked))
        out.execute("CREATE INDEX by_hash ON files(hash)")
        out.execute("CREATE INDEX by_local ON files(local)")
        out.execute("CREATE TABLE seed(checksum TEXT)")
        out.execute("INSERT INTO seed VALUES(?)", (hashlib.sha256(canonical(base)).hexdigest(),))
        append(source, out, base, blocked)

    def publish(segmented):
        guard()
        stats = latest_search.publish_latest(database, conf, mount, objects=objects, segmented=segmented, flush_mb=64)
        guard()
        return stats

    publish(False)
    old = inventory(database, before)
    with closing(sqlite3.connect(database)) as out, out:
        check(latest_search.observations_unchanged(out), "base-not-ready")
        out.execute("SAVEPOINT interrupted")
        append(source, out, delta, blocked)
        check(not latest_search.observations_unchanged(out), "missed-update")
        out.execute("ROLLBACK TO interrupted")
        out.execute("RELEASE interrupted")
        check(latest_search.observations_unchanged(out), "failed-rollback")
        append(source, out, delta, blocked)
    update = publish(True)
    locations = inventory(database, after)
    added = locations.keys() - old.keys()
    check(old.items() <= locations.items() and update["added_locations"] == len(added)
          and not update["repacked_locations"] and not update["purged_locations"], "unexpected-reindex")
    with closing(sqlite3.connect(database)) as db:
        stamps = dict(((p, h), stamp) for p, h, stamp in db.execute("SELECT path,pin,observed FROM revision_info"))
        expected = {}
        for path, h, _, _, _, stamp, *_ in base + delta:
            expected[path, h] = max(stamp, expected.get((path, h), stamp))
        check(stamps == expected, "stale-observation")
        check(latest_search.observations_unchanged(db), "update-not-ready")
        version = db.execute("PRAGMA data_version").fetchone()
        retry = publish(True)
        check(db.execute("PRAGMA data_version").fetchone() == version, "retry-wrote-catalog")
    check(not any(retry["mapping_changes"].values()) and not retry["added_locations"]
          and not retry["purged_locations"] and not retry["repacked_locations"]
          and inventory(database, after) == locations, "retry")
    return update


@contextmanager
def scratch():
    keys = ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME")
    saved = {k: os.environ.get(k) for k in keys}
    default = tempfile.tempdir
    with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
        try:
            os.environ.update(dict.fromkeys(keys, tmp))
            tempfile.tempdir = tmp
            yield Path(tmp)
        finally:
            tempfile.tempdir = default
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def text_search(work, after, guard):
    """Check current visibility separately. Never log content-derived terms."""
    heads, prior = after
    seen = set()

    def probe(term):
        guard()
        def hits(history):
            req = dict(op="collection-search", path="/", include_sessions=True, query=term, history=history)
            pairs = set()
            while True:
                guard()
                req["offset"] = len(pairs)
                result = archive_index.indexed(req, work / "locations.db", None, work / "config")
                pairs.update((e["path"], e["pin"]) for e in result["entries"])
                check(len(pairs) == req["offset"] + len(result["entries"]), "duplicate")
                if len(pairs) == result["total"]:
                    return pairs
                check(result["entries"], "missing-hit")
        found = hits(True)
        check(found <= heads | prior and hits(False) == found & heads, "history-leak")
        seen.update(found)

    common = ("message", "session", "model", "user", "type", "thread", "timestamp", "content", "id")
    for term in common:
        probe(term)
        if seen == heads | prior:
            return len(seen)

    # Some genuine records have none of the common schema words. Require
    # a hit on an actual word from their verified bytes, never the marker
    # added by the indexer. Keep the probe off argv and out of reports.
    for member in sorted((heads | prior) - seen):
        if member in seen:
            continue
        guard()
        with (work / "objects" / pin(member[1])).open("rb") as source:
            block = source.read(1 << 20)
        words = set(re.findall(rb"(?<!\S)[a-zA-Z]{5,24}(?!\S)", block.lower()))
        for word in sorted(words, key=lambda w: (-len(w), w))[:4]:
            probe('"' + word.decode("ascii") + '"')
            if member in seen:
                break
        check(member in seen, "unmatched-text")
    return len(seen)


def require_memory(db):
    check(not db.execute("PRAGMA database_list").fetchone()[2] and os.geteuid() != 0
          and not Path("/proc/swaps").read_text().splitlines()[1:], "memory-only")
    check(subprocess.check_output(["stat", "-f", "-c", "%T", "/dev/shm"]).strip() == b"tmpfs", "scratch")


def acquire(work, hashes, sizes, guard, fetch):
    check(shutil.disk_usage(work).free > sum(sizes[h] for h in hashes) + (512 << 20), "short-scratch")
    objects = work / "objects"
    objects.mkdir(mode=0o700)
    for h in sorted(hashes):
        guard()
        file = objects / pin(h)
        with closing(fetch(h, sizes[h])) as incoming:
            check(list(prefixes(incoming, file, h, [h], sizes, guard)) == [h], "member")
        file.chmod(0o440)


def reobserve(db, sizes, guard, fetch, progress):
    """A later observation of identical metadata must refresh the date without reindexing."""
    guard()
    require_memory(db)
    stamps = {}
    for r in latest_search.observations(db):
        if revision_fields.document(r) and latest_search.exported(r) and 0 < r["bytes"] <= 1 << 20:
            stamps.setdefault(pair(r), set()).add((r["stamp"], r["snapshot"]))
    choices = [(sizes[h], p, h) for (p, h), seen in stamps.items() if min(seen)[0] < max(seen)[0]]
    check(choices, "no-observed-repeat")
    _, p, h = min(choices)
    latest = max(stamps[p, h])[0]
    snapshots = {sid for stamp, sid in stamps[p, h] if stamp == latest}
    view = {(p, h)}, set()
    with scratch() as work:
        acquire(work, {h}, sizes, guard, fetch)
        update = exercise(work, db, snapshots, view, view, guard)
        check(update["added_locations"] == 0 and not any(update["mapping_changes"].values()), "unexpected-update")
        req = dict(op="collection-search", path="/", query="mime:*", include_sessions=True, history=True)
        result = archive_index.indexed(req, work / "locations.db", None, work / "config")
        check(result["total"] == 1 and result["entries"][0]["session"]["observed_at"] == latest,
              "stale-search")
    guard()
    progress(observations=len(stamps[p, h]), updated_dates=1, indexed=update["added_locations"])


def review(db, sizes, count, guard, fetch, progress, *, providers=None):
    guard()
    require_memory(db)
    check(type(count) is int and count > 0, "publication-count")
    snapshots = {sid for sid, in db.execute(
        "SELECT snapshot FROM publications ORDER BY stamp DESC,snapshot DESC LIMIT ?", (count,))}
    check(len(snapshots) == count, "missing-publications")
    completed = set()
    for provider, changed, before, after in project(db, snapshots):
        if providers is not None and provider not in providers:
            continue
        hashes = {h for p, h in after[0] | after[1]}
        total = sum(sizes[h] for h in hashes)
        progress(required=total, changed=len(changed))
        with scratch() as work:
            acquire(work, hashes, sizes, guard, fetch)
            progress(verified=len(hashes))
            update = exercise(work, db, snapshots, before, after, guard)
            progress(indexed=update["added_locations"])
            stats = search(work, guard)
            matches = text_search(work, after, guard)
            guard()
            progress(current=stats["current"], history=stats["historical"], added=update["added_locations"],
                     indexed_bytes=update["added_bytes"], displaced=len(before[0] - after[0]),
                     filters=stats["field_filters"], undated=stats["undated"], retry_changes=0, hits=matches)
        completed.add(provider)
    guard()
    check(completed and (providers is None or completed == providers), "incomplete")
