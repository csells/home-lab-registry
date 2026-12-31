"""Private recovery drill for changes between two witnessed published catalogs.

The operator connects the private binary pipes to a read-only publication
reader. Only the initial and final aggregate counts are suitable for reporting.
This partial repository never issues a marker or supplies a reuse baseline.
"""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import hourly_cut
import hourly_readback
from hourly_recovery import audit_objects, canonical, check, parse, pin, sha
import policy_witness
import session_seed


def admit(root, authority, previous=None):
    with (root / "package.z").open("rb") as stream:
        package = parse(stream.readline(65536))["package"]
        packed = stream.read((385 << 20) + 1)
    raw = canonical(package)
    receipt = sha(raw)
    check(len(packed) <= 385 << 20 and package["anchor"] == parse((root / "sourceAnchor").read_bytes()),
          "invalid-review")

    def policy():
        return policy_witness.current(authority, cut=receipt)

    with policy_witness.continuous(authority, cut=receipt):
        check(all((root / tag).read_text().strip() == policy() for tag in ("before", "after")),
              "different-policy")
        review = hourly_readback.review_catalog(raw, packed, receipt, policy, None, previous, files_only=True)
    return review, raw, packed


def check_receipt_pair(prior, current, current_policy):
    """Fast regression drill on two digest-only projections, never recovery evidence."""
    import published_files

    policy = pin(current_policy())

    def validate(meta):
        check(meta["policy_digest"] == policy == current_policy(), "different-policy")
        receipts = published_files.check_heads(meta)
        check(len(receipts) == len(meta["receipts"]), "duplicate-publication")
        direct, active = published_files.receipt_heads(meta, receipts)
        return receipts, direct, active

    previous, old_direct, before = validate(prior)
    latest, new_direct, after = validate(current)
    check(previous.items() <= latest.items(), "lost-publication")
    checked = check_republication(before, after, old_direct, new_direct, previous.keys())
    check(current_policy() == policy, "different-policy")
    return dict(added_publications=len(latest) - len(previous),
                sources_advanced=checked, refused_partial=checked)


def check_republication(before, after, previous_direct, current_direct, snapshots):
    """Check two genuine, changed source publications without making a removal plan."""
    import hourly_retention

    hourly_readback.continuity(before, after)
    hourly_retention.require_republication(before, after, current_direct, snapshots)
    # Keep the new active clocks while withholding one direct publication.
    # This is a rejection check, never a new catalog or a case receipt.
    check(previous_direct.keys() == current_direct.keys(), "different-source-set")
    for name, old in previous_direct.items():
        partial = dict(current_direct)
        partial[name] = old
        try:
            hourly_retention.require_republication(before, after, partial, snapshots)
        except ValueError as exc:
            check(str(exc) == "pre-removal-checkpoint", "unexpected-refusal")
        else:
            raise ValueError("Accepted old publication")
    return len(current_direct)


def check_retained_predecessor(view, proof, current_policy, scratch):
    """Reject missing history before looking for a successor in an empty spool."""
    from dataclasses import replace
    import hourly_writer

    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        folder = Path(tmp) / "hourly"
        folder.mkdir(mode=0o700)

        def expect(previous, reason):
            try:
                hourly_writer.preflight(folder, view.receipt, current_policy, previous=previous,
                                        files_only=True, retention=proof)
            except ValueError as exc:
                if str(exc) != reason:
                    raise
            else:
                raise ValueError("Empty spool accepted")

        # Only a valid predecessor may reach the empty spool check.
        expect(view, "wrong-layout")
        for field in ("observations", "attestations", "publications"):
            rows = getattr(view, field)
            expect(replace(view, **{field: rows - {next(iter(rows))}}), "changed-survivors")
        check(not any(folder.iterdir()), "unexpected-spool-write")
    return 3


def plan(old, new):
    check(old.policy == new.policy and old.sizes.items() < new.sizes.items()
          and old.observations < new.observations, "no-increment")
    additions = new.sizes.keys() - old.sizes.keys()
    selected = {h: new.sizes[h] for h in additions}
    check(len(selected) <= 256 and 0 < sum(selected.values()) <= 1 << 30, "private-drill-limit")
    rows = {h: [] for h in selected}
    for observation in new.observations - old.observations:
        h = observation[3]
        if h in selected:
            rows[h].append(sha(canonical(observation)))
    check(all(rows.values()) and sum(map(len, rows.values())) <= 512, "unbound-increment")
    return selected, {h: sorted(hashes) for h, hashes in rows.items()}


def receive(stream, objects, batch, guard):
    remaining = set(batch)
    while remaining:
        guard()
        line = stream.readline(66)
        check(len(line) == 65 and line.endswith(b"\n"), "short-header")
        h = pin(line[:-1].decode("ascii"))
        check(h in remaining, "unrequested-member")
        remaining.remove(h)
        size = batch[h]
        digest = hashlib.sha256()
        with (objects / h).open("xb") as target:
            while size:
                guard()
                block = stream.read(min(size, 1 << 20))
                check(block, "truncated-member")
                if not target.tell():
                    session_seed.check_header(block[:32])
                digest.update(block)
                check(target.write(block) == len(block), "short-write")
                size -= len(block)
            check(digest.hexdigest() == h, "changed-member")
            os.fchmod(target.fileno(), 0o400)
        guard()


def run(prior, prior_authority, latest, authority, source, sink, root):
    from qualify_hourly_recovery import TemporaryRepository

    check(os.geteuid() != 0 and not Path("/proc/swaps").read_text().splitlines()[1:], "unswapped-guest")
    check(root.resolve(strict=True) == root and root.stat().st_uid == os.geteuid()
          and not root.stat().st_mode & 0o077 and not any(root.iterdir()), "private-scratch")
    check(subprocess.check_output(["stat", "-f", "-c", "%T", root]).strip() == b"tmpfs", "memory-only")
    os.environ.update(HOME=str(root), TMPDIR=str(root), XDG_CACHE_HOME=str(root), XDG_CONFIG_HOME=str(root))
    tempfile.tempdir = str(root)
    old, _, _ = admit(prior, prior_authority)
    new, raw, packed = admit(latest, authority, old)
    selected, rows = plan(old, new)
    count = sum(selected.values())
    check(shutil.disk_usage(root).free > 2 * (count + len(packed)) + (256 << 20), "insufficient-memory")
    expected = sha(raw)

    def guard():
        policy = policy_witness.current(authority, cut=expected)
        check(new.policy == policy, "policy-changed")
        return policy

    def send(frame):
        guard()
        data = canonical(frame) + b"\n"
        check(sink.write(data) == len(data), "operator-write")
        sink.flush()

    with policy_witness.continuous(authority, cut=expected):
        send(dict(cut=expected, previous=sha(canonical(sorted(old.sizes.items()))),
                  policy=guard(), sizes=selected, observations=rows))
        generation = pin(parse(source.readline(128))["generation"])
        groups = list(hourly_cut.batches(selected))
        with tempfile.TemporaryDirectory(dir=root) as outgoing:
            folder = Path(outgoing) / "hourly"
            objects = folder / "objects"
            objects.mkdir(mode=0o700, parents=True)
            (folder / "manifests").mkdir(mode=0o700)
            (folder / "capture.json").write_bytes(raw)
            (folder / "cut.z").write_bytes(packed)
            for index, batch in enumerate(groups):
                frame = dict(generation=generation, sequence=index, batch=batch)
                send(frame)
                receive(source, objects, batch, guard)
                check(source.readline(128) == canonical(dict(confirmed=sha(canonical(frame)))) + b"\n",
                      "unconfirmed-transfer")
            send(dict(received=len(selected)))
            check(source.readline(128) == canonical(dict(complete=generation)) + b"\n"
                  and not source.read(1), "incomplete-export")
            guard()
            repo = TemporaryRepository(root / "private")
            sid = repo.append("--tag", "private-partial-review", "hourly", cwd=outgoing)
        guard()
        check(not Path(outgoing).exists() and repo.listing()[sid]["tags"] == ["private-partial-review"],
              "wrong-scope")
        try:
            hourly_readback.verify(repo, sid, expected, guard, files_only=True)
        except ValueError as exc:
            check(str(exc) == "wrong-members", "unexpected-refusal")
        else:
            raise ValueError("partial-accepted")
        guard()
        repo.execute("restore", sid, "--target", str(root))
        restored = root / "hourly"
        check((restored / "capture.json").read_bytes() == raw and (restored / "cut.z").read_bytes() == packed,
              "changed-catalog")
        audit_objects(restored / "objects", selected, guard=guard)
        guard()
        return dict(objects=len(selected), batches=len(groups), restored_bytes=count,
                    observations=sum(map(len, rows.values())), full_restore_refused=True, offsite=False)
