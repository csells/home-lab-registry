"""File recovery for a published reader without an original producer journal.

This profile cannot resume a collector or satisfy a producer witness. Validate
both current receiver checkpoints at source, but transport only commitments
to them. Preserve every eligible version, its ownership, links and publication.
"""

from datetime import datetime

import export_source
import hourly_cut as cut
from hourly_recovery import canonical, check, ledger, pin, sha
import producer_policy
import receipt_history

SCOPE = "published-files"
SOURCES = ("bb", "native")


def read_metadata(db):
    """Read in the same locked transaction as the ordered observations."""
    check(db.in_transaction and db.execute("PRAGMA query_only").fetchone() == (1,), "read-only")
    check(not db.execute("SELECT 1 FROM sqlite_master WHERE name IN "
                         "('fleet_policy','fleet_history','fleet_commitments','fleet_resume')").fetchone(),
          "use-journal-export")
    rows = list(db.execute("SELECT source,binding,receipt,stamp,manifest FROM fleet_sources ORDER BY source"))
    check(tuple(r[0] for r in rows) == SOURCES, "source-coverage")
    return checkpoint_metadata(db, rows), rows


def checkpoint_metadata(db, rows):
    heads, idle = [], []
    meta = metadata(db, heads)
    saved = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fleet_idle'").fetchone():
        saved = {r[0]: r[1:] for r in db.execute(
            "SELECT source,binding,publication,checkpoint_stamp,manifest_digest,inventory_digest,"
            "policy_digest,current_receipt FROM fleet_idle")}
    for name, binding, sid, stamp, data in rows:
        check(isinstance(data, bytes) and 0 < len(data) <= 32 << 20, "checkpoint-bound")
        current = [sha(name.encode()), pin(binding), pin(sid), stamp, sha(data)]
        if name in saved:
            bound, published, when, prior, members, policy, latest = saved.pop(name)
            expected_policy = sha(receipt_history.canonical(meta["policy"]))
            check((bound, latest, policy) == (binding, sid, expected_policy), "stale-idle")
            idle.append([*current, pin(members)])
            current = [current[0], binding, pin(published), when, pin(prior)]
        heads.append(current)
    check(not saved, "unknown-idle")
    if idle:
        meta["idle_pins"] = idle
    return meta


def metadata(db, heads):
    return dict(receipts=list(db.execute("SELECT snapshot,stamp,manifest FROM publications ORDER BY snapshot")),
                attestations=list(db.execute("SELECT snapshot,proof,manifest FROM attestations ORDER BY snapshot,proof")),
                policy=[pin(r[0]) for r in db.execute("SELECT token FROM thread_exclusions ORDER BY token")],
                checkpoint_pins=heads, sources=[], history=[], commitments=[])


def anchor(db, head, manifest, meta):
    result = export_source.describe_metadata(db, head, manifest, meta)
    result.update(scope=SCOPE, cp=sha(canonical(meta["checkpoint_pins"])))
    return result


def check_heads(meta):
    heads = meta["checkpoint_pins"]
    check([r[0] for r in heads] == [sha(n.encode()) for n in SOURCES], "source-coverage")
    receipts = {sid: (stamp, digest) for sid, stamp, digest in meta["receipts"]}
    proofs = {(sid, kind, digest) for sid, kind, digest in meta["attestations"]}
    check(len({r[2] for r in heads}) == len(heads), "duplicate-checkpoint")
    idle = meta.get("idle_pins", [])
    check(isinstance(idle, list) and ("idle_pins" not in meta or idle)
          and len(idle) <= len(heads) and all(isinstance(r, list) and len(r) == 6 for r in idle), "idle-shape")
    pending = list(reversed(idle))
    for name, (source, binding, sid, stamp, digest) in zip(SOURCES, heads, strict=True):
        check(sid in receipts and receipts[sid][1] == sid and (sid, "local", sid) in proofs, "unbound-head")
        published = receipts[sid][0]
        check(datetime.fromisoformat(stamp) >= datetime.fromisoformat(published), "checkpoint-before-publication")
        # Recompute the commitment from digests alone. This is not an original.
        expected = dict(stamp=published, binding=pin(binding), sources={name: dict(kind=name, sha256=pin(digest))})
        check(sha(receipt_history.canonical(expected)) == sid, "checkpoint-mismatch")
        if pending and pending[-1][0] == source:
            check_idle(name, binding, stamp, pending.pop(), receipts)
    check(not pending, "unknown-idle")
    return receipts


def check_idle(name, binding, stamp, idle, receipts):
    source, bound, sid, when, digest, members = idle
    pin(members)
    check(source == sha(name.encode()) and bound == binding and pin(sid) not in receipts
          and datetime.fromisoformat(when) > datetime.fromisoformat(stamp), "invalid-idle")
    wire = receipt_history.canonical(dict(stamp=when, binding=binding, sources={name: dict(kind=name, sha256=digest)}))
    receipt_history.envelope(name, binding, sid, digest, wire, name)


def receipt_heads(meta, receipts):
    """Keep publication clocks distinct from idle clocks after checking the pins."""
    direct = {source: (binding, sid, datetime.fromisoformat(receipts[sid][0]))
              for source, binding, sid, _, _ in meta["checkpoint_pins"]}
    heads = direct.copy()
    for source, binding, sid, stamp, _, _ in meta.get("idle_pins", []):
        heads[source] = (binding, sid, datetime.fromisoformat(stamp))
    return direct, heads


def active_heads(meta):
    """Compare authentic receipt times, not the time of a local reinstallation."""
    return receipt_heads(meta, check_heads(meta))[1]


def check_latest(meta, direct, head):
    """A valid old receipt must never serve as the active checkpoint."""
    receipts = {sid: datetime.fromisoformat(stamp) for sid, stamp, _ in meta["receipts"]}
    newest, owners = {}, {}
    for sid, member in direct:
        parts = member.split("/", 3)
        check(len(parts) == 4 and parts[:2] == ["", "sessions"] and parts[2] in SOURCES, "direct-source")
        source = parts[2]
        check(sid in receipts, "unknown-publication")
        check(owners.setdefault(sid, source) == source, "mixed-publication")
        current = newest.get(source)
        if current is None or receipts[sid] > receipts[current]:
            newest[source] = sid
        elif receipts[sid] == receipts[current]:
            check(sid == current, "ambiguous-checkpoint")
    check([newest.get(name) for name in SOURCES] == [row[2] for row in meta["checkpoint_pins"]],
          "stale-checkpoint")
    check(head in newest.values() and receipts[head] == max(receipts.values()), "stale-publication")


def verify_checkpoint(identity, record, receipts, tokens, idle):
    name, binding, sid, stamp, data = record
    active = idle[:5] if idle else identity
    check(active == [sha(name.encode()), binding, sid, stamp, sha(data)], "changed-checkpoint")
    when = stamp if idle else receipts[sid][0]
    wire = receipt_history.canonical(dict(stamp=when, binding=binding,
                                          sources={name: dict(kind=name, sha256=sha(data))}))
    _, doc = receipt_history.verify(name, binding, sid, data, wire, name)
    check(bool(doc["files"]) == (idle is None), "unpublished-checkpoint")
    producer_policy.eligible(name, name, data, tokens)
    if idle:
        from session_fleet import member_digest
        check(member_digest(doc, name) == idle[5], "idle-scope-drift")
    return [name, binding, sid, stamp, cut.b64(data), name]


def encode(meta, heads, rows, expected):
    """Only the source handles raw checkpoints. Never promote them to originals."""
    check(expected["scope"] == SCOPE and expected["cp"] == sha(canonical(meta["checkpoint_pins"])),
          "checkpoint-binding")
    receipts = check_heads(meta)
    check_latest(meta, ((r[3], r[4]) for r in rows if r[7] is None), expected["head"])
    tokens = set(meta["policy"])
    check(producer_policy.digest(tokens) == expected["policy"], "policy")
    idle = {r[0]: r for r in meta.get("idle_pins", [])}
    sources = [verify_checkpoint(identity, record, receipts, tokens, idle.get(identity[0]))
               for identity, record in zip(meta["checkpoint_pins"], heads, strict=True)]
    counts = cut.checkpoint_rows(dict(sources=sources), ((r[4], r[1], r[5], r[3], r[2]) for r in rows))
    header = canonical(meta)
    check(len(header) <= 64 << 20, "metadata-bound")
    stream, package = cut.encode_observations(header, rows, expected, tokens)
    package["ref"] = export_source.inventory_from_cut(stream, package)
    stream.seek(0)
    return stream, package, counts


def snapshot(work, library, sink, expected, observe):
    cut.fence(expected, observe)
    with export_source.readonly(work, library) as (db, head, generation):
        meta, heads = read_metadata(db)
        check(anchor(db, head, generation / "manifest.jsonl", meta) == expected, "changed-generation")
        rows = cut.buffered(db, meta, expected)
    stream, package, counts = encode(meta, heads, rows, expected)
    cut.fence(expected, observe)
    with stream.getbuffer() as view:
        check(sink.write(view) == len(view), "short-transfer")
    cut.fence(expected, observe)
    return package, counts


def restore_metadata(db, meta, ref):
    check(set(meta) - {"idle_pins"} == {"receipts", "attestations", "policy", "checkpoint_pins", "sources", "history",
                        "commitments"} and all(meta[key] == [] for key in ("sources", "history", "commitments")),
          "unsupported-checkpoint")
    check_heads(meta)
    evidence = {key: meta[key] for key in ("receipts", "attestations", "policy")}
    pubs = ledger(ref, dict(evidence, cp=meta["checkpoint_pins"]), ref["policy"])
    db.executemany("INSERT INTO publications(snapshot,stamp,manifest) VALUES(?,?,?)", evidence["receipts"])
    db.executemany("INSERT INTO attestations VALUES(?,?,?)", evidence["attestations"])
    db.executemany("INSERT INTO thread_exclusions VALUES(?)", ((v,) for v in evidence["policy"]))
    return {}, pubs


def reconstruct(stream, package, db, *, observe):
    """A fresh private, non-writer inventory bound to external controller evidence."""
    check(package["anchor"].get("scope") == SCOPE, "wrong-scope")
    cut.fence(package["anchor"], observe)
    check(export_source.inventory_from_cut(stream, package) == package["ref"], "inventory")
    stream.seek(0)
    counts, sizes, kinds = cut._reconstruct(stream, package, db, observe=observe, aux=None,
                                           legacy=False, files_only=True)
    check(not kinds and not db.execute("SELECT 1 FROM fleet_sources").fetchone(), "writer-state")
    for table in ("fleet_sources", "fleet_history", "publications"):
        db.execute(f"""CREATE TRIGGER prevent_admission_{table} BEFORE INSERT ON {table}
                       BEGIN SELECT RAISE(ABORT, 'file recovery is read-only'); END""")
    counts.update(checkpointCommitments=len(SOURCES), writerReady=False, producerOriginalsVerified=False)
    cut.fence(package["anchor"], observe)
    return counts, sizes, kinds
