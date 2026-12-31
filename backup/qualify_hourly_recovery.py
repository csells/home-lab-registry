"""Exercise a screened BB publication and its idle checkpoint on private tmpfs.

Requires an existing authenticated operator grant and the actual receiver
database. Only new, local, short-lived Restic repositories can be written.
This rehearsal does not count as a Drive restore.
"""
from contextlib import closing, redirect_stdout
import io
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import zlib

import archive_index
import browse
import evidence_cut
import export_source
import hourly_cut
import hourly_inventory
import hourly_readback
from hourly_recovery import canonical, check, pin, sha
import hourly_stream
import hourly_writer
import json
import sys
from qualify_hourly_transport import loopback


class TemporaryRepository(hourly_writer.WriterRepository):
    def __init__(self, root):
        check(root.is_absolute() and root.resolve() == root and not root.exists(), "existing-repository")
        check(subprocess.check_output(["stat", "-f", "-c", "%T", root.parent]).strip() == b"tmpfs",
              "require-private-memory")
        check(root.parent.stat().st_uid == os.geteuid() != 0 and not root.parent.stat().st_mode & 0o077,
              "private-directory")
        root.mkdir(mode=0o700)
        self.root = root
        self.entry = dict(uri=str(root), password=secrets.token_hex(32))
        self.execute("init")
        self.identity = pin(self.read_json("cat", "config")["id"])
        self.entry["id"] = browse.HOURLY_PREFIX + self.identity[:12]

    def execute(self, *args, cwd=None, data=None):
        environment = dict(RESTIC_REPOSITORY=str(self.root), RESTIC_PASSWORD=self.entry["password"],
                           TMPDIR=str(self.root.parent), GOMAXPROCS="2", GOMEMLIMIT="160MiB")
        subprocess.run(["/usr/bin/restic", "--quiet", "--no-cache", *args],
                       env=environment, cwd=cwd or self.root.parent, input=data,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=True)

    def append(self, *args, **kwargs):
        before = set(self.listing())
        self.execute("backup", *args, **kwargs)
        self.execute("check", "--read-data")
        after = set(self.listing())
        check(before < after and len(after - before) == 1, "ambiguous-snapshot")
        return (after - before).pop()


def check_exclusion_refusals(row, policy):
    """Exercise only in-memory denials of an existing admitted observation."""
    pf = hourly_cut.pp.pf
    for token, reason in (
        (pf.source_token(row[1]), "excluded-source"),
        (pf.session_token(*row[8].split(":", 1)), "excluded-owner"),
        (pf.observation_token(row[4], row[1]), "excluded-member"),
    ):
        try:
            hourly_cut.screen_observation(row, set(policy) | {token})
        except ValueError as exc:
            check(str(exc) == reason, "wrong-refusal")
        else:
            raise ValueError("denied-observation-accepted")


def freeze(root, journal, directory, previous):
    """Export the two sides of an admitted checkpoint without a database copy."""
    generation = (root / "library/current").resolve(strict=True)
    check(generation.parent == root / "library", "wrong-generation")
    manifest = generation / "manifest.jsonl"
    kinds = {"bb": "bb"}
    with closing(sqlite3.connect((root / "work/locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        sid, stamp = db.execute("SELECT snapshot,stamp FROM publications ORDER BY stamp DESC LIMIT 1").fetchone()
        head = dict(snapshot=sid, stamp=stamp)
        meta = hourly_cut.source_metadata(db, kinds)
        if previous:
            # A retained, valid publication must not replace its later idle
            # admission even when all referenced objects are unchanged.
            old, = [row for row in meta["history"] if row[0] == previous.heads[sha(b"bb")][1]]
            receipt, name, binding, kind, _, _, wire, digest, *_ = old
            prior_stamp = json.loads(hourly_cut.raw(wire))["stamp"]
            old_data, = db.execute("SELECT manifest FROM fleet_history WHERE receipt=?", (receipt,)).fetchone()
            check(sha(old_data) == digest, "wrong-old-admission")
            stale = [name, binding, receipt, prior_stamp, hourly_cut.b64(old_data), kind]
            try:
                hourly_cut.journal_heads(dict(meta, sources=[stale]))
            except ValueError as exc:
                check(str(exc) == "stale-source", "unexpected-admission-failure")
            else:
                raise ValueError("stale-admission-accepted")
        anchor = export_source.describe_metadata(db, head, manifest, meta)

        def observe():
            journal.guard()
            check((root / "library/current").resolve(strict=True) == generation, "changed-generation")
            return export_source.describe(db, head, manifest, kinds), journal.policy

        hourly_cut.fence(anchor, observe)
        rows = hourly_cut.buffered(db, meta, anchor)
        stream, cut = hourly_cut.checked_snapshot(meta, rows, anchor)
        check_exclusion_refusals(rows[0], meta["policy"])
        cut["ref"] = export_source.inventory_from_cut(stream, cut)
        with journal.locked() as witness:
            evidence_cut.bind_review(journal, witness, dict(cut=cut, metadata=meta), kinds,
                                     set(meta["policy"]))
        directory.mkdir(mode=0o700)
        aux = directory / "manifests"
        aux.mkdir(mode=0o700)
        for digest, raw in db.execute("SELECT DISTINCT digest,manifest FROM fleet_history"):
            check(sha(raw) == pin(digest), "wrong-admission")
            item = aux / digest
            item.write_bytes(raw)
            item.chmod(0o400)
        sizes = dict(db.execute("SELECT DISTINCT hash,bytes FROM files"))
        check(sum(sizes.values()) <= 32 << 20, "rehearsal-bound")
        (directory / "objects").mkdir(mode=0o700)
        (directory / "capture.json").write_bytes(canonical(cut))
        (directory / "cut.z").write_bytes(zlib.compress(stream.getvalue()))
        for item in ("capture.json", "cut.z"):
            (directory / item).chmod(0o400)
        hourly_cut.fence(anchor, observe)
    return sha(canonical(cut)), sizes


def qualify_batches(directory, digest, sizes, fetch, guard):
    """Force eviction and interrupt the last frame of the genuine staged handoff."""
    import hourly_view

    reader = hourly_view.BatchReader(directory, sizes, {}, fetch, guard, digest, limit=4096)
    try:
        for name, size in sorted(sizes.items()):
            check(sha(reader.read(name, 0, size)) == name, "batch-content")
        reader.complete()
        check(reader.transfers == len(sizes) and reader.peak < sum(sizes.values()), "no-eviction")
        count = len({id(group) for group in reader.groups.values()})
        check(count > 1, "single-batch")
    finally:
        reader.close()

    for reason in ("short-handoff", "extra-handoff", "payload-digest", "unbound-handoff"):
        def interrupted(batch, sink):
            wire = io.BytesIO()
            receipt = fetch(batch, wire)
            data = wire.getvalue()
            if reason == "short-handoff":
                sink.write(data[:-1])
            elif reason == "extra-handoff":
                sink.write(data)
                sink.write(data[:1])
            elif reason == "payload-digest":
                sink.write(data[:-1] + bytes([data[-1] ^ 1]))
            else:
                sink.write(data)
                return None
            return receipt

        reader = hourly_view.BatchReader(directory, sizes, {}, interrupted, guard, digest)
        try:
            reader.read(min(sizes), 0, 1)
        except ValueError as exc:
            check(str(exc) == reason and reader.failed and not reader.verified and reader.stream is None,
                  "batch-refusal")
        else:
            raise ValueError("unverified-byte-released")
        finally:
            reader.close()
    return count


class Rehearsal:
    def __init__(self, root, journal, control):
        self.root, self.journal = root, journal
        self.control = control
        self.payload = TemporaryRepository(root / "payload")
        self.witness = TemporaryRepository(root / "witness")
        self.rows = []
        self.pending_denials = 0
        self.seal = None
        self.previous = None

    def ledger(self, operation, *values):
        authority = (self.payload.identity, self.witness.identity, self.policy())
        message = canonical([operation, *authority, *values])
        with os.fdopen(os.dup(self.control), "r+b", buffering=0) as channel:
            request = b"L" + message + b"\n"
            check(channel.write(request) == len(request), "ledger-request")
            response = channel.readline(66)
        check(response.endswith(b"\n"), "ledger-unavailable")
        check(self.policy() == authority[2], "ledger-policy")
        return pin(response[:-1].decode("ascii"))

    def policy(self):
        self.journal.guard()
        return self.journal.policy

    def select(self, rows, requested, chain):
        return hourly_inventory.select_current(rows, self.payload.identity, self.witness.identity,
                                               self.policy(), chain, requested)

    def backup(self, receiver):
        pairs = [(r["snapshot"], r["marker"], r["receipt"]) for r in self.rows]
        if self.rows:
            # Drop all in-memory verification results. The local triples are
            # untrusted until reproduced against the separate controller head.
            self.previous = None
            heads = []

            def head():
                heads.append(self.ledger("head"))
                return heads[-1]

            prior = head()
            with hourly_stream.rebuilt_history(self.payload, self.witness, self.policy, self.root,
                                               self.portable, self.authority, prior, self.capture) as restored:
                committed, recovered_head = restored
                self.previous = hourly_readback.resume(self.payload, self.witness, self.policy,
                                                       recovered_head, committed, files_only=False)
                check(list(map(tuple, committed)) == pairs, "different-predecessor")
                pairs = list(map(tuple, committed))
            check(head() == prior, "changed-controller")
            check(type(self.previous) is hourly_readback.Predecessor and len(heads) == 2, "restart-readback")
            prior = heads[-1]
            self.select(self.rows, self.previous.snapshot, prior)
        else:
            prior = hourly_inventory.start_chain(self.payload.identity, self.witness.identity, self.policy())
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            directory = Path(tmp) / "hourly"
            digest, sizes = freeze(receiver, self.journal, directory, self.previous)
            transferred = len(sizes.keys() - (self.previous.objects.keys() if self.previous else set()))
            if not self.previous:
                for reason in ("wrong-layout", "payload-members"):
                    # First withhold a required directory, then leave the
                    # layout intact but supply no backing files or transport.
                    if reason == "wrong-layout":
                        (directory / "objects").rename(Path(tmp) / "objects")
                    try:
                        hourly_writer.preflight(directory, digest, self.policy, files_only=False)
                    except ValueError as exc:
                        check(str(exc) == reason, "wrong-preflight-failure")
                    else:
                        raise ValueError("invalid-spool-accepted")
                    finally:
                        if reason == "wrong-layout":
                            (Path(tmp) / "objects").rename(directory / "objects")
                check(not self.payload.listing() and not self.witness.listing(), "early-write")

            def interrupted():
                pending, = self.payload.listing().keys() - {r["snapshot"] for r in self.rows}
                self.pending_denials += self.check_reader([dict(snapshot=pending)])
                try:
                    with hourly_writer.exclusive(self.root):
                        raise ValueError("second-writer-allowed")
                except BlockingIOError:
                    pass
                if self.previous:
                    try:
                        hourly_inventory.pinned_tip(self.payload, self.witness, self.policy, pairs, prior)
                    except ValueError as exc:
                        check(str(exc) == "Invalid recovery inventory", "unexpected-restart-failure")
                    else:
                        raise ValueError("pending-restart-accepted")
                try:
                    hourly_inventory.audit(self.payload, self.witness, self.policy)
                except ValueError:
                    return
                raise ValueError("unwitnessed-cut-accepted")

            with loopback(receiver, directory / "capture.json", self.journal, digest, sizes,
                          self.policy, baseline=self.previous is None) as route_factory:
                if self.previous is None:
                    with route_factory() as remote:
                        self.batches = qualify_batches(Path(tmp), digest, sizes, remote, self.policy)
                row, verified, seal = hourly_writer.protect(
                    self.root, directory, digest, self.policy, self.payload, self.witness, self.ledger,
                    prior, pairs, files_only=False, previous=self.previous, channel=route_factory(),
                    on_pending=interrupted)
            check(seal.transfers == seal.hashed == verified.reread == transferred, "unexpected-byte-scan")
            check(not os.path.ismount(directory / "objects") and not any((directory / "objects").iterdir()),
                  "view-not-retired")
            if not self.previous:
                self.baseline_peak = seal.peak
                check(seal.peak == sum(n + 65 for n in sizes.values()), "batch-space")
            else:
                check(seal.peak == 0, "idle-space")
            check(transferred == (0 if self.previous else len(verified.objects)), "unexpected-transfer")
            # The same authenticated cut may reach the scheduler again after
            # a lost response. It must not start another repository operation.
            committed = (*pairs, (row["snapshot"], row["marker"], row["receipt"]))
            chain = hourly_inventory.advance_chain(prior, *committed[-1])
            if self.previous:
                # A lost commit response needs a read-only confirmation. The
                # independent head must agree without another append or commit.
                with hourly_writer.exclusive(self.root):
                    confirmed = hourly_writer._finish(self.payload, self.witness, self.policy,
                                                      self.ledger, prior, digest, committed, chain,
                                                      files_only=False, pending=False)
                    check(confirmed == row, "unconfirmed-reply")
            try:
                hourly_writer.protect(self.root, directory, digest, self.policy, self.payload, self.witness,
                                      self.ledger, chain, committed, files_only=False, previous=verified)
            except ValueError as exc:
                check(str(exc) == "duplicate-receipt", "late-duplicate-check")
            else:
                raise ValueError("duplicate-capture")
        # Preserve only portable digests from the successful commit, before
        # any subsequent repository listing or recovery attempt.
        self.portable = canonical(dict(version=1, receipts=committed))
        self.authority = self.payload.identity, self.witness.identity, self.policy()
        self.capture = digest
        self.rows.append(row)
        self.seal = seal
        self.previous = verified
        self.transferred = transferred

    def check_reader(self, rows):
        config = dict(repos=[self.payload.entry, self.witness.entry], plans=[])
        check(browse.browse(dict(op="roots"), config)["total"] == 0, "visible-hourly")
        denied = 0
        for row in rows:
            for repo, key in ((self.payload, "snapshot"), (self.witness, "marker")):
                if key not in row:
                    continue
                for op in ("versions", "list", "preview"):
                    request = dict(op=op, repo=repo.entry["id"], snapshot=row[key], path="/")
                    try:
                        browse.browse(request, config)
                    except browse.BrowseError as exc:
                        check(str(exc) == "Unknown backup repository.", "late-browse-denial")
                        denied += 1
                    else:
                        raise ValueError("visible-hourly")
        return denied

    def recover(self, destination):
        rows = hourly_inventory.audit(self.payload, self.witness, self.policy)
        check(len(rows) in (1, 2), "incomplete-pair")
        chain = self.ledger("head")
        row = self.select(rows, rows[-1]["snapshot"], chain)
        if len(rows) == 2:
            pairs = [(r["snapshot"], r["marker"], r["receipt"]) for r in rows]
            self.check_rebuild_refusals(chain)
            for altered in (pairs[:1], pairs[::-1]):
                try:
                    hourly_inventory.pinned_tip(self.payload, self.witness, self.policy, altered, chain)
                except ValueError as exc:
                    check(str(exc) == "Invalid recovery inventory", "unexpected-restart-failure")
                else:
                    raise ValueError("stale-restart-accepted")
            check(hourly_inventory.pinned_tip(self.payload, self.witness, self.policy, pairs, chain) == row,
                  "incorrect-restart-tip")
            for retained, requested in ((rows, rows[0]), (rows[:1], rows[0]), (rows[1:], rows[1])):
                try:
                    self.select(retained, requested["snapshot"], chain)
                except ValueError:
                    continue
                raise ValueError("stale-restore-accepted")
        indexed = self.streamed(row, chain, destination)
        check(self.ledger("head") == chain, "changed-controller")
        check(indexed["cold_receipts"] == len(rows), "receipt-coverage")
        if len(rows) == 1:
            self.baseline = indexed
            return
        check(rows[0]["stamp"] == rows[1]["stamp"] and rows[0]["receipt"] != rows[1]["receipt"],
              "idle-cut-did-not-advance")
        first, second = (r["source_times"] for r in rows)
        check(len(first) == 1 and first.keys() == second.keys() and
              all(hourly_inventory.timestamp(first[k]) < hourly_inventory.timestamp(second[k]) for k in first),
              "idle-marker-did-not-advance")
        try:
            hourly_inventory.protection(self.payload, self.witness, self.policy, pairs, lambda: chain)
        except ValueError:
            pass
        else:
            raise ValueError("bb-only-protection-accepted")
        check(indexed == dict(self.baseline, cold_receipts=2), "idle-index-drift")
        retained = hourly_readback.audit_retained(self.payload, self.witness, self.policy,
                                                   lambda: self.ledger("head"), pairs, files_only=False)
        check(retained["generations"] == len(rows)
              and retained["observations"] == sum(r["observations"] for r in rows)
              and retained["object_entries"] == sum(r["objects"] for r in rows)
              and retained["producer_receipts"] == 3 and retained["object_bodies_read"] == 0
              and not retained["retirement_verified"] and not retained["restore_verified"], "retained-audit")
        denied = self.check_reader(rows)
        check(denied == 12 and self.pending_denials == 6, "browse-coverage")
        for repo in (self.payload, self.witness):
            self.policy()
            repo.execute("check", "--read-data")
        return dict(encrypted_generations=len(rows), restored_objects=rows[-1]["objects"],
                    restored_bytes=rows[-1]["size"], idle_clock_preserved=True, offsite=False,
                    resumed_from_restore=True, baseline_readback=rows[0]["objects"],
                    rebuilt_ledgers=2, rebuilt_resume=True, rebuilt_refusals=4,
                    exclusion_refusals_per_generation=3,
                    idle_readback=self.previous.reread, idle_transfer=self.transferred,
                    spool_rejections=2, concurrent_writers_refused=2, duplicate_cuts_refused=2,
                    idle_spool_hashes=self.seal.hashed, retained_generations=retained["generations"],
                    batch_refusals=4, eviction_batches=self.batches, ssh_refusals=6, ssh_loopback=True,
                    browse_refusals=denied, pending_browse_refusals=self.pending_denials,
                    baseline_batch_bytes=self.baseline_peak, idle_batch_bytes=self.seal.peak,
                    predecessor_recovered=True, restart_refusals=3, stale_admission_refused=True,
                    rollback_refusals=3, direct_stream=True, interrupted_refused=2, separate_reader=True,
                    confirmed_after_commit=True, idle_marker_advanced=True, bb_only_protection_refused=True, **indexed)


    def check_rebuild_refusals(self, chain):
        pairs = json.loads(self.portable)["receipts"]
        payload, witness, policy = self.authority
        for raw, authority, receipt in (
            (canonical(dict(version=1, receipts=pairs[:1])), self.authority, self.capture),
            (canonical(dict(version=1, receipts=pairs[::-1])), self.authority, self.capture),
            (self.portable, (witness, payload, policy), self.capture),
            (self.portable, self.authority, pairs[0][2]),
        ):
            sink = io.BytesIO()
            with tempfile.TemporaryDirectory(dir=self.root) as directory:
                try:
                    hourly_stream.send_rebuilt(self.payload, self.witness, self.policy, Path(directory),
                                               raw, authority, chain, receipt, sink, files_only=False)
                except ValueError as exc:
                    check(str(exc) in ("Invalid recovery inventory", "wrong-authority", "wrong-receipt")
                          and not sink.tell() and not any(Path(directory).iterdir()), "rebuild-refusal")
                else:
                    raise ValueError("invalid-rebuild-accepted")

    def streamed(self, row, chain, destination):
        """Pass only the authenticated expectation and a pipe to a new interpreter."""
        env = dict(HOME=str(self.root), TMPDIR=str(self.root), PATH="/usr/bin:/bin", LANG="C.UTF-8")
        reader = """import os, sys, json, traceback
from pathlib import Path
sys.path[:0] = [os.getcwd(), os.getcwd() + '/exporters']
from qualify_hourly_recovery import rebuild
os.umask(0o077)
try:
    with os.fdopen(int(sys.argv[1]), 'rb') as control:
        proof = json.load(control)
    print(json.dumps(rebuild(proof, Path(sys.argv[2]))))
except Exception as exc:
    print(json.dumps(dict(error=type(exc).__name__,lines=[f.lineno for f in traceback.extract_tb(exc.__traceback__)])))
    sys.exit(1)
"""
        proof = canonical(dict(authority=str(self.journal.authority), anchor=self.journal.anchor,
                               receipt=row["receipt"], policy=self.policy()))
        check(len(proof) <= 4096, "control-size")
        # Keep a bounded negative control for the tiny rehearsal only. The
        # actual cold reader consumes the pipe directly, with no disk unpack.
        bad = io.BytesIO()

        class Tee:
            def write(self, data):
                check(bad.tell() + len(data) <= 2 << 20, "control-bound")
                n = sink.write(data)
                bad.write(data[:n])
                return n

            def flush(self):
                sink.flush()

        r, w = os.pipe()
        with os.fdopen(r, "rb") as control:
            with os.fdopen(w, "wb") as output:
                output.write(proof)
            with subprocess.Popen([sys.executable, "-I", "-B", "-c", reader, str(r), destination],
                                  env=env, cwd=Path(__file__).resolve().parent, pass_fds=(r,),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                with proc.stdin as sink:
                    check(self.ledger("head") == chain and self.capture == row["receipt"], "wrong-controller")
                    with tempfile.TemporaryDirectory(dir=self.root) as directory:
                        sent = hourly_stream.send_rebuilt(
                            self.payload, self.witness, self.policy, Path(directory),
                            self.portable, self.authority, chain, self.capture, Tee(), files_only=False)
                        check(not any(Path(directory).iterdir()), "ledger-retained")
                    check(self.ledger("head") == chain, "changed-controller")
                code = proc.wait(timeout=60)
                report = json.loads(proc.stdout.read(2048))
                if code:
                    lines = report.get("lines", [])
                    if all(type(n) is int for n in lines):
                        raise ValueError("reader-failed-" + "-".join(map(str, lines)))
                    raise ValueError("reader-failed")
        check(sent["objects"] == row["objects"] and sent["bytes"] == row["size"] and
              self.select(self.rows, row["snapshot"], chain) == row, "stream-count")
        # All file bytes arrived, but the controller never authorized EOF.
        incomplete = destination.with_name(destination.name + "-interrupted")
        bad.seek(-65, 2)
        check(bad.read() == row["receipt"].encode() + b"\n", "control-trailer")
        bad.truncate(bad.tell() - 65)
        bad.seek(0)
        try:
            hourly_stream.receive(bad, row["receipt"], self.policy, incomplete, files_only=False)
        except ValueError as exc:
            check(str(exc) == "missing-commit" and not (incomplete / "work/locations.db").exists(),
                  "unexpected-failure")
        else:
            raise ValueError("truncated-stream-accepted")
        return report


def rebuild(proof, destination):
    """Rehearsal grants bind the enrolled pair, with the individual receipt on a separate pipe."""
    import policy_witness
    check(not any(k.startswith("RESTIC_") for k in os.environ), "unexpected-access")
    authority = Path(proof["authority"])

    def policy():
        current = policy_witness.current(authority, cut=proof["anchor"])
        check(current == proof["policy"], "changed-policy")
        return current

    with policy_witness.continuous(authority, cut=proof["anchor"]), redirect_stdout(io.StringIO()):
        result = hourly_stream.receive(sys.stdin.buffer, proof["receipt"], policy, destination, files_only=False)
        return verify_search(result, destination)


def verify_search(result, destination):
    check(result["physical"] and result["integrity"] and result["identical"], "cold-index")
    work = destination / "work"

    def query(term="mime:*", **filters):
        request = dict(op="collection-search", query=term, include_sessions=True, **filters)
        reply = archive_index.indexed(request, work / "locations.db", None, work / "config")
        check(0 < reply["total"] == len(reply["entries"]), "incomplete-search")
        hits = {(row["path"], row["pin"]): row["session"] for row in reply["entries"]}
        check(len(hits) == reply["total"], "duplicate-search-result")
        return hits

    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        current = set(db.execute("SELECT path,hash FROM search_files"))
        history = current | set(db.execute("SELECT path,hash FROM search_versions"))
        observed = set(db.execute("SELECT path,hash FROM files"))
    # These complete BB exports include two primary members per thread,
    # plus transcripts and attachment ledgers available in history.
    primary = {k for k in observed if Path(k[0]).name in ("thread.json", "events.json")}
    check(len(current) == result["pins"] and primary <= current, "catalog-coverage")
    check(observed == history and len(history) == result["observations"], "history-coverage")
    for historical, expected in ((False, current), (True, history)):
        physical = query(history=historical)
        check(physical.keys() == expected, "physical-coverage")
        for provider in {path.split("/")[2] for path, _ in expected}:
            subset = {k: v for k, v in physical.items() if k[0].split("/")[2] == provider}
            check(query(provider=provider, history=historical) == subset, "metadata-disagreement")
            check(all(s["provider"] == provider and s["observed_at"] for s in subset.values()),
                  "metadata-coverage")
    # Each genuine BB event carries the schema key threadId. Never expose a
    # search term taken from a private conversation or any individual hit.
    events = {key for key in primary if Path(key[0]).name == "events.json"}
    for historical in (False, True):
        hits = query("threadId", provider="bb", history=historical)
        check(events and events <= hits.keys(), "missing-event-posting")
        for key in events:
            s = hits[key]
            day = s["started_day"]
            check(day and archive_index.session_key(key[0]).split("/", 2) ==
                  [s["machine"], "bb", s["id"]], "session-fields")
            narrowed = query("threadId", provider="bb", history=historical, session_id=s["id"],
                             machine=s["machine"], started_from=day, started_through=day)
            check(narrowed == {k: v for k, v in hits.items()
                               if archive_index.session_key(k[0]) == archive_index.session_key(key[0])
                               and v["started_day"] == day}, "event-filter")
    return dict(cold_search_pins=len(current), cold_history_pins=len(history), event_hits=len(events),
                cold_sessions=len({archive_index.session_key(path) for path, _ in primary}),
                cold_observations=result["observations"],
                cold_receipts=result["sidecars"])
