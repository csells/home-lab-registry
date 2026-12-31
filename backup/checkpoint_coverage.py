"""Compare a daily recovery shortfall with a witnessed hourly file catalog.

Run only in private staging. The old comparison contains hashed locators,
not the original ownership and link records. Check the latter through the
hourly catalog admission rules. Never credit inventory as a byte readback.
"""
from collections import defaultdict
from datetime import datetime, timezone

import checkpoint_proofs
import checkpoint_supplement
from hourly_recovery import audit_objects, check, parse, sha, canonical
import policy_witness
from qualify_published_delta import admit


def baseline(folder, policy):
    origins = {}
    for name, imported in (("published", True), ("direct1015", False)):
        with (folder / name).open("rb") as stream:
            header, rows = checkpoint_proofs.read(stream)
        check(header["policy"] == policy, "different-policy")
        for sid, member, checksum, size, path in rows:
            key = sid, member
            check(key not in origins, "ambiguous-locator")
            origins[key] = imported, checksum, size, path, header["heads"][sid]
    return origins


def compare(origins, outstanding, review, guard):
    """Require every earlier observation, even when other rows share its bytes."""
    guard()
    check(review.files_only and outstanding and outstanding.items() <= review.sizes.items(),
          "missing-revision")
    manifests = {(sid, digest) for sid, proof, digest in review.attestations if proof == "local"}
    pending = origins.copy()
    roles = defaultdict(set)
    matches = 0
    for i, (sid, member, path, checksum, size, original, owner, _) in enumerate(review.observations):
        if i % 2048 == 0:
            guard()
        key = sid, checkpoint_proofs.digest(member if original is None else original)
        if key not in origins:
            continue
        check(key in pending, "ambiguous-mapping")
        imported, prior, length, location, manifest = pending.pop(key)
        check((sid, manifest) in manifests, "missing-publication")
        check((original is not None) == imported and (checksum, size) == (prior, length)
              and checkpoint_proofs.digest(path) == location, "changed-mapping")
        if checksum in outstanding:
            matches += 1
            provider = owner.partition(":")[0]
            if provider == "codex" and path.endswith("/metadata.json"):
                provider = "codex_metadata"
            roles[checksum].add(provider if provider in {
                "bb", "claude", "claude-code", "codex", "codex_metadata", "goose", "pi"
            } else "other")
    check(not pending and roles.keys() == outstanding.keys(), "missing-mapping")
    groups = defaultdict(list)
    for checksum, providers in roles.items():
        groups[next(iter(providers)) if len(providers) == 1 else "shared"].append(outstanding[checksum])
    guard()
    return dict(baseline_observations=len(origins), outstanding_observations=matches,
                outstanding_objects=len(outstanding), outstanding_bytes=sum(outstanding.values()),
                by_role={k: dict(objects=len(v), bytes=sum(v)) for k, v in sorted(groups.items())},
                restore_verified=False)


def recovery_scope(review, origins, outstanding, evidence, guard, *, additional=frozenset()):
    """Partition the entire admitted cut, including revisions newer than the baseline.

    A journal may prove a byte match via a projection even if the raw file
    was never declared. Separate evidence has not been replayed here.
    No category certifies that the offsite archive can be restored.
    """
    from drive_inventory import timestamp

    guard()
    sizes = review.sizes
    base = evidence["baseline"]
    check(review.files_only and review.policy == evidence["policy"], "different-policy")
    check(base.items() <= sizes.items() and outstanding.items() <= base.items()
          and {row[1]: row[2] for row in origins.values()} == base, "different-baseline")
    declared = set()
    for table in evidence["declarations"].values():
        guard()
        for h, n in table.items():
            if h in sizes:
                check(type(n) is int and sizes[h] == n, "wrong-declared-length")
                declared.add(h)
    witnessed, separate = evidence["witnessed"], evidence["separate"]
    check((witnessed | separate) <= base.keys() and not declared.intersection(outstanding),
          "different-daily-scope")
    added = sizes.keys() - base.keys()
    check(additional <= added - declared, "unexpected-projection")
    groups = dict(journal_match=witnessed, separate_evidence=separate,
                  baseline_declared=(declared & base.keys()) - witnessed - separate,
                  baseline_unresolved=set(outstanding), new_declared=added & declared,
                  new_projection=additional, new_unmatched=added - declared - additional)
    check(sum(map(len, groups.values())) == len(sizes) and set().union(*groups.values()) == sizes.keys(),
          "overlapping-or-incomplete-evidence")

    # Match hourly_cut.ORDER, including its deterministic tie breakers.
    stamps = {sid: stamp for sid, stamp, _ in review.publications}
    after = {sid for sid, stamp in stamps.items() if timestamp(stamp) > timestamp(evidence["stamp"])}
    latest, seen, earlier = {}, set(), set()
    for i, (sid, member, path, h, n, original, _, _) in enumerate(review.observations):
        if i % 2048 == 0:
            guard()
        check(sizes.get(h) == n and sid in stamps, "unknown-observation")
        seen.add(h)
        if sid not in after:
            earlier.add(h)
        rank = stamps[sid], sid
        locator = member if original is None else original
        old = latest.get(path)
        if old is None or rank > old[0] or (rank == old[0] and locator < old[1]):
            latest[path] = rank, locator, h
    check(seen == sizes.keys(), "unreferenced-object")
    current = {entry[2] for entry in latest.values()}

    def measure(keys):
        return dict(objects=len(keys), bytes=sum(sizes[h] for h in keys))

    def breakdown(keys):
        return dict(**measure(keys), latest=measure(keys & current),
                    historical_only=measure(keys - current), first_after_daily=measure(keys - earlier))

    guard()
    return dict(eligible=breakdown(seen), daily_captures=len(evidence["declarations"]),
                paths=len(latest), observations=len(review.observations),
                groups={key: breakdown(values) for key, values in groups.items()},
                without_match=breakdown(groups["baseline_unresolved"] | groups["new_unmatched"]),
                restore_verified=False)


def private_readback(root, caches, outstanding, raw, packed, guard):
    """Recover just the available shortfall from a disposable encrypted copy."""
    import os
    from pathlib import Path
    import subprocess
    import hourly_readback
    from qualify_published_sample import available, encrypt

    check(os.geteuid() != 0 and not Path("/proc/swaps").read_text().splitlines()[1:], "unsafe-guest")
    check(root.resolve(strict=True) == root and not any(root.iterdir())
          and root.stat().st_uid == os.geteuid() and not root.stat().st_mode & 0o077
          and subprocess.check_output(["stat", "-f", "-c", "%T", root]).strip() == b"tmpfs",
          "private-scratch")
    guard()
    source = available(caches, outstanding)
    selected = {h: outstanding[h] for h in source}
    repo, sid = encrypt(root, source, parse(raw), packed, outstanding, guard)
    try:
        hourly_readback.verify(repo, sid, sha(raw), guard, files_only=True)
    except ValueError as exc:
        check(str(exc) == "wrong-members", "unexpected-refusal")
    else:
        raise ValueError("partial-accepted")
    guard()
    repo.execute("restore", sid, "--target", str(root))
    guard()
    restored = root / "hourly"
    check((restored / "capture.json").read_bytes() == raw and (restored / "cut.z").read_bytes() == packed,
          "changed-catalog")
    audit_objects(restored / "objects", selected, guard=guard)
    return dict(objects=len(selected), bytes=sum(selected.values()),
                partial_refused=True, offsite=False)


def qualify(folder, witness, operation, catalog, authority, *, scratch=None, caches=(), transfer=None,
            verify_additions=False):
    check(scratch is None or transfer is None, "choose-one-source")
    with (catalog / "package.z").open("rb") as stream:
        receipt = sha(canonical(parse(stream.readline(65536))["package"]))
    with policy_witness.continuous(authority, cut=receipt):
        review, raw, packed = admit(catalog, authority)

        def guard():
            policy = policy_witness.current(authority, cut=receipt)
            check(policy == review.policy, "changed-policy")
            return policy

        origins = baseline(folder, review.policy)
        guard()
        evidence = {}
        summary, outstanding = checkpoint_supplement.reconcile(
            folder, witness, operation, datetime.now(timezone.utc), evidence=evidence)
        check(summary["remaining"] == dict(objects=len(outstanding), bytes=sum(outstanding.values())),
              "changed-shortfall")
        result = compare(origins, outstanding, review, guard)
        matched = (checkpoint_supplement.verify_additions(folder, operation, review, evidence, guard)
                   if verify_additions else {})
        result["full_scope"] = recovery_scope(review, origins, outstanding, evidence, guard,
                                               additional=set(matched))
        if scratch is not None:
            result["private_readback"] = private_readback(scratch, caches, outstanding, raw, packed, guard)
        if transfer is not None:
            from qualify_checkpoint_batches import recover
            result["additional_readback"] = recover(transfer, caches, outstanding, receipt, review, guard)
        return result
