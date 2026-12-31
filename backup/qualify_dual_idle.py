"""Exercise both published-file checkpoints in one disposable receiver.

Use only the independently screened historical BB publication and its idle
successor. Optional encryption uses only new temporary local repositories.
No source database, remote job, offsite or original journal claim.
"""
import base64
from contextlib import closing
from datetime import datetime
from io import BytesIO
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zlib

from evidence_checks import source_document
import export_source
from exporters import bb_legacy, purge_filter
from hourly_recovery import check, sha
import hourly_inventory
import hourly_readback
import hourly_retention
import published_files
import session_fleet as fleet


def bb_command(folder, raw, payload, tokens, guard):
    guard()
    document = source_document("bb", "bb", raw, tokens)
    check(len(payload) == len(document["files"]), "bb-payload-count")
    folder.mkdir(mode=0o700)
    for item, encoded in zip(document["files"], payload, strict=True):
        guard()
        member = Path(item["path"])
        check(not member.is_absolute() and ".." not in member.parts, "bb-member")
        data = base64.b64decode(encoded, validate=True)
        check(len(data) == item["bytes"] and sha(data) == item["sha256"]
              and not purge_filter.mentions_in(BytesIO(data), tokens), "bb-payload")
        target = folder / member
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(data)
    with (folder / "manifest.json").open("xb") as stream:
        stream.write(raw)
    script = """import json,sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from bb_legacy import send_export
send_export(Path(sys.argv[2]), json.load(sys.stdin), None, sys.stdout.buffer)
"""
    return [sys.executable, "-I", "-B", "-c", script, str(Path(bb_legacy.__file__).parent), str(folder)]


def review(work, store, guard, previous=None, *, captures=None):
    def observe():
        policy = guard()
        with export_source.readonly(work, store) as (db, head, generation):
            meta, _ = published_files.read_metadata(db)
            anchor = published_files.anchor(db, head, generation / "manifest.jsonl", meta)
        return anchor, policy

    anchor, _ = observe()
    with BytesIO() as sink:
        package, counts = published_files.snapshot(work, store, sink, anchor, observe)
        check(set(counts) == set(published_files.SOURCES), "source-count")
        raw = hourly_inventory.canonical(package)
        packed = zlib.compress(sink.getvalue())
        view = hourly_readback.review_catalog(raw, packed, sha(raw), guard, None, previous, files_only=True)
        if captures is not None:
            captures.append((view, raw, packed))
        return view


def check_clocks(before, after, changed):
    """The independent watcher must see only the sender that checked in."""
    def times(view):
        clocks = hourly_inventory.watch_clocks(hourly_inventory.source_times(view.heads))
        return {key: datetime.fromisoformat(value) for key, value in clocks.items()}

    old, new = times(before), times(after)
    check(new[changed] > old[changed] and {k for k in new if new[k] != old[k]} == {changed},
          "wrong-source-freshness")
    try:
        hourly_readback.continuity(after.heads, before.heads)
    except ValueError as exc:
        if str(exc) != "source-rollback":
            raise
    else:
        raise ValueError("Accepted an older source receipt")


def exercise_pair(scratch, config, packet, tokens, native, pairs, library, guard, *, encrypted=False):
    work, store = Path(config["work"]), Path(config["library"])
    enrollment, profile = packet["enrollment"], packet["profile"]
    check(enrollment["policy"] == guard() and profile["kind"] == "bb"
          and fleet.digest(profile) == enrollment["kinds"]["bb"]["binding"], "bb-binding")
    initial, idle = [base64.b64decode(raw, validate=True) for raw in packet["originals"]]
    check([sha(initial), sha(idle)] == packet["approved"]["bb"], "bb-approvals")
    config["sources"]["bb"] = profile

    def collect(name, command):
        guard()
        stats = fleet.collect(config, name, command=command)
        guard()
        return stats

    before = bb_command(scratch / "bb-first", initial, packet["payload"], tokens, guard)
    check(collect("bb", before)["files"] == len(packet["payload"]) > 0, "bb-publication")
    captures = [] if encrypted else None
    first = review(work, store, guard, captures=captures)
    check(first.heads == first.direct_heads and len(first.publications) == 2, "missing-publication")
    proof = hourly_retention.freeze(first, tokens, first.receipt, guard)
    quiet = bb_command(scratch / "bb-idle", idle, [], tokens, guard)
    results = [collect("bb", quiet)]
    partial = review(work, store, guard, first)
    check_clocks(first, partial, "bb")
    results.append(collect("native", native))
    check(all(row["files"] == row["indexed"] == row["stored_bytes"] == 0
              and not row["changed"] for row in results), "unexpected-idle-work")
    second = review(work, store, guard, partial, captures=captures)
    check_clocks(partial, second, "native")
    check(first.receipt != second.receipt and first.direct_heads == second.direct_heads
          and first.sizes == second.sizes and first.observations == second.observations
          and first.publications == second.publications and first.attestations == second.attestations
          and all(second.heads[key][2] > first.heads[key][2] for key in first.heads), "idle-drift")
    for name, _, new, *_ in pairs:
        guard()
        shutil.copyfile(library / "objects" / new, scratch / "producer" / name)
    edits = collect("native", native)
    check(edits["files"] == len(pairs), "missing-edits")
    third = review(work, store, guard, second, captures=captures)
    check_clocks(second, third, "native")
    bb, native_tag = (sha(name.encode()) for name in ("bb", "native"))
    check(len(third.publications) == 3 and third.heads[bb] == second.heads[bb]
          and third.direct_heads[bb] == first.direct_heads[bb]
          and third.heads[native_tag] == third.direct_heads[native_tag] != first.direct_heads[native_tag],
          "mixed-heads")
    successors = (partial, second, third)
    for successor in successors:
        hourly_retention.verify(successor, proof, sha(proof), guard)
        try:
            hourly_retention.require_republication(first.heads, successor.heads, successor.direct_heads,
                                                   {r[0] for r in first.publications})
        except ValueError as exc:
            if str(exc) != "pre-removal-checkpoint":
                raise
        else:
            raise ValueError("Incomplete republication accepted")
    fleet.require_populated_index(work, physical=True)
    extra = encrypted_idle(scratch, store, captures, (proof, sha(proof)), guard) if encrypted else {}
    guard()
    return dict(initial_publications=len(first.publications), idle_receipts=len(second.heads),
                unchanged_objects=len(second.sizes), idle_stored_bytes=sum(r["stored_bytes"] for r in results),
                idle_indexed=sum(r["indexed"] for r in results), edits=edits["files"],
                final_publications=len(third.publications), rejected_partial_republications=len(successors),
                isolated_clock_advances=len(successors), rejected_clock_rollbacks=len(successors), **extra)


def mounted_restore(scratch, payload, witness, records, authority, head, expected, retention, guard, wire):
    """Reconstruct from two separate private mounts after the last writer exited."""
    import hourly_admission
    import hourly_ledger
    import hourly_stream

    def still_approved():
        check(guard() == authority[2], "changed-policy")

    still_approved()
    runtime = Path("/run/user") / str(os.getuid())
    with tempfile.TemporaryDirectory(dir="/tmp") as history, tempfile.TemporaryDirectory(dir=runtime) as tip:
        recovery, anchor = Path(history), Path(tip)
        mounts = (scratch, recovery, anchor)
        check(len({p.stat().st_dev for p in mounts}) == 3, "shared-review-storage")
        for directory in mounts:
            check(subprocess.check_output(["stat", "-f", "-c", "%T", directory]).strip() == b"tmpfs",
                  "require-private-memory")
        for path, data in ((recovery / "receipts.json", records),
                           (anchor / "head.json", hourly_admission.anchor_bytes(authority, head, expected))):
            with path.open("xb") as output:
                output.write(data)
            path.chmod(0o400)
        raw, trusted, verify = hourly_admission.mounted_inputs(recovery, anchor, authority, expected, still_approved)
        check(raw == records and trusted == head, "wrong-mounted-history")

        def policy():
            verify()
            return authority[2]

        # The local handles were created for this rehearsal. Never resolve
        # the central controller configuration or request a cloud credential.
        sent = hourly_stream.send_rebuilt(payload, witness, policy, scratch, raw, authority, trusted,
                                          expected, wire, files_only=True, retention=retention)
        return sent, len(hourly_ledger.receipt_rows(raw))


def encrypted_idle(scratch, store, captures, retention, guard):
    """Protect the baseline, both idle receipts and the edit in private tmpfs."""
    import hourly_ledger
    import hourly_stream
    import hourly_writer
    from qualify_hourly_recovery import TemporaryRepository
    from qualify_archive_sample import check_search

    guard()
    check(len(captures) == 3 and sum(captures[-1][0].sizes.values()) <= 32 << 20, "review-bound")
    payload, witness = (TemporaryRepository(scratch / name) for name in ("payload", "witness"))
    authority = (payload.identity, witness.identity, guard())
    spool = scratch / "spool"
    spool.mkdir(mode=0o700)
    head = hourly_inventory.start_chain(*authority)
    records = None
    committed = []
    reads = []
    for view, raw, packed in captures:
        # No cached ledger, index or verified object handles cross the restart.
        with tempfile.TemporaryDirectory(dir=scratch) as controller:
            ledger = Path(controller) / "ledger"

            def exchange(operation, *args):
                guard()
                return hourly_ledger.exchange(ledger, [operation, *authority, *args])

            previous = None
            if records is None:
                hourly_ledger.initialize(ledger, guard())
            else:
                hourly_ledger.restore_receipts(ledger, records, authority, head, guard,
                                               capture=committed[-1][2])
                previous = hourly_readback.resume(payload, witness, guard, lambda: exchange("head"),
                                                  committed, files_only=True)
            with tempfile.TemporaryDirectory(dir=spool) as stage:
                folder = Path(stage) / "hourly"
                folder.mkdir(mode=0o700)
                (folder / "objects").mkdir(mode=0o700)
                (folder / "manifests").mkdir(mode=0o700)
                for name, data in (("capture.json", raw), ("cut.z", packed)):
                    (folder / name).write_bytes(data)
                    (folder / name).chmod(0o400)
                for digest in view.sizes:
                    guard()
                    source = store / "objects" / digest
                    check(source.resolve(strict=True) == source and source.is_file(), "missing-review-object")
                    target = folder / "objects" / digest
                    shutil.copyfile(source, target)
                    target.chmod(0o400)
                row, verified, _ = hourly_writer.protect(
                    spool, folder, view.receipt, guard, payload, witness, exchange, head, committed,
                    files_only=True, previous=previous, retention=retention)
            check(verified.heads == view.heads and verified.observations == view.observations,
                  "changed-receipts")
            reads.append(verified.reread)
            committed.append((row["snapshot"], row["marker"], view.receipt))
            head = exchange("head")
            records = hourly_ledger.export_receipts(ledger, authority, head)
            del previous, verified

    baseline, quiet, changed = [item[0] for item in captures]
    check(reads == [len(baseline.sizes), 0, len(changed.sizes.keys() - quiet.sizes.keys())]
          and reads[-1] > 0, "wrong-delta")
    # Reconstruct every retained generation and recover the tip without the
    # source library or a writer ledger as an input to the recovery reader.
    destination = scratch / "restored"
    with BytesIO() as wire:
        sent, mounted = mounted_restore(scratch, payload, witness, records, authority, head, changed.receipt,
                                        retention, guard, wire)
        check(mounted == len(committed), "incomplete-mounted-history")
        wire.seek(0)
        restored = hourly_stream.receive(wire, changed.receipt, guard, destination, files_only=True,
                                         retention=retention)
    check(sent["objects"] == restored["objects"] == len(changed.sizes), "wrong-restored-set")
    work = destination / "work"
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        expected = {(r[2], r[3], r[4]) for r in changed.observations}
        current = set(db.execute("SELECT path,hash,bytes FROM search_files"))
        history = set(db.execute("SELECT path,hash,bytes FROM search_versions"))
        media = {p for p, in db.execute("SELECT hash FROM session_media WHERE plain_text=0")}
        check(current | history == {r for r in expected if r[1] not in media and r[2]}
              and len(history) >= 2, "restored-history")
        searches = check_search(work, db, sorted(current | history), guard)
        check((searches["current"], searches["historical"]) == (len(current), len(history)),
              "restored-search")
    guard()
    return dict(encrypted_generations=len(committed), mounted_generations=mounted, idle_new_objects=reads[1],
                edited_new_objects=reads[2], restored_objects=sent["objects"],
                restored_current=len(current), restored_historical=len(history),
                provider_labels=searches["searched_providers"], metadata_filters=searches["filter_checks"])
