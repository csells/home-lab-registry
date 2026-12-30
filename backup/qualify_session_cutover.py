"""Compare both frozen input inventories against a private replacement without exporting data."""
import argparse
from collections import Counter
from contextlib import ExitStack
import hashlib
from itertools import groupby
import json
from pathlib import Path
import sys
import traceback

import archive_index
import latest_search
import merge_session_archive as merge
import session_fleet as fleet
import thread_purge


def observations(db, machines=None, heads=None, *, skip=()):
    # Include provenance and multiplicity. Equal counts or even equal pin sets
    # can conceal a revision assigned to the wrong session or source.
    table = "files" if machines is None else "direct"
    for path, pin, size, sid, stamp, manifest, member, origin in db.execute(f"""
            SELECT path,hash,bytes,snapshot,stamp,manifest,member,coalesce(original,member)
            FROM {table} JOIN publications USING(snapshot) LEFT JOIN origins USING(snapshot,member)"""):
        if sid in skip:
            continue
        if machines is not None:
            parts = member.split("/")
            if len(parts) < 4 or parts[1] != "sessions" or parts[2] not in machines:
                raise ValueError("Unrecognized live member")
            path = "/" + machines[parts[2]] + "/" + path.split("/", 2)[2]
        if heads is not None:
            rank = (stamp, sid)
            prior = heads.get(path)
            if prior is None or prior[0] < rank or (prior[0] == rank and prior[1] > origin):
                heads[path] = (rank, origin, pin)
        yield fleet.digest([path, pin, size, sid, stamp, manifest, origin])


def check_subagents(db):
    """A flat imported Claude file and a native subagent may share a browse path."""
    merged = 0
    # Compare against the browse order independently of select_latest().
    rows = db.execute("""
        SELECT f.path, f.hash, f.member, s.hash FROM files f
        JOIN publications p USING(snapshot) LEFT JOIN origins o USING(snapshot,member)
        LEFT JOIN search_files s ON s.path=f.path
        WHERE f.path LIKE '/%/claude-code/%/current/agent-%.jsonl'
        ORDER BY f.path,p.stamp DESC,f.snapshot DESC,coalesce(o.original,f.member)""")
    for path, items in groupby(rows, key=lambda row: row[0]):
        group = list(items)
        native = ["/subagents/" in row[2] for row in group]
        if any(native) and not all(native):
            if group[0][1] != group[0][3]:
                raise ValueError("Subagent search and browse revisions differ")
            merged += 1
    return merged


def check_text_inventory(db):
    """Every retained version needs a search posting or an explicit reason."""
    counts = {"empty": 0, "non_text": 0}
    for empty, plain, total in db.execute("""
            WITH retained AS (SELECT DISTINCT path,hash,bytes FROM files),
                 indexed AS (SELECT path,hash FROM search_files UNION SELECT path,hash FROM search_versions)
            SELECT r.bytes=0,m.plain_text,count(*) FROM retained r
            LEFT JOIN indexed i USING(path,hash) LEFT JOIN session_media m USING(hash)
            WHERE i.path IS NULL GROUP BY 1,2"""):
        if not empty and plain != 0:
            raise ValueError("Unaccounted searchable version")
        counts["empty" if empty else "non_text"] += total
    return counts


def check_search_heads(db, baseline):
    """Recompute current entries and account for shifts from current to historical."""
    import sqlite3
    media = dict(db.execute("SELECT hash,plain_text FROM session_media"))
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    rows = [dict(row, plain_text=True) if media.get(row["hash"]) else row
            for row in latest_search.observations(cursor)]
    published = dict(db.execute("SELECT path,hash FROM search_files"))
    expected = {row["path"]: row["hash"] for row in latest_search.search_members(rows)}
    if published != expected:
        raise ValueError("Current search entries differ from retained observations")
    originals = (row for row in rows if row["snapshot"] in baseline)
    before = {row["path"]: row["hash"] for row in latest_search.search_members(originals)}
    moved = before.keys() - published.keys()
    if moved:
        history = set(db.execute("SELECT path,hash FROM search_versions"))
        owners = {archive_index.session_key(p) for p in published}
        if any((p, before[p]) not in history or archive_index.session_key(p) not in owners for p in moved):
            raise ValueError("Missing historical revision or conversation after handoff")
    return dict(current=len(published), added=len(published.keys() - before.keys()), retired=len(moved))


def check_subsequent(db, baseline, config):
    """Only a local, source-bound publication may extend the frozen inventories."""
    names = set(config["sources"])
    if {name for name, in db.execute("SELECT source FROM fleet_sources")} != names:
        raise ValueError("Unexpected checkpoint inventory")
    extra = {}
    for sid, stamp, member, path, pin, manifest, original in db.execute("""
            SELECT f.snapshot,p.stamp,f.member,f.path,f.hash,p.manifest,o.original
            FROM files f LEFT JOIN publications p USING(snapshot)
            LEFT JOIN origins o USING(snapshot,member)"""):
        if sid in baseline:
            continue
        parts = member.split("/", 3)
        if (len(parts) != 4 or parts[:2] != ["", "sessions"] or parts[2] not in names
                or manifest != sid or original is not None
                or not path.startswith("/" + config["sources"][parts[2]]["machine"] + "/")):
            raise ValueError("Unexpected follow-up observation")
        name = parts[2]
        if sid not in extra:
            proofs = {proof for proof, in db.execute(
                "SELECT proof FROM attestations WHERE snapshot=? AND manifest=?", (sid, sid))}
            allowed = {"sessions:/sessions/" + name + "/"}
            if config["sources"][name]["kind"] == "bb":
                allowed.add("bb-delta:/sessions/" + name + "/")
            if "local" not in proofs or not proofs & allowed:
                raise ValueError("Unverified follow-up publication")
            extra[sid] = (stamp, name, Counter())
        if extra[sid][1] != name:
            raise ValueError("Mixed follow-up publication")
        extra[sid][2][parts[3], pin] += 1
    for name, binding, sid, raw in db.execute("SELECT source,binding,receipt,manifest FROM fleet_sources"):
        files = json.loads(raw)["files"]
        latest = max(((stamp, key) for key, (stamp, owner, _) in extra.items() if owner == name),
                     default=None)
        if not files:
            if sid in extra:
                raise ValueError("Idle checkpoint claims a changed publication")
            continue
        if latest is None and sid in baseline:
            continue
        if latest is None or sid != latest[1]:
            raise ValueError("Follow-up checkpoint is stale")
        stamp, source, members = extra.get(sid, (None, None, None))
        description = dict(kind=config["sources"][name]["kind"], sha256=hashlib.sha256(raw).hexdigest())
        cap = dict(stamp=stamp, binding=binding, sources={name: description})
        if (source != name or fleet.digest(cap) != sid
                or members != Counter((f["path"], f["sha256"]) for f in files)):
            raise ValueError("Follow-up checkpoint differs from publication")
    return len(extra)


def compare(config, target, *, subsequent=False):
    live = json.loads((Path(config["live"]) / "receiver.json").read_bytes())
    new = json.loads((target / "receiver.json").read_bytes())
    library = target / "library"
    if Path(new["work"]) != target / "work" or Path(new["library"]) != library:
        raise ValueError("Receiver points outside this candidate")
    with ExitStack() as stack:
        history = merge.inputs(stack, Path(config["history"]), Path(config["history_library"]))
        source = merge.inputs(stack, Path(live["work"]), Path(live["library"]))
        candidate = merge.inputs(stack, target / "work", library)
        policy = set(json.loads(Path(config["policy"]).read_bytes()))
        if any(thread_purge.exclusions(db) != policy for db in (history, source, candidate)):
            raise ValueError("Exclusions differ")
        heads = {}
        expected = Counter(observations(history, heads=heads))
        # Rehearsal data seeded into the live trial is tracked by its origins table.
        prior = {sid for sid, in source.execute("SELECT DISTINCT snapshot FROM origins")}
        if len(prior) != config.get("prior_seed_snapshots", 0):
            raise ValueError("Unidentified seed")
        source.execute("CREATE TEMP VIEW direct AS SELECT * FROM files WHERE snapshot NOT IN "
                       "(SELECT snapshot FROM origins)")
        if source.execute("""SELECT 1 FROM files LEFT JOIN origins USING(snapshot,member)
                             WHERE original IS NULL AND snapshot IN (SELECT snapshot FROM origins) LIMIT 1""").fetchone():
            raise ValueError("Mixed trial seed and new observations")
        expected.update(observations(source, config["machines"], heads))
        published = {}
        actual = Counter(observations(candidate, heads=published))
        baseline = {s for s, in history.execute("SELECT DISTINCT snapshot FROM files")}
        baseline.update(s for s, in source.execute("SELECT DISTINCT snapshot FROM direct"))
        frozen = sum(n for sid, n in candidate.execute("SELECT snapshot,count(*) FROM files GROUP BY snapshot")
                     if sid in baseline)
        if expected - actual or frozen != expected.total() or (not subsequent and expected != actual):
            raise ValueError("Replacement inventory differs")
        followups = check_subsequent(candidate, baseline, new)
        if followups and not subsequent:
            raise ValueError("Unexpected follow-up publications")
        if not subsequent and heads != published:
            raise ValueError("Replacement browse heads differ from inputs")
        for name, binding, receipt, raw in source.execute("SELECT source,binding,receipt,manifest FROM fleet_sources"):
            original = fleet.binding(live, name)
            profile = fleet.binding(new, name)
            if binding != fleet.digest(original) or profile != dict(original, machine=config["machines"][name]):
                raise ValueError("Producer mismatch")
            new_binding, sid, manifest = candidate.execute(
                "SELECT binding,receipt,manifest FROM fleet_sources WHERE source=?", (name,)).fetchone()
            if (new_binding != fleet.digest(profile)
                    or ((not subsequent or json.loads(manifest)["files"] and sid in baseline)
                        and (sid, manifest) != (receipt, raw))):
                raise ValueError("Incomplete receiver checkpoint")
            fleet.verify_idle(target / "work/locations.db", library, name, profile["kind"], json.loads(manifest))
        if thread_purge.indexed_scope(candidate, set()) is None:
            raise ValueError("Unverified ownership")
        search = check_search_heads(candidate, baseline)
        counts = candidate.execute("SELECT count(DISTINCT owner),count(DISTINCT hash) FROM session_objects").fetchone()
        checked, entries, total = set(), set(), 0
        for path, pin, size in candidate.execute("SELECT DISTINCT path,hash,bytes FROM files"):
            if not archive_index.HEX.fullmatch(pin):
                raise ValueError("Invalid object")
            obj = library / "objects" / pin
            if obj.is_symlink() or obj.stat().st_size != size or obj.stat().st_mode & 0o222:
                raise ValueError("Unreadable or mutable object")
            if pin not in checked:
                with obj.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                        raise ValueError("Corrupt pin")
                checked.add(pin)
                total += size
            rel = path.lstrip("/")
            folder = Path("agent-sessions") if pin == published[path][2] else Path("history") / pin
            link = library / "current" / folder / rel
            if ".." in Path(rel).parts or link.is_symlink() or not link.is_file() or not link.samefile(obj):
                raise ValueError("Missing browse link")
            entries.add((path, pin))
        if len(checked) != counts[1]:
            raise ValueError("Unaccounted pins")
        return dict(sessions=counts[0], objects=len(checked), observations=actual.total(), heads=len(published),
                    merged_subagents=check_subagents(candidate), search=search,
                    unindexed=check_text_inventory(candidate),
                    baseline=expected.total(), followups=followups, entries=len(entries), bytes=total, exclusions=len(policy),
                    shared_rehearsal=(target / ".shared-rehearsal").exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--subsequent", action="store_true", help="Permit additional verified live observations")
    args = parser.parse_args()
    try:
        print(json.dumps(compare(json.loads(args.config.read_bytes()), args.target.resolve(strict=True),
                                 subsequent=args.subsequent)))
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        sys.exit(1)
