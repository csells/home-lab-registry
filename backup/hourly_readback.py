"""Controller readback of a pending hourly copy. No writes or repository keys on the receiver."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import io
import os
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import zlib

from browse import complete, restic
import export_source
import hourly_cut
import hourly_inventory
from hourly_recovery import check, parse, pin, sha


def catalog(packed, observations):
    """Limit decompression to the metadata and row bounds of the cut format."""
    check(type(observations) is int and 0 < observations <= 300000, "invalid-count")
    limit = min(384 << 20, (64 << 20) + 65536 * observations)
    decoder = zlib.decompressobj()
    stream = io.BytesIO()
    while True:
        block = decoder.decompress(packed, min(limit + 1, 1 << 20))
        limit -= len(block)
        check(limit >= 0, "catalog-bound")
        stream.write(block)
        if decoder.eof:
            check(not decoder.unused_data, "trailing-catalog")
            break
        packed = decoder.unconsumed_tail
        check(packed, "truncated-catalog")
    stream.seek(0)
    return stream


def tree(repo, sid, folder):
    rows = repo.read_json("cat", "tree", pin(sid) + ":" + folder)["nodes"]
    if rows is None:
        rows = []
    nodes = {item["name"]: item for item in rows}
    check(len(rows) == len(nodes), "duplicate-entry")
    return nodes


def files(repo, sid, folder, sizes):
    nodes = tree(repo, sid, folder)
    check(nodes.keys() == sizes.keys(), "wrong-members")
    fingerprints = {}
    for name, item in nodes.items():
        check(item["type"] == "file" and not item["mode"] & 0o222 and
              item.get("links", 1) == 1 and item.get("size", 0) == sizes[name], "unsafe-member")
        blobs = tuple(pin(d) for d in item.get("content") or ())
        check(bool(blobs) == bool(sizes[name]), "blob-count")
        fingerprints[pin(name)] = sizes[name], blobs
    return fingerprints


def verify_stream(stream, digest, size, guard, emit=None):
    hasher = hashlib.sha256()
    while size:
        guard()
        block = stream.read(min(size, 8 << 20))
        check(block, "short-object")
        if emit is not None:
            emit(block)
        hasher.update(block)
        size -= len(block)
    check(not stream.read(1) and hasher.hexdigest() == digest, "object-mismatch")


def _restore(repo, selector, target, guard, *options):
    with restic(repo.entry, "--no-cache", "--quiet", "restore", selector,
                "--overwrite", "never", "--target", str(target), *options) as proc:
        while True:
            guard()
            try:
                proc.communicate(timeout=2)
                break
            except subprocess.TimeoutExpired:
                continue
        complete(proc)
    guard()


def _verify_delta(repo, sid, pending, scratch, guard):
    """Group small changes by pack without writing the entire archive to scratch."""
    from hourly_recovery import audit_objects

    guard()
    info = scratch.lstat()
    check(scratch.resolve(strict=True) == scratch and stat.S_ISDIR(info.st_mode)
          and info.st_uid == os.geteuid() and not info.st_mode & 0o077, "unsafe-scratch")
    # Keep oversized members on the streaming path. The pattern list contains
    # only literal validated digests, never caller-controlled paths or globs.
    limit = 512 << 20

    def flush(batch):
        guard()
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            root = scratch / os.path.basename(tmp)
            names = root / "include"
            names.write_text("".join("/" + pin(name) + "\n" for name in batch))
            target = root / "objects"
            target.mkdir(mode=0o700)
            _restore(repo, pin(sid) + ":/hourly/objects", target, guard, "--include-file", str(names))
            audit_objects(target, batch, guard=guard)

    batch = {}
    total = 0
    for name, size in pending.items():
        if size > limit:
            verify_objects(repo, sid, {name: size}, False, guard)
            continue
        if total + size > limit or len(batch) >= 1024:
            flush(batch)
            batch = {}
            total = 0
        batch[name] = size
        total += size
    if batch:
        flush(batch)
    guard()


def verify_objects(repo, sid, pending, entire, guard, emit=None, *, scratch=None):
    # Stream a baseline in one process. A successor reads only changed content.
    if entire:
        remaining = pending.copy()
        with restic(repo.entry, "dump", sid + ":/hourly/objects", "/") as proc:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
                for item in archive:
                    name = pin(item.name)
                    check(item.isfile() and item.size == remaining.pop(name, None), "archive-entry")
                    if emit is not None:
                        emit(name.encode() + b"\n")
                    with archive.extractfile(item) as stream:
                        verify_stream(stream, name, item.size, guard, emit)
            check(not remaining, "missing-objects")
            # Drain any trailing tar padding before requiring a clean exit.
            check(not proc.stdout.read(65536).strip(b"\0") and not proc.stdout.read(1), "archive-tail")
            complete(proc)
    elif scratch is not None and len(pending) > 1:
        check(emit is None, "cannot-batch-relay")
        _verify_delta(repo, sid, pending, scratch, guard)
    else:
        for name, size in pending.items():
            guard()
            with restic(repo.entry, "dump", sid, "--", "/hourly/objects/" + name) as proc:
                verify_stream(proc.stdout, name, size, guard)
                complete(proc)


@dataclass(frozen=True)
class Predecessor:
    """Content identities for comparison only. No new byte verification."""
    repository: str
    snapshot: str
    receipt: str
    policy: str
    objects: dict
    observations: frozenset
    history: frozenset
    publications: frozenset
    attestations: frozenset
    heads: dict
    direct_heads: dict
    files_only: bool


@dataclass(frozen=True)
class Verified(Predecessor):
    """A candidate whose new content has passed readback."""
    reread: int


def continuity(before, after):
    """A growing archive must not mask a rolled back source checkpoint."""
    check(before and before.keys() == after.keys(), "changed-sources")
    for source, (binding, sid, stamp) in before.items():
        bound, receipt, when = after[source]
        check(bound == binding, "changed-binding")
        check(when == stamp if receipt == sid else when > stamp, "source-rollback")


def resume(payload, witness, current_policy, head, pairs, *, files_only):
    """Recover prior blob identities from an independently committed snapshot.

    Restic snapshot IDs commit to immutable trees and blob IDs. Never infer a
    reusable predecessor from cache files, a candidate or a listing alone.
    """
    policy = pin(current_policy())
    chain = pin(head())
    pairs = tuple(tuple(row) for row in pairs)

    def guard():
        check(current_policy() == policy, "changed-policy")
        return policy

    def tip():
        return hourly_inventory.pinned_tip(payload, witness, guard, pairs, chain)

    row = tip()
    check(row["files_only"] is files_only, "wrong-scope")
    prior = _read(payload, row["snapshot"], row["receipt"], guard, None, files_only, None, metadata_only=True)
    if "source_times" in row:
        check(row["source_times"] == hourly_inventory.source_times(prior.heads), "wrong-receipt-times")
    check(tip() == row and head() == chain, "changed-head")
    guard()
    return prior


def resume_configured(history, chain, expected, *, files_only):
    """Controller only. Both pins are supplied by separate custody."""
    import hourly_ledger
    import hourly_retention

    check("hourly_history" in history, "unconfigured-hourly")
    retention = hourly_retention.configured(history["hourly_history"])
    payload, witness, policy, ledger = hourly_inventory._repositories(
        history["hourly_history"], history["purge_policy"])
    authority = (payload.identity, witness.identity, policy())
    pairs = parse(hourly_ledger.export_receipts(ledger, authority, pin(chain)))["receipts"]
    check(pairs[-1][2] == pin(expected), "wrong-receipt")

    def head():
        check(hourly_ledger.head(ledger, authority) == chain and policy() == authority[2], "changed-head")
        return chain

    result = resume(payload, witness, policy, head, pairs, files_only=files_only)
    if retention is not None:
        hourly_retention.verify(result, *retention, policy)
        head()
    return result


def verify(repo, sid, expected, current_policy, previous=None, *, files_only=False, relay=None, scratch=None):
    """Require exact storage, lineage and current authority before issuing a marker."""
    return _read(repo, sid, expected, current_policy, previous, files_only, relay, metadata_only=False,
                 scratch=scratch)


def restore_published(repo, sid, expected, current_policy, destination, *, retention):
    """Read an entire published-files snapshot into fresh private quarantine.

    Restic restore groups reads by pack. On object storage this avoids a
    separate range request for every file in a sequential tar dump. Admit
    the remote tree first, then check the materialized bytes independently.
    A failed attempt leaves an unverified directory and cannot be resumed
    by pointing this operation at an existing directory.
    """
    return _read(repo, sid, expected, current_policy, None, True, None,
                 metadata_only=False, destination=destination, retention=retention)


def _materialize(repo, sid, destination, raw, packed, sizes, guard):
    from hourly_recovery import audit_objects

    guard()
    parent = destination.parent
    info = parent.lstat()
    check(parent.resolve(strict=True) == parent and stat.S_ISDIR(info.st_mode)
          and info.st_uid == os.geteuid() and not info.st_mode & 0o077, "unsafe-parent")
    destination.mkdir(mode=0o700)
    _restore(repo, pin(sid), destination, guard, "--verify")

    def directory(path, names):
        check(stat.S_ISDIR(path.lstat().st_mode) and {p.name for p in path.iterdir()} == names,
              "wrong-restored-layout")

    directory(destination, {"hourly"})
    folder = destination / "hourly"
    directory(folder, {"objects", "manifests", "capture.json", "cut.z"})
    directory(folder / "manifests", set())
    for name, expected in (("capture.json", raw), ("cut.z", packed)):
        path = folder / name
        info = path.lstat()
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == len(expected)
              and path.read_bytes() == expected, "restored-catalog-mismatch")
    audit_objects(folder / "objects", sizes, guard=guard)
    guard()


@dataclass(frozen=True)
class Catalog:
    """A validated inventory. Presence and readability of bytes are separate checks."""
    policy: str
    sizes: dict
    manifests: dict
    observations: frozenset
    history: frozenset
    publications: frozenset
    attestations: frozenset
    heads: dict
    direct_heads: dict
    files_only: bool
    receipt: str


def review_catalog(raw, packed, expected, current_policy, manifest, previous=None, *, files_only):
    """Use the same admission rules before upload and on encrypted readback."""
    policy = pin(current_policy())
    summary = hourly_inventory.inspect_capture(raw, expected, policy)
    check(summary["files_only"] is files_only, "wrong-scope")
    if previous is not None:
        check(previous.policy == policy and previous.files_only is files_only, "wrong-predecessor")
    cut = parse(raw)
    stream = catalog(packed, summary["observations"])
    check(current_policy() == policy, "changed-policy")
    if not files_only:
        check(export_source.inventory_from_cut(stream, cut) == cut["ref"], "cut-reference")
        stream.seek(0)

    with closing(sqlite3.connect(":memory:")) as db:
        def observe():
            return cut["anchor"], current_policy()

        if files_only:
            import published_files
            counts, sizes, _ = published_files.reconstruct(stream, cut, db, observe=observe)
        else:
            counts, sizes, _ = hourly_cut.reconstruct(stream, cut, db, manifest, observe=observe)
        view = catalog_evidence(db, stream, counts, sizes, policy, expected, files_only=files_only)
    if previous is not None:
        continuity(previous.heads, view.heads)
        check(previous.observations <= view.observations and previous.history <= view.history and
              previous.publications <= view.publications and previous.attestations <= view.attestations,
              "lost-history")
    check(current_policy() == policy, "changed-policy")
    return view


def catalog_evidence(db, stream, counts, sizes, policy, expected, *, files_only):
    """Extract retention evidence from the already reconstructed catalog."""
    manifests = dict(db.execute("SELECT digest,length(manifest) FROM fleet_history"))
    history = frozenset(db.execute("SELECT receipt,digest FROM fleet_history"))
    publications = frozenset(db.execute("SELECT snapshot,stamp,manifest FROM publications"))
    attestations = frozenset(db.execute("SELECT snapshot,proof,manifest FROM attestations"))
    observations = frozenset(db.execute(
        "SELECT snapshot,member,path,hash,bytes,original,owner,links FROM files "
        "JOIN session_objects USING(snapshot,member,path,hash) LEFT JOIN origins USING(snapshot,member)"))
    stream.seek(0)
    meta = parse(stream.readline(64 << 20))
    if files_only:
        import published_files
        direct, heads = published_files.receipt_heads(meta, published_files.check_heads(meta))
    else:
        direct, heads = {}, hourly_cut.journal_heads(meta)
    del meta
    check(len(observations) == counts["observations"], "ambiguous-observation")
    return Catalog(policy, sizes, manifests, observations, history, publications, attestations, heads, direct,
                   files_only, expected)


def _read(repo, sid, expected, current_policy, previous, files_only, relay, *, metadata_only, destination=None,
          scratch=None, retention=None):
    if destination is not None:
        check(files_only and previous is None and relay is None and not metadata_only, "invalid-restore-mode")
    policy = pin(current_policy())
    sid = pin(sid)

    def guard():
        check(current_policy() == policy, "changed-policy")

    if previous is not None:
        check(isinstance(previous, Predecessor), "unverified-predecessor")
        check(relay is None, "partial-relay")
        check(previous.repository == repo.identity and previous.policy == policy and
              previous.snapshot != sid and previous.files_only is files_only, "wrong-predecessor")
    guard()
    root = tree(repo, sid, "/")
    check(root.keys() == {"hourly"} and root["hourly"]["type"] == "dir", "extra-root")
    nodes = tree(repo, sid, "/hourly")
    check(nodes.keys() == {"capture.json", "cut.z", "objects", "manifests"} and
          all(nodes[n]["type"] == "dir" for n in ("objects", "manifests")) and
          all(nodes[n]["type"] == "file" for n in ("capture.json", "cut.z")), "wrong-layout")
    guard()
    raw = repo.dump(sid, "/hourly/capture.json", 8 << 20)
    guard()
    check(sha(raw) == pin(expected), "wrong-receipt")
    check(hourly_inventory.inspect_capture(raw, expected, policy)["files_only"] is files_only, "wrong-scope")
    packed = repo.dump(sid, "/hourly/cut.z", 385 << 20)

    def manifest(digest, size):
        guard()
        check(0 < size <= 32 << 20, "manifest-size")
        return repo.dump(sid, "/hourly/manifests/" + pin(digest), size)

    review = review_catalog(raw, packed, expected, current_policy, manifest, previous, files_only=files_only)
    check(review.policy == policy, "changed-policy")
    if retention is not None:
        import hourly_retention
        hourly_retention.verify(review, *retention, current_policy)
    if relay is None and destination is None:
        del packed
    sizes, manifests = review.sizes, review.manifests
    files(repo, sid, "/hourly/manifests", manifests)
    objects = files(repo, sid, "/hourly/objects", sizes)
    evidence = (pin(repo.identity), sid, sha(raw), policy, objects, review.observations, review.history,
                review.publications, review.attestations, review.heads, review.direct_heads, files_only)
    if destination is not None:
        check(not manifests, "unexpected-manifests")
        _materialize(repo, sid, destination, raw, packed, sizes, guard)
        return Verified(*evidence, reread=len(objects))
    if metadata_only:
        check(relay is None, "unexpected-relay")
        guard()
        return Predecessor(*evidence)
    prior = previous.objects if previous else {}
    pending = {d: sizes[d] for d, identity in objects.items() if prior.get(d) != identity}
    guard()
    if relay is not None:
        # Only start a private quarantine stream after checking the complete
        # catalog and both trees. A failed dump never gets a commit trailer.
        relay.begin(raw, packed)
        del packed
    verify_objects(repo, sid, pending, len(pending) == len(objects), guard,
                   relay.emit if relay is not None else None, scratch=scratch)
    if relay is not None and not files_only:
        relay.emit(b"\n")
        for digest, size in manifests.items():
            data = manifest(digest, size)
            check(len(data) == size and sha(data) == digest, "manifest-mismatch")
            relay.emit(digest.encode() + b"\n")
            relay.emit(data)
    guard()
    return Verified(*evidence, reread=len(pending))


def audit_retained(payload, witness, current_policy, head, pairs, *, files_only, retention=None):
    """Read-only exclusion audit, separate from routine incremental admission.

    Check every retained generation against one independently observed policy.
    No indexed search, object body dump, physical retirement or case closure.
    """
    policy = pin(current_policy())
    chain = pin(head())
    pairs = tuple(tuple(row) for row in pairs)
    hourly_inventory.require_chain(payload.identity, witness.identity, policy, pairs, chain)

    def guard():
        check(current_policy() == policy, "changed-policy")
        return policy

    rows = hourly_inventory.audit(payload, witness, guard, committed=pairs)
    hourly_inventory.select_current(rows, payload.identity, witness.identity, policy, chain, pairs[-1][0])
    check(rows[-1]["files_only"] is files_only, "wrong-scope")
    observations = manifest_entries = object_entries = 0
    previous = None
    for row in rows:
        guard()
        root = tree(witness, row["marker"], "/")
        check(root.keys() == {"archive-verified.json"}, "unexpected-witness-members")
        node = root["archive-verified.json"]
        check(node["type"] == "file" and 0 < node["size"] <= 16384, "invalid-witness-member")
        guard()
        # _read reconstructs all owners, direct and imported observations,
        # raw links, producer manifests and the exact two payload trees.
        previous = _read(payload, row["snapshot"], row["receipt"], guard, previous, files_only,
                         None, metadata_only=True)
        if retention is not None:
            import hourly_retention
            hourly_retention.verify(previous, *retention, guard)
        if "source_times" in row:
            check(row["source_times"] == hourly_inventory.source_times(previous.heads), "wrong-receipt-times")
        check(len(previous.objects) == row["objects"] and len(previous.observations) == row["observations"],
              "retained-counts")
        observations += len(previous.observations)
        manifest_entries += len(previous.history)
        object_entries += len(previous.objects)
    guard()
    hourly_inventory.require_membership(pairs, payload.listing().keys(), witness.listing().keys())
    check(head() == chain, "changed-head")
    guard()
    return dict(generations=len(rows), exclusions=rows[-1]["policies"], observations=observations,
                object_entries=object_entries, producer_receipts=manifest_entries,
                object_bodies_read=0, retirement_verified=False, restore_verified=False)


def audit_configured(history, chain, *, files_only, retention=None):
    """Bind a retained-history check to the independently supplied controller head."""
    import hourly_ledger
    import hourly_retention

    check("hourly_history" in history, "unconfigured-hourly")
    retention = hourly_retention.configured(history["hourly_history"], retention)
    payload, witness, policy, ledger = hourly_inventory._repositories(
        history["hourly_history"], history["purge_policy"])
    authority = (payload.identity, witness.identity, policy())
    pairs = parse(hourly_ledger.export_receipts(ledger, authority, pin(chain)))["receipts"]

    def head():
        check(policy() == authority[2] and hourly_ledger.head(ledger, authority) == chain, "changed-head")
        return chain

    return audit_retained(payload, witness, policy, head, pairs, files_only=files_only, retention=retention)
