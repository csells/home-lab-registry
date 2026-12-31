"""Catch up a frozen private rollback reader from one collection round."""
from collections import Counter
from contextlib import ExitStack, closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import traceback

from exporters.session_files import require_space
import materialize_session_archive as materialize
import qualify_session_cutover as audit
import session_fleet as fleet
import thread_purge


def receiver(root):
    config = json.loads((root / "receiver.json").read_bytes())
    for name in ("work", "library"):
        path = root / name
        if Path(config[name]) != path or path.resolve(strict=True) != path:
            raise ValueError("Unexpected handoff paths")
    fleet.local_library(config)
    return config


def publish(source, target, config, name, receipt, raw, entries, stamp):
    """Re-enter the normal receiver at its fsynced, post-filter boundary."""
    work = target / "work"
    reserve = config.get("minimum_free_bytes", 1024**3)
    require_space(work, reserve, 2 * sum(size for _, _, size in entries) + len(raw))
    with fleet.capture_scratch(work) as tmp:
        staging = tmp / "staging"
        folder = staging / "sessions" / name
        folder.mkdir(parents=True)
        for member, pin, size in entries:
            leaf = member.removeprefix("/sessions/" + name + "/")
            path = Path(leaf)
            if (leaf == member or path.is_absolute() or ".." in path.parts
                    or str(path) != leaf or leaf in ("", ".", "manifest.json")):
                raise ValueError("Unexpected receipt member")
            dest = folder / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                raise ValueError("Duplicate receipt member")
            objects = tmp / "objects"
            objects.mkdir(exist_ok=True)
            materialize.transfer(source / "library/objects", objects, pin, size)
            (objects / pin).rename(dest)
        (folder / "manifest.json").write_bytes(raw)
        fleet.save(staging / "receipt.json", receipt)
        fleet.save(staging / "replay.json", dict(receipt=fleet.digest(receipt), stamp=stamp))
        fleet.sync_tree(staging)
        staging.rename(work / "fleet-pending")
        fleet.sync_directory(work)


def replay(root):
    """Require a common baseline. Never infer or omit an intermediate receipt."""
    source, target = root / "standalone/archive", root / "unified"
    selector = root / "review-target"
    if (any(p.resolve(strict=True) != p for p in (source, target, selector))
            or (source / ".shared-rehearsal").exists() or (source / ".materializing").exists()):
        raise ValueError("Incomplete independent reader")
    active, config = receiver(source), receiver(target)
    if active["sources"] != config["sources"]:
        raise ValueError("Mismatched source profiles")
    policy = set(json.loads((source / "policy.json").read_bytes()))
    with ExitStack() as stack:
        current = stack.enter_context(selector.open("rb"))
        fcntl.flock(current, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samefile(selector, current.fileno()) or current.read().strip() != b"independent":
            raise ValueError("Rollback reader must be offline for writes")
        pending = target / "work/fleet-pending"
        resume = None
        for folder in (target, source):
            work = folder / "work"
            lock = stack.enter_context((work / "locations.lock").open("rb"))
            # The active catalog stays readable. Hold off both writers until
            # every checkpoint on the offline reader has caught up.
            mode = fcntl.LOCK_EX if folder == target else fcntl.LOCK_SH
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
            thread_purge.require_idle(work)
            if (any((work / p).exists() for p in ("pending", "drive-pending.json"))
                    or (folder == source and (work / "fleet-pending").exists())):
                raise ValueError("Resolve unfinished publication before replay")
            if folder == target and pending.exists():
                if pending.resolve() != pending or not (pending / "replay.json").is_file():
                    raise ValueError("Unexpected pending upload")
                resume = json.loads((pending / "replay.json").read_bytes())
            catalog = stack.enter_context(closing(sqlite3.connect(
                (work / "locations.db").as_uri() + "?mode=ro", uri=True)))
            if folder == target:
                fleet.require_legacy_catalog(catalog)
            if (set(json.loads((folder / "policy.json").read_bytes())) != policy
                    or thread_purge.exclusions(catalog) != policy
                    or ((folder == source or resume is None) and thread_purge.indexed_scope(catalog, set()) is None)):
                raise ValueError("Divergent policy or ownership")
            if folder == target:
                old = catalog
        latest = catalog
        baseline = {sid for sid, in old.execute("SELECT snapshot FROM publications")}
        # A stopped receiver may already have registered its files. Only the
        # exact same source receipt can finish this incomplete publication.
        interrupted = {resume["receipt"]} if resume is not None else set()
        baseline -= interrupted
        missing = {sid for sid, in latest.execute("SELECT snapshot FROM publications")} - baseline
        if not interrupted <= missing:
            raise ValueError("Unrecognized pending replay")
        audit.check_subsequent(latest, baseline, active)
        if Counter(audit.observations(old, skip=interrupted)) != Counter(audit.observations(latest, skip=missing)):
            raise ValueError("Rollback baseline changed")
        prior = {row[0]:row for row in old.execute("SELECT * FROM fleet_sources")}
        changes = []
        for row in latest.execute("SELECT * FROM fleet_sources"):
            name, binding, sid, stamp, raw = row
            profile = fleet.binding(active, name)
            if name not in prior or binding != fleet.digest(profile) or prior[name][1] != binding:
                raise ValueError("Unverified source binding")
            if row == prior[name] and sid not in interrupted:
                continue
            if row != prior[name] and stamp <= prior[name][3]:
                raise ValueError("Rollback checkpoint is newer or divergent")
            manifest = json.loads(raw)
            fleet.verify_idle(source / "work/locations.db", source / "library", name, profile["kind"], manifest)
            cap, entries = None, []
            if sid in missing:
                published, = latest.execute("SELECT stamp FROM publications WHERE snapshot=?", (sid,)).fetchone()
                description = dict(kind=profile["kind"], sha256=hashlib.sha256(raw).hexdigest())
                cap = dict(stamp=published, binding=binding, sources={name: description})
                if fleet.digest(cap) != sid:
                    raise ValueError("Unverified receipt")
                entries = list(latest.execute("SELECT member,hash,bytes FROM files WHERE snapshot=?", (sid,)))
                missing.remove(sid)
            elif manifest["files"] and (sid != prior[name][2] or raw != prior[name][4]):
                raise ValueError("Unexpected existing publication")
            changes.append((stamp, name, row, cap, entries))
        if missing or set(prior) != set(active["sources"]):
            raise ValueError("Rebuild rollback reader from all retained observations")
        for stamp, name, row, cap, entries in sorted(changes):
            if resume is not None:
                if (not cap or resume != dict(receipt=row[2], stamp=stamp)
                        or json.loads((pending / "receipt.json").read_bytes()) != cap):
                    raise ValueError("Pending replay differs from active receipt")
                resume = None
            elif cap:
                publish(source, target, config, name, cap, row[4], entries, stamp)
            if cap:
                fleet.finish(target / "work", target / "library", config, checkpoint_stamp=stamp)
            fleet.verify_idle(target / "work/locations.db", target / "library", name,
                              config["sources"][name]["kind"], json.loads(row[4]))
            if not cap:
                fleet.remember(target / "work/locations.db", name, fleet.binding(config, name),
                               row[2], row[4], stamp=stamp)
        return dict(checkpoints=len(changes), members=sum(len(c[-1]) for c in changes))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(replay(Path.cwd().resolve(strict=True))))
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        sys.exit(1)
