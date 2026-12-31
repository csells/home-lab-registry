"""Private restore drill for daily gaps outside the local sample.

Only use with an independently admitted catalog and an operator-controlled
pipe to a pinned read-only publication. No producer, marker or remote write.
Intermediate messages contain private hashes and must never reach a terminal.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import hourly_cut
from hourly_recovery import audit_objects, canonical, check, parse, pin, sha
from qualify_hourly_recovery import TemporaryRepository
from qualify_published_delta import receive
from qualify_published_sample import available

BATCH_BYTES = 860 << 20


@dataclass(frozen=True)
class Transfer:
    scratch: Path
    source: object
    sink: object


def plan(outstanding, cached, receipt, review):
    selected = {h: n for h, n in sorted(outstanding.items()) if h not in cached}
    check(review.files_only and selected and cached.keys() < outstanding.keys()
          and outstanding.items() <= review.sizes.items(), "invalid-selection")
    rows = {h: [] for h in selected}
    for row in review.observations:
        if row[3] in rows:
            rows[row[3]].append(sha(canonical(row)))
    check(all(rows.values()), "missing-observation")
    request = dict(cut=pin(receipt), policy=review.policy, sizes=selected,
                   observations={k: sorted(v) for k, v in rows.items()})
    check(len(canonical(request)) < 1 << 20, "oversized-selection")
    return request


def reconcile(request, closing, records):
    """Replay operator-held acknowledgments against a separately derived plan.

    These private checksums detect omissions and changes within the rehearsal.
    They are neither signed producer receipts nor a repository commitment.
    """
    groups = list(hourly_cut.batches(request["sizes"], BATCH_BYTES))
    generation = pin(closing["generation"])
    commitment = sha(canonical(request))
    check(groups and len(records) == len(groups), "part-count")
    total = dict(objects=len(request["sizes"]), bytes=sum(request["sizes"].values()), batches=len(groups))
    check(canonical(closing) == canonical(dict(request=commitment, generation=generation, **total)),
          "different-drill")
    for i, (group, record) in enumerate(zip(groups, records, strict=True)):
        frame = dict(generation=generation, sequence=i, batch=group)
        proof = dict(restored=sha(canonical(frame)), objects=len(group), size=sum(group.values()))
        check(canonical(record) == canonical(dict(request=commitment, proof=proof)), "wrong-part")
    return dict(**total, offsite=False, restore_verified=False)


def restore_part(root, batch, frame, source, guard):
    """Drop unencrypted input before restoring from a fresh local repository."""
    guard()
    check(shutil.disk_usage(root).free > 2 * sum(batch.values()) + (256 << 20), "short-scratch")
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        private = Path(scratch)
        with tempfile.TemporaryDirectory(dir=private) as outgoing:
            objects = Path(outgoing) / "objects"
            objects.mkdir(mode=0o700)
            receive(source, objects, batch, guard)
            check(source.readline(128) == canonical(dict(confirmed=sha(canonical(frame)))) + b"\n",
                  "unconfirmed-transfer")
            guard()
            repo = TemporaryRepository(private / "repository")
            sid = repo.append("--tag", "private-partial-review", "objects", cwd=outgoing)
        guard()
        check(not Path(outgoing).exists() and repo.listing()[sid]["tags"] == ["private-partial-review"],
              "wrong-scope")
        target = private / "restored"
        repo.execute("restore", sid, "--target", str(target))
        check({p.name for p in target.iterdir()} == {"objects"}, "extra-root")
        audit_objects(target / "objects", batch, guard=guard)
    check(not private.exists(), "scratch-retained")
    guard()


def recover(transfer, caches, outstanding, receipt, review, guard):
    root, source, sink = transfer.scratch, transfer.source, transfer.sink
    check(not sink.isatty() and not source.isatty() and os.geteuid() != 0
          and not Path("/proc/swaps").read_text().splitlines()[1:], "unsafe-guest")
    check(root.resolve(strict=True) == root and not any(root.iterdir())
          and root.stat().st_uid == os.geteuid() and not root.stat().st_mode & 0o077
          and subprocess.check_output(["stat", "-f", "-c", "%T", root]).strip() == b"tmpfs",
          "private-scratch")

    def send(row):
        guard()
        data = canonical(row) + b"\n"
        check(sink.write(data) == len(data), "short-write")
        sink.flush()

    guard()
    request = plan(outstanding, available(caches, outstanding), receipt, review)
    groups = list(hourly_cut.batches(request["sizes"], BATCH_BYTES))
    send(request)
    binding = parse(source.readline(256))
    generation = pin(binding["generation"])
    check(binding["request"] == sha(canonical(request)), "wrong-request")
    # The operator may omit earlier verified batches. Never count those
    # toward this run, even if the same generation is still available.
    start = binding["start"]
    check(type(start) is int and 0 <= start < len(groups), "invalid-start")
    verified = {}
    for index, batch in enumerate(groups[start:], start):
        frame = dict(generation=generation, sequence=index, batch=batch)
        send(frame)
        restore_part(root, batch, frame, source, guard)
        check(verified.keys().isdisjoint(batch), "duplicate-object")
        verified.update(batch)
        send(dict(restored=sha(canonical(frame)), objects=len(batch), size=sum(batch.values())))
    if start == 0:
        check(verified == request["sizes"], "missing-object")
    send(dict(received=len(verified)))
    check(source.readline(128) == canonical(dict(complete=generation)) + b"\n" and not source.read(1),
          "incomplete-export")
    guard()
    return dict(objects=len(verified), bytes=sum(verified.values()), batches=len(groups)-start,
                skipped_batches=start, offsite=False, restore_verified=False)
