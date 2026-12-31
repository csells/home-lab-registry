"""Use the private, hash-only output of the real encrypted daily readback."""
import os
from pathlib import Path
import unittest

from checkpoint_batches import decode
from checkpoint_codex import targets, verify
from checkpoint_proofs import read


@unittest.skipUnless(os.getenv("CODEX_DAILY_REVIEW"), "requires private daily Codex evidence")
class CodexDailyReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["CODEX_DAILY_REVIEW"])
        with (root / "published").open("rb") as f:
            head, cls.observations = read(f)
        with (root / "direct1015").open("rb") as f:
            extra, direct = read(f)
        if head["policy"] != extra["policy"]:
            raise ValueError("Exclusion mismatch")
        cls.observations.update(direct)
        cls.expected = head["policy"]
        cls.mapping = decode((root / "codexScope2").read_bytes())
        cls.request = decode((root / "codexRequest").read_bytes())
        cls.wanted = set(cls.request["indexes"])
        for members in cls.request["streams"].values():
            cls.wanted.update(members)
        cls.indexes, cls.spans = targets(cls.mapping, cls.observations, cls.wanted)
        with (root / "dailyVerified").open("rb") as f:
            cls.daily = {row["snapshot"]: row["files"] for row in map(decode, f) if "files" in row}
        with (root / "codexReadback").open("rb") as f:
            cls.rows = list(map(decode, f))

    def check(self, rows):
        return verify(rows, self.expected, self.daily, self.indexes, self.spans)

    def test_exact_object_identity_and_duplicates(self):
        self.assertTrue(self.request["streams"] == self.spans)
        self.assertTrue(set(self.request["indexes"]) == self.indexes.keys())
        hits = self.check(self.rows)
        self.assertTrue(hits and hits.keys() <= self.wanted)
        self.assertTrue(len(hits) <= sum(len(r["outputs"]) for r in self.rows[:-1]))
        self.assertTrue({r["snapshot"] for r in self.rows[:-1] if r["stream"] is None} == self.daily.keys())

    def test_unverified_scope_and_changed_span_refused(self):
        selected = next(r for r in self.mapping if r[2] in self.wanted and r[6])
        with self.assertRaises(ValueError):
            targets([selected], set(), self.wanted)
        with self.assertRaises(ValueError):
            targets([selected[:-1] + [selected[-1] + 1]], self.observations, self.wanted)

    def test_unverified_source_owner_and_truncated_stream_refused(self):
        row = next(r for r in self.rows[:-1] if r["outputs"])
        checksum, size, owner = row["outputs"][0]
        for damaged in (self.rows[:-1], [row] + self.rows,
                        [dict(row, policy=row["source"])],
                        [dict(row, length=row["length"] + 1)],
                        [dict(row, outputs=[[checksum, size, row["source"]]])]):
            with self.assertRaises(ValueError):
                self.check(damaged)
