"""Run privately in the guarded cold reader, with the original digest projection."""
from hashlib import sha256
import unittest

import qualify_gap_recovery as audit
from hourly_recovery import canonical


def controls(db, proof, guard):
    """Keep negative controls in memory. Never edit a recovery image or proof."""
    class Rejection(unittest.TestCase):
        def test_smaller_scope_with_valid_individual_digests(self):
            reduced = proof["gaps"].copy()
            reduced.popitem()
            with self.assertRaisesRegex(ValueError, "different-comparison"):
                audit.unpack(canonical(dict(proof, gaps=reduced)), sha256(canonical(proof)).hexdigest())

        def test_substituted_policy(self):
            with self.assertRaisesRegex(ValueError, "different-policy"):
                audit.compare(db, dict(proof, policy=next(iter(proof["gaps"]))), guard)

        def test_swapped_publication_commitments(self):
            altered = proof["publications"].copy()
            a, b = sorted(altered)[:2]
            altered[a], altered[b] = altered[b], altered[a]
            with self.assertRaisesRegex(ValueError, "changed-mapping"):
                audit.compare(db, dict(proof, publications=altered), guard)

        def test_other_objects_cannot_substitute(self):
            lengths = proof["gaps"].copy()
            other = next((h, n) for h, n in db.execute("SELECT pin,bytes FROM objects") if h not in lengths)
            lengths.popitem()
            lengths[other[0]] = other[1]
            with self.assertRaisesRegex(ValueError, "changed-mapping"):
                audit.compare(db, dict(proof, gaps=lengths), guard)

        def test_swapped_lengths(self):
            lengths = proof["gaps"].copy()
            a = next(iter(lengths))
            b = next(k for k in lengths if lengths[k] != lengths[a])
            lengths[a], lengths[b] = lengths[b], lengths[a]
            with self.assertRaisesRegex(ValueError, "missing-object"):
                audit.compare(db, dict(proof, gaps=lengths), guard)

        def test_repeated_observation_still_needs_a_mapping(self):
            groups = {}
            for sid, member, path, checksum in db.execute("SELECT snapshot,member,path,hash FROM files"):
                if sid in proof["publications"] and checksum in proof["gaps"]:
                    rows = groups.setdefault(checksum, [])
                    rows.append((sid, member, path))
                    if len(rows) == 2:
                        self.assertNotEqual(audit.commitments({checksum: rows}),
                                            audit.commitments({checksum: rows[:1]}))
                        return
            self.fail("No shared object available")

    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromTestCase(Rejection).run(result)
    guard()
    return dict(controls=result.testsRun, failures=len(result.failures), errors=len(result.errors),
                skipped=len(result.skipped))
