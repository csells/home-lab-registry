"""Private R3 cold replay of a real BB publication and its idle successor.

Run only under a fresh independent staging grant. No remote fetch, sender
database or preexisting index. No production receipt is claimed.
"""
import base64
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

from evidence_checks import compare_admission, source_document
from exporters import bb_history, purge_filter
from exporters.producer_witness import journal_original, require
from hourly_recovery import sha
import latest_search
import local_archive
import receipt_history
import searchable_text
from receive_search_receipt import register_sources, require_populated_index
from session_fleet import digest, now, verify_idle


def initialize(work, tokens):
    work.mkdir()
    (work / "mount").mkdir()
    config = work / "config"
    shutil.copytree(Path(latest_search.__file__).parent / "recoll", config)
    searchable_text.configure(config, (config / "recoll.conf").read_bytes().replace(
        b"${ARCHIVE_SNAPSHOT_MOUNT}", bytes(work / "mount")))
    with closing(sqlite3.connect(work / "locations.db")) as db, db:
        db.execute("CREATE TABLE thread_exclusions(token TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO thread_exclusions VALUES(?)", [(t,) for t in tokens])
        db.execute("CREATE TABLE origins(snapshot TEXT,member TEXT,original TEXT,PRIMARY KEY(snapshot,member))")
        # The incremental mapper reads prior dates before the first register.
        db.execute("""CREATE TABLE files(path TEXT NOT NULL, hash TEXT NOT NULL, bytes INTEGER NOT NULL,
                   snapshot TEXT NOT NULL, member TEXT NOT NULL, local TEXT NOT NULL,
                   PRIMARY KEY(path,snapshot,member))""")


def receive(directory):
    """Return only transport evidence. The custodian confirms admission separately."""
    import collect_plan
    import fleet_wire
    from manifest_screen import screen

    context = json.loads((directory / "context").read_bytes())
    tokens = set(context["tokens"])
    hello = json.loads(fleet_wire.receive(sys.stdin.buffer, 4096))
    require(hello["id"] == "bb" and digest(hello["binding"]) == context["binding"])
    prior = (directory / "prior").read_bytes() if context["incremental"] else None
    wire = []

    def inspect(data):
        screen(data, tokens)
        require("bb_suffixes" in json.loads(data) and not wire)
        wire.append(sha(data))

    source = dict(kind="bb", id="bb", command=["upload"], incremental=True, bb_suffixes=True)
    stats = collect_plan.collect_one(source, directory / "incoming", prior,
                                     objects=directory.parent / "library/objects",
                                     transport=fleet_wire.upload, inspect_manifest=inspect)
    require(len(wire) == 1)
    fleet_wire.send(sys.stdout.buffer, json.dumps(dict(transport=wire[0], size=stats["transfer_bytes"])).encode())


def transfer(root, journal, tokens, profile, ticket, raw, payload, prior):
    from exporters import collect_plan, fleet_sender
    require(Path(fleet_sender.collect_plan.__file__).samefile(collect_plan.__file__))

    def witness(sock):
        with journal.locked() as db:
            request = journal.request(db, "bb", "bb", ticket["seq"], tokens)
        require(journal_original(sock, journal, request, tokens) == ticket)
        return True

    directory = root / str(ticket["seq"])
    folder = directory / "producer"
    folder.mkdir(parents=True)
    incoming = directory / "incoming"
    incoming.mkdir()
    doc = json.loads(raw)
    require(len(payload) == len(doc["files"]))
    for item, encoded in zip(doc["files"], payload, strict=True):
        blob = base64.b64decode(encoded, validate=True)
        require(sha(blob) == item["sha256"] and len(blob) == item["bytes"])
        require(not purge_filter.mentions_in(io.BytesIO(blob), tokens))
        member = Path(item["path"])
        require(not member.is_absolute() and ".." not in member.parts)
        target = folder / member
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(blob)
    (folder / "manifest.json").write_bytes(raw)
    script = """import sys,json
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
from bb_legacy import send_export
assert sys.argv[4] == '--witness-fd'
send_export(Path(sys.argv[3]), json.load(sys.stdin), int(sys.argv[5]), sys.stdout.buffer)
"""
    argv = [sys.executable, "-I", "-B", "-c", script, str(Path(collect_plan.__file__).parent),
            str(Path(bb_history.__file__).parent), str(folder)]
    (directory / "context").write_text(json.dumps(dict(tokens=sorted(tokens), binding=ticket["binding"],
                                                       incremental=prior is not None)))
    if prior is not None:
        (directory / "prior").write_bytes(prior)
    receiver = """import sys
from pathlib import Path
sys.path[:0] = sys.argv[1:5]
from qualify_witness_pair import receive
receive(Path(sys.argv[5]))
"""
    candidate = Path(__file__).resolve().parent
    runtime = Path(bb_history.__file__).resolve().parents[1]
    command = [sys.executable, "-I", "-B", "-c", receiver, str(candidate / "exporters"),
               str(candidate), str(runtime / "exporters"), str(runtime), str(directory)]
    source = dict(id="bb", binding=profile, command=argv, receiver=command)
    if prior is None:
        # Replay the same export to a separate scratch receiver. An explicit
        # custody refusal must precede even the first forwarded tar block.
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            refused = Path(tmp)
            (refused / "incoming").mkdir()
            shutil.copyfile(directory / "context", refused / "context")
            attempt = dict(source, receiver=[*command[:-1], tmp])
            diagnostic = {}
            try:
                fleet_sender.relay(attempt, refused, diagnostic=diagnostic, witness=lambda sock: False)
            except ValueError as exc:
                require(str(exc) == "Independent custody failed" and diagnostic["forwarded"] == 0)
            else:
                raise ValueError("Custody refusal did not stop transfer")
    diagnostic = {}
    with redirect_stdout(io.StringIO()):
        bb_history.verify(folder)
        result = fleet_sender.relay(source, directory, diagnostic=diagnostic, witness=witness)
    require(result["size"] == diagnostic["forwarded"] > 0)
    admitted = (incoming / "bb/manifest.json").read_bytes()
    require(len({result["transport"], sha(raw), sha(admitted)}) == 3)
    return incoming, admitted, result["transport"]


def check_idle_publication(db, tokens, profile, sid, stamp, raw):
    """Exercise the non-journal write on the same real pair, then undo it."""
    import hourly_cut
    import published_files
    from session_fleet import store_checkpoint

    db.execute("SAVEPOINT file_proof")
    try:
        def read():
            rows = db.execute("SELECT source,binding,receipt,stamp,manifest FROM fleet_sources").fetchall()
            require(len(rows) == 1 and rows[0][0] == "bb")
            return published_files.checkpoint_metadata(db, rows), rows[0]

        before, old = read()
        receipts = {key: (when, value) for key, when, value in before["receipts"]}
        for _ in range(2):
            store_checkpoint(db, "bb", profile, sid, raw, stamp, idle=True)
            after, current = read()
            idle, = after.pop("idle_pins")
            require(after == before and current[2] == sid)
            published_files.check_idle("bb", old[1], old[3], idle, receipts)
            source = published_files.verify_checkpoint(after["checkpoint_pins"][0], current, receipts, tokens, idle)
            counts = hourly_cut.checkpoints(db, dict(sources=[source]))
            require(counts["bb"]["delta"] == 0 and counts["bb"]["members"] > 0)
        # A previous manifest digest cannot authenticate the new receipt.
        try:
            published_files.check_idle("bb", old[1], old[3], [*idle[:4], sha(old[4]), idle[5]], receipts)
        except ValueError as exc:
            require(str(exc) == "unbound-source")
        else:
            raise ValueError("Swapped idle digest accepted")
        try:
            published_files.verify_checkpoint(after["checkpoint_pins"][0], current, receipts, tokens,
                                              [*idle[:5], sha(old[4])])
        except ValueError as exc:
            require(str(exc) == "idle-scope-drift")
        else:
            raise ValueError("Changed inventory commitment accepted")
        members = json.loads(raw)["member_pins"]
        owner = next(iter(members))
        missing = "/sessions/bb/" + owner + "/" + next(iter(members[owner]))
        available = db.execute("""SELECT member,hash,stamp,snapshot,bytes FROM files
                                  JOIN publications USING(snapshot) WHERE member<>?""", (missing,))
        try:
            hourly_cut.checkpoint_rows(dict(sources=[source]), available)
        except ValueError as exc:
            require(str(exc) == "checkpoint-member")
        else:
            raise ValueError("Missing idle member accepted")
    finally:
        db.execute("ROLLBACK TO file_proof")
        db.execute("RELEASE file_proof")


def replay(root, journal, tokens, profile, ticket, original, payload, prior=None):
    require(digest(profile) == ticket["binding"] and profile["kind"] == "bb")
    source_document("bb", "bb", original, tokens)
    require(ticket["raw"] == sha(original))
    incoming, raw, wire_digest = transfer(root, journal, tokens, profile, ticket, original, payload, prior)
    doc = json.loads(raw)
    compare_admission("bb", "bb", raw, tokens, ticket)
    stamp = now()
    cap = dict(stamp=stamp, binding=ticket["binding"], sources={"bb": dict(kind="bb", sha256=sha(raw))})
    envelope = receipt_history.canonical(cap)
    sid = sha(envelope)
    work, library = root / "work", root / "library"
    database = work / "locations.db"
    require(len(payload) == len(doc["files"]))
    if payload:
        initialize(work, tokens)
        destination = work / "mount" / sid / "sessions"
        destination.parent.mkdir(parents=True)
        incoming.rename(destination)
        with redirect_stdout(io.StringIO()):
            gaps = register_sources(work, destination, Path("/sessions"), cap, sid, sid, stamp,
                                    {"bb": profile}, {}, proof="local")
            require(not any(gaps.values()))
            latest_search.publish_latest(database, work / "config", work / "mount")
            local_archive.publish(library, database, work / "mount")
    require_populated_index(work, physical=True)
    verify_idle(database, library, "bb", "bb", doc)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not payload:
            check_idle_publication(db, tokens, profile, sid, stamp, raw)
        receipt_history.record(db, "bb", ticket["binding"], sid, stamp, raw, envelope, "bb", ticket["policy"])
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        stored = receipt_history.check_source(db, "bb", ticket["binding"], "bb", tokens)
        require(stored == raw)
        record, wire, policy = db.execute("SELECT evidence,envelope,policy FROM fleet_history WHERE receipt=?",
                                          (sid,)).fetchone()
        publication = db.execute("SELECT snapshot,stamp,manifest FROM publications WHERE snapshot=?", (sid,)).fetchone()
        proof = db.execute("SELECT manifest FROM attestations WHERE snapshot=? AND proof='local'", (sid,)).fetchone()
    return dict(ticket=ticket, policy=policy, record=record, transport=wire_digest, receipt=sid,
                envelope=base64.b64encode(wire).decode(), checkpoint=base64.b64encode(stored).decode(),
                publication=list(publication) if publication else None, local=proof[0] if proof else None)


def pair(journal, tokens, original, idle, ticket, transmit, packet):
    from policy_witness import continuous
    root = journal.path.parent
    os.environ.update(HOME=str(root), TMPDIR=str(root), XDG_CACHE_HOME=str(root), XDG_CONFIG_HOME=str(root))
    with continuous(journal.authority, cut=journal.anchor):
        recovery = None
        if packet.get("encrypted_rehearsal") is True:
            from qualify_hourly_recovery import Rehearsal
            recovery = Rehearsal(root, journal, packet["control"])
        first = replay(root, journal, tokens, packet["profile"], ticket, original, packet["payload"])
        with journal.locked() as db:
            result = journal.confirm(db, first, tokens)
            require(result["published"] and not result["replay"])
            require(journal.confirm(db, first, tokens)["replay"])
        receiver = root
        prior = base64.b64decode(first["checkpoint"], validate=True)
        if recovery:
            recovery.backup(root)
            receiver = root / "cold-receiver"
            recovery.recover(receiver)
            uri = (receiver / "work/locations.db").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                recovered = receipt_history.check_source(db, "bb", ticket["binding"], "bb", tokens)
                require(recovered == prior)
                prior = recovered
        # Only the independent operator can install the next declaration.
        # Use a dedicated control descriptor, never log a receipt to stdout.
        with os.fdopen(os.dup(packet["control"]), "r+b", buffering=0) as control:
            control.write(first["receipt"].encode())
            require(control.read(1) == b"+")
        with journal.locked() as db:
            request = journal.request(db, "bb", "bb", 1, tokens)
            require(request["previous"] == first["receipt"])
        successor = transmit(idle, request=request)
        require(successor and successor["previous"] == first["receipt"])
        second = replay(receiver, journal, tokens, packet["profile"], successor, idle, [], prior)
        with journal.locked() as db:
            result = journal.confirm(db, second, tokens)
            require(not result["published"] and not result["replay"])
        with journal.locked() as db:
            chain = journal.inventory(db, {"bb": "bb"}, tokens)
            require(len(chain) == 2 and chain[first["receipt"]][2] == original and chain[second["receipt"]][2] == idle)
            try:
                journal.inventory(db, {"bb": "bb", "native": "native"}, tokens)
            except ValueError as exc:
                require(str(exc) == "missing-source")
            else:
                raise ValueError("Missing native evidence accepted")
        restored = {}
        if recovery:
            recovery.backup(receiver)
            restored = recovery.recover(root / "cold-successor")
    return dict(originals=2, acknowledged=2, publications=1, idle=1, native_missing_refused=True, **restored,
                receipt_retry_idempotent=True, verified_index=True, distinct_transport_pins=True,
                framed_relay=True, refusal_forwarded_bytes=0, live_delivery=False, idle_file_proof=True)
