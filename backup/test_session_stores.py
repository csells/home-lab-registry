"""Exercise enrolled real SQLite stores in read-only mode. No test databases."""
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
import bb_legacy
import session_files


@unittest.skipUnless(os.getenv("SESSION_NATIVE_AUDIT"), "requires a private receipt pipe and enrolled Mac")
class NativeChanges(unittest.TestCase):
    def test_published_changes(self):
        import qualify_native_changes as audit
        config = json.loads(Path(os.environ["SESSION_NATIVE_AUDIT"]).read_bytes())
        report = json.load(sys.stdin)
        measured = audit.producer(config, deepcopy(report))
        self.assertFalse(audit.failed(measured))
        print("Native comparisons", json.dumps(measured))
        shortened = deepcopy(report)
        shortened["changes"].popitem()
        with self.assertRaisesRegex(ValueError, "Different publication"):
            audit.producer(config, shortened)
        swapped = deepcopy(report)
        changes = swapped["changes"]
        direct = [v for v in changes.values() if v[2] is None and v[3] is None]
        a = direct[0]
        b = next(v for v in direct if v[0] != a[0])
        a[0], b[0] = b[0], a[0]
        self.assertTrue(audit.failed(audit.producer(config, swapped)))
        altered = deepcopy(report)
        proofs = [v[3]["tables"] for v in altered["changes"].values()
                  if isinstance(v[3], dict) and v[3]["tables"]["thread_items"][0]]
        self.assertTrue(proofs)
        proofs[0]["thread_items"][1] = proofs[0]["thread_turns"][1]
        self.assertTrue(audit.failed(audit.producer(config, altered)))


@unittest.skipUnless(os.getenv("SESSION_ASSET_REVIEW"), "requires the independent private archive")
class AttachmentEdits(unittest.TestCase):
    def test_same_size_edit_with_restored_mtime(self):
        base = Path(os.environ["SESSION_ASSET_REVIEW"]).resolve(strict=True)
        with session_files.readonly_store(base / "work/locations.db") as db:
            pin, = db.execute("""SELECT hash FROM files WHERE path LIKE '%/bb/%/attachments/%'
                AND bytes BETWEEN 4096 AND 1048576 LIMIT 1""").fetchone()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            leaf = Path("asset")
            asset = root / leaf
            shutil.copyfile(base / "library/objects" / pin, asset)
            time.sleep(2.1)
            def verify(prior, expected):
                generations = {}
                metrics = dict(read_asset_bytes=0, reused_asset_bytes=0)
                state = session_files.states(root, {leaf}, set())[leaf]
                proof = prior, generations, {"attachment": expected}, metrics
                result = bb_legacy.checked_asset(root, leaf, state, None, proof, "attachment")
                return result, generations, metrics

            initial, settled, _ = verify({}, pin)
            self.assertTrue(initial == pin)
            self.assertEqual(verify(settled, pin)[2]["read_asset_bytes"], 0)
            old = asset.stat()
            with asset.open("r+b") as stream:
                b = stream.read(1)
                stream.seek(0)
                stream.write(bytes([b[0] ^ 1]))
            os.utime(asset, ns=(old.st_atime_ns, old.st_mtime_ns))
            time.sleep(2.1)
            changed, _, metrics = verify(settled, pin)
            self.assertEqual(metrics["read_asset_bytes"], old.st_size)
            self.assertTrue(changed != pin and changed == hashlib.sha256(asset.read_bytes()).hexdigest())


@unittest.skipUnless(os.environ.get("SESSION_STORE_REVIEW"), "needs an enrolled workstation")
class StoreTests(unittest.TestCase):
    def test_source_censuses_reject_omitted_rows(self):
        import codex_projection
        import codex_sessions
        import goose_sessions
        import mac_conversations

        root = Path.home()
        with session_files.readonly_store(root / ".bb/bb.db") as db:
            thread, count = db.execute("""
                SELECT thread_id, count(*) FROM events GROUP BY thread_id HAVING count(*) > 0 LIMIT 1
            """).fetchone()
            bb_legacy.check_event_count(db, thread, {"events": count})
            with self.assertRaisesRegex(ValueError, "event count"):
                bb_legacy.check_event_count(db, thread, {"events": count - 1})

        stores = mac_conversations.inventory(root, {})[0]
        self.assertTrue(stores)
        for store in stores:
            with session_files.readonly_store(root / store) as db:
                counts = dict(db.execute("""
                    SELECT s.id,count(m.id) FROM sessions s LEFT JOIN messages m
                    ON s.id=m.session_id GROUP BY s.id
                """))
                goose_sessions.check_message_counts(db, None, counts)
                if counts:
                    counts.pop(next(iter(counts)))
                    with self.assertRaisesRegex(ValueError, "per-session"):
                        goose_sessions.check_message_counts(db, None, counts)

        history, = (root / ".codex").glob("thread_history_[0-9]*.sqlite")
        with session_files.readonly_store(history) as db:
            codex_projection.check_schema(db)
            with patch.dict(codex_projection.PROJECTION_FIELDS, thread_items="thread_id"):
                with self.assertRaises(session_files.UnsupportedStore):
                    codex_projection.check_schema(db)
        paths = {}
        for name in ("state", "goals"):
            path, = (root / ".codex").glob(name + "_[0-9]*.sqlite")
            paths[name] = path.relative_to(root)
        records = codex_sessions.metadata(root, paths)
        with session_files.readonly_store(root / paths["state"]) as db:
            one = next(k for k in records if "thread" in records[k])
            del records[one]["thread"]
            with self.assertRaisesRegex(ValueError, "count differs"):
                codex_sessions.check_metadata_counts(db, records, {"threads": "thread"})

    @unittest.skipUnless(os.getenv("SESSION_ATTACHMENT_REVIEW"), "requires enrolled BB attachment roots")
    def test_bb_attachment_reuse(self):
        """Exercise only the read paths of the enrolled attachment inventory."""
        import bb_history
        config = json.loads(Path(os.environ["SESSION_ATTACHMENT_REVIEW"]).read_bytes())
        command, = [s["command"] for s in config["sources"] if s["binding"]["kind"] == "bb"]
        roots = [Path(command[n+1]).resolve(strict=True) for n, flag in enumerate(command) if flag == "--attachment-root"]
        self.assertTrue(roots)
        prior, pins = {}, {}
        with session_files.readonly_store(Path.home() / ".bb/bb.db") as db:
            tables = {"project_attachments", "project_attachment_threads"}
            rows = list(db.execute("""SELECT DISTINCT t.id,t.project_id FROM threads t
                JOIN project_attachment_threads a ON t.id=a.thread_id WHERE t.deleted_at IS NULL"""))
            for step in ("initial", "reuse", "recheck"):
                metrics = dict(read_asset_bytes=0, reused_asset_bytes=0)
                for owner, project in rows:
                    current = {}
                    proof = (prior.get(owner, {}) if step == "reuse" else {}, current,
                             pins.get(owner, {}), metrics)
                    assets, missing = bb_legacy.captured_assets(
                        db, owner, bb_history.identifier(project), None, roots, tables,
                        session_export=True, checkpoint=proof)
                    self.assertFalse(bool(missing), "Incomplete attachment inventory")
                    received = {a["path"]: a["sha256"] for a in assets}
                    if step != "initial":
                        self.assertTrue(received == pins[owner], "Changed attachment pin")
                    pins[owner], prior[owner] = received, current
                if step == "reuse":
                    self.assertGreater(metrics["reused_asset_bytes"], 0)
                else:
                    self.assertEqual(metrics["reused_asset_bytes"], 0)
                print("Attachment verification", step, sum(map(len, pins.values())), metrics)

    def test_bb_windows_match_single_snapshot(self):
        """Use settled real threads, including retained output when available."""
        database = Path.home() / ".bb/bb.db"
        with session_files.readonly_store(database) as db:
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                self.skipTest("Needs a live WAL producer")
            owned = bb_legacy.output_owners(db, {"retained_event_outputs"})
            candidates = [k for k, in db.execute("""
                SELECT t.id FROM threads t WHERE deleted_at IS NULL AND status <> 'active'
                AND NOT EXISTS(SELECT 1 FROM project_attachment_threads a WHERE a.thread_id=t.id)
                AND (SELECT count(*) FROM events e WHERE e.thread_id=t.id) BETWEEN 1 AND 3000
                ORDER BY t.updated_at""")]
        chosen = set(candidates[:4]) | set([k for k in candidates if k in (owned or ())][:1])
        self.assertGreater(len(chosen), 2)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            def collect(label, base):
                dest = Path(tmp).resolve() / label
                bb_legacy.export(database, dest, [], base.get("revisions", {}), chosen,
                                 base, session_export=True)
                return json.loads((dest / "manifest.json").read_bytes())

            with patch.object(bb_legacy, "output_owners", return_value=None), \
                 patch.object(bb_legacy, "WINDOW_THREADS", len(chosen)), \
                 patch.object(bb_legacy, "WINDOW_BYTES", 2**40), patch.object(bb_legacy, "WINDOW_SECONDS", 999):
                original = collect("original", {})
            with patch.object(bb_legacy, "WINDOW_THREADS", 1):
                current = collect("windows", {})
            metrics = current["coverage"].pop("verification")
            self.assertEqual(metrics["read_windows"], len(chosen))
            self.assertGreater(metrics["output_lookups_skipped"], 0)
            self.assertEqual(original["coverage"].pop("verification")["read_windows"], 1)
            for manifest in (original, current):
                manifest["coverage"].pop("store_generation", None)
            self.assertTrue(original == current, "Windowed export differs from direct verification")
            self.assertFalse(collect("idle", current)["files"])
        print("WAL snapshots verified", len(chosen), len(chosen & (owned or set())))

    def test_native_assistant_tool_postings(self):
        """Compare native records and their offsets without saving a local archive."""
        from collections import Counter, defaultdict
        from contextlib import closing
        import socket
        import sqlite3
        import archive_index
        from exporters import session_members, session_tree
        import latest_search
        from qualify_seed_search import tool_query
        import turn_index
        root = Path.home()
        sources = [p for pattern in (".pi/agent/sessions/**/*.jsonl",
                    ".bb/plugins/provider-pi/bridge-data/sessions/*.jsonl",
                    ".bb/pi-bridge-sessions/*.jsonl", ".claude/projects/*/*.jsonl")
                   for p in root.glob(pattern) if p.resolve() == p and p.is_file()
                   and 0 < p.stat().st_size <= (2 if ".claude" in p.parts else 16) * 1024**2]
        machine = socket.gethostname().split(".")[0]
        pins = {str(p.relative_to(root)): session_tree.digest(p) for p in sources}
        members = session_members.inventory({"revisions": pins})
        inputs = {pins[rel]: root / rel for rel in pins}
        expected, fields, examples = set(), set(), {}
        observed = defaultdict(set)
        heads = []
        counts = Counter()
        for (app, identity, leaf), rel in members.items():
            file = root / rel
            day = session_tree.member_start(file, app, leaf, identity) or session_tree.UNKNOWN_START
            path = f"/{machine}/{app}/{day}/{identity}/current/{leaf}"
            heads.append(dict(path=path, hash=pins[rel], member=rel, session_export=True))
            parents, changes = {}, {}
            with file.open("rb") as source:
                while line := source.readline():
                    offset = source.tell() - len(line)
                    event = json.loads(line)
                    if app == "pi" and event.get("id"):
                        parents[event["id"]] = event.get("parentId")
                        if event.get("type") == "thinking_level_change":
                            changes[event["id"]] = event.get("thinkingLevel")
                    msg = event.get("message")
                    if not isinstance(msg, dict) or msg.get("role") != "assistant":
                        continue
                    model = msg.get("model")
                    effort = msg.get("thinkingLevel", msg.get("reasoning_effort"))
                    if app == "pi" and not {"thinkingLevel", "reasoning_effort"} & msg.keys():
                        ancestor = event.get("parentId")
                        seen = set()
                        while ancestor and ancestor not in seen:
                            if ancestor in changes:
                                effort = changes[ancestor]
                                break
                            seen.add(ancestor)
                            ancestor = parents.get(ancestor)
                    for key, value in (("model_provider", msg.get("provider")),
                                       ("model", model), ("reasoning_effort", effort)):
                        if isinstance(value, str) and value:
                            fields.add((path, key, value))
                    blocks = msg.get("content")
                    text, tools = bool(blocks) if isinstance(blocks, str) else False, []
                    if isinstance(blocks, list):
                        for block in blocks:
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "text" and block.get("text"):
                                text = True
                            if block.get("type") == ("toolCall" if app == "pi" else "tool_use"):
                                tools.append(block)
                    if model and (text or tools):
                        expected.add((path, offset, model, effort))
                        observed[path].add((model, effort))
                        if tools and not text:
                            counts[app] += 1
                            filters = tool_query(app, msg)
                            if filters:
                                examples.setdefault(app, (path, offset, model, effort, filters))
            self.assertTrue(session_tree.digest(file) == pins[rel], "Native stream changed")
        self.assertEqual(set(examples), {"pi", "claude-code"})
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("PRAGMA temp_store=MEMORY")
            db.create_function("session_key", 1, archive_index.session_key, deterministic=True)
            db.execute("CREATE TABLE search_files(path TEXT PRIMARY KEY, hash TEXT, bytes INTEGER, local TEXT)")
            db.executemany("INSERT INTO search_files VALUES(?,?,?,?)",
                           ((r["path"], r["hash"], inputs[r["hash"]].stat().st_size,
                             str(inputs[r["hash"]])) for r in heads))
            latest_search.publish_fields(db, heads, inputs)

            def verify():
                self.assertTrue(expected == set(db.execute("SELECT source,offset,model,effort FROM turn_events")),
                                "Wrong event offset or settings")
                self.assertTrue(fields == set(db.execute("SELECT source,field,value FROM session_fields")),
                                "Unexpected session metadata")
                for path, offset, model, effort, filters in examples.values():
                    def offsets(m, e):
                        args = [path]
                        where = archive_index.restrict_sessions(db, filters, "f.path=?", args)
                        sql = archive_index.turn_matches(db, dict(turn_model=m, turn_effort=e),
                                                         filters["query"], args, where)
                        return {r[6] for r in db.execute(sql, args)}
                    self.assertIn(offset, offsets(model, effort))
                    self.assertNotIn(offset, offsets(model + "-mismatch", effort))
                    if effort:
                        self.assertNotIn(offset, offsets(model, effort + "-mismatch"))
            verify()
            db.execute("ALTER TABLE turn_ranges DROP COLUMN message_format")
            db.execute("DELETE FROM session_fields")
            files = list(inputs.values())
            with self.assertRaisesRegex(ValueError, "Message pin changed"):
                turn_index.upgrade_messages(db, dict(zip(inputs, files[1:] + files[:1])))
            self.assertEqual(turn_index.upgrade_messages(db, inputs), len(heads))
            verify()
            self.assertEqual(turn_index.upgrade_messages(db, {}), 0)
            path, _, model, _, _ = examples["pi"]
            current = next(row["hash"] for row in heads if row["path"] == path)
            wrong = next(pin for pin in inputs if pin != current)
            db.execute("UPDATE search_files SET hash=? WHERE path=?", (wrong, path))
            args = [path]
            sql = archive_index.turn_matches(db, dict(turn_model=model), "mime:*", args, "f.path=?")
            self.assertIsNone(db.execute(sql, args).fetchone())
            db.execute("DELETE FROM search_files")
            for table in ("turn_events", "turn_terms", "turn_ranges", "session_fields"):
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone())
        print("Native streams", len(heads), "postings", len(expected), "tool-only", dict(counts),
              "streams with multiple settings", sum(len(settings) > 1 for settings in observed.values()))

    def test_provider_schema_and_message_parity(self):
        from itertools import zip_longest
        import mac_conversations
        import sqlite3
        root = Path.home()
        stores = mac_conversations.inventory(root, {})[0]
        self.assertTrue(stores)
        with session_files.readonly_store(root / ".bb/bb.db") as db:
            session_files.check_store_schema(db, "bb")
            # Withdraw one reviewed column from the allowlist. No writes
            # to the live schema, and no need for a substitute database.
            columns = session_files.STORE_FIELDS["bb"]
            with patch.dict(columns, events=(columns["events"][0].replace("parent_tool_call_id", ""), "")):
                with self.assertRaises(session_files.UnsupportedStore):
                    session_files.check_store_schema(db, "bb")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp).resolve()
            manifest = session_files.capture(root, output, dict(
                session_members=True, goose_databases=list(map(str, stores))))
            checked = messages = 0
            for store in stores:
                prefix = "" if store == mac_conversations.STANDARD else hashlib.sha256(str(store).encode()).hexdigest()+"."
                with session_files.readonly_store(root / store) as db:
                    db.row_factory = sqlite3.Row
                    for session in db.execute("SELECT * FROM sessions"):
                        owner = prefix + session["id"]
                        folder = output / "goose/sessions" / owner
                        meta = json.loads((folder / "session.json").read_bytes())
                        for key in ("id", "name", "working_dir", "project_id", "parent_session_id", "provider_name"):
                            if key in session.keys() and session[key]:
                                self.assertTrue(meta["session"].get(key) == session[key], "Changed Goose metadata")
                        self.assertFalse(set(meta["session"]) & {"recipe_json","user_recipe_values_json","extension_data",
                                                               "system_prompt_override","model_config_json"})
                        rows = db.execute("SELECT * FROM messages WHERE session_id=? ORDER BY created_timestamp,id",
                                          (session["id"],))
                        stream = folder / (owner + ".jsonl")
                        count = 0
                        with stream.open("rb") as events:
                            for row, line in zip_longest(rows, events):
                                self.assertTrue(row is not None and line is not None, "Missing or extra Goose row")
                                item = json.loads(line)
                                self.assertTrue(item["source"] == dict(row)
                                                and item["content"] == json.loads(row["content_json"]),
                                                "Substituted Goose row")
                                count += 1
                        self.assertEqual(count, meta["message_count"])
                        with stream.open("rb") as events:
                            self.assertTrue(hashlib.file_digest(events, "sha256").hexdigest()
                                            == manifest["revisions"][str(stream.relative_to(output))])
                        checked += 1
                        messages += count
            self.assertGreater(messages, 0)
            print("Goose sessions and messages checked", checked, messages)

    def test_bb_append_from_real_prefix(self):
        from contextlib import closing
        import sqlite3
        import collect_plan
        import bb_event_ledger
        database = Path.home() / ".bb/bb.db"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            thread, = db.execute("""SELECT t.id FROM threads t WHERE deleted_at IS NULL
                AND NOT EXISTS(SELECT 1 FROM project_attachment_threads a WHERE a.thread_id=t.id)
                AND (SELECT count(*) FROM events e WHERE e.thread_id=t.id) BETWEEN 25 AND 200
                ORDER BY t.updated_at LIMIT 1""").fetchone()
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            work = Path(tmp).resolve()
            objects = work / "objects"
            objects.mkdir()
            source = dict(id="bb", kind="bb", incremental=True, bb_suffixes=True,
                          command=[sys.executable, "-B", bb_legacy.__file__, "--database", str(database),
                                   "--session-export", "--tar", "--since", "-", "--thread", thread])
            def collect(name, receipt):
                root = work / name
                root.mkdir()
                stats = collect_plan.collect_one(source, root, receipt, objects=objects)
                return stats, json.loads((root / "bb/manifest.json").read_bytes())
            _, prior = collect("first", None)
            original = (work / "first/bb" / thread / "events.json").read_bytes()
            prefix = original.rsplit(b",\n", 1)[0] + b"]\n"
            pin = hashlib.sha256(prefix).hexdigest()
            (objects / pin).write_bytes(prefix)
            ledger = bb_event_ledger.Ledger()
            for event in json.loads(prefix):
                ledger.add(event["id"], event["seq"], event["type"], event["data"])
            prior["event_ledgers"][thread] = ledger.receipt()
            prior["member_pins"][thread]["events.json"] = prior["event_pins"][thread] = pin
            prior["revisions"].pop(thread)
            receipt = json.dumps(prior).encode()
            stats, after = collect("append", receipt)
            self.assertEqual(stats["reused_prefix_bytes"], len(prefix) - 2)
            self.assertTrue((work / "append/bb" / thread / "events.json").read_bytes() == original)
            self.assertEqual(after["event_pins"][thread], hashlib.sha256(original).hexdigest())
            (objects / pin).write_bytes(prefix[::-1])
            with self.assertRaisesRegex(ValueError, "Different BB append base"):
                collect("corrupt", receipt)

    def test_bb_edited_history_transfer(self):
        """Drop an interior event only in the disposable base, then collect the real timeline."""
        import bb_blocks
        import collect_plan
        import purge_filter
        database = Path.home() / ".bb/bb.db"
        with session_files.readonly_store(database) as db:
            thread, = db.execute("""SELECT t.id FROM threads t WHERE deleted_at IS NULL
                AND NOT EXISTS(SELECT 1 FROM project_attachment_threads a WHERE a.thread_id=t.id)
                AND (SELECT count(*) FROM events e WHERE e.thread_id=t.id) BETWEEN 2000 AND 8000
                ORDER BY t.updated_at LIMIT 1""").fetchone()
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            work = Path(tmp).resolve()
            objects = work / "objects"
            objects.mkdir()
            source = dict(id="bb", kind="bb", incremental=True, bb_suffixes=True,
                          command=[sys.executable, "-B", bb_legacy.__file__, "--database", str(database),
                                   "--session-export", "--tar", "--since", "-", "--thread", thread])

            def collect(name, prior=None):
                dest = work / name
                dest.mkdir()
                stats = collect_plan.collect_one(source, dest, json.dumps(prior).encode() if prior else None,
                                                 objects=objects)
                return stats, json.loads((dest / "bb/manifest.json").read_bytes())

            _, prior = collect("initial")
            original = work / "initial/bb" / thread / "events.json"
            self.assertIn(thread, prior["event_blocks"])
            expected = prior["event_pins"][thread]
            lines = original.read_bytes().splitlines(keepends=True)
            del lines[len(lines)//2]
            original.write_bytes(b"".join(lines))
            pin = hashlib.sha256(original.read_bytes()).hexdigest()
            prior["member_pins"][thread]["events.json"] = prior["event_pins"][thread] = pin
            prior["event_blocks"] = bb_blocks.checkpoint(work / "initial/bb", prior, {})
            prior["revisions"].pop(thread)
            (objects / pin).write_bytes(original.read_bytes())
            stats, after = collect("edited", prior)
            self.assertGreater(stats["reused_block_bytes"], 0)
            self.assertEqual(stats["reused_prefix_bytes"], 0)
            self.assertEqual(after["event_pins"][thread], expected)
            self.assertNotIn("bb_splices", after)
            latest = work / "edited/bb" / thread / "events.json"
            self.assertTrue(hashlib.sha256(latest.read_bytes()).hexdigest() == expected)
            (objects / expected).write_bytes(latest.read_bytes())
            idle, unchanged = collect("idle", after)
            self.assertEqual(idle["payload_bytes"], 0)
            self.assertTrue(unchanged["event_blocks"] == after["event_blocks"])
            purge_filter.filter_source(work / "idle/bb", Path("/sessions/bb"), "bb",
                                       {purge_filter.session_token("bb", thread)})
            filtered = json.loads((work / "idle/bb/manifest.json").read_bytes())
            self.assertFalse(filtered["event_blocks"])
            with (objects / pin).open("r+b") as base:
                base.write(b"!")
            with self.assertRaisesRegex(ValueError, "BB .*range"):
                collect("corrupt", prior)

    def test_goose_idle_and_repair(self):
        import mac_conversations
        root = Path.home()
        stores = mac_conversations.inventory(root, {})[0]
        self.assertTrue(stores)
        rules = dict(session_members=True, goose_databases=list(map(str, stores)))
        with tempfile.TemporaryDirectory() as tmp:
            def collect(name, base, **options):
                dest = Path(tmp).resolve() / name
                dest.mkdir()
                return session_files.capture(root, dest, rules | options, base.get("revisions"),
                                             prior_coverage=base.get("coverage"))
            first = collect("first", {})
            self.assertTrue(first["files"])
            with patch("goose_sessions.export_message", side_effect=AssertionError("idle serialization")):
                idle = collect("idle", first)
            self.assertEqual(first["revisions"], idle["revisions"])
            self.assertFalse(idle["files"])
            name = next(k for k in idle["revisions"] if k.endswith("/session.json"))
            repaired = collect("repair", idle, replay_paths=[name])
            self.assertEqual([f["path"] for f in repaired["files"]], [name])

    def test_bb_unchanged_payload(self):
        import sqlite3
        from contextlib import closing
        database = Path.home() / ".bb/bb.db"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            chosen = db.execute("""SELECT t.id FROM threads t WHERE deleted_at IS NULL
              AND NOT EXISTS(SELECT 1 FROM project_attachment_threads a WHERE a.thread_id=t.id)
              AND EXISTS(SELECT 1 FROM events e WHERE e.thread_id=t.id)
              ORDER BY t.updated_at LIMIT 2""").fetchall()
        self.assertEqual(len(chosen), 2)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            def collect(name, prior):
                dest = Path(tmp).resolve() / name
                bb_legacy.export(database, dest, [], prior.get("revisions", {}), {x[0] for x in chosen},
                                 prior, session_export=True)
                return json.loads((dest / "manifest.json").read_bytes())
            first = collect("first", {})
            with patch("bb_legacy.event_data", side_effect=AssertionError("idle JSON parsing")):
                idle = collect("idle", first)
            self.assertEqual(first["member_pins"], idle["member_pins"])
            self.assertFalse(idle["files"])
            missing = chosen[0][0]
            del idle["member_pins"][missing]["thread.json"]
            repair = collect("repair", idle)
            self.assertEqual([x["path"] for x in repair["files"]], [missing + "/thread.json"])
            # Replay one thread and introduce the other as a new arrival.
            joining = json.loads(json.dumps(first))
            new = chosen[1][0]
            for key in ("event_ledgers", "event_pins", "member_pins", "attachment_ledgers", "revisions"):
                joining[key].pop(new, None)
            del joining["member_pins"][missing]["thread.json"]
            added = collect("joining", joining)
            self.assertTrue(added["sparse"])
            self.assertEqual({x["path"] for x in added["files"]},
                             {missing + "/thread.json"} | {new + "/" + k for k in first["member_pins"][new]})

    def test_real_codex_projection_coexists_with_rollout(self):
        from contextlib import closing
        import sqlite3
        import codex_projection
        import codex_sessions
        import session_tree

        home = Path.home()
        store, = (home / ".codex").glob("thread_history_[0-9]*.sqlite")
        with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db, tempfile.TemporaryDirectory() as tmp:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            owners = {r[0] for r in db.execute("SELECT DISTINCT thread_id FROM thread_turns")}
            rules = session_tree.matchers({}, "native")
            pairs = []
            for path in (home / ".codex/sessions").rglob("rollout-*.jsonl"):
                rel = path.relative_to(home)
                found = session_tree.identify(rules, str(rel), session_tree.UNKNOWN_START)
                if found and found[1] in owners and path.is_file():
                    pairs.append((path.stat().st_size, rel, found[1]))
            _, rel, owner = min(pairs)
            # Use the same real session in all four read-only views.
            db.execute("CREATE TEMP TABLE chosen(id TEXT)")
            db.execute("INSERT INTO chosen VALUES(?)", (owner,))
            for table in codex_projection.TABLE_ORDER:
                db.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} "
                           "WHERE thread_id IN (SELECT id FROM chosen)")
            db.commit()
            dest = Path(tmp).resolve()
            parts = dict(files=[], revisions={}, coverage={})
            self.assertTrue(codex_sessions.rollout(home, dest, rel, parts, {}, {}, 0, False, set()))
            with redirect_stdout(io.StringIO()):
                result = codex_projection.export(db, dest, prior_fingerprints={})
            checkpoint = result["coverage"]
            codex_sessions.verify_history_census(db, checkpoint)
            with self.assertRaises(session_files.Changed):
                codex_sessions.verify_history_census(db, dict(checkpoint, codex_fingerprints={}))
            with self.assertRaises(session_files.Changed):
                codex_sessions.verify_history_census(db, dict(checkpoint, codex_row_census=""))
            self.assertEqual(len(result["files"]), 2)
            self.assertFalse(parts["revisions"].keys() & result["revisions"].keys())
            for name, pin in (parts["revisions"] | result["revisions"]).items():
                self.assertTrue(hashlib.sha256((dest / name).read_bytes()).hexdigest() == pin)
