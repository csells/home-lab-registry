"""Read-only Drive receipt inventory. Never export document names or content.

The private output compares whole-file digests. It cannot certify object
availability, reconstruct a missing revision from a prefix or prove erasure.
"""
import argparse
from contextlib import closing
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys


PROVIDERS = {"bb", "codex", "goose", "claude-code", "pi", "pi-worker", "spork",
             "vscode-chat", "t3-code", "gemini", "copilot"}


def require(ok):
    if not ok:
        raise ValueError("Invalid recovery inventory")


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def pin(value):
    require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value))
    return value


def member_key(base, relative):
    name = PurePosixPath(relative)
    require(name.parts and not name.is_absolute() and ".." not in name.parts and str(name) == relative)
    return hashlib.sha256(str(base / name).encode()).hexdigest()


def decoded(raw, digest):
    require(hashlib.sha256(raw).hexdigest() == pin(digest))
    return json.loads(raw, object_pairs_hook=unique)


def verified_markers(snapshots, dump, repository):
    by_id = {pin(s["id"]): s for s in snapshots}
    require(len(by_id) == len(snapshots))
    markers = [s for s in snapshots if "/archive-verified.json" in s["paths"]
               or "archive-verified:" + repository in (s.get("tags") or ())]
    require(markers)
    seen = set()
    for entry in sorted(markers, key=lambda s: timestamp(s["time"]), reverse=True):
        require(entry["paths"] == ["/archive-verified.json"])
        marker = json.loads(dump(entry["id"], "/archive-verified.json", 16384), object_pairs_hook=unique)
        sid = pin(marker["snapshot"])
        require(sid != entry["id"] and sid in by_id)
        source = by_id[sid]
        stamp = timestamp(source["time"])
        require(stamp <= timestamp(entry["time"]))
        receipt = pin(marker["capture_sha256"])
        if marker.get("kind") == "hourly-originals":
            require(set(marker) == {"schema", "snapshot", "kind", "capture_sha256"} and marker["schema"] == 2)
            yield dict(kind="hourly-reference", snapshot=sid, stamp=stamp.isoformat(), receipt=receipt), source
            continue
        require(set(marker) == {"schema", "snapshot", "capture_sha256"} and marker["schema"] == 1)
        tags = entry["tags"]
        archive, = [tag.removeprefix("archive-verified:") for tag in tags if tag.startswith("archive-verified:")]
        require(re.fullmatch(r"[A-Za-z0-9_-]+", archive) and "archive-capture:" + sid in tags)
        if (sid, receipt) in seen:
            continue
        seen.add((sid, receipt))
        path, = source["paths"]
        root = PurePosixPath(path)
        require(root.is_absolute() and ".." not in root.parts and root.name == "current")
        if archive != repository:
            # A shared repository can contain a drill with its own archive
            # tag. Require its digest-bound capture to agree before skipping.
            other = decoded(dump(sid, str(root / "capture.json"), 8 << 20), receipt)
            require(other["schema"] == 1 and other["archive"] == archive)
            continue
        yield dict(kind="daily", snapshot=sid, stamp=stamp.isoformat(), receipt=receipt), source


def verified_captures(snapshots, dump, repository):
    for record, source in verified_markers(snapshots, dump, repository):
        sid, receipt = record["snapshot"], record["receipt"]
        if record["kind"] == "hourly-reference":
            cut = decoded(dump(sid, "/hourly/capture.json", 8 << 20), receipt)
            require(cut["version"] == 2 and set(cut) == {"version", "anchor", "metadata", "ordered", "ref"})
            yield record, None
            continue
        root = PurePosixPath(source["paths"][0])
        cap = decoded(dump(sid, str(root / "capture.json"), 8 << 20), receipt)
        require(cap["schema"] == 1 and cap["archive"] == repository and cap["sources"])
        yield dict(record, sources=len(cap["sources"]), catalog=bool(cap.get("session_catalog_sha256"))), (root, cap)


def manifests(sid, root, cap, dump):
    for name, descriptor in cap["sources"].items():
        require(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,239}", name))
        raw = dump(sid, str(root / name / "manifest.json"), 192 << 20)
        yield root / name, descriptor["kind"], decoded(raw, descriptor["sha256"])
        del raw


def receipts(snapshots, dump, repository, *, provenance=False):
    for record, daily in verified_captures(snapshots, dump, repository):
        if daily is None:
            yield record
            continue
        files, referenced, members = {}, set(), {}
        for base, kind, manifest in manifests(record["snapshot"], *daily, dump):
            # revisions, member_pins and event ledgers may refer to files in
            # older snapshots. Only count bytes declared in this increment.
            for item in manifest["files"]:
                digest, size = pin(item["sha256"]), item["bytes"]
                require(type(size) is int and size >= 0 and files.setdefault(digest, size) == size)
                if provenance:
                    key = member_key(base, item["path"])
                    require(key not in members)
                    members[key] = digest
            if provenance:
                if kind == "bb":
                    for pins in manifest.get("member_pins", {}).values():
                        referenced.update(pin(p) for p in pins.values())
                else:
                    referenced.update(pin(p) for p in manifest.get("revisions", {}).values())
            del manifest
        if provenance:
            record.update(members=members, referenced=sorted(referenced - files.keys()))
        yield dict(record, files=files)


def repository_reader():
    from archive_index import REPO
    from browse import CONFIG, complete, restic

    repo, = [r for r in json.loads(CONFIG.read_bytes())["repos"] if r["id"] == REPO]
    require(repo["uri"].startswith("rclone:"))

    def dump(sid, name, bound):
        with restic(repo, "dump", sid, "--", name) as proc:
            data = proc.stdout.read(bound + 1)
            require(len(data) <= bound)
            complete(proc)
            return data

    def listing():
        with restic(repo, "snapshots", "--json") as proc:
            items = json.load(proc.stdout, object_pairs_hook=unique)
            complete(proc)
            return items

    return REPO, listing, dump


def controller(*, provenance=False):
    require(not sys.stdout.isatty())
    REPO, listing, dump = repository_reader()
    snapshots = listing()
    count = 0
    for row in receipts(snapshots, dump, REPO, provenance=provenance):
        print(json.dumps(row, separators=(",", ":")), flush=True)
        count += 1
    ids = sorted(s["id"] for s in snapshots)
    require(ids == sorted(s["id"] for s in listing()))
    end = dict(kind="complete", records=count, snapshots=len(snapshots))
    if provenance:
        end["all_ids"] = ids
    print(json.dumps(end))


def timestamp(stamp):
    time = datetime.fromisoformat(stamp)
    require(time.utcoffset() is not None)
    return time


def locator_evidence(db):
    """Private digest-only references for reconciling imported baseline snapshots."""
    import prompt_history
    rows = []
    for path, digest, size, sid, member in db.execute("""
            SELECT f.path, f.hash, f.bytes, f.snapshot, o.original
            FROM files f LEFT JOIN origins o USING(snapshot,member)
            ORDER BY f.snapshot,f.path"""):
        original = prompt_history.location(member) if member else None
        name = original["path"] if original else member
        role = ("aggregate" if original else "attachment" if "/attachments/" in path
                else "stream" if path.endswith((".jsonl", "/events.json"))
                else "transcript" if path.endswith(".md") else "other")
        rows.append([pin(digest), size, pin(sid), role, hashlib.sha256(path.encode()).hexdigest(),
                     hashlib.sha256(name.encode()).hexdigest() if name else None,
                     pin(original["source_pin"]) if original else None])
    return rows


def reader(work, library, *, provenance=False):
    """Measure the published order without retaining paths or source records."""
    with (work / "locations.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        for name in ("fleet-pending", "pending", "drive-pending.json", "thread-purge.pending"):
            require(not os.path.lexists(work / name))
        head = json.loads((work / "drive-index.json").read_bytes())
        require(head["maintenance"]["state"] in ("idle", "completed"))
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", timeout=0, uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            pubs = {sid: (stamp, digest) for sid, stamp, digest in
                    db.execute("SELECT snapshot,stamp,manifest FROM publications")}
            require(pubs[head["snapshot"]][0] == head["stamp"])
            count = db.execute("SELECT count(*) FROM files").fetchone()[0]
            expected = {}
            for digest, size in db.execute("SELECT DISTINCT hash,bytes FROM files"):
                require(expected.setdefault(digest, size) == size)
            exclusions = db.execute("SELECT count(*) FROM thread_exclusions").fetchone()[0]
            direct = pubs.keys() - {r[0] for r in db.execute("SELECT DISTINCT snapshot FROM origins")}
            checkpoints = {r[0] for r in db.execute("SELECT receipt FROM fleet_sources WHERE manifest IS NOT NULL")}
            history = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fleet_history'").fetchone())
            references = locator_evidence(db) if provenance else None
        # Keep the open descriptor, not the writer lock, while parsing this
        # immutable publication. A concurrent rotation cannot mix generations.
        stream = (library / "current" / "manifest.jsonl").open("rb")
    objects, latest, seen, paths, providers = {}, set(), set(), set(), {}
    previous = None
    with stream:
        for index, line in enumerate(stream, 1):
            row = json.loads(line, object_pairs_hook=unique)
            name, sid, digest = row["path"], row["snapshot"], pin(row["hash"])
            require(pubs[sid] == (row["stamp"], row["manifest_sha256"]))
            require(expected[digest] == row["bytes"])
            provider = name.split("/", 3)[2]
            providers.setdefault(provider if provider in PROVIDERS else "other", set()).add(digest)
            seen.add(sid)
            stamp = row["stamp"]
            if name not in paths:
                latest.add(digest)
                paths.add(name)
            else:
                require(previous[0] == name and previous[1] >= stamp)
            previous = name, stamp
            time = timestamp(stamp)
            objects[digest] = min(time, objects.get(digest, time))
        require(objects and index == count and objects.keys() == expected.keys() and seen == pubs.keys())
    return dict(stamp=head["stamp"], observations=count, publications=len(pubs), paths=len(paths),
                references=references, anchors={s: pin(p[1]) for s, p in pubs.items()} if provenance else None,
                exclusions=exclusions, direct_publications=len(direct), history_table=history,
                direct_with_current_checkpoint=len(direct & checkpoints),
                providers={p: sorted(keys) for p, keys in providers.items()},
                objects={k: [expected[k], v.isoformat(), k in latest] for k, v in objects.items()})


def compare(archive, stream):
    """A content match is weaker than a retrievable file or a restorable archive."""
    daily, hourly, files, complete = set(), set(), {}, None
    cutoff = None
    catalogs = 0
    for line in stream:
        require(complete is None)
        record = json.loads(line, object_pairs_hook=unique)
        if record["kind"] == "complete":
            complete = record
            continue
        sid = pin(record["snapshot"])
        pin(record["receipt"])
        require(sid not in daily and sid not in hourly)
        when = timestamp(record["stamp"])
        if record["kind"] == "hourly-reference":
            hourly.add(sid)
            continue
        require(record["kind"] == "daily" and record["sources"] > 0)
        daily.add(sid)
        catalogs += int(record["catalog"])
        cutoff = max(when, cutoff or when)
        for digest, size in record["files"].items():
            require(type(size) is int and size >= 0 and files.setdefault(pin(digest), size) == size)
    require(complete and complete["records"] == len(daily) + len(hourly) > 0)
    objects = archive["objects"]
    require(objects)
    observed = timestamp(archive["stamp"])
    missing, current, newer = set(), set(), set()
    for digest, (size, first, latest) in objects.items():
        pin(digest)
        require(type(size) is int and size >= 0 and type(latest) is bool)
        first_seen = timestamp(first)
        require(first_seen <= observed)
        if latest:
            current.add(digest)
        if digest in files:
            require(files[digest] == size)
        else:
            missing.add(digest)
            if cutoff and first_seen > cutoff:
                newer.add(digest)

    def totals(group):
        return dict(objects=len(group), bytes=sum(objects[k][0] for k in group))

    # Shared bytes can belong to multiple providers. Only the global total
    # deduplicates across them. Never print labels originating in arbitrary paths.
    groups = {p: set(keys) for p, keys in archive["providers"].items()}
    require(groups.keys() <= PROVIDERS | {"other"} and set().union(*groups.values()) == objects.keys())
    breakdown = {p: dict(objects=len(keys), unmatched=len(keys & missing),
                         unmatched_latest=len(keys & missing & current))
                 for p, keys in groups.items()}
    return dict(comparison="daily-file-manifests-only", snapshots=complete["snapshots"],
                by_provider=breakdown,
                daily=len(daily), hourly_references=len(hourly), daily_catalogs=catalogs,
                last_daily=cutoff.isoformat() if cutoff else None, reader=archive["stamp"],
                observations=archive["observations"], publications=archive["publications"],
                direct_publications=archive["direct_publications"], history_table=archive["history_table"],
                direct_with_current_checkpoint=archive["direct_with_current_checkpoint"],
                exclusions=archive["exclusions"], paths=archive["paths"],
                eligible=totals(objects), matched=totals(objects.keys() - missing),
                unmatched=totals(missing), unmatched_latest=totals(missing & current),
                unmatched_historical_only=totals(missing - current),
                unmatched_first_seen_after_daily=totals(newer), restore_verified=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("controller").add_argument("--provenance", action="store_true")
    source = commands.add_parser("reader")
    source.add_argument("work", type=Path)
    source.add_argument("library", type=Path)
    source.add_argument("--provenance", action="store_true")
    audit = commands.add_parser("compare")
    audit.add_argument("reader", type=Path)
    audit.add_argument("drive", type=Path)
    args = parser.parse_args()
    if args.mode == "controller":
        controller(provenance=args.provenance)
    elif args.mode == "reader":
        require(not sys.stdout.isatty())
        print(json.dumps(reader(args.work, args.library, provenance=args.provenance), separators=(",", ":")))
    else:
        with args.drive.open("rb") as stream:
            print(json.dumps(compare(json.loads(args.reader.read_bytes(), object_pairs_hook=unique), stream)))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("Drive inventory incomplete (" + type(exc).__name__ + ")")
