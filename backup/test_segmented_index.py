"""Replay real version changes in private scratch on a disposable Linux writer."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from archive_index import indexed, segments
from latest_search import publish_latest
from local_capture import clone
from receive_search_receipt import require_populated_index


@unittest.skipUnless(os.getenv("ARCHIVE_REVIEW_CONFIG"), "needs a real local capture and Recoll")
class SegmentReplayTests(unittest.TestCase):
    def test_replacement_repack_retry_and_consolidation(self):
        config = json.loads(Path(os.environ["ARCHIVE_REVIEW_CONFIG"]).read_bytes())
        work = Path(config["work"]).resolve(strict=True)
        with tempfile.TemporaryDirectory() as scratch:
            trial = Path(scratch).resolve()
            conf = trial / "config"
            conf.mkdir()
            for name in ("recoll.conf", "backends", "mimeconf", "mimemap", "mimeview", "ptrans"):
                if (work / "config" / name).is_file():
                    shutil.copyfile(work / "config" / name, conf / name)
            self.assertNotRegex((conf / "recoll.conf").read_text(), r"(?im)^\s*(?:\[|(?:dbdir|cachedir)\s*=)")
            database = trial / "locations.db"
            clone(work / "locations.db", database)
            with closing(sqlite3.connect(database)) as db:
                groups = {}
                for rowid, path, pin, snapshot, member in db.execute("""
                        SELECT f.rowid,path,hash,snapshot,member FROM files f
                        JOIN publications USING(snapshot) JOIN attestations USING(snapshot)
                        WHERE proof='local' AND member LIKE '/capture/%/.codex/sessions/%.jsonl'
                        ORDER BY stamp,snapshot"""):
                    if (work / "mount" / snapshot / member.lstrip("/")).is_file():
                        groups.setdefault(path, {})[pin] = rowid
                pairs = [p for p, versions in groups.items() if len(versions) >= 2]
                self.assertGreaterEqual(len(pairs), 2, "Need two retained native streams with revisions")
                sizes = dict(db.execute("SELECT hash,bytes FROM files"))
                a, b = sorted(pairs, key=lambda p: sum(sizes[h] for h in groups[p]))[:2]
                a1, a2 = list(groups[a])[-2:]
                b1, b2 = list(groups[b])[-2:]
                # Replay a subset of the actual locator. Preserve receipt IDs,
                # member names, recorded times, hashes and source bytes.
                db.execute("DROP TABLE IF EXISTS search_segments")
                db.execute("DELETE FROM search_files")
                db.execute("ALTER TABLE files RENAME TO retained")
                db.execute("CREATE TABLE files AS SELECT * FROM retained WHERE 0")
                db.commit()

                def publish(changes, expected, segmented=None):
                    db.executemany("INSERT INTO files SELECT * FROM retained WHERE rowid=?",
                                   [(groups[path][pin],) for path, pin in changes.items()])
                    db.commit()
                    result = publish_latest(database, conf, work / "mount", segmented=segmented)
                    require_populated_index(trial)
                    hits = indexed(dict(op="collection-search", query="mime:*"), database, None, conf)
                    self.assertEqual(hits["total"], len(expected))
                    self.assertEqual({e["path"]: e["pin"] for e in hits["entries"]}, expected)
                    self.assertEqual({p.name for p in (conf / "segments").glob("*")}, set(segments(db)))
                    return result

                publish({a: a1}, {a: a1}, False)
                added = publish({a: a2, b: b1}, {a: a2, b: b1}, True)
                self.assertEqual((added["segments"], added["hidden_base_locations"]), (1, 1))
                result = publish({b: b2}, {a: a2, b: b2})
                self.assertEqual((result["segments"], result["repacked_locations"]), (2, 1))
                repeat = publish({}, {a: a2, b: b2})
                self.assertEqual((repeat["added_locations"], repeat["repacked_locations"]), (0, 0))
                folded = publish({}, {a: a2, b: b2}, False)
                self.assertEqual((folded["segments"], folded["purged_locations"]), (0, 1))
