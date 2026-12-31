"""Receive one incremental session export into a verified, purgeable seed."""
import argparse
from contextlib import closing, redirect_stdout, redirect_stderr
from datetime import datetime, UTC
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import traceback

import index_maintenance
import local_archive
import thread_purge
from collections import Counter
from exporters import fleet_wire, mac_conversations, purge_filter, session_members, session_tree, worker_journal
from exporters.session_files import coverage_marks, coverage_problems, inventory_stamp
from index_archive_receipts import component, file_digest
from latest_search import publish_latest, sync_directory
from local_capture import capture_scratch, cleanup_capture, collect_one
from receive_search_receipt import local_library, register_sources, reconcile, save, require_populated_index
from receive_search_receipt import require_legacy_catalog, require_legacy_writer


def now():
    return datetime.now(UTC).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def binding(config, name):
    profile = config["sources"][component(name)]
    kind = profile["kind"]
    if kind not in ("native", "bb") or not profile["scope"]:
        raise ValueError("Invalid session source")
    return dict(kind=kind, machine=component(profile["machine"]), scope=profile["scope"])


def checkpoint(database, name, profile):
    with closing(sqlite3.connect(database)) as db, db:
        require_legacy_catalog(db)
        db.execute("""CREATE TABLE IF NOT EXISTS fleet_sources(
                   source TEXT PRIMARY KEY, binding TEXT, receipt TEXT, stamp TEXT, manifest BLOB)""")
        row = db.execute("SELECT binding,manifest FROM fleet_sources WHERE source=?", (name,)).fetchone()
        if row and row[0] != digest(profile):
            raise ValueError("Source binding changed")
        return (row[1] if row else None), thread_purge.exclusions(db)


def sync_tree(folder):
    for directory, _, files in os.walk(folder, topdown=False):
        for leaf in files:
            with (Path(directory) / leaf).open("rb") as stream:
                os.fsync(stream.fileno())
        sync_directory(Path(directory))


def finish(work, library, config, *, checkpoint_stamp=None):
    require_legacy_writer(work)
    pending = work / "fleet-pending"
    cap = json.loads((pending / "receipt.json").read_bytes())
    name, = cap["sources"]
    profile = binding(config, name)
    if digest(profile) != cap["binding"]:
        raise ValueError("Restore the pending source binding")
    sid = digest(cap)
    database, mount = work / "locations.db", work / "mount"
    folder = mount / sid
    folder.mkdir(exist_ok=True)
    destination = folder / "sessions"
    # Keep a single, resumable copy until all pins have been reconciled.
    raw = pending / "sessions"
    if raw.exists():
        raw.rename(destination)
    inventory = {}
    gaps = register_sources(work, destination, Path("/sessions"), cap, sid, sid, cap["stamp"],
                            {name: profile}, {}, proof="local", inventory=inventory)
    if any(gaps.values()):
        raise ValueError("Incomplete session mapping")
    with redirect_stdout(io.StringIO()):
        result = local_archive.publish(library, database, mount, reuse=True, managed=True)
    links = local_archive.link_snapshot(library)
    destination.rename(raw)
    # Index only the immutable objects. No index entry may point into scratch.
    report = publish_latest(database, work / "config", mount, objects=library / "objects", segmented=True,
                            batch_bytes=config.get("segment_bytes", 1024**3),
                            flush_mb=config.get("segment_flush_mb", 96))
    reconcile(database, library, inventory)
    # publish_latest verified the combined Recoll view and the committed
    # mapping. Independently reopen the physical segments after the switch.
    require_populated_index(work, physical=True)
    head = json.loads((work / "drive-index.json").read_bytes())
    head.update(snapshot=sid, stamp=cap["stamp"], publication=report, maintenance=dict(state="idle"))
    save(work / "drive-index.json", head)
    data = (raw / name / "manifest.json").read_bytes()
    remember(database, name, profile, sid, data, stamp=checkpoint_stamp)
    folder.rmdir()
    with capture_scratch(work) as tmp:
        pending.rename(tmp / "done")
    sync_directory(work)
    local_archive.retire_generations(library)
    local_archive.finish_links(library, links)
    if index_maintenance.trigger(report):
        head["maintenance"] = index_maintenance.maintain(work, report, config.get("minimum_free_bytes", 1024**3))
        save(work / "drive-index.json", head)
    return dict(indexed=report["added_locations"], indexed_bytes=report["added_bytes"],
                stored_bytes=result["stored_bytes"], members=len(inventory), changed=result["changed"])


def member_digest(doc, kind):
    """Bind the whole inventory, including members absent from an idle delta."""
    if kind == "bb":
        return digest([doc["member_pins"], doc["attachment_ledgers"]])
    return digest(doc["revisions"])


def source_receipt(name, kind, bound, stamp, checksum):
    return digest(dict(stamp=stamp, binding=bound, sources={name: dict(kind=kind, sha256=checksum)}))


def publication_time(db, sid):
    row = db.execute("""SELECT p.stamp FROM publications p JOIN attestations a USING(snapshot)
                        WHERE p.snapshot=? AND p.manifest=p.snapshot AND a.proof='local'
                        AND a.manifest=p.snapshot""", (sid,)).fetchone()
    return row[0] if row else None


def store_checkpoint(db, name, profile, sid, data, stamp, *, idle=False):
    """Keep one digest-only publication anchor across consecutive idle hours."""
    if not db.in_transaction:
        raise ValueError("Checkpoint needs a transaction")
    bound = digest(profile)
    db.execute("""CREATE TABLE IF NOT EXISTS fleet_idle(
               source TEXT PRIMARY KEY, binding TEXT, publication TEXT, checkpoint_stamp TEXT,
               manifest_digest TEXT, inventory_digest TEXT, policy_digest TEXT, current_receipt TEXT)""")
    if idle:
        kind = profile["kind"]
        checksum = hashlib.sha256(data).hexdigest()
        if sid != source_receipt(name, kind, bound, stamp, checksum):
            raise ValueError("Unbound idle checkpoint")
        prior = db.execute("SELECT binding,receipt,stamp,manifest FROM fleet_sources WHERE source=?",
                           (name,)).fetchone()
        incoming = json.loads(data)
        if incoming["files"]:
            raise ValueError("Idle checkpoint includes changes")
        if prior and prior[0] != bound:
            raise ValueError("Source binding changed")
        saved = db.execute("""SELECT binding,current_receipt,inventory_digest,policy_digest,
                                     publication,checkpoint_stamp,manifest_digest
                              FROM fleet_idle WHERE source=?""", (name,)).fetchone()
        if saved and not (prior and prior[3]):
            raise ValueError("Stale idle anchor")
        if prior and prior[3]:
            _, old, when, raw = prior
            # Reconciliation checks the reported pins, so a strict subset
            # can pass. Compare with the last accepted membership inside the
            # writer transaction, before replacing either checkpoint.
            doc = json.loads(raw)
            members = member_digest(doc, kind)
            policy = digest(sorted(thread_purge.exclusions(db)))
            previous = hashlib.sha256(raw).hexdigest()
            if saved:
                publication, start, checksum = saved[4:]
                published = publication_time(db, publication)
                if (saved[:4] != (bound, old, members, policy) or doc["files"] or not published
                        or source_receipt(name, kind, bound, when, previous) != old
                        or source_receipt(name, kind, bound, published, checksum) != publication
                        or not datetime.fromisoformat(published) <= datetime.fromisoformat(start)
                        < datetime.fromisoformat(when)):
                    raise ValueError("Stale idle anchor")
            if member_digest(incoming, kind) != members:
                raise ValueError("Idle checkpoint changed membership")
            if old == sid:
                if when != stamp or raw != data:
                    raise ValueError("Inconsistent idle replay")
                return
            if datetime.fromisoformat(stamp) <= datetime.fromisoformat(when):
                raise ValueError("Idle checkpoint did not advance")
            # Only a directly attested publication can start the chain. A
            # legacy idle or scrubbed checkpoint remains a delta hint alone.
            if saved:
                db.execute("UPDATE fleet_idle SET current_receipt=? WHERE source=?", (sid, name))
            else:
                published = publication_time(db, old)
                if published and source_receipt(name, kind, bound, published, previous) == old:
                    if not doc["files"] or datetime.fromisoformat(when) < datetime.fromisoformat(published):
                        raise ValueError("Invalid idle publication")
                    db.execute("INSERT INTO fleet_idle VALUES(?,?,?,?,?,?,?,?)",
                               (name, bound, old, when, previous, members, policy, sid))
    else:
        db.execute("DELETE FROM fleet_idle WHERE source=?", (name,))
    db.execute("INSERT OR REPLACE INTO fleet_sources VALUES(?,?,?,?,?)", (name, bound, sid, stamp, data))


def remember(database, name, profile, sid, data, *, stamp=None, idle=False):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        require_legacy_catalog(db)
        store_checkpoint(db, name, profile, sid, data, stamp or now(), idle=idle)


def verify_idle(database, library, name, kind, manifest):
    """An unchanged source is healthy only while its acknowledged pins are live."""
    root = Path("/sessions") / name
    expected = {}
    if kind == "native":
        for (agent, identity, leaf), path in session_members.inventory(manifest).items():
            primary = session_tree.primary_stream(agent, identity, leaf) or (agent, leaf) == ("goose", "session.json")
            expected[str(root / path)] = (manifest["revisions"][path], primary)
    else:
        for thread, members in manifest["member_pins"].items():
            for leaf, pin in members.items():
                expected[str(root / thread / leaf)] = (pin, leaf in ("thread.json", "events.json"))
        for thread, members in manifest.get("attachment_ledgers", {}).items():
            for leaf, pin in members.items():
                expected[str(root / thread / leaf)] = (pin, False)
    reconcile(database, library, expected)


def coverage_report(manifest, kind):
    coverage = manifest["coverage"]
    counts = Counter()
    stamps = []
    if kind == "bb":
        counts["bb"] = len(manifest["event_ledgers"])
        if counts["bb"]:
            stamps.append(inventory_stamp("bb", ".bb/bb.db", manifest["event_ledgers"]))
        issues = sum(len(coverage.get(k, [])) for k in ("event_gaps", "missing_threads", "missing_assets"))
        issues += coverage.get("orphan_events", 0)
    else:
        for row in coverage.get("agent_profiles", []):
            counts[row["agent"]] += row.get("matched_paths", 0)
            if row.get("matched_paths"):
                stamps.append(row.get("inventory_stamp"))
        mac = coverage.get("mac_conversations", {})
        counts["goose"] += sum(map(len, mac.get("stores", {}).values()))
        for store, ids in mac.get("stores", {}).items():
            if ids:
                stamps.append(inventory_stamp("goose", store, (i.rsplit(".", 1)[-1] for i in ids)))
        issues = sum(map(len, mac_conversations.outstanding(mac).values()))
        issues += sum(row["status"] in ("inaccessible", "symlink") for row in coverage.get("agent_profiles", []))
        runs = coverage.get("worker_runs", {})
        if runs:
            counts["pi-worker"] += len(runs)
            stamps.append(coverage["worker_stamp"])
            issues += sum(row["status"] != "sealed" for row in runs.values())
    verification = coverage.get("verification", {})
    metrics = {key: verification[key] for key in ("verified_rows", "verified_row_bytes", "reused_threads", "reused_stores",
               "read_windows", "peak_window_bytes", "peak_window_ms", "output_lookups_skipped",
               "read_asset_bytes", "reused_asset_bytes")
               if key in verification}
    if any(type(n) is not int or n < 0 for n in metrics.values()):
        raise ValueError("Invalid verification metrics")
    return dict(profiles={k:v for k,v in counts.items() if v}, issues=issues, stamps=stamps, **metrics)


def retained_only(database, library, name, machine, manifest, previous):
    """Report departed producer members only if their last direct receipt is still readable."""
    mac = manifest["coverage"].get("mac_conversations", {})
    lost = mac_conversations.outstanding(mac).get("lost_members", [])
    if not lost:
        return 0
    prefix = f"/sessions/{component(name)}/"
    wanted = {prefix + path: previous.get(path) for path in lost}
    cache = json.loads((library / "objects/.verified.json").read_bytes())
    resolved = set()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("CREATE TEMP TABLE missing(member TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO missing VALUES(?)", ((k,) for k in wanted))
        rows = db.execute("""
            WITH prior AS (
                SELECT f.member,f.path,f.hash,f.bytes,
                       row_number() OVER(PARTITION BY f.member ORDER BY p.stamp DESC,f.snapshot DESC) AS n
                FROM files f JOIN missing USING(member) JOIN publications p USING(snapshot)
                WHERE EXISTS(SELECT 1 FROM attestations a WHERE a.snapshot=f.snapshot
                             AND a.proof='local' AND a.manifest=f.snapshot))
            SELECT member,path,hash,bytes FROM prior WHERE n=1 AND (
                EXISTS(SELECT 1 FROM search_files s WHERE s.path=prior.path AND s.hash=prior.hash)
                OR EXISTS(SELECT 1 FROM search_versions v WHERE v.path=prior.path AND v.hash=prior.hash))""")
        for member, path, pin, size in rows:
            if not path.startswith(f"/{machine}/") or wanted[member] not in (None, pin):
                continue
            obj = library / "objects" / pin
            if (obj.is_symlink() or not obj.is_file() or obj.stat().st_size != size
                    or obj.stat().st_mode & 0o222 or cache.get(pin) != local_archive.signature(obj)):
                continue
            relative = path.lstrip("/")
            if any(p.is_file() and not p.is_symlink() and p.samefile(obj) for p in (
                    library / "current/agent-sessions" / relative, library / "current/history" / pin / relative)):
                resolved.add(member)
    return len(resolved)


def collect(config, name, *, command=None):
    work = Path(config["work"]).resolve(strict=True)
    reserve = config.get("minimum_free_bytes", 1024**3)
    database = work / "locations.db"
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require_legacy_writer(work)
        profile = binding(config, name)
        kind = profile["kind"]
        thread_purge.require_idle(work)
        library = local_library(config)
        if (work / "drive-pending.json").exists() or (work / "pending").exists():
            raise ValueError("Other publication pending")
        cleanup_capture(work)
        index_maintenance.cleanup(work / "config")
        # Check every physical location before accepting the stream. Changed
        # publications still pass a full Recoll query in finish().
        require_populated_index(work, physical=True)
        if (work / "fleet-pending").exists():
            finish(work, library, config)
        prior, tokens = checkpoint(database, name, profile)
        observed = now()
        with capture_scratch(work) as scratch:
            staging = scratch / "staging"
            incoming = staging / "sessions"
            incoming.mkdir(parents=True)
            source = dict(id=name, kind=kind, command=command or ["upload"], incremental=True,
                          session_delta=kind == "native", bb_suffixes=kind == "bb")
            with redirect_stderr(io.StringIO()):
                stats = collect_one(source, incoming, prior, reserve=reserve, objects=library / "objects",
                                    **({} if command else dict(transport=fleet_wire.upload)))
            base = incoming / name
            path = base / "manifest.json"
            field = "session_export" if kind == "bb" else "session_members"
            original = json.loads(path.read_bytes())
            if original["coverage"].get(field) is not True:
                raise ValueError("Only session exports are accepted")
            stats.update(coverage_report(original, kind))
            if tokens:
                purge_filter.filter_source(base, Path("/sessions") / name, kind, tokens)
            data = path.read_bytes()
            manifest = json.loads(data)
            if manifest["coverage"].get("purge_unresolved"):
                raise ValueError("Unresolved ownership in replay")
            # Keep a source disappearance visible even when the receiver
            # can still serve its last pin. Use the exclusion-filtered scope.
            marks = coverage_marks(coverage_problems({"id": name}, manifest))
            stats["coverage_marks"] = marks[:512]
            stats["coverage_overflow"] = len(marks) > 512
            stats.update(deferred=len(manifest.get("deferred", [])),
                         missing=manifest.get("missing_attachments", 0))
            cap = dict(stamp=now(), binding=digest(profile),
                       sources={name: dict(kind=kind, sha256=file_digest(path))})
            if manifest["files"]:
                save(staging / "receipt.json", cap)
                sync_tree(staging)
                staging.rename(work / "fleet-pending")
                sync_directory(work)
                received = now()
                result = finish(work, library, config)
            else:
                if prior is None and manifest["revisions"]:
                    raise ValueError("Missing initial payload")
                verify_idle(database, library, name, kind, manifest)
                remember(database, name, profile, digest(cap), data, stamp=cap["stamp"], idle=True)
                received = now()
                result = dict(changed=False, indexed=0, stored_bytes=0, indexed_bytes=0)
            if kind == "native" and manifest["coverage"].get("worker_runs"):
                verify_idle(database, library, name, kind, manifest)
                stats["worker_proof"] = worker_journal.receipt(manifest)
                if not stats["worker_proof"]:
                    stats["issues"] += 1
            if kind == "native":
                old = json.loads(prior)["revisions"] if prior else {}
                retained = retained_only(database, library, name, profile["machine"], original, old)
                stats["retained_only"] = retained
                stats["issues"] -= retained
        return dict(stats, **result, observed=observed, received=received, searchable=now())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("source")
    args = parser.parse_args()
    os.umask(0o077)
    accepted = False
    try:
        config = json.loads(args.config.read_bytes())
        expected = dict(id=args.source, binding=binding(config, args.source))
        if json.loads(fleet_wire.receive(sys.stdin.buffer, 4096)) != expected:
            raise ValueError("Unexpected export binding")
        accepted = True
        result = collect(config, args.source)
        fleet_wire.send(sys.stdout.buffer, json.dumps(result).encode())
    except Exception as error:
        # An SSH relay may keep stdin open after the socket closes. End the
        # current handshake explicitly so the producer never waits for EOF.
        try:
            if accepted:
                fleet_wire.send(sys.stdout.buffer, b"")
        except OSError:
            pass
        frames = [f.lineno for f in traceback.extract_tb(error.__traceback__)]
        if accepted:
            save(Path(config["work"]) / f"last-failure-{args.source}.json",
                 dict(stamp=now(), error=type(error).__name__, errno=getattr(error, "errno", None), lines=frames))
        sys.exit(f"Session handoff failed ({type(error).__name__}, lines {frames})")
