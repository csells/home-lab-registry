"""Bind the original daily shortfall to an independently restored file catalog.

The operator sends only commitments and object sizes. The guest needs neither
a producer nor a repository credential. This comparison cannot admit a cut.
"""
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import json
import math
import random
from pathlib import Path

from hourly_recovery import canonical, check, pin


def digest(text):
    return sha256(text.encode()).hexdigest()


def commitments(rows):
    # Keep duplicate observations. Sharing a blob never discharges a locator.
    return {sid: sha256(canonical(sorted(entries))).hexdigest() for sid, entries in rows.items()}


def project(bundle):
    """Replay the original verified daily comparison from private digest reports."""
    import checkpoint_daily
    from checkpoint_batches import decode
    from checkpoint_proofs import read

    wanted = {"published", "archived", "direct1015", "batch", "dailyVerified", "dailyBaseline"}
    parts = {}
    for member in bundle:
        name = Path(member.name).name
        if name in wanted:
            check(member.isfile() and name not in parts and 0 < member.size <= 128 << 20,
                  "invalid-evidence-member")
            parts[name] = bundle.extractfile(member).read()
    check(parts.keys() == wanted, "missing-evidence")
    summary, _, gaps, _ = checkpoint_daily.reconcile(
        BytesIO(parts["published"]), BytesIO(parts["archived"]), BytesIO(parts["direct1015"]),
        decode(parts["batch"])["checkpoint"], BytesIO(parts["dailyVerified"]), decode(parts["dailyBaseline"]))
    rows, sizes = defaultdict(list), {}
    for name in ("published", "direct1015"):
        header, observations = read(BytesIO(parts[name]))
        for sid, member, checksum, size, path in observations:
            rows[sid].append((header["heads"][sid], name == "published", member, checksum, size, path,
                              checksum in gaps))
            if checksum in gaps:
                check(sizes.setdefault(checksum, size) == size, "length-conflict")
    check(gaps and sizes.keys() == gaps and len(sizes) == summary["daily_gap"]["objects"],
          "different-shortfall")
    return dict(policy=header["policy"], publications=commitments(rows), gaps=sizes,
                captures=summary["captures"], version=2)


def unpack(raw, expected):
    """Bind the entire selection to the operator before any guest-side filtering."""
    check(sha256(raw).hexdigest() == pin(expected), "different-comparison")
    proof = json.loads(raw)
    check(canonical(proof) == raw, "ambiguous-comparison")
    return proof


def compare(db, proof, guard):
    """Compare every original mapping and resolve its present or historical index entry."""
    from hourly_cut import PREFIX

    guard()
    check(db.in_transaction and db.execute("PRAGMA query_only").fetchone() == (1,), "read-only")
    tokens = sorted(t for t, in db.execute("SELECT token FROM thread_exclusions"))
    check(tokens and sha256(canonical(tokens)).hexdigest() == proof["policy"], "different-policy")
    check(proof["version"] == 2 and proof["publications"] and proof["gaps"], "missing-evidence")
    published = {s: m for s, m in db.execute("""
        SELECT p.snapshot,p.manifest FROM publications p JOIN attestations a
        USING(snapshot,manifest) WHERE a.proof='local'""")}
    check(proof["publications"].keys() <= published.keys(), "missing-publication")
    direct_proofs = defaultdict(set)
    for sid, kind in db.execute("SELECT snapshot,proof FROM attestations WHERE snapshot=manifest"):
        if kind.startswith(("sessions:/sessions/", "bb-delta:/sessions/")) and kind.endswith("/"):
            direct_proofs[sid].add(kind[9:])
    available = dict(db.execute("SELECT pin,bytes FROM objects"))
    aggregates = defaultdict(set)
    raw = set()
    direct_heads = set()
    rows = defaultdict(list)
    sizes, locations = {}, defaultdict(list)
    direct, imported, current = set(), set(), set()
    for i, (sid, member, original, path, checksum, size, links) in enumerate(db.execute("""
        SELECT snapshot,member,original,path,hash,bytes,links FROM files
        LEFT JOIN origins USING(snapshot,member) JOIN session_objects USING(path,hash,snapshot,member)""")):
        if i % 2048 == 0:
            guard()
        if sid not in proof["publications"]:
            continue
        locator = member if original is None else original
        rows[sid].append((published[sid], original is not None, digest(locator), checksum, size,
                          digest(path), checksum in proof["gaps"]))
        if original is None:
            check(any(member.startswith(pre) for pre in direct_proofs[sid]), "unbound-direct-member")
            direct_heads.add(sid)
        if original is not None and original.startswith(PREFIX):
            aggregates[pin(original.split("/")[4])].add(checksum)
        if checksum in proof["gaps"]:
            for edge in json.loads(links):
                if edge["relation"] == "rendered-from":
                    check(edge["pin"] == checksum, "wrong-rendering")
                    raw.add(pin(edge["source_pin"]))
            check(sizes.setdefault(checksum, size) == size, "length-conflict")
            (direct if original is None else imported).add(checksum)
            locations[checksum].append(path)
    check(commitments(rows) == proof["publications"], "changed-mapping")
    check(sizes == proof["gaps"] and sizes.items() <= available.items() and raw <= available.keys(), "missing-object")
    absent = aggregates.keys() - available.keys()
    projected = {h for key in absent for h in aggregates[key]}
    indexed = set(db.execute("SELECT path,hash,bytes FROM search_files"))
    historic = set(db.execute("SELECT path,hash,bytes FROM search_versions"))
    binary = {h for h, in db.execute("SELECT hash FROM session_media WHERE plain_text=0")}
    media = set()
    for i, (checksum, paths) in enumerate(locations.items()):
        if i % 2048 == 0:
            guard()
        for path in paths:
            key = path, checksum, sizes[checksum]
            if checksum in binary:
                check(key not in indexed and key not in historic, "binary-in-text-index")
                media.add(checksum)
            elif key in indexed:
                current.add(checksum)
            else:
                check(key in historic, "unindexed-version")
    guard()
    return dict(captures=proof["captures"], publications=len(rows),
                direct_publications=len(direct_heads), missing_aggregates=len(absent),
                affected_objects=len(projected.intersection(sizes)), raw_sources=len(raw),
                observations=sum(map(len, rows.values())), objects=len(sizes), size=sum(sizes.values()),
                references=sum(map(len, locations.values())), direct_only=len(direct - imported),
                imported_only=len(imported - direct), shared=len(imported & direct),
                current_text=len(current), historical_text_only=len(sizes) - len(current) - len(media),
                nontext=len(media)), locations, media


def qualify(work, library, db, proof, receipt, guard):
    """One uniform sample without replacement of gap digests, one reference per draw."""
    from qualify_archive_sample import check_search

    counts, locations, media = compare(db, proof, guard)
    rng = random.Random("daily-gap-v1/" + pin(receipt))
    draw = rng.sample(sorted(locations), min(len(locations), math.ceil(math.log(.05) / math.log(.99))))
    searchable = []
    # Check rare nontext blobs separately without inflating the sample.
    extra_media = sorted(media.difference(draw))
    for checksum in draw + extra_media:
        guard()
        path, size = rng.choice(sorted(locations[checksum])), proof["gaps"][checksum]
        obj = library / "objects" / pin(checksum)
        check(obj.resolve(strict=True) == obj and obj.is_file() and not obj.stat().st_mode & 0o222
              and obj.stat().st_size == size, "invalid-object")
        hashed = sha256()
        with obj.open("rb") as stream:
            while block := stream.read(8 << 20):
                guard()
                hashed.update(block)
        check(hashed.hexdigest() == checksum, "wrong-content")
        if db.execute("SELECT 1 FROM revision_info WHERE path=? AND pin=?", (path, checksum)).fetchone():
            searchable.append((path, checksum, size))
        else:
            check(not size or db.execute("SELECT 1 FROM session_media WHERE hash=? AND plain_text=0",
                                         (checksum,)).fetchone(), "missing-index-revision")
    counts.update(sampled=len(draw), extra_media=len(extra_media), searchable=len(searchable))
    if searchable:
        counts.update(check_search(work, db, searchable, guard))
    guard()
    return counts
