"""Join private session references to encrypted snapshot inventories.

Input paths, session identifiers and tokens must never appear in a report.
A matching manifest is evidence of a declaration, not a successful restore.
"""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys

from drive_inventory import compare, member_key, pin, require, timestamp, unique


def history(sid, listing, dump):
    """Reproduce index_archive_receipts.backfill's original inventory pin."""
    paths, catalogs, sizes, members, pins = [], [], {}, {}, {}
    for node in listing(sid):
        if node.get("type") != "file":
            continue
        name, size = node["path"], node["size"]
        require(type(size) is int and size >= 0)
        key = hashlib.sha256(name.encode()).hexdigest()
        require(key not in sizes)
        sizes[key] = size
        if node["name"] == "manifest.json":
            require(PurePosixPath(name).name == "manifest.json")
            paths.append(name)
        elif node["name"] == "session-catalog.json":
            require(PurePosixPath(name).name == "session-catalog.json")
            catalogs.append(name)

    if catalogs:
        from index_archive_receipts import members as catalog_members
        name, = catalogs
        raw = dump(sid, name, 192 << 20)
        catalog = json.loads(raw, object_pairs_hook=unique)
        root = PurePosixPath(name).parent
        for _, target, digest in catalog_members(catalog, str(root)):
            key = member_key(root, str(PurePosixPath(target).relative_to(root)))
            require(key in sizes and key not in members)
            members[key] = [pin(digest), sizes[key]]
        return dict(snapshot=sid, files=len(sizes), manifests=1, membership=members,
                    anchor=hashlib.sha256(raw).hexdigest(), skipped=0)

    for name in paths:
        raw = dump(sid, name, 192 << 20)
        pins[name] = hashlib.sha256(raw).hexdigest()
        manifest = json.loads(raw, object_pairs_hook=unique)
        for item in manifest["files"]:
            key = member_key(PurePosixPath(name).parent, item["path"])
            require(key in sizes and key not in members)
            require(item.get("bytes", sizes[key]) == sizes[key])
            members[key] = [pin(item["sha256"]), sizes[key]]
    anchor = hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()
    return dict(snapshot=sid, files=len(sizes), manifests=len(pins), membership=members,
                anchor=anchor, skipped=0)


def collect(imported):
    """Controller-side. Restrict discovery to requested, non-daily snapshots."""
    from browse import CONFIG, complete, restic
    from drive_inventory import repository_reader

    require(not sys.stdout.isatty())
    repo_id, snapshots, dump = repository_reader()
    repo, = [s for s in json.loads(CONFIG.read_bytes())["repos"] if s["id"] == repo_id]
    before = snapshots()
    ids = sorted(pin(s["id"]) for s in before)
    require(len(set(ids)) == len(ids))
    daily = {tag.removeprefix("archive-capture:") for s in before
             for tag in s.get("tags") or [] if tag.startswith("archive-capture:")}

    def listing(sid):
        with restic(repo, "ls", "--json", sid) as proc:
            for line in proc.stdout:
                yield json.loads(line, object_pairs_hook=unique)
            complete(proc)

    for sid in sorted((set(map(pin, imported)) & set(ids)) - daily):
        print(json.dumps(history(sid, listing, dump)), flush=True)
    require(ids == sorted(s["id"] for s in snapshots()))
    print(json.dumps(dict(complete=True, all_ids=ids)))


def provenance(archive, records, historical):
    """Assign each unique gap once, even if several sources contain the object."""
    records = list(records)
    result = compare(archive, records)
    objects = archive["objects"]
    anchors = archive["anchors"]
    assigned, references = set(), set()
    daily, different = set(), set()
    for line in records:
        row = json.loads(line, object_pairs_hook=unique)
        if row["kind"] == "daily":
            if row["snapshot"] in anchors and pin(anchors[row["snapshot"]]) != row["receipt"]:
                # The daily chain was independently verified by its marker.
                # It cannot attest a reader publication using a different pin.
                different.add(row["snapshot"])
            assigned.update(row["files"])
            references.update(pin(k) for k in row["referenced"])
            daily.add(row["snapshot"])

    history_by_id, present, unbound = {}, None, set()
    for line in historical:
        row = json.loads(line, object_pairs_hook=unique)
        require(present is None)
        if row.get("complete") is True:
            present = set(map(pin, row["all_ids"]))
            require(len(present) == len(row["all_ids"]) == result["snapshots"])
            continue
        sid = pin(row["snapshot"])
        require(sid not in history_by_id and sid not in daily and row["skipped"] == 0)
        require(type(row["manifests"]) is int and row["manifests"] >= 0)
        require(len(row["membership"]) <= row["files"])
        if row["manifests"]:
            # A historical catalog may use a different attestation.
            # A matching member digest alone cannot establish that proof.
            if pin(row["anchor"]) != pin(anchors[sid]):
                unbound.add(sid)
        else:
            require(not row["membership"])
        history_by_id[sid] = row["membership"]
    require(present and daily <= present)
    require(sorted(present) == json.loads(records[-1], object_pairs_hook=unique)["all_ids"])
    imported = set()
    roles, paths = defaultdict(set), defaultdict(set)
    reasons = defaultdict(set)
    expected = set(objects) - assigned
    require(len(archive["references"]) == archive["observations"])
    seen, publications = set(), set()
    for digest, size, sid, role, path, key, source in archive["references"]:
        require(objects[pin(digest)][0] == size)
        pin(sid)
        publications.add(sid)
        pin(path)
        seen.add(digest)
        if key:
            pin(key)
            imported.add(sid)
        if digest not in expected:
            paths[path].add(size)
            continue
        require(role in {"aggregate", "stream", "attachment", "transcript", "other"})
        roles[role].add(digest)
        if source:
            require(key and role == "aggregate")
            pin(source)
            reasons["projected_from_aggregate"].add(digest)
        elif not key:
            reasons["direct"].add(digest)
        elif sid not in present:
            reasons["local_receipt" if anchors[sid] == sid else "import_without_snapshot"].add(digest)
        elif sid in history_by_id:
            item = history_by_id[sid].get(key)
            if item is not None:
                require(item == [digest, size])
                reason = "unbound_manifest" if sid in unbound else "historical_manifest"
                reasons[reason].add(digest)
            else:
                reasons["import_without_member_proof"].add(digest)
        else:
            reasons["daily_without_member_proof"].add(digest)
    require(len(publications) == archive["publications"] and imported <= anchors.keys())
    require(len(publications - imported) == archive["direct_publications"])
    require(seen == objects.keys() and (imported & present) - daily == history_by_id.keys())

    def counts(keys):
        return dict(objects=len(keys), bytes=sum(objects[k][0] for k in keys),
                    latest=sum(objects[k][2] for k in keys))

    remaining = expected.copy()
    by_origin = {}
    for reason in ("historical_manifest", "unbound_manifest", "projected_from_aggregate",
                   "daily_without_member_proof", "import_without_member_proof",
                   "import_without_snapshot", "local_receipt", "direct"):
        by_origin[reason] = counts(remaining & reasons[reason])
        remaining -= reasons[reason]
    require(not remaining)
    unresolved = expected - reasons["historical_manifest"]
    possible = {k for k, size, _, role, path, _, _ in archive["references"]
                if k in unresolved and role == "stream" and any(n > size for n in paths.get(path, ()))}
    cutoff = timestamp(result["last_daily"])
    return dict(reader=result["reader"], last_daily=result["last_daily"], eligible=result["eligible"],
                daily_match=result["matched"], daily_gap=result["unmatched"], gap_by_origin=by_origin,
                imported=len(imported), absent_snapshot_ids=len(imported - present),
                different_daily_receipts=len(different),
                historical_snapshots=len(history_by_id), unbound_snapshots=len(unbound),
                unresolved=counts(unresolved), without_matching_declaration=counts(unresolved - reasons["unbound_manifest"]),
                unresolved_by_role={k: counts(v & unresolved) for k, v in roles.items()},
                unresolved_after_daily=counts({k for k in unresolved if timestamp(objects[k][1]) > cutoff}),
                referenced_without_file=counts(references & unresolved),
                longer_daily_match_on_same_path=counts(possible), restore_verified=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("controller")
    audit = commands.add_parser("compare")
    for name in ("reader", "drive", "history"):
        audit.add_argument(name, type=Path)
    args = parser.parse_args()
    if args.action == "controller":
        collect(json.load(sys.stdin))
    else:
        reader = json.loads(args.reader.read_bytes(), object_pairs_hook=unique)
        with args.history.open("rb") as stream:
            print(json.dumps(provenance(reader, args.drive.read_bytes().splitlines(), stream)))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("Provenance unavailable (" + type(exc).__name__ + ")")
