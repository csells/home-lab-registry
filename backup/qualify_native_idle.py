"""Guarded native receiver rehearsal using two real revisions in private tmpfs."""
from contextlib import closing, redirect_stdout
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import sys
import tempfile

from hourly_recovery import check
from qualify_profile_replay import pair


@dataclass(frozen=True)
class Checkpoint:
    publication: list
    count: int
    record: tuple
    direct: dict
    active: dict

    @property
    def receipt(self):
        return self.record[2]


def run(root, library, tokens, guard, *, approved_bb=None, encrypted=False):
    check(not encrypted or approved_bb is not None, "missing-bb-evidence")
    check(tokens and os.geteuid() != 0 and not Path("/proc/swaps").read_text().splitlines()[1:], "unsafe-guest")
    guard()
    pairs = [pair(root, agent, library=library, guard=guard) for agent in ("claude-code", "codex")]
    sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
    try:
        with tempfile.TemporaryDirectory(dir="/dev/shm") as scratch, redirect_stdout(StringIO()):
            result = exercise(Path(scratch), library, pairs, tokens, guard, approved_bb=approved_bb,
                              encrypted=encrypted)
    finally:
        sys.path.pop(0)
    guard()
    return result


def exercise(scratch, library, pairs, tokens, guard, *, approved_bb=None, encrypted=False):
    import session_fleet as fleet
    import session_files
    import published_files
    import qualify_witness_pair
    import hourly_cut
    import hourly_retention

    check(shutil.disk_usage(scratch).free > (256 << 20) + 12 * sum(p[-1] for p in pairs), "space")
    work, store = scratch / "work", scratch / "library"
    home = scratch / "producer"
    for name, old, *_ in pairs:
        destination = home / name
        destination.parent.mkdir(parents=True)
        shutil.copyfile(library / "objects" / old, destination)
    rules = dict(session_members=True, mac_conversations=True, minimum_free_bytes=32 << 20)
    settings = scratch / "rules"
    settings.write_text(json.dumps(rules))
    argv = ["/usr/bin/env", f"TMPDIR={scratch}", sys.executable, "-B", session_files.__file__,
            "--root", str(home), "--config", str(settings), "--since", "-"]
    source = dict(id="native", kind="native", incremental=True, session_delta=True, command=argv)
    profile = dict(kind="native", machine=socket.gethostname(), scope=fleet.digest(rules))
    config = dict(work=str(work), library=str(store), sources={"native": profile}, minimum_free_bytes=32 << 20)
    qualify_witness_pair.initialize(work, tokens)
    (work / "locations.lock").touch()
    database = work / "locations.db"
    incoming = scratch / "incoming"
    incoming.mkdir()
    guard()
    fleet.collect_one(source, incoming, None, reserve=32 << 20, objects=library / "objects")
    fleet.purge_filter.filter_source(incoming / "native", Path("/sessions/native"), "native", tokens)
    raw = (incoming / "native/manifest.json").read_bytes()
    check(len(json.loads(raw)["files"]) == 2, "initial-selection")
    cap = dict(stamp=fleet.now(), binding=fleet.digest(profile),
               sources={"native": dict(kind="native", sha256=sha256(raw).hexdigest())})
    sid = fleet.digest(cap)
    mount = work / "mount"
    destination = mount / sid / "sessions"
    destination.parent.mkdir()
    incoming.rename(destination)
    gaps = fleet.register_sources(work, destination, Path("/sessions"), cap, sid, sid, cap["stamp"],
                                  {"native": profile}, {}, proof="local")
    check(not any(gaps.values()), "initial-mapping")
    index = fleet.publish_latest(database, work / "config", mount)
    fleet.local_archive.publish(store, database, mount)
    fleet.require_populated_index(work, physical=True)
    fleet.save(work / "drive-index.json", dict(snapshot=sid, stamp=cap["stamp"], publication=index))
    fleet.checkpoint(database, "native", profile)
    fleet.remember(database, "native", profile, sid, raw, stamp=cap["stamp"])

    if approved_bb is not None:
        from qualify_dual_idle import exercise_pair
        return exercise_pair(scratch, config, approved_bb, tokens, argv, pairs, library, guard,
                             encrypted=encrypted)

    def read():
        guard()
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            rows = list(db.execute("SELECT source,binding,receipt,stamp,manifest FROM fleet_sources"))
            meta = published_files.checkpoint_metadata(db, rows)
            current, = rows
            heads, = meta["checkpoint_pins"]
            pubs = {s: (t, m) for s, t, m in meta["receipts"]}
            idle, = meta.get("idle_pins", [None])
            if idle:
                published_files.check_idle("native", heads[1], heads[3], idle, pubs)
            record = published_files.verify_checkpoint(heads, current, pubs, tokens, idle)
            counts = hourly_cut.checkpoints(db, dict(sources=[record]))
            check(counts["native"]["members"] == 2, "member-count")
            direct, active = published_files.receipt_heads(meta, pubs)
            return Checkpoint(heads, len(pubs), current, direct, active)

    def collect():
        guard()
        result = fleet.collect(config, "native", command=argv)
        guard()
        return result

    first = read()
    check(not collect()["files"], "initial-idle")
    idle = read()
    check(not collect()["files"], "repeat-idle")
    second = read()
    check(first.publication == idle.publication == second.publication
          and len({first.receipt, idle.receipt, second.receipt}) == 3,
          "unchanged-publication")

    # Exercise the post-removal freshness rule in isolation. No case,
    # exclusion change or deletion is needed to compare genuine receipts.
    def check_publication(saved):
        hourly_retention.require_republication(first.active, saved.active, saved.direct, {first.receipt})

    for quiet in (idle, second):
        try:
            check_publication(quiet)
        except ValueError as exc:
            if str(exc) != "pre-removal-checkpoint":
                raise
        else:
            raise ValueError("Idle receipt accepted as republication")

    def replay(db, saved, expected=None):
        _, _, receipt, stamp, manifest = saved.record
        try:
            fleet.store_checkpoint(db, "native", profile, receipt, manifest, stamp, idle=True)
        except ValueError as exc:
            if not expected or str(exc) != expected:
                raise
        else:
            check(expected is None, "accepted-invalid-replay")

    with closing(sqlite3.connect(database)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        replay(db, second)
        replay(db, idle, "Idle checkpoint did not advance")
        replay(db, first, "Idle checkpoint includes changes")
        # Interrupt the chain using an older genuine receipt in the private
        # rehearsal database. Even an exact retry must detect the mismatch.
        for assignment in ("current_receipt=?", "inventory_digest=?", "policy_digest=?",
                           "publication=?", "manifest_digest=?"):
            db.execute("SAVEPOINT detached")
            db.execute(f"UPDATE fleet_idle SET {assignment} WHERE source='native'", (idle.receipt,))
            replay(db, second, "Stale idle anchor")
            db.execute("ROLLBACK TO detached")
            db.execute("RELEASE detached")
    check(read() == second, "replay-changed-checkpoint")
    # A real zero-file delta after losing a root must leave the prior receiver
    # checkpoint usable. Restoring the source must not need another full copy.
    folder = home / pairs[0][0].parts[0]
    offline = scratch / folder.name
    folder.rename(offline)
    try:
        collect()
    except ValueError as exc:
        if str(exc) != "Idle checkpoint changed membership":
            raise
    else:
        raise ValueError("Accepted incomplete idle report")
    check(read() == second, "checkpoint-overwritten")
    offline.rename(folder)
    for name, _, new, *_ in pairs:
        shutil.copyfile(library / "objects" / new, home / name)
    check(collect()["files"] == 2, "changed-delta")
    changed = read()
    check(changed.publication != first.publication and changed.count == first.count + 1, "new-publication")
    check(not collect()["files"], "last-idle")
    last = read()
    check(last.publication == changed.publication and last.receipt != changed.receipt, "stale-head")
    check_publication(changed)
    check_publication(last)
    return dict(publications=last.count, idle_intervals=3, rejected_omission=1, changed_files=2,
                exact_replay=1, refused_replays=7, rejected_idle_publications=2, accepted_after_change=2)
