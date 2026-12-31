"""Read-only inventory of dedicated hourly payload and witness repositories.

Only the controller can open these repositories. Matching receipts identify
cuts eligible for a restore attempt. They cannot certify object contents,
successful restoration or erasure of any retained data.
"""
import hashlib
import json
from pathlib import Path
import sys

from drive_inventory import decoded, pin, require, timestamp, unique


def canonical(value):
    return json.dumps(value, separators=(",", ":")).encode()


def source_times(heads):
    """Only the original receipt times, including authenticated idle receipts."""
    require(heads)
    result = {pin(key): heads[key][2].isoformat() for key in sorted(heads)}
    for stamp in result.values():
        timestamp(stamp)
    return result


def parse_marker(raw):
    require(0 < len(raw) <= 16384)
    marker = json.loads(raw, object_pairs_hook=unique)
    require(type(marker["schema"]) is int and marker["schema"] in (2, 3) and marker["kind"] == "hourly-originals")
    fields = {"schema", "kind", "snapshot", "capture_sha256"}
    if marker["schema"] == 3:
        fields.add("source_times")
        clocks = marker["source_times"]
        require(type(clocks) is dict and clocks)
        for source, stamp in clocks.items():
            pin(source)
            timestamp(stamp)
    require(set(marker) == fields)
    require(raw == canonical(marker))
    pin(marker["snapshot"])
    pin(marker["capture_sha256"])
    return marker


def marker_target(raw):
    marker = parse_marker(raw)
    return pin(marker["snapshot"]), pin(marker["capture_sha256"])


def inspect_capture(raw, digest, policy):
    require(0 < len(raw) <= 8 << 20)
    cut = decoded(raw, digest)
    require(raw == canonical(cut) and type(cut["version"]) is int and cut["version"] == 2)
    require(set(cut) == {"version", "anchor", "metadata", "ordered", "ref"})
    anchor, ref = cut["anchor"], cut["ref"]
    require(cut["metadata"] == anchor["metadata"])
    for field in ("policy", "head", "cp"):
        require(pin(anchor[field]) == ref[field])
    require(pin(anchor["published"]) == ref["originalManifest"])
    for value in (cut["metadata"], cut["ordered"], anchor["metadata"], ref["objectTable"],
                  ref["manifestOrdered"], ref["receipts"], ref["attestations"]):
        pin(value)
    for key in ("observations", "objects", "bytes", "nreceipt", "nattest", "policies"):
        require(type(ref[key]) is int and ref[key] >= 0)
    require(0 < ref["objects"] <= ref["observations"] and ref["bytes"] > 0)
    for key, count in (("files", "observations"), ("session_objects", "observations"),
                       ("publications", "nreceipt"), ("attestations", "nattest"),
                       ("thread_exclusions", "policies")):
        require(anchor["counts"][key] == ref[count])
    require(pin(policy) == anchor["policy"])
    if "scope" in anchor:
        require(anchor["scope"] == "published-files" and type(ref["ncp"]) is int and ref["ncp"] == 2)
    return dict(stamp=timestamp(anchor["stamp"]), objects=ref["objects"], size=ref["bytes"],
                observations=ref["observations"], policies=ref["policies"],
                files_only="scope" in anchor)


def require_membership(pairs, snapshots, markers):
    """Reject missing or additional generations before requesting any document."""
    wanted = {pin(sid) for sid, _, _ in pairs}
    proofs = {pin(mid) for _, mid, _ in pairs}
    require(pairs and len(wanted) == len(proofs) == len(pairs) and wanted.isdisjoint(proofs))
    require(wanted == snapshots and proofs == markers)


def _read_pair(payload, witness, current_policy, policy, mid, marker, available, objects, expected):
    def guarded(repo, sid, path, limit):
        require(current_policy() == policy)
        raw = repo.dump(sid, path, limit)
        require(current_policy() == policy)
        return raw

    require(marker["tags"] == ["verified-hourly"] and marker["paths"] == ["/archive-verified.json"])
    proof = parse_marker(guarded(witness, mid, "/archive-verified.json", 16384))
    sid, digest = proof["snapshot"], proof["capture_sha256"]
    require(sid in available and (expected is None or expected == (sid, digest)))
    source = objects[sid]
    require(source["tags"] == ["hourly-originals"] and len(source["paths"]) == 1)
    require(Path(source["paths"][0]).name == "hourly")
    raw = guarded(payload, sid, "/hourly/capture.json", 8 << 20)
    summary = inspect_capture(raw, digest, policy)
    require(summary["stamp"] <= timestamp(source["time"]) <= timestamp(marker["time"]))
    if "source_times" in proof:
        require(all(timestamp(t) <= timestamp(source["time"]) for t in proof["source_times"].values()))
        summary["source_times"] = proof["source_times"]
    return dict(summary, marker=mid, snapshot=sid, receipt=digest, witnessed=timestamp(marker["time"]))


def audit(payload, witness, current_policy, *, committed=None):
    """Require one independently witnessed receipt per retained generation.

    Check both inventories and the controller policy before returning any
    result. This also refuses incomplete, orphaned or stale generations even
    if a newer one succeeds. No payload objects are downloaded here.
    """
    policy = pin(current_policy())

    require(pin(payload.identity) != pin(witness.identity))
    objects, markers = payload.listing(), witness.listing()
    require(objects and len(objects) == len(markers) and objects.keys().isdisjoint(markers))
    if committed is not None:
        require_membership(committed, objects.keys(), markers.keys())
        expected = {mid: (sid, receipt) for sid, mid, receipt in committed}
    pending = set(objects)
    result = []
    for mid, marker in markers.items():
        row = _read_pair(payload, witness, current_policy, policy, mid, marker, pending, objects,
                         expected[mid] if committed is not None else None)
        pending.remove(row["snapshot"])
        result.append(row)
    require(not pending and objects == payload.listing() and markers == witness.listing())
    require(current_policy() == policy)
    # An idle checkpoint changes the resume map without advancing search.
    # Use the witness time to break ties but never to refresh the source age.
    result.sort(key=lambda row: row["witnessed"])
    require(all(a["witnessed"] < b["witnessed"] and a["stamp"] <= b["stamp"]
                for a, b in zip(result, result[1:])))
    require(len({r["receipt"] for r in result}) == len(result))
    require(len({r["files_only"] for r in result}) == 1)
    return result


def start_chain(payload_id, witness_id, policy):
    """Bind the independent controller's starting point to both repositories."""
    require(pin(payload_id) != pin(witness_id))
    return hashlib.sha256(canonical(["hourly-v2", payload_id, witness_id, pin(policy)])).hexdigest()


def advance_chain(previous, snapshot, marker, receipt):
    return hashlib.sha256(canonical([pin(v) for v in (previous, snapshot, marker, receipt)])).hexdigest()


def require_chain(payload_id, witness_id, policy, pairs, expected_chain):
    """Check the complete operator sequence before reading stored documents."""
    chain = start_chain(payload_id, witness_id, policy)
    for snapshot, marker, receipt in pairs:
        chain = advance_chain(chain, snapshot, marker, receipt)
    require(pairs and chain == pin(expected_chain))


def pinned_tip(payload, witness, current_policy, pairs, expected_chain, *, check_transition=False):
    """Check the independent sequence, then read only the last committed pair.

    This is for continuing incremental verification. A recovery still audits
    all retained generations and reads every required object.
    """
    policy = pin(current_policy())
    require_chain(payload.identity, witness.identity, policy, pairs, expected_chain)
    objects, markers = payload.listing(), witness.listing()
    require_membership(pairs, objects.keys(), markers.keys())
    def read(pair):
        sid, mid, digest = pair
        return _read_pair(payload, witness, current_policy, policy, mid, markers[mid], {sid}, objects, (sid, digest))

    tip = read(pairs[-1])
    if check_transition and len(pairs) > 1:
        prior = read(pairs[-2])
        require(prior["files_only"] is tip["files_only"] and prior["witnessed"] < tip["witnessed"]
                and prior["stamp"] <= tip["stamp"])
    return tip


def select_current(rows, payload_id, witness_id, policy, expected_chain, requested_snapshot):
    """Select a current restore from an audited inventory, never by date alone.

    The caller must obtain expected_chain from the controller's committed
    sequence, independently of this listing. Losing both sides of any pair
    must not make a truncated history appear complete.
    """
    chain = start_chain(payload_id, witness_id, policy)
    for row in rows:
        chain = advance_chain(chain, row["snapshot"], row["marker"], row["receipt"])
    require(rows and chain == pin(expected_chain))
    require(pin(requested_snapshot) == rows[-1]["snapshot"])
    return rows[-1]


def committed_history(payload, witness, current_policy, ledger):
    """A complete-looking prefix is insufficient if the newest pair disappeared."""
    from hourly_ledger import export_receipts, head

    policy = pin(current_policy())
    authority = (payload.identity, witness.identity, policy)
    expected = head(ledger, authority)
    pairs = json.loads(export_receipts(ledger, authority, expected))["receipts"]

    def pinned_policy():
        require(current_policy() == policy)
        return policy

    rows = audit(payload, witness, pinned_policy, committed=pairs)
    select_current(rows, *authority, expected, rows[-1]["snapshot"])
    require(head(ledger, authority) == expected and current_policy() == policy)
    return rows


class Repository:
    """The caller supplies a controller-owned Backrest configuration entry."""

    def __init__(self, entry, expected_id):
        require(entry["uri"].startswith("rclone:"))
        self.entry = entry
        self.identity = pin(self.read_json("cat", "config")["id"])
        require(self.identity == pin(expected_id))

    def read_json(self, *args):
        from browse import complete, restic
        with restic(self.entry, *args) as proc:
            data = json.load(proc.stdout, object_pairs_hook=unique)
            complete(proc)
            return data

    def listing(self):
        rows = self.read_json("snapshots", "--json")
        result = {pin(row["id"]): row for row in rows}
        require(len(rows) == len(result))
        return result

    def dump(self, sid, name, limit):
        from browse import complete, restic
        with restic(self.entry, "dump", pin(sid), "--", name) as proc:
            raw = proc.stdout.read(limit + 1)
            require(len(raw) <= limit)
            complete(proc)
            return raw


def policy_digest(policy_path):
    tokens = json.loads(Path(policy_path).read_bytes())
    require(isinstance(tokens, list) and tokens and len(set(tokens)) == len(tokens))
    return hashlib.sha256(canonical(sorted(map(pin, tokens)))).hexdigest()


def _pair_entries(config, *, dedicated=False):
    """Controller process only. These handles must never leave the controller."""
    from browse import CONFIG

    backrest = json.loads(CONFIG.read_bytes(), object_pairs_hook=unique)
    entries = backrest["repos"]

    def entry(role):
        selected, = [item for item in entries if item["id"] == config[role]["name"]]
        return selected

    data, proof = entry("payload"), entry("witness")
    require(data["uri"] != proof["uri"] and data["password"] and proof["password"])
    require(data["password"] != proof["password"])
    if dedicated:
        from browse import HOURLY_PREFIX
        names = {data["id"], proof["id"]}
        require(len(names) == 2 and all(name.startswith(HOURLY_PREFIX) for name in names))
        require(not any(plan["repo"] in names for plan in backrest["plans"]))
        require(all(sum(item["uri"] == repo["uri"] for item in entries) == 1 for repo in (data, proof)))
        require(pin(config["payload"]["id"]) != pin(config["witness"]["id"]))
    return data, proof


def _pair_settings(config, policy_path, *, dedicated=False):
    data, proof = _pair_entries(config, dedicated=dedicated)
    return data, proof, lambda: policy_digest(policy_path)


def _settings(config, policy_path, *, dedicated=False):
    data, proof, policy = _pair_settings(config, policy_path, dedicated=dedicated)
    return data, proof, policy, Path(config["ledger"])


def _repositories(config, policy_path):
    data, proof, policy, ledger = _settings(config, policy_path)
    return (Repository(data, config["payload"]["id"]),
            Repository(proof, config["witness"]["id"]), policy, ledger)


def controller(config, policy_path):
    """Read only configured repository IDs. Never return access material."""
    return committed_history(*_repositories(config, policy_path))


def watch_clocks(clocks):
    """The published reader requires both source classes, even in a quiet hour."""
    sources = {hashlib.sha256(name.encode()).hexdigest(): name for name in ("bb", "native")}
    require(clocks.keys() == sources.keys())
    return {name: clocks[key] for key, name in sources.items()}


def protection(payload, witness, policy, pairs, head):
    """Check the committed pair without reading session bodies or older catalogs."""
    chain = pin(head())
    row = pinned_tip(payload, witness, policy, pairs, chain)
    require(row["files_only"] and "source_times" in row)
    clocks = watch_clocks(row["source_times"])
    require_membership(pairs, payload.listing().keys(), witness.listing().keys())
    require(head() == chain)
    return dict(status="hourly-pair", generation=len(pairs), observed=clocks,
                witnessed=row["witnessed"].isoformat(), restore_verified=False)


def writer_running(root):
    """Check the nonblocking directory lock only after a failed observation."""
    import fcntl
    import os
    require(root.is_absolute() and root.resolve(strict=True) == root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def watch(config, policy_path):
    import hourly_ledger

    data, proof, policy, ledger = _settings(config, policy_path, dedicated=True)
    payload = Repository(data, config["payload"]["id"])
    witness = Repository(proof, config["witness"]["id"])
    authority = (payload.identity, witness.identity, policy())

    def head():
        require(policy() == authority[2])
        return hourly_ledger.head(ledger, authority)

    try:
        pairs = json.loads(hourly_ledger.export_receipts(ledger, authority, head()))["receipts"]
        return protection(payload, witness, policy, pairs, head)
    except ValueError:
        # A normal append temporarily changes the repository listings before
        # the ledger advances. A stale pending row alone is never activity.
        if policy() == authority[2] and writer_running(Path(config["spool"])):
            return dict(status="writing", restore_verified=False)
        raise


def report(*, watch_only=False):
    history = json.loads(Path("/etc/agent-conversation-archive/history.json").read_bytes(),
                         object_pairs_hook=unique)
    if "hourly_history" not in history:
        return dict(status="unconfigured", restore_verified=False)
    if watch_only:
        return watch(history["hourly_history"], history["purge_policy"])
    rows = controller(history["hourly_history"], history["purge_policy"])
    last = rows[-1]
    return dict(status="references_verified", generations=len(rows), latest=last["stamp"].isoformat(),
                objects=last["objects"], size=last["size"], observations=last["observations"],
                exclusions=last["policies"], files_only=last["files_only"], restore_verified=False)


if __name__ == "__main__":
    try:
        require(sys.argv[1:] in ([], ["--watch"]))
        result = report(watch_only=bool(sys.argv[1:]))
    except Exception:
        result = dict(status="unverified", restore_verified=False)
    print(json.dumps(result, sort_keys=True))
    sys.exit(0 if result["status"] in ("references_verified", "hourly-pair", "writing") else 1)
