"""Exercise projections against two real, policy-screened private inventories."""
from collections import Counter
import os
from pathlib import Path
import sqlite3
import unittest

import checkpoint_batches as batches
import checkpoint_prefixes as prefixes


@unittest.skipUnless(os.getenv("CHECKPOINT_PREFIX_REVIEW") and os.getenv("REVISION_REVIEW"),
                     "requires both a private checkpoint and a staged metadata tree")
class ProjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["CHECKPOINT_PREFIX_REVIEW"])
        review = Path(os.environ["REVISION_REVIEW"])
        cls.objects = review / "objects"
        request = batches.decode((root / "batch").read_bytes())
        with (root / "published").open("rb") as live, (root / "archived").open("rb") as saved:
            cls.policy, cls.options = prefixes.candidates(live, saved, request["checkpoint"])
        db = sqlite3.connect((review / "work/locations.db").as_uri() + "?mode=ro", uri=True)
        try:
            metadata = {h for h, in db.execute("SELECT DISTINCT hash FROM files WHERE path LIKE '%/thread.json'")}
        finally:
            db.close()
        cls.plans = {key: v for key, v in prefixes.select(cls.options).items() if key[2] in metadata}
        if not cls.plans:
            raise ValueError("No comparable metadata in private review")

    def test_exact_reencoding_and_no_source_reuse_on_retry(self):
        found = Counter()
        attempted = set()
        for (_, _, source, length), targets in self.plans.items():
            with (self.objects / source).open("rb") as stream:
                results = prefixes.project(stream, "thread.json", source, length,
                                           {h: v[0] for h, v in targets.items()}, lambda: None)
            found.update(results.values())
            attempted.update((h, source) for h in targets)
        self.assertGreater(found["bb-null-overrides"], 0)
        for (_, _, source, _), targets in prefixes.select(self.options, attempted).items():
            self.assertFalse(any((h, source) in attempted for h in targets))

    @unittest.skipUnless(os.getenv("DIRECT_REVIEW"), "requires a second locked receipt inventory")
    def test_direct_scope_and_policy(self):
        root = Path(os.environ["CHECKPOINT_PREFIX_REVIEW"])
        extra = Path(os.environ["DIRECT_REVIEW"])
        checkpoint = batches.decode((root / "batch").read_bytes())["checkpoint"]

        def compare(stream, **kwargs):
            with (root / "published").open("rb") as live, (root / "archived").open("rb") as saved:
                return prefixes.candidates(live, saved, checkpoint, direct=stream, **kwargs)

        with extra.open("rb") as stream:
            policy, both = compare(stream)
        self.assertEqual(policy, self.policy)
        self.assertTrue(self.options.keys() < both.keys())
        self.assertTrue(all(both[k] == v for k, v in self.options.items()))
        with extra.open("rb") as stream:
            header = batches.decode(next(stream))
            header["policy"] = checkpoint
            with self.assertRaises(ValueError):
                compare(iter([batches.canonical(header), *stream]))
        with self.assertRaises(ValueError):
            compare(None, captures={checkpoint: checkpoint})

    def test_bad_source_digest_length_and_interruption_refused(self):
        (_, _, source, length), targets = next(iter(self.plans.items()))
        sizes = {h: v[0] for h, v in targets.items()}

        def changed():
            raise ValueError("Policy changed")

        for checksum, size, guard in ((next(iter(sizes)), length, lambda: None),
                                      (source, length + 1, lambda: None), (source, length, changed)):
            with (self.objects / source).open("rb") as stream, self.assertRaises(ValueError):
                prefixes.project(stream, "thread.json", checksum, size, sizes, guard)
        with self.assertRaises(ValueError):
            prefixes.checked(self.plans, self.policy, ())

    @unittest.skipUnless(os.getenv("PROJECTION_RECEIPT_REVIEW"), "requires an encrypted projection response")
    def test_controller_proofs_bound_to_recomputed_selection(self):
        with Path(os.environ["PROJECTION_RECEIPT_REVIEW"]).open("rb") as stream:
            rows = list(map(batches.decode, stream))
        self.assertTrue(rows.pop() == {"complete": True})
        groups = prefixes.select(self.options)
        chosen = {(r["snapshot"], r["member"], r["source"], r["length"]) for r in rows}
        selection = {key: groups[key] for key in chosen if key in groups}
        self.assertEqual(len(selection), len(rows))
        matches = prefixes.checked(selection, self.policy, rows)
        self.assertTrue({"bb-events", "bb-null-overrides"} <= set(matches.values()))
        for altered in (rows[1:], rows + rows[:1], [dict(rows[0], policy=rows[0]["snapshot"])] + rows[1:],
                        [dict(rows[0], hits={rows[0]["source"]: "prefix"})] + rows[1:]):
            with self.assertRaises(ValueError):
                prefixes.checked(selection, self.policy, altered)
