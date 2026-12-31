"""Run the real sender over pinned SSH against a disposable archive inside the private guest."""
from contextlib import closing, contextmanager, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


@unittest.skipUnless(os.environ.get("SSH_CONNECTION"), "requires an SSH producer session")
class RemoteExportStatus(unittest.TestCase):
    def test_legacy_error_class_only(self):
        exporters = Path(__file__).resolve().parent / "exporters"
        sys.path.insert(0, str(exporters))
        self.addCleanup(sys.path.pop, 0)
        import collect_plan

        with tempfile.TemporaryDirectory() as folder:
            # A fixed command predating status codes returns only exit 1.
            # Exercise the real exporters without opening producer stores.
            for script, args, reason in (
                ("session_files.py", ["--root", folder, "--config", folder + "/absent"], "missing"),
                ("bb_legacy.py", ["--database", folder + "/absent", "--tar",
                                  "--session-export", "--since=-"], "invalid_json"),
            ):
                for flags in ([], ["-v"]):
                    command = ["/usr/bin/env", "-u", "SSH_CONNECTION", "-u", "SESSION_EXPORT_STATUS",
                               sys.executable, "-E", "-s", "-B", *flags, exporters / script, *args]
                    diagnostic = {}
                    with self.assertRaises(subprocess.CalledProcessError) as caught:
                        with collect_plan.capture_stream(command, folder, None, 0, "source", timeout=10,
                                                         typed_status=True, diagnostic=diagnostic) as reader:
                            self.assertEqual(reader.read(1), b"")
                    self.assertEqual(caught.exception.returncode, 1)
                    self.assertIsNone(caught.exception.stderr)
                    self.assertEqual(caught.exception.cmd, ["source"])
                    self.assertEqual(diagnostic, {"reason": "unknown" if flags else reason})

    def test_status_survives_without_collector_environment(self):
        exporters = Path(__file__).resolve().parent / "exporters"
        env = os.environ.copy()
        env.pop("SESSION_EXPORT_STATUS", None)
        with tempfile.TemporaryDirectory() as folder:
            # Fail before opening any live store. Empty stdin is a truncated
            # checkpoint and the private directory contains no source policy.
            for script, args, status in (
                ("session_files.py", ["--root", ".", "--config", "absent", "--since", "-"], 43),
                ("bb_legacy.py", ["--database", "absent", "--tar", "--session-export", "--since=-"], 45),
                ("session_files.py", ["--root", ".", "--config", "absent"], 1),
            ):
                with self.subTest(script=script, status=status):
                    proc = subprocess.run([sys.executable, "-E", "-s", "-B", exporters / script, *args],
                                          cwd=folder, env=env, input=b"", capture_output=True, timeout=15)
                    self.assertEqual(proc.returncode, status)
                    self.assertEqual(len(proc.stdout), 0)


def proof(rows):
    digest = hashlib.sha256()
    count = 0
    for row in rows:
        digest.update((json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n").encode())
        count += 1
    return count, digest.hexdigest()


def evidence(root, name):
    """Reconstruct the source evidence from the *published* objects and metadata index."""
    import archive_index
    import session_fleet
    work, library = root / "work", root / "library"
    database = work / "locations.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        manifest, = db.execute("SELECT manifest FROM fleet_sources WHERE source=?", (name,)).fetchone()
        manifest = json.loads(manifest)
        session_fleet.verify_idle(database, library, name, "native", manifest)
        session_fleet.require_populated_index(work)
        session_fleet.thread_purge.require_idle(work)
        result = {}
        direct = dict(db.execute("""SELECT member,path FROM files JOIN search_files USING(path,hash)
                                     WHERE member LIKE ?""", ("/sessions/" + name + "/%",)))
        for member, pin in manifest["revisions"].items():
            obj = library / "objects" / pin
            with obj.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                    raise ValueError("Stored bytes differ")
            if not member.endswith("/session.json"):
                continue
            folder = Path(member).parent
            prefix = "/sessions/" + name + "/"
            path = direct[prefix + member]
            owner = archive_index.session_key(path)
            stream = (folder / (folder.name + ".jsonl")).as_posix()
            if archive_index.session_key(direct[prefix + stream]) != owner:
                raise ValueError("Session stream belongs to another owner")
            meta = json.loads(obj.read_bytes())["session"]
            indexed = set(db.execute("SELECT field,value FROM session_fields WHERE source=? AND owner=?",
                                     (path,owner)))
            for key, field in (("working_dir","working_dir"), ("project_id","project_id"),
                               ("model_name","model"), ("provider_name","model_provider"),
                               ("reasoning_effort","reasoning_effort"), ("parent_session_id","parent_thread_id")):
                value = meta.get(key)
                if value and key == "parent_session_id":
                    value = folder.name[:-len(meta["id"])] + value
                if value and (field, value) not in indexed:
                    raise ValueError("Missing searchable source metadata")
            if meta.get("working_dir"):
                request = dict(op="collection-search", path="/", query="mime:*", session_id=folder.name,
                               working_dir=meta["working_dir"], provider="goose", machine=owner.split("/")[0])
                matches = archive_index.indexed(request, database, None, work / "config")
                if not matches["total"]:
                    raise ValueError("Working directory search failed")
                request["working_dir"] += "/."
                if archive_index.indexed(request, database, None, work / "config")["total"]:
                    raise ValueError("Working directory filter ignored")
            with (library / "objects" / manifest["revisions"][stream]).open("rb") as events:
                result[folder.name] = proof(json.loads(line)["source"] for line in events)
        return result


def bb_evidence(root, name):
    import archive_index
    import session_fleet
    from exporters.bb_event_ledger import read_events

    work, library = root / "work", root / "library"
    database = work / "locations.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        manifest, = db.execute("SELECT manifest FROM fleet_sources WHERE source=?", (name,)).fetchone()
        manifest = json.loads(manifest)
        session_fleet.verify_idle(database, library, name, "bb", manifest)
        session_fleet.require_populated_index(work)
        owner, = manifest["member_pins"]
        pin = manifest["event_pins"][owner]
        obj = library / "objects" / pin
        with obj.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
                raise ValueError("Wrong published event pin")
        request = dict(op="collection-search", path="/", query="mime:*", session_id=owner, provider="bb")
        matches = archive_index.indexed(request, database, None, work / "config")
        if not any(item["pin"] == pin for item in matches["entries"]):
            raise ValueError("Latest event history missing from search")
        return proof([row["id"], row["seq"], row["type"], row["data"]] for row in read_events(obj))


def bb_source(db):
    thread = os.environ["BB_THREAD_ID"]
    if db.execute("SELECT 1 FROM project_attachment_threads WHERE thread_id=?", (thread,)).fetchone():
        raise ValueError("This trial needs a thread without external attachments")
    rows = db.execute("SELECT id, sequence, type, data FROM events WHERE thread_id=? "
                      "ORDER BY sequence, id", (thread,))
    return list(proof([key, seq, kind, None if kind == "provider.env-resolved" else json.loads(raw)]
                      for key, seq, kind, raw in rows))


def observed_export():
    """Audit the real exporter's transaction before SQLite releases the snapshot."""
    from unittest.mock import patch
    sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
    import bb_legacy
    import session_files
    open_store = session_files.readonly_store
    evidence_file = Path(sys.argv[2])
    del sys.argv[1:3]

    @contextmanager
    def observe(database):
        with open_store(database) as db:
            yield db
            if not db.in_transaction:
                raise ValueError("Lost the active transaction")
            with evidence_file.open("x") as out:
                json.dump(bb_source(db), out)

    with patch.object(session_files, "readonly_store", observe):
        return bb_legacy.main()


def serve(kind="native"):
    # Only the SSH test parent holds the lifetime of this temporary root.
    from test_session_seed import Migration
    import prepare_session_archive
    import session_fleet
    os.umask(0o077)
    base = Path.cwd().resolve(strict=True)
    settings = json.loads((base / "unified/receiver.json").read_bytes())
    name, = [k for k, v in settings["sources"].items() if v["kind"] == kind]
    profile = session_fleet.binding(settings, name)
    with tempfile.TemporaryDirectory(prefix="relay-", dir=base) as folder:
        root = Path(folder)
        with redirect_stdout(io.StringIO()):
            config = Migration().stage(base / "sample2", root)
            prepare_session_archive.import_exclusions(root / "work", base / "unified/policy.json")
        config["sources"] = {name: profile}
        route = root / "receiver.json"
        route.write_text(json.dumps(config))
        print(json.dumps(dict(route=str(route), name=name, profile=profile)), flush=True)
        for command in sys.stdin:
            if command == "check\n":
                check = bb_evidence if kind == "bb" else evidence
                print(json.dumps(check(root, name)), flush=True)
            elif command == "idle\n":
                with closing(sqlite3.connect(root / "work/locations.db")) as db:
                    has_sources = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fleet_sources'").fetchone()
                    sources = db.execute("SELECT count(*) FROM fleet_sources").fetchone()[0] if has_sources else 0
                    pubs, files = db.execute("SELECT (SELECT count(*) FROM publications),count(*) FROM files").fetchone()
                    print(json.dumps([sources, pubs, files]), flush=True)
            else:
                raise ValueError("Unknown verification command")


@unittest.skipUnless(os.getenv("SESSION_RELAY_SSH"), "requires a private staged receiver and enrolled workstation")
class RealRelay(unittest.TestCase):
    @unittest.skipUnless(os.getenv("SESSION_ACTIVE_BB_REVIEW") == "1", "requires an active approved BB thread")
    def test_busy_bb_upload(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
        import fleet_sender
        import session_files

        database = Path.home() / ".bb/bb.db"
        thread = os.environ["BB_THREAD_ID"]

        ssh = os.environ["SESSION_RELAY_SSH"]
        server = "cd candidate && python3 -B checks/backup/test_session_relay.py --serve-bb"
        with tempfile.TemporaryDirectory() as tmp, subprocess.Popen([ssh, server], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as guest:
            hello = json.loads(guest.stdout.readline())
            name = hello["name"]
            receiver = [ssh, "cd candidate && " + shlex.join(["python3", "-B", "checks/backup/session_fleet.py",
                                                               hello["route"], name])]
            prior = None
            for phase in ("initial", "change", "retry"):
                check = Path(tmp).resolve() / phase
                command = [sys.executable, "-B", str(Path(__file__).resolve()), "--observe-bb", str(check),
                           "--database", str(database), "--session-export", "--tar", "--since", "-", "--thread", thread]
                source = dict(command=command, id=name, binding=hello["profile"], receiver=receiver)
                if phase == "change":
                    deadline = time.monotonic() + 120
                    while time.monotonic() < deadline:
                        with session_files.readonly_store(database) as db:
                            if bb_source(db) != prior:
                                break
                        time.sleep(3)
                    else:
                        self.fail("No live BB change observed")
                stats = fleet_sender.relay(source, Path(tmp).resolve())
                self.assertTrue(fleet_sender.fresh(stats))
                self.assertFalse(stats["issues"] or stats["missing"] or stats["deferred"])
                guest.stdin.write(b"check\n")
                guest.stdin.flush()
                actual = json.loads(guest.stdout.readline())
                self.assertTrue(actual == json.loads(check.read_bytes()), "Published events differ from the snapshot")
                if phase == "change":
                    self.assertTrue(actual != prior)
                    self.assertGreater(stats["reused_prefix_bytes"] + stats["reused_block_bytes"], 0)
                if phase == "retry" and actual == prior:
                    self.assertTrue(all(stats[k] == 0 for k in
                                        ("files", "payload_bytes", "indexed", "stored_bytes", "indexed_bytes")))
                prior = actual
                print("BB live", phase, actual[0], json.dumps({k: stats[k] for k in (
                    "transfer_bytes", "checkpoint_bytes", "verified_row_bytes", "payload_bytes",
                    "reused_prefix_bytes", "reused_block_bytes", "stored_bytes", "indexed_bytes")}), flush=True)
            guest.stdin.close()
            self.assertEqual(guest.wait(timeout=60), 0)

    def test_interrupted_goose_upload(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
        import collect_plan
        import fleet_sender
        import fleet_wire
        import mac_conversations
        import session_files
        home = Path.home()
        stores = mac_conversations.inventory(home, {})[0]
        self.assertTrue(stores)

        def local():
            observed = {}
            for store in stores:
                prefix = "" if store == mac_conversations.STANDARD else hashlib.sha256(str(store).encode()).hexdigest()+"."
                with session_files.readonly_store(home / store) as db:
                    db.row_factory = sqlite3.Row
                    for identity, in db.execute("SELECT id FROM sessions"):
                        rows = db.execute("SELECT * FROM messages WHERE session_id=? ORDER BY created_timestamp,id",
                                          (identity,))
                        observed[prefix + identity] = list(proof(dict(row) for row in rows))
            return observed

        ssh = [os.environ["SESSION_RELAY_SSH"]]
        server = "cd candidate && python3 -B checks/backup/test_session_relay.py --serve"
        with tempfile.TemporaryDirectory() as tmp, subprocess.Popen([*ssh, server], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as guest:
            hello = json.loads(guest.stdout.readline())
            name = hello["name"]
            work = Path(tmp).resolve()
            rules = work / "rules.json"
            rules.write_text(json.dumps(dict(goose_databases=list(map(str, stores)), session_members=True)))
            command = [sys.executable, "-B", session_files.__file__, "--root", str(home),
                       "--config", str(rules), "--since", "-"]
            receiver = [*ssh, "cd candidate && " + shlex.join(["python3", "-B", "checks/backup/session_fleet.py",
                                                                hello["route"], name])]
            source = dict(command=command, id=name, binding=hello["profile"], receiver=receiver)
            expected = local()
            def counters():
                guest.stdin.write(b"idle\n")
                guest.stdin.flush()
                return json.loads(guest.stdout.readline())
            initial = counters()
            # An inaccessible producer config must yield a content-free
            # diagnosis and leave the receiver checkpoint untouched.
            unavailable = work / "held"
            rules.rename(unavailable)
            diagnostic = {}
            try:
                with self.assertRaises(subprocess.CalledProcessError):
                    fleet_sender.relay(source, work, diagnostic=diagnostic)
            finally:
                unavailable.rename(rules)
            self.assertEqual(diagnostic["stage"], "export")
            self.assertEqual(diagnostic["reason"], "missing")
            self.assertEqual(diagnostic["forwarded"], 0)
            self.assertEqual(set(diagnostic), {"stage", "reason", "export_exit", "forwarded", "checkpoint_bytes"})
            self.assertEqual(initial, counters())
            with subprocess.Popen(receiver, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as transport:
                fleet_wire.send(transport.stdin, json.dumps(dict(id=name,binding=hello["profile"])).encode())
                request = fleet_wire.receive(transport.stdout, 128*1024**2)
                self.assertTrue(bool(request))
                with self.assertRaises(InterruptedError), collect_plan.capture_stream(command, work, request, 0, name) as live:
                    block = live.read(fleet_wire.BLOCK)
                    self.assertTrue(bool(block))
                    fleet_wire.send(transport.stdin, block)
                    transport.stdin.close()
                    raise InterruptedError("Break the live upload before its final frame")
                self.assertNotEqual(transport.wait(timeout=60), 0)
            self.assertEqual(initial, counters(), "Partial transfer advanced a checkpoint")
            start = time.monotonic()
            # Forward the real checkpoint request but consume the final response
            # after the receiver commits. The sender must observe failure.
            discard = ("import sys; from fleet_wire import receive,send; "
                       "r=sys.stdin.buffer; send(sys.stdout.buffer,receive(r,128*1024**2)); "
                       "receipt=receive(r,65536); sys.exit(0 if receipt and not r.read(1) else 1)")
            drop = receiver[1] + " | (cd checks/backup/exporters && " + shlex.join(
                ["python3", "-B", "-c", discard]) + ")"
            diagnostic = {}
            with self.assertRaises(EOFError):
                fleet_sender.relay(dict(source, receiver=[*ssh, drop]), work, diagnostic=diagnostic)
            self.assertEqual(diagnostic["stage"], "acknowledgement")
            self.assertGreater(diagnostic["forwarded"], 0)
            elapsed = time.monotonic() - start
            committed = counters()
            self.assertEqual(committed[:2], [1, initial[1] + 1])
            self.assertGreater(committed[2], initial[2])
            for step in ("received", "idle"):
                if step == "idle":
                    idle = fleet_sender.relay(source, work)
                    self.assertTrue(fleet_sender.fresh(idle))
                    self.assertTrue(all(idle[key] == 0 for key in
                                        ("files","payload_bytes","indexed","stored_bytes","indexed_bytes")))
                    self.assertEqual(counters(), committed)
                guest.stdin.write(b"check\n")
                guest.stdin.flush()
                self.assertTrue(json.loads(guest.stdout.readline()) == expected, "Remote messages differ from source")
            self.assertTrue(local() == expected, "Source changed during comparison")
            guest.stdin.close()
            self.assertEqual(guest.wait(timeout=60), 0)
            print("Relay verified", len(expected), sum(v[0] for v in expected.values()), round(elapsed, 2),
                  committed[2]-initial[2], idle["payload_bytes"], idle["transfer_bytes"])


if __name__ == "__main__" and sys.argv[1:] == ["--serve"]:
    serve()
elif __name__ == "__main__" and sys.argv[1:] == ["--serve-bb"]:
    serve("bb")
elif __name__ == "__main__" and sys.argv[1:2] == ["--observe-bb"]:
    sys.exit(observed_export())
