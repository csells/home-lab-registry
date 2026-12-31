"""Replay a real encrypted directory receipt in an isolated verifier."""
import os
from pathlib import Path
import tempfile
import unittest

import checkpoint_batches as batches
import checkpoint_groups as groups


@unittest.skipUnless(os.environ.get("CHECKPOINT_GROUP_REVIEW"), "requires a private directory receipt")
class DirectoryReceipts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = root = Path(os.environ["CHECKPOINT_GROUP_REVIEW"])
        request = batches.decode((root / "batch").read_bytes())
        with (root / "published").open("rb") as live, (root / "archived").open("rb") as saved:
            cls.scope = batches.compare(live, saved, request["checkpoint"], select=request["select"])
        cls.plan = batches.decode((root / "first").read_bytes())
        cls.reply = batches.decode((root / "response").read_bytes())
        cls.excluded = batches.deferred(cls.scope, request)

    def test_complete_only_once(self):
        with tempfile.TemporaryFile(dir=self.root) as journal:
            result = groups.record(self.scope, self.plan, self.reply, journal, self.excluded)
            self.assertEqual(result[0], len(self.reply["rows"]))
            with self.assertRaises(ValueError):
                groups.record(self.scope, self.plan, self.reply, journal, self.excluded)
            journal.seek(0)
            self.assertEqual(len(batches.verified(self.scope, journal)), result[0])

    def test_partial_duplicate_or_mismatched_evidence_writes_nothing(self):
        rows = self.reply["rows"]
        for reply in (dict(self.reply, rows=rows[:-1]), dict(self.reply, rows=rows[:-1]+rows[:1]),
                      dict(self.reply, plan=self.plan["policy"]),
                      dict(self.reply, rows=rows[:-1]+[dict(rows[-1], policy=self.plan["directory"])]),
                      dict(self.reply, rows=rows[:-1]+[dict(rows[-1], checksum=rows[0]["checksum"])])):
            with tempfile.TemporaryFile(dir=self.root) as journal:
                with self.assertRaises(ValueError):
                    groups.record(self.scope, self.plan, reply, journal, self.excluded)
                self.assertEqual(journal.tell(), 0)

    def test_reselection_excludes_completed_members_and_their_whole_directory(self):
        with (self.root / "tree").open("rb") as stream:
            listing = groups.unique_inventory(stream)
        with (self.root / "journal").open("rb") as stream:
            done = batches.verified(self.scope, stream)
        seen = done.keys() | self.excluded
        count = 0
        for plan in groups.groups(self.scope, listing, seen.copy()):
            _, members = groups.validate(plan)
            for checksum in {h for h, _ in members.values()}:
                self.assertNotIn(checksum, seen)
                seen.add(checksum)
            count += 1
        self.assertGreater(count, 0)

    @unittest.skipUnless(os.getenv("CHECKPOINT_SHARED_REVIEW"), "requires a real multi-path response")
    def test_all_paths_required_even_when_bytes_are_shared(self):
        root = Path(os.environ["CHECKPOINT_SHARED_REVIEW"])
        plan, = batches.decode((root / "groups3").read_bytes())
        reply = batches.decode((root / "stream3").read_bytes())
        rows = reply["rows"]
        sizes = {r["checksum"]: r["size"] for r in rows}
        self.assertLess(len(sizes), len(rows))
        first = {}
        altered = rows.copy()
        for index, row in enumerate(rows):
            prior = first.setdefault(row["checksum"], row)
            if prior["member"] != row["member"]:
                altered[index] = prior
                break
        with tempfile.TemporaryFile(dir=self.root) as journal:
            with self.assertRaises(ValueError):
                groups.record(self.scope, plan, dict(reply, rows=altered), journal, self.excluded)
            self.assertEqual(journal.tell(), 0)
            result = groups.record(self.scope, plan, reply, journal, self.excluded)
            self.assertEqual(result, (len(sizes), sum(sizes.values())))
            journal.seek(0)
            self.assertEqual(batches.verified(self.scope, journal), sizes)
