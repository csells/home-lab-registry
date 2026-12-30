"""Exercise migration, interrupted builds and erasure only in private temporary copies."""
from contextlib import chdir, closing, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest

import archive_index
import index_maintenance
import removal_case
import prepare_session_archive as seed
import session_seed
import thread_purge
from exporters.session_tree import CLAUDE_HISTORY
from local_archive import serve


@unittest.skipUnless(os.getenv("MIXED_SESSION_REVIEW"), "needs an isolated real multi-provider library")
class Migration(unittest.TestCase):
    def test_verified_native_log_transport(self):
        import sys
        from local_capture import collect_one
        source = Path(os.environ["MIXED_SESSION_REVIEW"]).resolve(strict=True) / "source"
        log = next(p for p in source.rglob("*.jsonl") if p.relative_to(source).as_posix() != CLAUDE_HISTORY
                   and 4096 < p.stat().st_size < 10**7 and len(p.read_bytes().splitlines()) > 3)
        data = log.read_bytes()
        lines = data.splitlines(keepends=True)
        prefix = b"".join(lines[:-1])
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            rel = log.relative_to(source)
            item = work / "input" / rel
            item.parent.mkdir(parents=True)
            objects = work / "objects"
            objects.mkdir()
            config = work / "selection.json"
            config.write_text(json.dumps(dict(session_members=True, files=[str(rel)])))
            cmd = [sys.executable, "-B", str(Path(__file__).parent / "exporters/session_files.py"),
                   "--config", str(config), "--root", str(work / "input"), "--since", "-"]

            def collect(name, prior=None):
                dest = work / name
                dest.mkdir()
                return collect_one(dict(id="native", kind="native", incremental=True, session_delta=True,
                                        command=cmd), dest, prior, objects=objects)

            item.write_bytes(prefix)
            collect("initial")
            checkpoint = (work / "initial/native/manifest.json").read_bytes()
            obj = objects / hashlib.sha256(prefix).hexdigest()
            obj.write_bytes(prefix)
            item.write_bytes(data)
            stats = collect("append", checkpoint)
            self.assertEqual(stats["reused_prefix_bytes"], len(prefix))
            self.assertEqual(stats["payload_bytes"], len(lines[-1]))
            self.assertTrue((work / "append/native" / rel).read_bytes() == data)
            self.assertNotIn(b"accept_log_prefix", (work / "append/native/manifest.json").read_bytes())
            obj.write_bytes(prefix[::-1])
            with self.assertRaisesRegex(ValueError, "Different log append base"):
                collect("lost", checkpoint)
            obj.write_bytes(prefix)
            item.write_bytes(b"".join([lines[1], lines[0], *lines[2:]]))
            stats = collect("edited", checkpoint)
            self.assertEqual(stats["reused_prefix_bytes"], 0)
            self.assertEqual(stats["payload_bytes"], len(data))
            item.write_bytes(b"".join(lines[:-2]))
            self.assertEqual(collect("truncated", checkpoint)["reused_prefix_bytes"], 0)

    def stage(self, source, root):
        work, library = root / "work", root / "library"
        library.mkdir(parents=True)
        with chdir(library), redirect_stdout(io.StringIO()):
            generation = (source / "library/current").resolve(strict=True)
            shutil.copyfile(generation / "manifest.jsonl", "manifest.jsonl")
            sizes = session_seed.members()
            with chdir(generation):
                stream = io.BytesIO()
                session_seed.emit(sizes, stream)
            with self.assertRaises(EOFError):
                session_seed.receive(io.BytesIO(stream.getvalue()[:-1]), sizes)
            remaining = list(session_seed.pending(sizes))
            self.assertEqual(len(remaining), 1)
            with chdir(generation):
                stream = io.BytesIO()
                session_seed.emit(remaining, stream)
            stream.seek(0)
            session_seed.receive(stream, sizes)
            self.assertFalse(list(session_seed.pending(sizes)))
            work.mkdir()
            seed.catalog(work)
            seed.metadata(work)
            first = seed.prepare(work, 2, 4)
            self.assertGreater(len(first), 1)
            resumed = seed.prepare(work, 2, 4)
            self.assertEqual(first, resumed)
            seed.finish(work, resumed)
            pointer = work / "drive-index.json"
            counts = json.loads(pointer.read_bytes())["publication"]
            self.assertGreater(counts["segments"], 8)
            deferred = index_maintenance.maintain(work, counts, shutil.disk_usage(work).free)
            self.assertEqual(deferred["state"], "deferred")
            merged = index_maintenance.maintain(work, counts, 0)
            self.assertEqual(merged["remaining_segments"], counts["segments"] - 7)
            with closing(sqlite3.connect(work / "locations.db")) as db:
                self.assertEqual(archive_index.published_locations(db),
                                 seed.latest_search.recoll_files(work / "config", archive_index.segments(db)))
        return {"work":str(work), "library":str(library)}

    def test_context_is_incremental_and_retires_with_its_source(self):
        import session_context
        source = Path(os.environ["MIXED_SESSION_REVIEW"]).resolve(strict=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            self.stage(source, root)
            objects = root / "library/objects"
            work = root / "work"
            self.assertEqual(session_context.upgrade(work, objects)["inspected"], 0)
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                db.execute("BEGIN IMMEDIATE")
                path, pin = db.execute("""SELECT source,pin FROM session_context_inputs
                    JOIN session_fields USING(source) WHERE field='working_dir' LIMIT 1""").fetchone()
                # Supply only this source. Access to a second pin would fail.
                db.execute("DELETE FROM session_context_inputs WHERE source=?", (path,))
                self.assertEqual(session_context.publish(db, {pin: objects / pin})["inspected"], 1)
                db.execute("DELETE FROM search_files WHERE path=?", (path,))
                for table in ("session_context_inputs", "session_fields"):
                    self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE source=?", (path,)).fetchone())
                db.rollback()

    def test_verified_seed_and_reconnect(self):
        source = Path(os.environ["MIXED_SESSION_REVIEW"]).resolve(strict=True)
        owner = json.loads((source / "source" / CLAUDE_HISTORY).read_bytes().splitlines()[-1])["sessionId"]
        request = dict(root="claude-code:" + owner, sessions=["claude-code:" + owner])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            copies = [self.stage(source, root / str(i)) for i in range(2)]
            routes = {str(i): config for i, config in enumerate(copies)}
            def archive(*, replica, apply=None):
                return thread_purge.purge(routes[replica], dict(request, apply=apply, include_history=True))

            previews = removal_case.review_replicas(routes, archive)
            journal = dict(plan=dict(replicas=previews))
            checkpoint = root / "receipts.json"
            def save():
                checkpoint.write_text(json.dumps(journal))

            self.assertNotEqual(previews["0"]["digest"], previews["1"]["digest"])
            with self.assertRaisesRegex(ValueError, "scope changed"):
                archive(replica="1", apply=previews["0"]["digest"])
            with self.assertRaisesRegex(ValueError, "list changed"):
                removal_case.reconcile_replicas(journal, {}, archive, save)
            before = []
            for config in copies:
                database = Path(config["work"]) / "locations.db"
                with closing(sqlite3.connect(database)) as db:
                    old = set(archive_index.segments(db))
                    kept = set(db.execute("SELECT path,hash FROM session_objects WHERE owner<>?", (request["root"],)))
                    before.append((old, kept))
            delayed = root / "unavailable"
            (root / "1").rename(delayed)
            start = time.monotonic()
            self.assertEqual(len(removal_case.reconcile_replicas(journal, routes, archive, save)), 1)
            journal = json.loads(checkpoint.read_bytes())
            self.assertEqual(journal["replica_receipts"], {"0": previews["0"]["digest"]})
            delayed.rename(root / "1")
            with self.assertRaisesRegex(ValueError, "list changed"):
                removal_case.reconcile_replicas(journal, {"0": routes["1"], "1": routes["0"]}, archive, save)
            self.assertFalse(removal_case.reconcile_replicas(journal, routes, archive, save))
            self.assertEqual(len(json.loads(checkpoint.read_bytes())["replica_receipts"]), 2)
            # A finished journal is insufficient when a replica later goes
            # offline or its catalog loses an exclusion. Only recheck it.
            def check_only(*, replica):
                return archive(replica=replica)
            primary = previews["0"]["digest"]
            approved = dict(library=primary, plan=dict(library=primary), done=["archive"])
            removal_case.verify_primary(approved, lambda: check_only(replica="0"))
            with self.assertRaisesRegex(ValueError, "lost its receipt"):
                removal_case.verify_primary(approved, lambda: check_only(replica="1"))
            with self.assertRaisesRegex(ValueError, "changed since approval"):
                removal_case.verify_primary(dict(approved, library=previews["1"]["digest"]),
                                            lambda: check_only(replica="1"))
            (root / "0").rename(delayed)
            self.assertEqual(len(removal_case.reconcile_replicas(journal, routes, check_only, save)), 1)
            delayed.rename(root / "0")
            work = Path(copies[0]["work"])
            with closing(sqlite3.connect(work / "locations.db")) as db:
                tokens = json.loads(db.execute("SELECT scope FROM purge_jobs").fetchone()[0])["tokens"]
                other = next(t for t in tokens if t != db.execute("SELECT thread FROM purge_jobs").fetchone()[0])
                with db:
                    db.execute("DELETE FROM thread_exclusions WHERE token=?", (other,))
                with self.assertRaisesRegex(ValueError, "Missing replay exclusions"):
                    removal_case.verify_primary(approved, lambda: check_only(replica="0"))
                self.assertEqual(len(removal_case.reconcile_replicas(journal, routes, check_only, save)), 1)
                with db:
                    db.execute("INSERT INTO thread_exclusions VALUES(?)", (other,))
            self.assertFalse(removal_case.reconcile_replicas(journal, routes, check_only, save))
            elapsed = time.monotonic()-start
            print("Disposable replica seconds", round(elapsed, 3))
            self.assertLess(elapsed, 300)
            for i, config in enumerate(copies):
                old, kept = before[i]
                work, library = map(Path, (config["work"], config["library"]))
                database = work / "locations.db"
                self.assertEqual(archive(replica=str(i), apply=previews[str(i)]["digest"])["state"], "already_purged")
                with closing(sqlite3.connect(database)) as db:
                    self.assertEqual(set(db.execute("SELECT path,hash FROM session_objects")), kept)
                    self.assertTrue(old.intersection(archive_index.segments(db)))
                    self.assertFalse(db.execute("SELECT 1 FROM origins LEFT JOIN files USING(snapshot,member) "
                                                "WHERE files.path IS NULL").fetchone())
                    self.assertEqual(archive_index.published_locations(db),
                                     seed.latest_search.recoll_files(work / "config", archive_index.segments(db)))
                for path, pin in kept:
                    out = io.BytesIO()
                    serve(library, dict(op="collection-read", path=path, pin=pin), out)
                    self.assertTrue(hashlib.sha256(out.getvalue()).hexdigest() == pin)
                self.assertFalse(archive_index.indexed(dict(op="collection-search", query="mime:*", history=True,
                                                            session_id=owner), database, None, work / "config")["total"])

    def test_independent_cutover_and_checkpoint(self):
        import fcntl
        import merge_session_archive
        import materialize_session_archive
        import qualify_session_cutover
        from qualify_session_members import check_native_receipt, source_pins
        import session_fleet
        import switch_session_reader
        import sys
        source = Path(os.environ["MIXED_SESSION_REVIEW"]).resolve(strict=True)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root = Path(tmp).resolve()
            history = self.stage(source, root / "history")
            live = self.stage(source, root / "live")
            with closing(sqlite3.connect(Path(history["work"]) / "locations.db")) as db:
                machines = {path.split("/")[1] for path, in db.execute("SELECT path FROM files")}
                machine, = machines
                prior, = db.execute("SELECT count(DISTINCT snapshot) FROM origins").fetchone()
                policy = root / "policy.json"
                policy.write_text(json.dumps(sorted(thread_purge.exclusions(db))))
            live["sources"] = {"native": dict(machine="staging", kind="native", scope="review")}
            (root / "live/receiver.json").write_text(json.dumps(live))
            selectors = root / "selectors.json"
            inputs = root / "inputs"
            shutil.copytree(source / "source", inputs)
            prompts = inputs / CLAUDE_HISTORY
            lines = prompts.read_bytes().splitlines(keepends=True)
            prompts.write_bytes(b"".join(lines[:-1]))
            selectors.write_text(json.dumps(dict(session_members=True, files=[
                str(p.relative_to(inputs)) for p in inputs.rglob("*") if p.is_file()])))
            command = [sys.executable, "-B", str(Path(__file__).parent / "exporters/session_files.py"),
                       "--config", str(selectors), "--root", str(inputs), "--since", "-"]
            session_fleet.collect(live, "native", command=command)
            original = source_pins(inputs)
            self.assertEqual(check_native_receipt(root / "live", "native", original, {}), len(original))
            self.assertEqual(session_fleet.collect(live, "native", command=command)["payload_bytes"], 0)
            self.assertEqual(check_native_receipt(root / "live", "native", original, original), 0)
            config = dict(history=history["work"], history_library=history["library"], live=str(root / "live"),
                          machines={"native": machine}, prior_seed_snapshots=prior, policy=str(policy))
            target = root / "unified"
            merge_session_archive.assemble(config, target, False)
            with chdir(target / "library"):
                work = target / "work"
                seed.metadata(work)
                seed.finish(work, seed.prepare(work, 2))
            result = qualify_session_cutover.compare(config, target)
            self.assertFalse(result["shared_rehearsal"])
            merged = json.loads((target / "receiver.json").read_bytes())
            idle = session_fleet.collect(merged, "native", command=command)
            self.assertEqual(idle["payload_bytes"], 0)
            self.assertEqual(qualify_session_cutover.compare(config, target, subsequent=True), result)
            with prompts.open("ab") as out:
                out.write(lines[-1])
            self.assertEqual(session_fleet.collect(merged, "native", command=command)["files"], 1)
            appended = source_pins(inputs)
            self.assertEqual(check_native_receipt(target, "native", appended, original), 1)
            with self.assertRaisesRegex(ValueError, "source inventory"):
                check_native_receipt(target, "native", original, original)
            changed, = [p for p in appended if appended[p] != original.get(p)]
            other = next(p for p in appended if appended[p] != appended[changed])
            swapped = dict(appended)
            swapped[changed], swapped[other] = swapped[other], swapped[changed]
            with self.assertRaisesRegex(ValueError, "source inventory"):
                check_native_receipt(target, "native", swapped, original)
            self.assertEqual(qualify_session_cutover.compare(config, target, subsequent=True)["followups"], 1)
            detached = root / "standalone/archive"
            detached.parent.mkdir()
            objects = target / "library/objects"
            last = max((p for p in objects.iterdir() if archive_index.HEX.fullmatch(p.name)),
                       key=lambda p: p.stat().st_size)
            last.chmod(0o600)
            try:
                with self.assertRaises(ValueError):
                    materialize_session_archive.materialize(target, detached, policy)
            finally:
                last.chmod(0o440)
            self.assertTrue((detached / ".materializing").exists())
            scratch = detached / "library/objects/.transfer"
            with last.open("rb") as stream:
                scratch.write_bytes(stream.read(512))
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                proof, = db.execute("DELETE FROM attestations WHERE proof LIKE 'sessions:%' AND snapshot IN "
                                    "(SELECT receipt FROM fleet_sources) RETURNING *")
            with self.assertRaises(ValueError):
                materialize_session_archive.materialize(target, detached, policy, resume=True)
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                db.execute("INSERT INTO attestations VALUES(?,?,?)", proof)
            materialize_session_archive.materialize(target, detached, policy, resume=True)
            self.assertFalse(scratch.exists())
            with chdir(detached / "library"):
                seed.metadata(detached / "work")
                seed.finish(detached / "work", seed.prepare(detached / "work", 2))
            independently = qualify_session_cutover.compare(config, detached, subsequent=True)
            # A cold rebuild can change Recoll document IDs and segment
            # boundaries. Physical inventory pages must keep the same order.
            for folder in (target, detached):
                catalog = folder / "work/locations.db"
                for include_history in (False, True):
                    page = archive_index.indexed(dict(op="collection-search", query="mime:*",
                                                      history=include_history), catalog, None, folder / "work/config")
                    sql = "SELECT path,hash FROM search_files"
                    if include_history:
                        sql += " UNION ALL SELECT path,hash FROM search_versions"
                    with closing(sqlite3.connect(catalog)) as db:
                        expected = list(db.execute(sql + " ORDER BY path,hash LIMIT ?", (archive_index.PAGE,)))
                    self.assertTrue([(e["path"], e["pin"]) for e in page["entries"]] == expected)
            self.assertEqual(independently, qualify_session_cutover.compare(config, target, subsequent=True))
            self.assertEqual(materialize_session_archive.verify(target, detached, policy)["verified_objects"],
                             independently["objects"])
            selector = root / "review-target"
            selector.write_text("unified\n")
            selector.chmod(0o640)
            acl = "system.posix_acl_access"
            private_selector = source.parent / "review-target"
            if private_selector.is_file() and acl in os.listxattr(private_selector):
                os.setxattr(selector, acl, os.getxattr(private_selector, acl))
            original_mode = selector.stat().st_mode

            def check_locks(reader):
                for archive in (target, detached):
                    with (archive / "work/locations.lock").open("rb") as lock:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

            switch_session_reader.switch(root, "independent", check_ready=check_locks)
            self.assertEqual(selector.read_text(), "independent\n")
            self.assertEqual(selector.stat().st_mode, original_mode)
            if private_selector.is_file() and acl in os.listxattr(private_selector):
                self.assertTrue(os.getxattr(selector, acl) == os.getxattr(private_selector, acl))
            pending = thread_purge.pending(work)
            pending.touch(exist_ok=False)
            with self.assertRaisesRegex(ValueError, "pending thread purge"):
                switch_session_reader.switch(root, "unified", check_ready=check_locks)
            self.assertEqual(selector.read_text(), "independent\n")
            pending.unlink()
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                checkpoint, = db.execute("SELECT manifest FROM fleet_sources").fetchone()
                db.execute("UPDATE fleet_sources SET manifest=CAST(manifest || ' ' AS BLOB)")
            with self.assertRaisesRegex(ValueError, "Changed handoff table"):
                switch_session_reader.switch(root, "unified", check_ready=check_locks)
            self.assertEqual(selector.read_text(), "independent\n")
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                db.execute("UPDATE fleet_sources SET manifest=?", (checkpoint,))
            switch_session_reader.switch(root, "unified", check_ready=check_locks)
            self.assertEqual(selector.read_text(), "unified\n")
            # Equal posting counts do not prove that offsets still open the
            # correct turn. Exercise each guard on the disposable rebuild.
            with closing(sqlite3.connect(detached / "work/locations.db")) as db:
                event, = db.execute("SELECT id FROM turn_events LIMIT 1").fetchone()
                baseline = materialize_session_archive.turn_inventory(db)
                db.execute("UPDATE turn_events SET offset=offset+1 WHERE id=?", (event,))
                self.assertTrue(materialize_session_archive.turn_inventory(db) != baseline)
                db.rollback()
                db.execute("DELETE FROM turn_terms WHERE rowid=?", (event,))
                with self.assertRaisesRegex(ValueError, "posting identifiers"):
                    materialize_session_archive.turn_inventory(db)
                db.rollback()
            external = root / "external"
            os.link(detached / "library/objects" / last.name, external)
            with self.assertRaisesRegex(ValueError, "External link"):
                materialize_session_archive.verify(target, detached, policy)
            external.unlink()
            for pin in (target / "library/objects").iterdir():
                if archive_index.HEX.fullmatch(pin.name):
                    self.assertFalse(pin.samefile(detached / "library/objects" / pin.name))
            with self.assertRaises(FileExistsError):
                materialize_session_archive.materialize(target, detached, policy)
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                db.execute("UPDATE fleet_sources SET manifest=CAST(manifest || ' ' AS BLOB)")
            with self.assertRaisesRegex(ValueError, "Follow-up checkpoint"):
                qualify_session_cutover.compare(config, target, subsequent=True)
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                db.execute("UPDATE fleet_sources SET manifest=substr(manifest,1,length(manifest)-1)")
                proof, = db.execute("DELETE FROM attestations WHERE proof LIKE 'sessions:%' AND snapshot IN "
                                    "(SELECT receipt FROM fleet_sources) RETURNING *")
            with self.assertRaisesRegex(ValueError, "Unverified follow-up"):
                qualify_session_cutover.compare(config, target, subsequent=True)
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                db.execute("INSERT INTO attestations VALUES(?,?,?)", proof)
            self.assertEqual(qualify_session_cutover.compare(config, target, subsequent=True)["followups"], 1)
            for pin in (Path(history["library"]) / "objects").iterdir():
                if archive_index.HEX.fullmatch(pin.name):
                    self.assertFalse(pin.samefile(target / "library/objects" / pin.name))
            import replay_session_handoff
            switch_session_reader.switch(root, "independent", check_ready=check_locks)
            receiver = json.loads((detached / "receiver.json").read_bytes())
            prompts.write_bytes(b"".join(lines[:-1]))
            self.assertEqual(session_fleet.collect(receiver, "native", command=command)["files"], 1)
            self.assertEqual(check_native_receipt(detached, "native", original, appended), 1)
            with self.assertRaisesRegex(ValueError, "Changed handoff table"):
                switch_session_reader.switch(root, "unified", check_ready=check_locks)
            from unittest.mock import patch
            with patch.object(session_fleet, "remember", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    replay_session_handoff.replay(root)
            pending = work / "fleet-pending/replay.json"
            marker = pending.read_bytes()
            pending.write_text(json.dumps(dict(json.loads(marker), stamp="")))
            with self.assertRaisesRegex(ValueError, "Pending replay differs"):
                replay_session_handoff.replay(root)
            pending.write_bytes(marker)
            self.assertEqual(replay_session_handoff.replay(root), dict(checkpoints=1, members=1))
            self.assertEqual(replay_session_handoff.replay(root), dict(checkpoints=0, members=0))
            self.assertEqual(session_fleet.collect(receiver, "native", command=command)["files"], 0)
            self.assertEqual(replay_session_handoff.replay(root), dict(checkpoints=1, members=0))
            switch_session_reader.switch(root, "unified", check_ready=check_locks)
            with closing(sqlite3.connect(work / "locations.db")) as db, db:
                db.execute("UPDATE origins SET original=member WHERE original<>member")
            with self.assertRaisesRegex(ValueError, "inventory differs"):
                qualify_session_cutover.compare(config, target, subsequent=True)

    def test_replay_after_interruption_and_erasure(self):
        from unittest.mock import patch
        import session_fleet
        import sys
        source = Path(os.environ["MIXED_SESSION_REVIEW"]).resolve(strict=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self.stage(source, root)
            work = Path(config["work"])
            config["sources"] = {"native":dict(machine="review", kind="native", scope="review")}
            config["segment_bytes"] = 1
            # Reject a mismatched route before disclosing a checkpoint or taking a lock.
            import subprocess
            route = root / "receiver.json"
            route.write_text(json.dumps(config))
            wire = io.BytesIO()
            wrong = dict(config["sources"]["native"], scope="other")
            session_fleet.fleet_wire.send(wire, json.dumps(dict(id="native", binding=wrong)).encode())
            refused = subprocess.run([sys.executable, "-B", session_fleet.__file__, str(route), "native"],
                                     input=wire.getvalue(), capture_output=True, timeout=10)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn(b"ValueError", refused.stderr)
            self.assertFalse(refused.stdout)
            selectors = root / "selectors.json"
            inputs = root / "inputs"
            shutil.copytree(source / "source", inputs)
            selectors.write_text(json.dumps(dict(session_members=True, files=[
                str(p.relative_to(inputs)) for p in inputs.rglob("*") if p.is_file()])))
            command = [sys.executable, "-B", str(Path(__file__).parent / "exporters/session_files.py"),
                       "--config", str(selectors), "--root", str(inputs), "--since", "-"]
            def receive():
                return session_fleet.collect(config, "native", command=command)
            history = inputs / CLAUDE_HISTORY
            lines = history.read_bytes().splitlines(keepends=True)
            owner = json.loads(lines[-1])["sessionId"]
            target = "claude-code:" + owner
            request = dict(root=target, sessions=[target], include_history=True)
            history.write_bytes(b"".join(lines[:-1]))
            paths = {str(p) for p in inputs.rglob("*") if p.is_file()}
            batches = list(seed.latest_search.index_batches(paths, config["segment_bytes"]))
            self.assertGreater(len(batches), 1)
            self.assertLessEqual(len(batches), 32)
            self.assertTrue(set.union(*batches) == paths)
            self.assertEqual(sum(map(len, batches)), len(paths))
            with patch.object(session_fleet, "publish_latest", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    receive()
            with self.assertRaisesRegex(ValueError, "Finish session collection"):
                thread_purge.purge(config, request)
            self.assertEqual(receive()["payload_bytes"], 0)
            def mappings():
                with closing(sqlite3.connect(work / "locations.db")) as db:
                    return {kind: set(db.execute("SELECT * FROM search_" + table))
                            for kind, table in (("heads", "files"), ("segments", "segments"),
                                                ("versions", "versions"))}

            before = mappings()
            with history.open("ab") as out:
                out.write(lines[-1])
            self.assertEqual(receive()["files"], 1)
            after = mappings()
            changes = json.loads((work / "drive-index.json").read_bytes())["publication"]["mapping_changes"]
            self.assertEqual(changes, {kind: len(before[kind] ^ after[kind]) for kind in before})
            self.assertGreater(changes["heads"], 0)
            self.assertLess(changes["heads"], len(before["heads"]))
            idle = receive()
            self.assertEqual((idle["payload_bytes"], idle["indexed"], idle["stored_bytes"],
                              idle["indexed_bytes"]), (0, 0, 0, 0))
            self.assertLessEqual(idle["observed"], idle["received"])
            self.assertLessEqual(idle["received"], idle["searchable"])
            # A lost browse link must fail an otherwise idle capture.
            with closing(sqlite3.connect(work / "locations.db")) as db:
                path, touched = db.execute("""SELECT o.path,o.hash FROM session_objects o
                    JOIN search_files s USING(path,hash)
                    WHERE o.member LIKE '/sessions/native/%' AND o.owner<>? LIMIT 1""", (target,)).fetchone()
            member = Path(config["library"]) / "current/agent-sessions" / path.lstrip("/")
            member.rename(root / "held")
            try:
                with self.assertRaisesRegex(ValueError, "Conversation census"):
                    receive()
            finally:
                (root / "held").rename(member)
            preview = thread_purge.purge(config, request)
            approved = dict(request, apply=preview["digest"])
            marker = work.parent / ".shared-rehearsal"
            marker.touch()
            with self.assertRaisesRegex(ValueError, "shared rehearsal"):
                thread_purge.purge(config, approved)
            marker.unlink()
            # A read-only query socket must not prevent erasure or WAL truncation.
            import session_review_catalog
            with session_review_catalog.keep_open(work / "locations.db"), patch.object(session_fleet.local_archive, "verify",
                              wraps=session_fleet.local_archive.verify) as rehash:
                self.assertEqual(thread_purge.purge(config, approved)["state"], "purged")
                self.assertEqual((work / "locations.db-wal").stat().st_size, 0)
                # Moving the unrelated link changed ctime. Erasure neither
                # rehashes its bytes nor upgrades the stale verification.
                rehash.assert_not_called()
                objects = Path(config["library"]) / "objects"
                cached = json.loads((objects / ".verified.json").read_bytes())
                self.assertTrue(cached[touched] != session_fleet.local_archive.signature(objects / touched))
            with closing(sqlite3.connect(work / "locations.db")) as db:
                checkpoint, = db.execute("SELECT manifest FROM fleet_sources").fetchone()
                self.assertTrue(json.loads(checkpoint)["revisions"])
                self.assertNotIn(owner.encode(), checkpoint)
                kept = set(db.execute("SELECT path,hash FROM session_objects"))
                self.assertTrue(kept)
                self.assertLess(receive()["files"], 3)
                self.assertEqual(set(db.execute("SELECT path,hash FROM session_objects")), kept)
                self.assertFalse(db.execute("SELECT 1 FROM session_objects WHERE owner=?", (target,)).fetchone())
                self.assertNotIn(owner.encode(), db.execute("SELECT manifest FROM fleet_sources").fetchone()[0])
                self.assertEqual(archive_index.published_locations(db),
                                 seed.latest_search.recoll_files(work / "config", archive_index.segments(db)))
            self.assertFalse((work / "fleet-pending").exists())
            self.assertFalse(list(work.glob(".capture-*")))
            self.assertEqual(thread_purge.purge(config, approved)["state"], "already_purged")
