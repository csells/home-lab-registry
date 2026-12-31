"""Requires a real, private, controller-bracketed published inventory."""
from contextlib import closing
from copy import deepcopy
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

import checkpoint_proofs
import hourly_cut
import hourly_inventory
from hourly_recovery import canonical, parse, sha
from hourly_readback import catalog
import published_files


@unittest.skipUnless(os.getenv("PUBLISHED_REVIEW"), "requires private published inventory")
class PublishedReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["PUBLISHED_REVIEW"])
        cls.anchor = parse((cls.root / "sourceAnchor").read_bytes())
        cls.policy = (cls.root / "before").read_text().strip()
        if cls.policy != (cls.root / "after").read_text().strip():
            raise ValueError("changed policy")
        with (cls.root / "package.z").open("rb") as f:
            header = parse(f.readline(65536))
            cls.package = header["package"]
            cls.stream = catalog(f.read(), cls.anchor["counts"]["files"])
        if cls.package["anchor"] != cls.anchor or cls.anchor["policy"] != cls.policy:
            raise ValueError("changed source")

    def setUp(self):
        self.stream.seek(0)

    def observe(self):
        return self.anchor, self.policy

    def test_preserves_prior_inventory_and_refuses_writes(self):
        with closing(sqlite3.connect(":memory:")) as db:
            counts, sizes, kinds = published_files.reconstruct(self.stream, self.package, db, observe=self.observe)
            self.assertFalse(kinds or counts["writerReady"] or counts["producerOriginalsVerified"])
            self.assertTrue(len(sizes) == self.package["ref"]["objects"])
            self.assertTrue(sum(sizes.values()) == self.package["ref"]["bytes"])
            self.assertTrue(counts["observations"] == self.anchor["counts"]["files"])
            self.assertTrue(db.execute("SELECT count(*) FROM fleet_sources").fetchone() == (0,))
            self.assertTrue(db.execute("SELECT count(*) FROM fleet_history").fetchone() == (0,))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "read-only"):
                db.execute("INSERT OR REPLACE INTO publications SELECT * FROM publications LIMIT 1")
            prior = set()
            for label in ("published", "direct1015"):
                with (self.root.parent / label).open("rb") as f:
                    head, rows = checkpoint_proofs.read(f)
                self.assertTrue(head["policy"] == self.policy)
                prior.update(rows)
            seen = 0
            for sid, member, h, n, path in db.execute(
                    "SELECT snapshot,coalesce(original,member),hash,bytes,path FROM files "
                    "LEFT JOIN origins USING(snapshot,member)"):
                prior.discard((sid, checkpoint_proofs.digest(member), h, n, checkpoint_proofs.digest(path)))
                seen += 1
            self.assertTrue(seen == counts["observations"] and not prior)

    def test_unproved_admission_stays_closed(self):
        with closing(sqlite3.connect(":memory:")) as db:
            with self.assertRaisesRegex(ValueError, "unsupported-scope"):
                hourly_cut.reconstruct(self.stream, self.package, db, observe=self.observe)

    def test_changed_policy_refused_before_read(self):
        with closing(sqlite3.connect(":memory:")) as db:
            with self.assertRaisesRegex(ValueError, "superseded-policy"):
                published_files.reconstruct(self.stream, self.package, db,
                                            observe=lambda: (self.anchor, self.anchor["head"]))
            self.assertEqual(self.stream.tell(), 0)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master").fetchone())

    def test_commitments_are_not_raw_or_sufficient_for_resumption(self):
        meta = parse(self.stream.readline())
        self.assertTrue(not meta["history"] and not meta["sources"] and not meta["commitments"])
        self.assertTrue(len(meta["checkpoint_pins"]) == 2)
        for key in ("history", "sources", "checkpoint_pins"):
            altered = deepcopy(meta)
            if key == "checkpoint_pins":
                altered[key].pop()
            else:
                altered[key] = meta["checkpoint_pins"]
            with closing(sqlite3.connect(":memory:")) as db, self.assertRaises(ValueError):
                published_files.restore_metadata(db, altered, self.package["ref"])

    def test_truncation_and_mislabeling(self):
        raw = canonical(self.package)
        self.assertTrue(hourly_inventory.inspect_capture(raw, sha(raw), self.policy)["files_only"])
        alternate = deepcopy(self.package)
        alternate["anchor"]["scope"] = "unrecognized"
        altered = canonical(alternate)
        with self.assertRaises(ValueError):
            hourly_inventory.inspect_capture(altered, sha(altered), self.policy)
        short = io.BytesIO(self.stream.readline() + self.stream.readline())
        with closing(sqlite3.connect(":memory:")) as db, self.assertRaises(ValueError):
            published_files.reconstruct(short, self.package, db, observe=self.observe)

    def test_no_index_from_inventory_without_object_bytes(self):
        import recover_index
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            dest = Path(tmp) / "recovery"
            with self.assertRaisesRegex(ValueError, "wrong-recovery-scope"):
                recover_index.restore(self.package, self.stream, io.BytesIO(), None, dest, self.observe)
            self.assertFalse(dest.exists())
            with self.assertRaisesRegex(ValueError, "unexpected-sidecar"):
                recover_index.restore(self.package, self.stream, io.BytesIO(), self.stream, dest,
                                      self.observe, files_only=True)
            self.assertFalse(dest.exists())
            with self.assertRaisesRegex(ValueError, "payload-members"):
                recover_index.restore(self.package, self.stream, io.BytesIO(), None, dest,
                                      self.observe, files_only=True)
            self.assertFalse((dest / "work/locations.db").exists())
            self.assertFalse((dest / "library/current").exists())

    def test_exclusion_scope_on_published_observations(self):
        from exporters.purge_filter import observation_token, session_token, source_token

        tokens = set(parse(self.stream.readline())["policy"])
        examples = set()
        by_digest = {}
        shared = imported = group = False
        for line in self.stream:
            path, digest, size, _, member, _, _, origin, owner, _ = parse(line)
            row = path, member, digest, size, origin, owner
            provider, name = owner.split(":", 1)
            kind = (provider, origin is not None, bool(origin and origin.startswith(hourly_cut.PREFIX)))
            if kind not in examples:
                examples.add(kind)
                hourly_cut.allowed(*row, tokens)
                controls = [(source_token(digest), "excluded-source"),
                            (session_token(provider, name), "excluded-owner"),
                            (observation_token(member, digest), "excluded-member")]
                if origin:
                    imported = True
                    controls.append((observation_token(origin, digest), "excluded-member"))
                    if origin.startswith(hourly_cut.PREFIX):
                        group = True
                        controls.append((source_token(origin.split("/")[4]), "excluded-group"))
                for denied, reason in controls:
                    with self.assertRaisesRegex(ValueError, reason):
                        hourly_cut.allowed(*row, tokens | {denied})
            if shared:
                continue
            other = by_digest.setdefault(digest, row)
            if other[5] == owner or other[1] in (member, origin):
                continue
            # A shared digest alone is insufficient to deny a different owner.
            for denied in (session_token(*other[5].split(":", 1)), observation_token(other[1], digest)):
                with self.assertRaisesRegex(ValueError, "excluded-(owner|member)"):
                    hourly_cut.allowed(*other, tokens | {denied})
                hourly_cut.allowed(*row, tokens | {denied})
            for item in (other, row):
                with self.assertRaisesRegex(ValueError, "excluded-source"):
                    hourly_cut.allowed(*item, tokens | {source_token(digest)})
            shared = True
            by_digest.clear()
        self.assertTrue(imported and group and shared)

    def test_linked_exclusions_and_ownership(self):
        import producer_policy as policy
        from exporters.purge_filter import PROVIDERS, session_token

        tokens = set(parse(self.stream.readline())["policy"])
        counts = dict(claim=0, pi=0, spork=0, bridge=0, child=0, raw=0)
        other = None
        for line in self.stream:
            *_, owner, raw = parse(line)
            if raw == "[]":
                continue
            policy.validate_links(raw, tokens, owner)
            for edge in parse(raw):
                relation = edge["relation"]
                if relation == "provider-claim":
                    counts["claim"] += 1
                    other = other or owner
                    if other != owner:
                        with self.assertRaisesRegex(ValueError, "claim-owner"):
                            policy.validate_links(raw, tokens, other)
                    value = edge["session"]
                    if value.startswith("pi_"):
                        counts["pi"] += 1
                        denied = [session_token("pi", value[3:])]
                    elif value.startswith("spork_"):
                        counts["spork"] += 1
                        denied = [session_token("spork", value)]
                    else:
                        denied = [session_token(provider, value) for provider in PROVIDERS]
                    for blocked in denied:
                        with self.assertRaisesRegex(ValueError, "linked-session-denied"):
                            policy.validate_links(raw, tokens | {blocked}, owner)
                elif relation == "rendered-from":
                    counts["raw"] += 1
                    blocked = policy.pf.source_token(edge["source_pin"])
                    with self.assertRaisesRegex(ValueError, "link-denied"):
                        policy.validate_links(raw, tokens | {blocked}, owner)
                elif "child" in edge:
                    counts["child"] += 1
                    if edge["child"] != owner:
                        counts["bridge"] += 1
                        with self.assertRaisesRegex(ValueError, "child-owner"):
                            policy.validate_links(canonical([edge]), tokens, owner)
                    blocked = session_token(*edge["parent"].split(":", 1))
                    with self.assertRaisesRegex(ValueError, "linked-owner-denied"):
                        policy.validate_links(raw, tokens | {blocked}, owner)
        self.assertTrue(all(counts.values()))


@unittest.skipUnless(os.getenv("PUBLISHED_PINS"), "requires a private pair of publication commitments")
class PublishedPins(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from qualify_published_delta import check_receipt_pair
        cls.compare = staticmethod(check_receipt_pair)
        root = Path(os.environ["PUBLISHED_PINS"])
        cls.old = parse((root / "prior").read_bytes())
        cls.new = parse((root / "current").read_bytes())

    @staticmethod
    def policy():
        return (Path(os.environ["PUBLISHED_PINS"]) / "policy").read_text().strip()

    def test_both_sources_required(self):
        result = self.compare(self.old, self.new, self.policy)
        self.assertEqual(result["sources_advanced"], 2)
        self.assertEqual(result["refused_partial"], 2)
        self.assertGreaterEqual(result["added_publications"], 2)
        for meta in self.old, self.new:
            with self.assertRaisesRegex(ValueError, "pre-removal-checkpoint"):
                self.compare(meta, meta, self.policy)

    def test_lost_history(self):
        retained = {row[2] for row in self.new["checkpoint_pins"]}
        missing = next(row for row in self.old["receipts"] if row[0] not in retained)
        altered = deepcopy(self.new)
        altered["receipts"].remove(missing)
        with self.assertRaisesRegex(ValueError, "lost-publication"):
            self.compare(self.old, altered, self.policy)
        altered["receipts"].append(altered["receipts"][0])
        with self.assertRaisesRegex(ValueError, "duplicate-publication"):
            self.compare(self.old, altered, self.policy)

    def test_policy_guard(self):
        with self.assertRaisesRegex(ValueError, "different-policy"):
            self.compare(self.old, self.new, lambda: self.old["receipts"][0][0])


@unittest.skipUnless(os.getenv("PUBLISHED_PRIOR") and os.getenv("PUBLISHED_REVIEW"),
                     "requires two independent published inventories with changes")
class PublishedSuccessor(unittest.TestCase):
    @staticmethod
    def inventory(variable):
        root = Path(os.environ[variable])
        with (root / "package.z").open("rb") as f:
            package = parse(f.readline(65536))["package"]
            stream = catalog(f.read(), package["ref"]["observations"])
        anchor = parse((root / "sourceAnchor").read_bytes())
        if anchor != package["anchor"] or any(
                (root / tag).read_text().strip() != anchor["policy"] for tag in ("before", "after")):
            raise ValueError("unverified-review")
        meta = parse(stream.readline())
        published_files.check_heads(meta)
        direct = {(r[3], r[4]) for r in map(parse, stream) if r[7] is None}
        published_files.check_latest(meta, direct, anchor["head"])
        return anchor, meta, direct

    @classmethod
    def setUpClass(cls):
        cls.prior, cls.old, cls.before = cls.inventory("PUBLISHED_PRIOR")
        cls.latest, cls.new, cls.after = cls.inventory("PUBLISHED_REVIEW")

    def test_prior_commitments_cannot_replace_current(self):
        self.assertTrue(self.before < self.after and self.prior["policy"] == self.latest["policy"])
        for i, prior in enumerate(self.old["checkpoint_pins"]):
            if prior == self.new["checkpoint_pins"][i]:
                continue
            changed = deepcopy(self.new)
            changed["checkpoint_pins"][i] = prior
            # This was a valid publication, still part of the retained history.
            published_files.check_heads(changed)
            with self.assertRaisesRegex(ValueError, "stale-checkpoint"):
                published_files.check_latest(changed, self.after, self.latest["head"])
        with self.assertRaisesRegex(ValueError, "stale-publication"):
            published_files.check_latest(self.new, self.after, self.prior["head"])

    def test_mixed_commitments(self):
        for i, current in enumerate(self.new["checkpoint_pins"]):
            changed = deepcopy(self.new)
            changed["checkpoint_pins"][i][4] = self.new["checkpoint_pins"][1-i][4]
            with self.assertRaisesRegex(ValueError, "checkpoint-mismatch"):
                published_files.check_heads(changed)

    def test_individual_source_rollback(self):
        from hourly_readback import continuity
        before = published_files.active_heads(self.old)
        after = published_files.active_heads(self.new)
        continuity(before, after)
        continuity(after, after)
        changed = [source for source in before if before[source] != after[source]]
        self.assertTrue(changed)
        for source in changed:
            with self.assertRaisesRegex(ValueError, "source-rollback"):
                continuity(after, {**after, source: before[source]})
            with self.assertRaisesRegex(ValueError, "changed-sources"):
                continuity(after, {s: entry for s, entry in after.items() if s != source})

    def test_publication_cannot_double_as_idle(self):
        for head in self.new["checkpoint_pins"]:
            # Even a well-shaped entry cannot relabel a published receipt.
            with self.assertRaisesRegex(ValueError, "invalid-idle"):
                published_files.check_heads(dict(self.new, idle_pins=[[*head, head[4]]]))
        for malformed in ([], self.new["checkpoint_pins"]):
            with self.assertRaisesRegex(ValueError, "idle-shape"):
                published_files.check_heads(dict(self.new, idle_pins=malformed))
