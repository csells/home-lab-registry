import hashlib
import json
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from exporters.session_tree import primary_stream
from index_archive_receipts import index_rows, raw_members
from latest_search import publish_latest, search_members, select_latest


class ReceiptIndexTests(unittest.TestCase):
    def test_prompt_receipt_distinguishes_projection_catalog_skip_and_invalid_rows(self):
        from receive_search_receipt import register_sources
        from exporters.session_tree import CLAUDE_HISTORY

        def record(number, display="example"):
            identity = f"00000000-0000-4000-8000-{number:012d}"
            return (json.dumps(dict(type="user", sessionId=identity, display=display)) + "\n").encode()

        rich = {"mac/claude-code/00000000-0000-4000-8000-000000000001":
                dict(date="2026-01-01", members={"session.jsonl": "0"*64}, revisions={})}
        sid = "a"*64
        profiles = dict(native=dict(machine="mac", kind="native"))
        for case, data, projected, skipped, invalid, withheld in (
                ("only", record(2), 1, 0, 0, 0),
                ("richer", record(1), 0, 1, 0, 0),
                ("both", record(1) + record(2), 1, 1, 0, 0),
                ("invalid", b"{", 0, 0, 1, 0),
                ("empty", b"", 0, 0, 0, 0),
                ("mixed", record(2) + b"{}\n", 1, 0, 1, 0),
                ("mixed-rich", record(1) + b"{", 0, 1, 1, 0),
                ("same-id-invalid", record(2) + record(2, None), 0, 0, 1, 1),
                ("bad-id", record(2) + b'{"display":"example","sessionId":5}', 1, 0, 1, 0),
                ("codex", record(2), 0, 0, 0, 0),
                ("codex-index", record(2), 0, 0, 0, 0),
                ("codex-native", b'{"text":"example","session_id":"id"}', 0, 0, 0, 0)):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp).resolve()
                destination = work / "mount" / sid / "capture"
                base = destination / "native"
                codex = case.startswith("codex")
                name = ".codex/history.jsonl" if codex else CLAUDE_HISTORY
                if case == "codex-index":
                    name = ".codex/session_index.jsonl"
                (base / name).parent.mkdir(parents=True)
                (base / name).write_bytes(data)
                digest = hashlib.sha256(data).hexdigest()
                raw = json.dumps(dict(files=[dict(path=name, sha256=digest)])).encode()
                (base / "manifest.json").write_bytes(raw)
                receipt = dict(sources=dict(native=dict(kind="native", sha256=hashlib.sha256(raw).hexdigest())))
                audits = {}
                unknown = dict(native=[hashlib.sha256(name.encode()).hexdigest()])
                gaps = register_sources(work, destination, Path("/capture"), receipt, sid, "b"*64,
                                        "2026-01-01T00:00:00Z", profiles, rich, unknown=unknown, aggregates=audits)
                self.assertEqual(gaps["native"], int(codex or bool(invalid) or not data))
                self.assertEqual((base / name).read_bytes(), data)
                with closing(sqlite3.connect(work / "locations.db")) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM files").fetchone()[0], projected)
                if codex:
                    self.assertEqual(audits, {})
                else:
                    self.assertEqual(audits["native"], dict(snapshot=sid, sha256=digest, projected_rows=projected,
                                                            catalog_skipped_rows=skipped, invalid_rows=invalid,
                                                            withheld_rows=withheld))

    def test_drop_of_declared_conversation_rejects_receipt(self):
        from receive_search_receipt import register_sources
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "native"
            base.mkdir()
            (base / "stream.jsonl").write_bytes(b"{}")
            raw = json.dumps({"files": [dict(path="stream.jsonl", sha256=hashlib.sha256(b"{}").hexdigest())],
                              "coverage": {"mac_conversations": {"streams": ["stream.jsonl"]}}}).encode()
            (base / "manifest.json").write_bytes(raw)
            receipt = {"sources": {"native": dict(kind="native", sha256=hashlib.sha256(raw).hexdigest())}}
            profiles = {"native": dict(machine="mac", kind="native", rules=[])}
            with self.assertRaisesRegex(ValueError, "Unmapped conversation"):
                register_sources(root, root, Path("/capture"), receipt, "a"*64, "b"*64,
                                 "2026-01-01T00:00:00Z", profiles, {})

    def test_unchanged_pin_needs_both_browse_and_search(self):
        from receive_search_receipt import reconcile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE publications(snapshot,stamp);
                    CREATE TABLE files(path,member,hash,snapshot);
                    CREATE TABLE search_files(path,hash);
                    INSERT INTO publications VALUES('s',1);
                    INSERT INTO files VALUES('/session','/stream','current','s');
                    INSERT INTO files VALUES('/asset','/image','image','s');
                """)
                streams = {"/stream": ("current", True), "/image": ("image", False)}
                with self.assertRaises(ValueError):
                    reconcile(path, None, streams)
                db.execute("INSERT INTO search_files VALUES('/session','current')")
                db.commit()
                reconcile(path, None, streams)
                db.execute("DELETE FROM files WHERE member='/image'")
                db.commit()
                with self.assertRaises(ValueError):
                    reconcile(path, None, streams)
                db.execute("INSERT INTO files VALUES('/session','/another','wrong','s')")
                db.commit()
                with self.assertRaises(ValueError):
                    reconcile(path, None, {"/stream": ("current", True)})

    def test_first_import_from_another_directory_satisfies_the_census(self):
        from receive_search_receipt import reconcile
        name = ".codex/sessions/rollout.jsonl"
        wanted = {f"/capture/mac/{name}": ("pin", True, name, "mac", ("codex", "id"))}
        bare = {f"/capture/mac/{name}": ("pin", True)}
        kept, single = "/mac/codex/2026-01-01/id/current/rollout.jsonl", "/mac/codex/2026-01-01/id.jsonl"
        source = f"/import/payload/laptop/{name}"
        for path_, member, digest, posting, found in (
                (kept, source, "pin", "pin", True), (single, source, "pin", "pin", True),
                (kept, source, "pin", "old", False), (kept, source, "old", "old", False),
                (kept, "/import/payload/laptop/.codex/other/rollout.jsonl", "pin", "pin", False),
                ("/mini/codex/2026-01-01/id.jsonl", source, "pin", "pin", False),
                ("/mac/codex/2026-01-01/other.jsonl", source, "pin", "pin", False),
                ("/mac/codex/2026-01-01/id/versions/pin/rollout.jsonl", source, "pin", "pin", False)):
            with self.subTest(path=path_, member=member, digest=digest, posting=posting), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "db"
                with closing(sqlite3.connect(path)) as db:
                    db.executescript("""
                        CREATE TABLE publications(snapshot,stamp);
                        CREATE TABLE files(path,member,hash,snapshot);
                        CREATE TABLE search_files(path,hash);
                        INSERT INTO publications VALUES('s',1);
                    """)
                    db.execute("INSERT INTO files VALUES(?,?,?,'s')", (path_, member, digest))
                    db.execute("INSERT INTO search_files VALUES(?,?)", (path_, posting))
                    db.commit()
                if found:
                    reconcile(path, None, wanted)
                else:
                    with self.assertRaises(ValueError):
                        reconcile(path, None, wanted)
                with self.assertRaises(ValueError):
                    reconcile(path, None, bare)

    def test_later_import_of_the_same_bytes_keeps_the_earlier_name(self):
        from receive_search_receipt import reconcile
        wanted = {"/capture/mac/a.jsonl": ("pin", True)}
        for later, found in (("pin", True), ("newer", False)):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "db"
                with closing(sqlite3.connect(path)) as db:
                    db.executescript("""
                        CREATE TABLE publications(snapshot,stamp);
                        CREATE TABLE files(path,member,hash,snapshot);
                        CREATE TABLE search_files(path,hash);
                        INSERT INTO publications VALUES('s',1), ('t',2);
                        INSERT INTO files VALUES('/session','/capture/mac/a.jsonl','pin','s');
                    """)
                    db.execute("INSERT INTO files VALUES('/session','/sessions/a.jsonl',?,'t')", (later,))
                    db.execute("INSERT INTO search_files VALUES('/session',?)", (later,))
                    db.commit()
                if found:
                    reconcile(path, None, wanted)
                else:
                    with self.assertRaises(ValueError):
                        reconcile(path, None, wanted)

    def test_health_accepts_only_the_reviewed_legacy_count(self):
        import receive_search_receipt as receiver
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "config").mkdir()
            for head, reviewed, expected in (
                    (dict(unclassified={"a": 4}, legacy_unclassified={"a": 4}), {"a": 4}, []),
                    (dict(unclassified={"a": 4}, legacy_unclassified={"a": 4}), {"a": 3},
                     ["unresolved legacy classification counts"]),
                    (dict(unclassified={"a": 5}, legacy_unclassified={"a": 4}), {"a": 4},
                     ["unclassified archive members"])):
                state = dict(delivery=head, pending=False, writer_busy=False)
                with patch("archive_status.status", return_value=state), patch.object(receiver, "local_library"):
                    self.assertEqual(receiver.health(dict(work=tmp, minimum_free_bytes=0,
                                                          reviewed_legacy_unclassified=reviewed))["problems"], expected)

    def test_reviewed_member_is_not_counted_as_unknown(self):
        from receive_search_receipt import register_sources
        name = ".claude/projects/p/memory/MEMORY.md"
        for reviewed, expected in ((None, 1), ({"native": [".claude/projects/*/memory/*.md"]}, 0)):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                file = root / "data/native" / name
                file.parent.mkdir(parents=True)
                file.write_bytes(b"note")
                raw = json.dumps({"files": [dict(path=name, sha256=hashlib.sha256(b"note").hexdigest())]}).encode()
                (root / "data/native/manifest.json").write_bytes(raw)
                receipt = {"sources": {"native": dict(kind="native", sha256=hashlib.sha256(raw).hexdigest())}}
                unknown = {}
                gaps = register_sources(root, root / "data", Path("/capture"), receipt, "a"*64, "b"*64,
                                        "2026-01-01T00:00:00Z", {"native": dict(machine="mac", kind="native")}, {},
                                        unknown=unknown, reviewed=reviewed)
                self.assertEqual((gaps["native"], len(unknown["native"])), (expected, expected))

    def test_empty_primary_requires_browse_pin_and_no_stale_posting(self):
        from receive_search_receipt import reconcile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pin = hashlib.sha256(b"").hexdigest()
            link = root / "current/agent-sessions/empty"
            link.parent.mkdir(parents=True)
            (root / "objects").mkdir()
            obj = root / "objects" / pin
            obj.touch()
            path = root / "db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE publications(snapshot,stamp);
                    CREATE TABLE files(path,member,hash,snapshot);
                    CREATE TABLE search_files(path,hash);
                    INSERT INTO publications VALUES('s',1);
                """)
                db.execute("INSERT INTO files VALUES('/empty','/stream',?,'s')", (pin,))
                db.commit()
                inventory = {"/stream": (pin, True)}
                with self.assertRaises(ValueError):
                    reconcile(path, root, inventory)
                link.hardlink_to(obj)
                reconcile(path, root, inventory)
                db.execute("INSERT INTO search_files VALUES('/empty','stale')")
                db.commit()
                with self.assertRaises(ValueError):
                    reconcile(path, root, inventory)

    def test_legacy_coverage_counts_cannot_be_cleared_by_an_empty_delta(self):
        from archive_status import legacy_unknowns
        previous = dict(unclassified=dict(native=7, other=3))
        legacy = legacy_unknowns(previous)
        self.assertEqual(legacy, previous["unclassified"])
        next_head = dict(legacy_unclassified=legacy, unknown_members={"native": ["a"]},
                         unclassified={"native": 8, "other": 3})
        self.assertEqual(legacy_unknowns(next_head), legacy)
        self.assertEqual(legacy_unknowns(dict(unclassified={"native": 1}, unknown_members={"native": ["a"]})), {})

    def test_native_folder_discovery_members(self):
        for provider, leaf in (("pi-worker", "events.jsonl"), ("copilot", "events.jsonl"),
                               ("spork", "session.json"), ("vscode-chat", "session.json"),
                               ("vscode-chat", "session.jsonl")):
            with self.subTest(provider=provider, leaf=leaf):
                self.assertTrue(primary_stream(provider, None, leaf))
                self.assertFalse(primary_stream(provider, None, "launch.json"))
                self.assertFalse(primary_stream(provider, None, "exit.json"))
        self.assertFalse(primary_stream("claude-code", None, "subagents/child/hooks.jsonl"))

    def test_claude_tool_result_preserves_the_native_session(self):
        identity = "12345678-1234-1234-1234-123456789abc"
        name = f".claude/projects/project/{identity}/tool-results/result.txt"
        catalog = {f"mac/claude-code/{identity}": {"date": "2026-12-01", "members": {"session.jsonl": "a"*64},
                   "single": identity + ".jsonl", "revisions": {}}}
        [(path, member, _)] = raw_members({"machine": "mac", "kind": "native"},
                                         {"files": [{"path": name, "sha256": "b"*64}]}, Path("/src"), catalog)
        base = "/mac/claude-code/2026-12-01/" + identity
        self.assertEqual(path, base + "/current/tool-results/result.txt")
        native = dict(path=base + ".jsonl", member="/original/session.jsonl", bytes=10, stamp="1", snapshot="1")
        tool = dict(path=path, member=member, bytes=20, stamp="2", snapshot="2")
        self.assertCountEqual(select_latest([native, tool]), [native, tool])
        self.assertCountEqual(search_members([native, tool]), [native, tool])
        prompt = dict(native, path="/mac/claude-code/unknown-start/" + identity + "/current/prompt-history.jsonl",
                      member="/.session-search/claude-prompts/A/hash/history.jsonl")
        self.assertIn(prompt, search_members([prompt, tool]))

    def test_saved_output_is_searchable_without_an_extension(self):
        base = "/mac/bb/2026-12-01/thr_A/current/"
        def row(leaf, **extra):
            return dict(dict(path=base + leaf, member="/capture/bb-current/thr_A/" + leaf, bytes=10,
                             stamp="1", snapshot="1"), **extra)
        kept = [row("events.json"), row("outputs/evt_a"), row("attachments/note.md")]
        self.assertCountEqual(search_members([*kept, row("LICENSE"), row("attachments/x.png"),
                                              row("outputs/evt_b", bytes=0)]), kept)

    def test_codex_projection_and_native_singleton_survive_in_either_order(self):
        identity = "12345678-1234-1234-1234-123456789abc"
        folder = "codex-projection/" + identity + "/"
        known = {"mac/codex/" + identity: {"date": "2026-12-01", "single": identity + ".jsonl",
                 "members": {"rollout.jsonl": "a" * 64}, "revisions": {}}}
        files = [{"path": folder + leaf, "sha256": checksum * 64}
                 for leaf, checksum in (("projection.jsonl", "b"), ("transcript.md", "c"))]
        mapped = list(raw_members({"machine": "mac", "kind": "native"},
                                  {"files": files}, Path("/src"), known))
        rows = [dict(path=path, member=member, hash=pin, bytes=30, stamp="2", snapshot="2")
                for path, member, pin in mapped]
        for stamp in ("1", "3"):
            native = dict(path="/mac/codex/2026-12-01/" + identity + ".jsonl",
                          member="/native/rollout.jsonl", bytes=100, stamp=stamp, snapshot=stamp)
            old = dict(rows[0], stamp="0", snapshot="0")
            self.assertCountEqual(select_latest([old, *rows, native]), [native, *rows])
            self.assertCountEqual(search_members([old, *rows, native]), [rows[0], native])
            self.assertCountEqual(search_members([native, *rows]), [native, rows[0]])
            self.assertEqual(list(search_members(rows)), [rows[0]])

    def test_native_transcript_supersedes_newer_prompt_projection(self):
        prompt = dict(path="/mac/claude-code/unknown-start/A/current/prompt-history.jsonl",
                      member="/.session-search/claude-prompts/A/hash/history.jsonl",
                      stamp="2026-12-10", snapshot="later", bytes=24)
        self.assertEqual(list(select_latest([prompt])), [prompt])
        self.assertEqual(list(search_members([prompt])), [prompt])
        for name in ("A.jsonl", "A/current/streams/native.jsonl"):
            with self.subTest(name=name):
                native = dict(path="/mac/claude-code/2026-10-01/" + name, member="/native/A.jsonl",
                              stamp="2026-12-09", snapshot="earlier", bytes=100)
                self.assertEqual(list(select_latest([native, prompt])), [native])
                self.assertEqual(list(search_members([native, prompt])), [native])
                empty = dict(native, bytes=0)
                self.assertEqual(list(search_members([empty, prompt])), [prompt])
                self.assertEqual(list(search_members([prompt, empty])), [prompt])
                self.assertEqual(list(search_members([empty, prompt, dict(native, stamp="2026-12-11")])),
                                 [dict(native, stamp="2026-12-11")])

    def test_shared_bytes_do_not_create_cross_session_aliases(self):
        checksum = "a" * 64
        known = {}
        files = []
        for thread, day in (("thr_A", "2026-10-02"), ("thr_B", "2026-11-01")):
            known["mac/bb/" + thread] = {
                "date": day, "members": {"transcript.md": checksum}, "revisions": {}
            }
            files.append({"path": thread + "/transcript.md", "sha256": checksum})
        rows = list(raw_members({"machine": "mac", "kind": "bb"}, {"files": files}, Path("/src"), known))
        self.assertEqual([(r[0], r[1]) for r in rows], [
            ("/mac/bb/2026-10-02/thr_A/current/transcript.md", "/src/thr_A/transcript.md"),
            ("/mac/bb/2026-11-01/thr_B/current/transcript.md", "/src/thr_B/transcript.md"),
        ])

    def test_previously_unseen_thread_uses_transcript_start_from_sibling_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            thread = root / "thr_new"
            thread.mkdir()
            (thread / "transcript.md").write_text("hello")
            (thread / "thread.json").write_text('{"thread":{"createdAt":"2026-11-30T23:15:00-08:00"}}')
            files = [
                {"path": "thr_new/" + name, "sha256": hashlib.sha256((thread / name).read_bytes()).hexdigest()}
                for name in ("transcript.md", "thread.json")
            ]
            source = {"machine": "mac", "kind": "bb"}
            rows = list(raw_members(source, {"files": files}, Path("/src"), {}, root))
            self.assertEqual(rows[0][0], "/mac/bb/2026-12-01/thr_new/current/transcript.md")

    def test_full_backfill_indexes_one_head_and_preserves_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db, conf = root / "locations.db", root / "config"
            pins = []
            for sid, day, content in [("a"*64, 1, b"old-only"), ("b"*64, 2, b"new-only")]:
                file = root / sid / "session.md"
                file.parent.mkdir()
                file.write_bytes(content)
                checksum = hashlib.sha256(content).hexdigest()
                pins.append(checksum)
                args = (db, conf, root, sid, "c"*64, f"2026-12-0{day}T00:00:00Z")
                with self.assertRaisesRegex(ValueError, "differs"):
                    index_rows(*args, [("/one.md", "/session.md", "d"*64)])
                index_rows(*args, [("/one.md", "/session.md", checksum)])
            old = str(root / ("a"*64) / "session.md")
            new = str(root / ("b"*64) / "session.md")
            postings = {old}
            def edit(_, flags, paths):
                if "-e" in flags:
                    postings.difference_update(paths)
                else:
                    postings.update(paths)
            with patch("latest_search.recoll_files", side_effect=lambda _: set(postings)), patch("latest_search.edit_index", side_effect=edit):
                publish_latest(db, conf, root)
                publish_latest(db, conf, root)
            self.assertEqual(postings, {new})
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT hash FROM search_files").fetchall(), [(pins[1],)])
                self.assertEqual({r[0] for r in conn.execute("SELECT hash FROM files")}, set(pins))

    def test_mixed_checkpoint_and_raw_receipts(self):
        base = "/mac/bb/2026-11-01/thr_A/"
        def row(display, physical, stamp, digest):
            return dict(path=base+display, member=physical, stamp=stamp, snapshot=stamp, hash=digest, bytes=10)
        raw = row("versions/old/transcript.md", "/bb-current/thr_A/transcript.md", "1", "old")
        older_db = row("current/transcript.md", "/bb-separate-history/thr_A/transcript.md", "4", "checkpoint")
        current = row("current/transcript.md", "/bb-latest/thr_A/transcript.md", "3", "latest")
        saved = row("versions/old/transcript.md", "/agent-sessions"+base+"versions/old/transcript.md", "5", "old")
        self.assertEqual(list(select_latest([older_db, raw, saved])), [raw])
        self.assertEqual(list(select_latest([current, older_db, saved, raw])), [current])
        self.assertEqual(list(search_members([current, older_db, saved, raw])), [current])
