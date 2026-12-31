#!/usr/bin/env python3
"""Apply one verified capture to a populated search index and optional local library."""
import argparse
import errno
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from archive_status import legacy_unknowns
from exporters.mac_conversations import accepted
from exporters.session_tree import UNKNOWN_START, identify, matchers, primary_stream
from exporters import session_members
from archive_index import FOLDED, published_locations, HEX, REPO, segments
import index_maintenance
from local_archive import publish, retire_generations
from browse import absolute
from index_archive_receipts import checked, component, file_digest, index_receipt, index_rows, raw_members
from latest_search import physical_locations, publish_latest, recoll_files
from exporters import purge_filter
from thread_purge import excluded, exclusions, require_idle


def save(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        json.dump(value, out, sort_keys=True)
    Path(out.name).replace(path)


def clone(source, target):
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, closing(
        sqlite3.connect(target, timeout=60)
    ) as dst:
        src.backup(dst)


def require_populated_index(work, *, physical=False):
    """Keep a missing or incomplete checkpoint from triggering a historical rebuild."""
    confdir = work / "config"
    if not (confdir / "xapiandb" / "iamglass").is_file():
        raise ValueError("The populated Xapian database is required")
    uri = (work / "locations.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        expected = published_locations(db)
        active = segments(db)
    # Interrupted imports may leave extra unpublished postings. The importer
    # reconciles those on retry, provided the current published set is intact.
    inventory = physical_locations if physical else recoll_files
    if not expected or not expected.issubset(inventory(confdir, active)):
        raise ValueError("Published search locations are missing from this checkpoint")


def capture_files(stream, directory, root, reserve=0):
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for entry in archive:
            name = PurePosixPath(entry.name)
            if ".." in name.parts or not (entry.isdir() or entry.isreg()):
                raise ValueError("Unexpected archive member")
            if entry.isdir():
                continue
            if name.is_absolute():
                name = name.relative_to("/")
            for prefix in (PurePosixPath(str(root).lstrip("/")), PurePosixPath(root.name)):
                if name.is_relative_to(prefix):
                    name = name.relative_to(prefix)
                    break
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry.size + reserve > shutil.disk_usage(target.parent).free:
                raise OSError(errno.ENOSPC, "Insufficient space for the next archive member")
            with target.open("xb") as out, archive.extractfile(entry) as inp:
                shutil.copyfileobj(inp, out, 1024 * 1024)


def register_sources(work, destination, root, cap, sid, pin, stamp, profiles, catalog, *,
                     proof="capture", database=None, inventory=None, unknown=None, aggregates=None, reviewed=None):
    """Map a verified raw capture using the same rules for local and restored files."""
    dbpath = database or work / "locations.db"
    mount = work / "mount"
    gaps = {}
    days = None
    blocked = set()
    if proof == "local" or (inventory is not None and dbpath.exists()):
        days = {}
        with closing(sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True)) as db:
            blocked = exclusions(db)
            for (path,) in db.execute("SELECT DISTINCT path FROM files"):
                parts = path.strip("/").split("/")
                if len(parts) >= 4:
                    machine, agent, day, name = parts[:4]
                    identity = Path(name).stem if len(parts) == 4 else name
                    key = "/".join((machine, agent, identity))
                    days[key] = min(day, days.get(key, day))
    for source, description in cap["sources"].items():
        base = destination / component(source)
        manifest = checked((base / "manifest.json").read_bytes(), description["sha256"])
        for f in manifest["files"]:
            member = base / absolute("/" + f["path"]).lstrip("/")
            if not member.is_file() or file_digest(member) != f["sha256"]:
                raise ValueError("Invalid source payload")
        # A late capture can hold a session the purged thread started and that
        # no earlier capture had shown.
        barred = blocked and description["kind"] == "native" and purge_filter.with_children(
            blocked, ((f["path"], base / f["path"]) for f in manifest["files"])) or blocked
        profile = profiles.get(source)
        coverage = manifest.get("coverage", {})
        exported = coverage.get("session_members") is True or coverage.get("session_export") is True
        mapped = []
        if profile and profile["kind"] == description["kind"]:
            keep_layout = (proof == "local" or "event_pins" in manifest
                           or "mac_conversations" in manifest.get("coverage", {}))
            layout = days if keep_layout else None
            if {"codex_fingerprints", "session_members"} & manifest.get("coverage", {}).keys():
                # Even a metadata-only first receipt needs its own member name.
                layout = days if days is not None else {}
            mapped = [v for v in raw_members(profile, manifest, root / source, catalog, base,
                                              local_days=layout) if v is not None]
        elif proof == "local":
            raise ValueError("Local source profile changed during capture")
        # A verified transport alone cannot establish conversation coverage.
        # Never acknowledge a receiver profile that drops a declared stream.
        expected_streams = set(manifest.get("conversation_folders", {}))
        mac = manifest.get("coverage", {}).get("mac_conversations", {})
        expected_streams.update(mac.get("streams", []))
        changed = {f["path"]: f["sha256"] for f in manifest["files"]}
        hashes = dict(manifest.get("revisions", {}))
        expected = set(mac.get("members", []))
        if manifest.get("coverage", {}).get("session_members"):
            for (agent, identity, leaf), name in session_members.inventory(manifest).items():
                expected.add(name)
                if primary_stream(agent, identity, leaf) or (agent, leaf) == ("goose", "session.json"):
                    expected_streams.add(name)
        if "codex_fingerprints" in manifest.get("coverage", {}):
            projected = {name for name in hashes if name.startswith("codex-projection/")}
            expected.update(projected)
            expected_streams.update(name for name in projected
                                    if "/streams/" in name or Path(name).name in {"metadata.json", "prompts.jsonl", "session-index.jsonl", "projection.jsonl"})
        if description["kind"] == "bb":
            expected_streams.update(path for path in changed if path.endswith("/events.json"))
            if exported:
                for thread, members in manifest["member_pins"].items():
                    expected_streams.add(f"{thread}/thread.json")
                    for leaf, digest in members.items():
                        name = f"{thread}/{leaf}"
                        expected.add(name)
                        hashes[name] = digest
            for thread in manifest.get("event_ledgers", {}):
                name = f"{thread}/events.json"
                expected_streams.add(name)
                hashes[name] = manifest.get("event_pins", {}).get(thread)
            for thread, assets in manifest.get("attachment_ledgers", {}).items():
                for leaf, digest in assets.items():
                    name = f"{thread}/{leaf}"
                    hashes[name] = digest
                    expected.add(name)
        expected.update(expected_streams)
        resolved = {str(Path(member).relative_to(root / source)) for _, member, _ in mapped}
        ignored = {member for path, member, pinned in mapped if excluded(barred, path, member, pinned)}
        if (expected & changed.keys()) - resolved:
            raise ValueError("Unmapped conversation members in capture")
        for name in expected:
            digest = hashes.get(name) or changed.get(name)
            if not digest or changed.get(name, digest) != digest:
                raise ValueError("Unpinned conversation member")
            if inventory is not None:
                member = absolute(str(root / source / name))
                if member in ignored or (barred and purge_filter.classify(
                        barred, description["kind"], name, member, digest) == purge_filter.TARGET):
                    continue
                session = identify(matchers(profile or {}, description["kind"]), name, UNKNOWN_START)
                inventory[member] = (digest, name in expected_streams, name,
                                     (profile or {}).get("machine"), session and session[:2])
        # Raw database groups are intentionally held by restic, independently
        # of any conversation projection indexed from the same checkpoint.
        raw = {db + suffix for db in manifest.get("sqlite_databases", [])
               for suffix in ("", "-wal", "-journal")}
        unmapped = changed.keys() - resolved - raw
        if profile and profile["kind"] == description["kind"] == "native":
            from exporters.session_tree import CLAUDE_HISTORY
            from prompt_history import rows as prompt_rows
            if CLAUDE_HISTORY in changed:
                audit = dict(snapshot=sid)
                delivered = changed[CLAUDE_HISTORY]
                # A capture taken before the controller learned of a purge can
                # still hold the thread's prompts. Store only the other ones.
                if blocked and purge_filter.filter_history(base / CLAUDE_HISTORY, CLAUDE_HISTORY, blocked):
                    changed[CLAUDE_HISTORY] = file_digest(base / CLAUDE_HISTORY)
                mapped.extend(prompt_rows(profile["machine"], catalog, mount / sid,
                                          str(root / source / CLAUDE_HISTORY), changed[CLAUDE_HISTORY],
                                          audit=audit))
                valid = audit["projected_rows"] + audit["catalog_skipped_rows"] + audit["withheld_rows"]
                if changed[CLAUDE_HISTORY] == delivered and "claude_history" in mac and mac["claude_history"] != dict(
                        sha256=audit["sha256"], valid=valid, invalid=audit["invalid_rows"]):
                    raise ValueError("Claude history census differs from receipt")
                if aggregates is not None:
                    aggregates[source] = audit
                if valid and not audit["invalid_rows"]:
                    unmapped.discard(CLAUDE_HISTORY)
                else:
                    unmapped.add(CLAUDE_HISTORY)
        if unknown is not None:
            # Persist unresolved identities without exposing source names in
            # status. Empty deltas and vanished inputs cannot clear a warning.
            unresolved = set(unknown.get(source, []))
            known = [*(reviewed or {}).get(source, []), *mac.get("reviewed", {}).get("unclassified", [])]
            unresolved -= {hashlib.sha256(name.encode()).hexdigest() for name in known}
            for name in changed:
                token = hashlib.sha256(name.encode()).hexdigest()
                if name in unmapped and not accepted(name, known):
                    unresolved.add(token)
                else:
                    unresolved.discard(token)
            unknown[source] = sorted(unresolved)
            gaps[source] = len(unresolved)
        else:
            gaps[source] = len(unmapped)
        mapped = [row for row in mapped if not excluded(barred, *row)]
        index_rows(dbpath, work / "config", mount, sid, pin, stamp, mapped, proof=proof,
                   session_root=root / source if exported else None,
                   sparse_bb=description["kind"] == "bb" and manifest.get("sparse") is True)
    return gaps


EMPTY_PIN = hashlib.sha256(b"").hexdigest()


def same_conversation(path, member, origin):
    """The archive path must name the same machine, agent and session."""
    name, machine, session = origin
    parts = path.strip("/").split("/")
    if len(parts) < 4 or parts[0] != machine or "versions" in parts[4:5] or not member.endswith("/" + name):
        return False
    return session is None or (parts[1], Path(parts[3]).stem if len(parts) == 4 else parts[3]) == tuple(session)


def reconcile(dbpath, library, inventory):
    """Check every declared member, including deltas reusing older observations.

    The first captures were imported from other directories. Match those on
    the machine and session together with the producer's own file name and the
    exact content pin.
    """
    if not inventory:
        return
    unresolved = set(inventory)
    imported = {}
    for member, (pin, _, *origin) in inventory.items():
        if origin:
            imported.setdefault((member.rsplit("/", 1)[-1], pin), []).append((origin, member))
    with closing(sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""
            SELECT f.path, f.member, f.hash, s.hash
            FROM files f JOIN publications p USING(snapshot)
            LEFT JOIN search_files s ON s.path=f.path
            ORDER BY f.path, p.stamp DESC, f.snapshot DESC, f.member
        """)
        last = current = None
        for path, member, pin, search_pin in rows:
            if path != last:
                last, current = path, pin
            elif pin != current:
                continue
            if member not in inventory:
                member = next((declared for origin, declared in imported.get((member.rsplit("/", 1)[-1], pin), ())
                               if declared in unresolved and same_conversation(path, member, origin)), None)
            if member not in unresolved:
                continue
            expected, primary = inventory[member][:2]
            if expected != pin:
                continue
            # Recoll has no posting for a zero-byte stream. Its verified
            # content pin and browse link remain mandatory, even on replay.
            if primary and search_pin != pin and not (pin == EMPTY_PIN and search_pin is None):
                continue
            if library:
                link = library / "current/agent-sessions" / absolute(path).lstrip("/")
                if not link.is_file() or not link.samefile(library / "objects" / pin):
                    continue
            unresolved.remove(member)
    if unresolved:
        raise ValueError("Conversation census differs from published library or search pins")


class ProtectedReceiver(ValueError):
    """The legacy receiver cannot authenticate a recovered source."""


def require_legacy_catalog(db):
    # A files-only restore deliberately has empty checkpoints. A journal
    # restore requires witnessed writes. Neither is a fresh legacy seed.
    if db.execute("""SELECT 1 FROM sqlite_master
            WHERE (type='trigger' AND name GLOB 'prevent_admission_*')
               OR (type='table' AND name IN
                   ('fleet_history','fleet_policy','fleet_commitments','fleet_resume'))
            LIMIT 1""").fetchone():
        raise ProtectedReceiver("Recovered catalogs require authenticated admission")


def require_legacy_writer(work):
    uri = (work / "locations.db").resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        require_legacy_catalog(db)


def local_library(config):
    work = Path(config["work"])
    library = Path(config["library"]).resolve(strict=True)
    if library.stat().st_dev != work.stat().st_dev or (work / "local-capture.json").exists():
        raise ValueError("Use a dedicated Drive receiver and a library on the same filesystem")
    if config.get("separate_index") and (work / "config").stat().st_dev == work.stat().st_dev:
        raise ValueError("Dedicated search filesystem is not mounted")
    for path, key in ((work, "work_uuid"), (work / "config", "index_uuid")):
        if key in config:
            observed = subprocess.check_output(
                ["findmnt", "--noheadings", "--output", "UUID", "--target", path], text=True
            ).strip()
            if not observed or observed != config[key]:
                raise ValueError("Unexpected archive filesystem")
    if not (library / "current/manifest.jsonl").is_file():
        raise ValueError("Restore the local library before enabling delivery")
    return library


def apply(config, stream):
    p = Path(config["work"])
    # Reject before consuming a header. Recheck under the writer lock in
    # case a restore switched the catalog while the sender was connecting.
    require_legacy_writer(p)
    header = json.loads(stream.readline(65536))
    marker, mid = header["marker"], header["id"]
    sid, pin = marker["snapshot"], marker["capture_sha256"]
    stamp = header["time"]
    if not all(HEX.fullmatch(x) for x in (sid, mid, pin)) or marker["schema"] != 1 or not datetime.fromisoformat(stamp).tzinfo:
        raise ValueError("Invalid capture receipt")
    root = Path(absolute(config["capture_root"]))
    if header["root"] != str(root) or not root.name:
        raise ValueError("Unexpected capture root")
    dbpath = p / "locations.db"
    catalog = checked((p / "reference.json").read_bytes(), config["reference_sha256"])
    profiles = json.loads((p / "profiles.json").read_bytes())
    with (p / "locations.lock").open("r" if "library" in config else "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require_legacy_writer(p)
        require_idle(p)
        if (p / "fleet-pending").exists():
            raise ValueError("Finish pending session export first")
        library = local_library(config) if "library" in config else None
        reserve = config.get("minimum_free_bytes", 1024**3)
        pending = p / "drive-pending.json"
        mount = p / "mount"
        if library:
            expected = set(config["expected_source_ids"])
            if not expected or expected - profiles.keys() or type(reserve) is not int or reserve <= 0:
                raise ValueError("Invalid receiver enrollment or reserve")
            ack = p / "applied" / mid
            if ack.exists():
                prior = json.loads(ack.read_bytes())
                if prior["snapshot"] != sid or prior["stamp"] != stamp:
                    raise ValueError("Conflicting applied receipt")
                while stream.read(1024 * 1024):
                    pass
                print(json.dumps(prior))
                return
            if pending.exists():
                unfinished = json.loads(pending.read_bytes())
                if (unfinished["id"], unfinished["snapshot"], unfinished["root"]) != (mid, sid, str(root)):
                    raise ValueError("Resume the interrupted receipt first")
                # The sender always retransmits the entire immutable capture.
                # Discard only this writer's unacknowledged transfer scratch.
                previous = mount / sid / root.relative_to("/")
                if previous.is_dir():
                    shutil.rmtree(previous)
            index_maintenance.cleanup(p / "config")
            retire_generations(library)
            for tmp in mount.glob(".intake-*"):
                if not tmp.is_symlink() and (tmp / ".receiving").is_file():
                    shutil.rmtree(tmp)
        require_populated_index(p)
        mount.mkdir(exist_ok=True)
        # Preserve the snapshot paths used as Recoll URLs across retries.
        with tempfile.TemporaryDirectory(dir=mount, prefix=".intake-") as tmp:
            stage = Path(tmp) / "data"
            stage.mkdir()
            if library:
                (Path(tmp) / ".receiving").touch()
            capture_files(stream, stage, root, reserve)
            while stream.read(1024 * 1024):
                pass
            cap = checked((stage / "capture.json").read_bytes(), pin)
            if cap["archive"] != REPO or cap["schema"] != 1:
                raise ValueError("Capture belongs to another archive")
            candidate = dbpath
            if library:
                sources = cap.get("sources", {})
                if not cap.get("session_catalog_sha256") and (
                        not sources or expected - sources.keys()
                        or any(profiles.get(k, {}).get("kind") != v["kind"] for k, v in sources.items())):
                    raise ValueError("Receipt source coverage differs from receiver enrollment")
                candidate = Path(tmp) / "candidate.db"
                clone(dbpath, candidate)
                save(pending, dict(id=mid, snapshot=sid, stamp=stamp, root=str(root)))
            destination = mount / sid / root.relative_to("/")
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                # A retry may reuse the earlier immutable source directory.
                if (destination / "capture.json").read_bytes() != (stage / "capture.json").read_bytes():
                    raise ValueError("Conflicting staged capture")
            else:
                stage.rename(destination)
            gaps = {}
            inventory = {}
            pointer = p / "drive-index.json"
            prior = json.loads(pointer.read_bytes()) if library and pointer.exists() else {}
            legacy = legacy_unknowns(prior)
            unknown = dict(prior.get("unknown_members", {}))
            aggregates = dict(prior.get("claude_history", {}))
            if cap.get("session_catalog_sha256"):
                index_receipt(candidate, p / "config", mount, sid, (destination / "session-catalog.json").read_bytes(),
                              cap["session_catalog_sha256"], root, stamp)
            else:
                gaps = register_sources(p, destination, root, cap, sid, pin, stamp, profiles, catalog,
                                        database=candidate, inventory=inventory, unknown=unknown if library else None,
                                        aggregates=aggregates, reviewed=config.get("reviewed_members"))
            if library:
                # Publish all pins before they can show up in search. A failed
                # index update leaves the earlier hits readable via history.
                publish(library, candidate, mount, reuse=True, managed=True)
                clone(candidate, dbpath)
                counts = publish_latest(dbpath, p / "config", mount, objects=library / "objects",
                                        segmented=True, flush_mb=config.get("segment_flush_mb"))
            else:
                counts = publish_latest(dbpath, p / "config", mount)
            reconcile(dbpath, library, inventory)
            if any(shutil.disk_usage(path).free < reserve for path in (p, p / "config")):
                raise OSError(errno.ENOSPC, "Archive publication below reserve")
            # An empty delta is not evidence that pre-migration omissions were
            # repaired. Preserve the anonymous counts separately from new IDs.
            for source, tokens in unknown.items():
                gaps.setdefault(source, len(tokens))
            for source, count in legacy.items():
                gaps[source] = gaps.get(source, 0) + count
            evidence = dict(snapshot=sid, stamp=stamp, unclassified=gaps,
                            legacy_unclassified=legacy, publication=counts, claude_history=aggregates)
            if cap.get("transfer"):
                now = datetime.now(UTC)
                progress = {}
                for source, values in cap["transfer"].items():
                    if source not in cap["sources"]:
                        raise ValueError("Unexpected measured source")
                    start = datetime.fromisoformat(values["capture_started"])
                    received = datetime.fromisoformat(values["received"])
                    if not start.tzinfo or not received.tzinfo or received < start:
                        raise ValueError("Invalid source observation window")
                    elapsed = (now - start).total_seconds()
                    progress[source] = dict(capture_started=start.isoformat(), received=received.isoformat(),
                                            searchable=now.isoformat(), elapsed_seconds=round(elapsed, 3),
                                            within_15_minutes=0 <= elapsed <= 900 and not gaps.get(source),
                                            **{k: values[k] for k in ("transfer_bytes", "checkpoint_bytes",
                                                                      "payload_bytes", "read_chars", "files")})
                evidence["session_delivery"] = progress
            receipts = p / "applied"
            receipts.mkdir(exist_ok=True)
            temp = Path(tmp) / "receipt.json"
            temp.write_text(json.dumps(evidence))
            shutil.rmtree(destination)
            virtual = mount / sid / ".session-search"
            if virtual.is_dir():
                shutil.rmtree(virtual)
            if library:
                head = dict(evidence, id=mid, unknown_members=unknown)
                if prior and datetime.fromisoformat(prior["stamp"]) > datetime.fromisoformat(stamp):
                    head.update({k: prior[k] for k in ("snapshot", "id", "stamp", "unclassified")})
                    head["session_delivery"] = prior.get("session_delivery")
                    head["unknown_members"] = prior.get("unknown_members", {})
                    head["claude_history"] = prior.get("claude_history", {})
                save(pointer, head)
                pending.unlink()
            temp.replace(receipts / mid)
            print(json.dumps(evidence))


def adopt_receipts(work, library):
    """Initialize the delivery head of an offline, pre-library search checkpoint."""
    pointer = work / "drive-index.json"
    if pointer.exists():
        return
    latest = None
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        for path in (work / "applied").glob("*"):
            if not HEX.fullmatch(path.name):
                continue
            data = json.loads(path.read_bytes())
            stamp = datetime.fromisoformat(data["stamp"])
            if not stamp.tzinfo or not db.execute(
                    "SELECT 1 FROM publications WHERE snapshot=?", (data["snapshot"],)).fetchone():
                raise ValueError("Applied receipt does not match the restored locator")
            key = stamp, path.name
            if latest is None or key > latest[0]:
                latest = key, dict(data, id=path.name)
    if latest:
        head = latest[1]
        head["publication"] = publish_latest(work / "locations.db", work / "config", work / "mount",
                                             objects=library / "objects", segmented=True)
        save(pointer, head)


def maintain(config):
    """Run once after catch-up. Even an idle delivery retries a deferred consolidation."""
    work = Path(config["work"])
    pointer = work / "drive-index.json"
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require_legacy_writer(work)
        require_idle(work)
        library = local_library(config)
        retire_generations(library)
        index_maintenance.cleanup(work / "config")
        if (work / "drive-pending.json").exists() or (work / "fleet-pending").exists():
            raise ValueError("Finish receiving the pending snapshot before maintenance")
        adopt_receipts(work, library)
        if not pointer.exists():
            return
        head = json.loads(pointer.read_bytes())
        counts = head["publication"]
        if not index_maintenance.trigger(counts):
            return
        prior = head.get("maintenance", {}).get("state")
        head["maintenance"] = dict(state="running")
        save(pointer, head)
        try:
            # Recover a killed exchange, including death between committing
            # the locator and recording the smaller segment count.
            if prior in ("failed", "running") or (work / "config/xapiandb" / FOLDED).exists():
                counts = head["publication"] = publish_latest(
                    work / "locations.db", work / "config", work / "mount",
                    objects=library / "objects", segmented=True)
            result = index_maintenance.maintain(work, counts, config.get("minimum_free_bytes", 0))
        except Exception:
            head["maintenance"] = dict(state="failed")
            save(pointer, head)
            raise
        if result["state"] == "completed":
            counts.update(segments=result.get("remaining_segments", 0), hidden_base_locations=0)
        head["maintenance"] = result
        save(pointer, head)
        print(json.dumps(result))


def rebuild(config):
    """Index every visible file again under the current text rules. Run by an operator."""
    work = Path(config["work"])
    pointer = work / "drive-index.json"
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require_idle(work)
        library = local_library(config)
        index_maintenance.cleanup(work / "config")
        if (work / "drive-pending.json").exists() or (work / "fleet-pending").exists():
            raise ValueError("Finish receiving the pending snapshot before a rebuild")
        head = json.loads(pointer.read_bytes())
        head["publication"] = publish_latest(work / "locations.db", work / "config", work / "mount",
                                             objects=library / "objects", segmented=True,
                                             flush_mb=config.get("segment_flush_mb"), rebuild=True)
        save(pointer, head)
        print(json.dumps(head["publication"]), flush=True)
    # A deferred or interrupted switch is retried by the next scheduled delivery.
    maintain(config)


def health(config):
    from archive_status import status

    work = Path(config["work"])
    local_library(config)
    state = status(work)
    head = state["delivery"] or {}
    problems = []
    # These counts have no names behind them. They can only be compared with
    # the number an operator reconciled against the earlier manifests.
    settled, legacy = config.get("reviewed_legacy_unclassified", {}), head.get("legacy_unclassified", {})
    if any(count > settled.get(source, 0) for source, count in legacy.items()):
        problems.append("unresolved legacy classification counts")
    if any(count > legacy.get(source, 0) for source, count in head.get("unclassified", {}).items()):
        problems.append("unclassified archive members")
    if min(shutil.disk_usage(path).free for path in (work, work / "config")) < config.get("minimum_free_bytes", 1024**3):
        problems.append("low disk space")
    if state["pending"] and not state["writer_busy"]:
        problems.append("unfinished publication")
    if head.get("maintenance") == "deferred":
        problems.append("index maintenance deferred for space")
    if head.get("maintenance") == "failed" or (
            head.get("maintenance") == "running" and not state["writer_busy"]):
        problems.append("index maintenance failed or interrupted")
    # The names stay here. Their marks tell the monitor when a new one appears.
    pointer = work / "drive-index.json"
    unknown = json.loads(pointer.read_bytes()).get("unknown_members", {}) if pointer.exists() else {}
    return dict(snapshot=head.get("snapshot"), problems=problems,
                marks=sorted({token[:12] for tokens in unknown.values() for token in tokens}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--rebuild", action="store_true", help="index every visible file again (operator only)")
    args = parser.parse_args()
    cfg = json.loads(args.config.read_bytes())
    os.umask(0o027 if "library" in cfg else 0o077)
    command = os.environ.get("SSH_ORIGINAL_COMMAND")
    if args.rebuild:
        if command:
            raise SystemExit("A rebuild runs only from a local shell")
        rebuild(cfg)
    elif command and command.startswith("purge-scope-") and HEX.fullmatch(command[12:]):
        work = Path(cfg["work"])
        with (work / "locations.lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            local_library(cfg)
            require_idle(work)
            with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
                digest, scope = db.execute("SELECT digest,scope FROM purge_jobs WHERE thread=?",
                                           (command[12:],)).fetchone()
                print(json.dumps(dict(json.loads(scope), digest=digest)))
    elif command == "status":
        if "library" in cfg:
            local_library(cfg)
        print(json.dumps(sorted(p.name for p in (Path(cfg["work"]) / "applied").glob("*") if HEX.fullmatch(p.name))))
    elif command == "maintain":
        maintain(cfg)
    elif command == "health":
        print(json.dumps(health(cfg)))
    elif command == "receive":
        apply(cfg, sys.stdin.buffer)
    else:
        raise SystemExit("Unsupported search feed operation")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        command = os.environ.get("SSH_ORIGINAL_COMMAND")
        operation = command if command in ("status", "receive", "maintain", "health") else "request"
        sys.exit(f"Archive {operation} failed ({type(error).__name__})")
