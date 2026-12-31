"""Read-only conservation check for a replacement published-files repository.

Freeze while the old catalog is still eligible. After a policy change use
only the separately pinned, digest-only result. Never reopen denied history,
infer removal authority, mutate a repository or certify physical retirement.
"""
from datetime import datetime
import hashlib
import os
from pathlib import Path
import stat

from exporters.purge_filter import observation_token
import hourly_cut
import hourly_readback
from hourly_recovery import canonical, check, parse, pin, sha
import producer_policy


def configured(config, supplied=None):
    """A controller-pinned baseline cannot be skipped by omitting a call argument."""
    if "retention" not in config:
        return supplied
    settings = config["retention"]
    check(set(settings) == {"path", "sha256"}, "retention-settings")
    expected = pin(settings["sha256"])
    path = Path(settings["path"])
    check(path.is_absolute() and path.resolve(strict=True) == path, "retention-path")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        check(stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.geteuid())
              and not info.st_mode & 0o077 and 0 < info.st_size <= 64 << 20, "retention-file")
        raw = stream.read(info.st_size + 1)
        check(len(raw) == info.st_size and sha(raw) == expected, "wrong-retention-proof")
    check(supplied is None or supplied == (raw, expected), "conflicting-retention-proof")
    return raw, expected


def _commit(rows, guard):
    # Include every occurrence, including duplicate content and shared files.
    digests = []
    for i, row in enumerate(rows):
        if i % 2048 == 0:
            guard()
        digests.append(hashlib.sha256(canonical(row)).digest())
    return [len(digests), sha(b"".join(sorted(digests)))]


def _history(view, snapshots, rows, guard):
    return dict(
        publications=_commit((r for r in view.publications if r[0] in snapshots), guard),
        attestations=_commit((r for r in view.attestations if r[0] in snapshots), guard),
        observations=_commit(rows, guard),
    )


def _scope(approved):
    if approved is None:
        return set(), set(), None, 0
    # Only the operator holding the original library lock can supply the
    # freshly recomputed plan. Never load an alleged plan from the backup.
    job, expected = approved
    check(pin(job["digest"]) == pin(expected), "unbound-case")
    scope = job["scope"]
    check(scope["histories"] == {}, "shared-rewrite-requires-separate-proof")
    rows = set(map(tuple, job["rows"]))
    check(rows and len(rows) == len(job["rows"]) == job["observations"], "case-count")
    tokens = set(map(pin, scope["tokens"]))
    check(len(tokens) == len(scope["tokens"]) and pin(job["thread"]) in tokens, "case-policy")
    check({sid for _, _, _, sid in rows} == set(scope["snapshots"]), "case-publications")
    for _, member, digest, _ in rows:
        check(observation_token(member, pin(digest)) in tokens, "unreviewed-member")
    return rows, tokens, expected, job["shared_files_kept"]


def freeze(view, tokens, expected, current_policy, *, approved=None):
    """Require the latest admitted pre-change view and its independent receipt."""
    def guard():
        check(current_policy() == view.policy, "changed-policy")

    guard()
    check(view.files_only is True and view.receipt == pin(expected), "wrong-baseline")
    check(producer_policy.digest(tokens) == view.policy, "wrong-exclusions")
    remove, extra, case, shared = _scope(approved)
    future = set(tokens) | extra
    check(case is None or future > set(tokens), "unchanged-case-policy")
    survivors, retained, removed = [], set(), set()
    for i, row in enumerate(view.observations):
        if i % 2048 == 0:
            guard()
        sid, member, path, digest, size, origin, owner, links = row
        key = path, member, digest, sid
        if key in remove:
            remove.remove(key)
            removed.add(digest)
            continue
        if case is not None:
            # A denial extending beyond the approved rows must halt the
            # comparison. It cannot silently enlarge the set of omissions.
            hourly_cut.allowed(path, member, digest, size, origin, owner, future)
            producer_policy.validate_links(links, future, owner)
        retained.add(digest)
        survivors.append(row)
    check(not remove and survivors, "case-not-in-baseline")
    check(len(removed & retained) == shared, "changed-shared-ownership")
    snapshots = {sid for sid, _, _ in view.publications}
    result = canonical(dict(
        version=1, baseline=expected, case=case, policy=producer_policy.digest(future),
        snapshots=sorted(snapshots), history=_history(view, snapshots, survivors, guard),
        heads={s: [b, sid, t.isoformat()] for s, (b, sid, t) in sorted(view.heads.items())},
        absent=sorted(sha(h.encode()) for h in removed - retained),
        shared=len(removed & retained),
    ))
    guard()
    return result


def _absent(view, denied, guard):
    if denied:
        objects = view.sizes if isinstance(view, hourly_readback.Catalog) else view.objects
        for i, digest in enumerate(objects):
            if i % 2048 == 0:
                guard()
            check(sha(digest.encode()) not in denied, "retired-object-returned")


def require_republication(before, after, direct, snapshots):
    """A new idle receipt must not stand in for a post-removal publication."""
    check(before and before.keys() == direct.keys() == after.keys(), "changed-sources")
    for source, (binding, receipt, stamp) in before.items():
        bound, publication, published = direct[source]
        check(bound == binding, "changed-binding")
        check(publication not in snapshots and publication != receipt and published > stamp
              and after[source][1] != receipt, "pre-removal-checkpoint")
    hourly_readback.continuity(direct, after)


def verify(view, raw, expected, current_policy):
    """Compare an admitted successor with the independently retained proof."""
    check(sha(raw) == pin(expected), "wrong-retention-proof")
    prior = parse(raw)
    check(prior["version"] == 1 and view.files_only is True, "wrong-retention-profile")

    def guard():
        check(current_policy() == view.policy == prior["policy"], "changed-policy")

    guard()
    heads = {s: (b, sid, datetime.fromisoformat(t)) for s, (b, sid, t) in prior["heads"].items()}
    hourly_readback.continuity(heads, view.heads)
    snapshots = set(prior["snapshots"])
    if prior["case"] is not None:
        require_republication(heads, view.heads, view.direct_heads, snapshots)
    rows = (r for r in view.observations if r[0] in snapshots)
    check(_history(view, snapshots, rows, guard) == prior["history"], "changed-survivors")
    denied = set(prior["absent"])
    _absent(view, denied, guard)
    guard()
    return dict(preserved=prior["history"]["observations"][0], shared=prior["shared"],
                absent=len(denied), retirement_verified=False)
