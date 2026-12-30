"""Read-only checks against a populated, disposable mixed-provider review."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from exporters import session_files, session_members, session_tree


@unittest.skipUnless(os.environ.get("MIXED_SESSION_REVIEW"), "needs a real mixed export review")
class MixedExportTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(os.environ["MIXED_SESSION_REVIEW"]).resolve(strict=True)
        self.source = self.work / "source"
        self.db = sqlite3.connect((self.work / "locations.db").as_uri() + "?mode=ro", uri=True)
        self.addCleanup(self.db.close)

    def test_replay_same_size_change_and_periodic_recheck(self):
        # Use a real adjacent message pair. Reordering preserves size and both
        # records, as in a late timeline correction. Restore the old mtime.
        rules = session_tree.matchers({}, "native")
        rel = next(p.relative_to(self.source) for p in self.source.rglob("*.jsonl")
                   if (s := session_tree.identify(rules, str(p.relative_to(self.source)), session_tree.UNKNOWN_START))
                   and s[0] == "claude-code" and s[3] == "session.jsonl"
                   and len(p.read_bytes().splitlines()) == 2)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / rel
            path.parent.mkdir(parents=True)
            path.write_bytes((self.source / rel).read_bytes())
            files = dict(session_members=True, files=[str(rel)])

            def capture(step, prior, **options):
                out = root / step
                out.mkdir()
                m = session_files.capture(root, out, files | options, prior.get("revisions"),
                                          prior_coverage=prior.get("coverage"))
                self.assertEqual(m["revisions"][str(rel)], hashlib.sha256(path.read_bytes()).hexdigest())
                return m

            first = capture("first", {})
            idle = capture("idle", first)
            self.assertFalse(idle["files"])
            self.assertNotIn(str(rel), first["coverage"]["member_generations"])
            old = path.stat()
            path.write_bytes(b"".join(reversed(path.read_bytes().splitlines(keepends=True))))
            os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
            edited = capture("edited", idle)
            self.assertEqual(len(edited["files"]), 1)
            forced = capture("forced", edited, replay_paths=[str(rel)])
            self.assertEqual(len(forced["files"]), 1)
            # Simulate a missed change signal by pairing stale evidence with
            # the current stat. A reconciliation pass must disregard it.
            old_pin = idle["revisions"][str(rel)]
            state = session_files.states(root, {rel}, set())[rel]
            time.sleep(2.1)
            idle["coverage"].update(member_pass=23, member_generations={
                str(rel): session_members.generation(state, old_pin)})
            checked = capture("recheck", idle)
            self.assertEqual(len(checked["files"]), 1)
            self.assertIn(str(rel), checked["coverage"]["member_generations"])

    def test_exact_indexed_scope(self):
        from thread_purge import indexed_scope
        target = ("claude-code", json.loads((self.source / session_tree.CLAUDE_HISTORY)
                                            .read_bytes().splitlines()[-1])["sessionId"])
        rows, links = indexed_scope(self.db, {target})
        self.assertGreaterEqual(len({r[3] for r in rows}), 2)
        self.assertTrue(any(link["relation"] == "provider-claim" for link in links))
        self.assertFalse(self.db.execute(
            "SELECT 1 FROM session_objects WHERE links IS NULL OR owner IS NULL LIMIT 1").fetchone())

    def test_shared_history_reuses_only_complete_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            def collect(step, prior, replay=()):
                target = Path(directory).resolve() / step
                target.mkdir()
                return session_files.capture(self.source, target, dict(
                    session_members=True, files=[session_tree.CLAUDE_HISTORY], replay_paths=list(replay)),
                    prior.get("revisions"), prior_coverage=prior.get("coverage"))

            first = collect("first", {})
            self.assertTrue(first["files"])
            with patch.object(session_tree, "claude_prompt_id", side_effect=AssertionError("idle log scan")):
                idle = collect("idle", first)
            self.assertFalse(idle["files"])
            self.assertTrue(first["revisions"] == idle["revisions"])
            path = next(iter(first["revisions"]))
            repaired = collect("repair", idle, [path])
            self.assertEqual(len(repaired["files"]), 1)
            self.assertTrue(repaired["files"][0]["path"] == path)
            self.assertTrue(first["revisions"] == repaired["revisions"])

    def test_date_range_uses_known_session_days(self):
        from archive_query import query
        from browse import BrowseError
        dates = [p.split("/")[3] for p, in self.db.execute("SELECT path FROM search_files")]
        day = next(value for value in dates if value.startswith("20"))
        req = dict(op="collection-search", query="mime:*", started_from=day, started_through=day)
        self.assertEqual(query(self.work, req)["total"], dates.count(day))
        with self.assertRaises(BrowseError):
            query(self.work, dict(req, started_through=day[:4] + "-02-30"))

    def test_search_describes_session_independently_of_turn(self):
        from archive_query import query
        from archive_index import session_key
        page = query(self.work, dict(op="collection-search", query="mime:*", provider="bb",
                                     history=True, include_providers=True))
        self.assertTrue(page["entries"])
        for row in page["entries"]:
            key = session_key(row["path"])
            metadata = row["session"]
            self.assertTrue("/".join(metadata[name] for name in ("machine", "provider", "id")) == key)
            fields = metadata["current_fields"]
            self.assertTrue(fields.get("application"))
            self.assertTrue({(k, v) for k in fields for v in fields[k]} == set(self.db.execute(
                "SELECT field,value FROM session_fields WHERE owner=?", (key,))))

    def test_metadata_uses_published_inventory(self):
        from archive_query import query
        from archive_index import session_key
        from archive_status import session_status
        coverage = session_status(self.db)["turn_coverage"]
        self.assertTrue(coverage)
        self.assertEqual(sum(v["locations"] for v in coverage.values()),
                         len({session_key(p) for p, in self.db.execute("SELECT path FROM search_files")}))
        for history in (False, True):
            request = dict(op="collection-search", query="mime:*", history=history, include_sessions=True)
            all_hits = query(self.work, request)
            self.assertEqual(len(all_hits["entries"]), all_hits["total"])
            for provider in coverage:
                expected = {(r["path"], r["pin"]) for r in all_hits["entries"]
                            if r["path"].split("/")[2] == provider}
                with patch("archive_index.search_paths", side_effect=AssertionError("Full posting scan")):
                    page = query(self.work, dict(request, provider=provider))
                self.assertEqual(page["limitations"]["turn_coverage"], coverage)
                self.assertTrue(expected == {(r["path"], r["pin"]) for r in page["entries"]})

    def test_message_offsets_and_negative_filters(self):
        from qualify_session_members import verify_queries
        self.assertTrue(verify_queries(self.work, self.source))
        seen = set()
        for path, local, offset, model in self.db.execute("""
            SELECT path,local,offset,model FROM turn_events JOIN search_files ON path=source
            WHERE path LIKE '%/pi/%' OR path LIKE '%/claude-code/%'"""):
            with Path(local).open("rb") as stream:
                stream.seek(offset)
                event = json.loads(stream.readline())
            self.assertTrue(model and model == event["message"]["model"])
            seen.add(path.split("/")[2])
        self.assertEqual(seen, {"pi", "claude-code"})
