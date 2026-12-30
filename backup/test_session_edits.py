"""Replay adjacent large BB revisions from a private library. Report only totals."""
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
import bb_blocks
import bb_history


def revisions(root):
    database = root / "work/locations.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""SELECT f.path, f.hash FROM files f JOIN publications p USING(snapshot)
            WHERE f.path LIKE '%/bb/%/events.json' AND EXISTS(
                SELECT 1 FROM attestations a WHERE a.snapshot=f.snapshot AND a.proof='local')
            ORDER BY p.stamp DESC, f.path, f.snapshot DESC""").fetchall()
    latest = {}
    for path, pin in rows:
        previous = latest.get(path)
        obj = root / "library/objects" / pin
        if obj.parent != root / "library/objects" or obj.resolve(strict=True) != obj:
            raise ValueError("Unexpected event location")
        if previous and previous != obj and min(obj.stat().st_size, previous.stat().st_size) >= bb_blocks.MIN_FILE:
            yield bb_history.identifier(path.split("/")[-2]), obj, previous
        latest[path] = obj


@unittest.skipUnless(os.environ.get("SESSION_EDIT_REVIEW"), "requires a private library with live BB revisions")
class TimelineEdits(unittest.TestCase):
    def test_event_edits(self):
        root = Path(os.environ["SESSION_EDIT_REVIEW"]).resolve(strict=True)
        volume = os.environ.get("SESSION_EDIT_BTRFS")
        totals = Counter()
        for owner, base, current in revisions(root):
            if totals["pairs"] == 10:
                break
            name = owner + "/events.json"

            def member(obj):
                return dict(files=[dict(path=name, bytes=obj.stat().st_size, sha256=obj.name)],
                            member_pins={owner: {"events.json": obj.name}}, event_pins={owner: obj.name})

            with tempfile.TemporaryDirectory(dir=volume) as tmp:
                scratch = Path(tmp).resolve()
                dest = scratch / "receipt/sessions"
                (dest / owner).mkdir(parents=True)
                events = dest / name
                prior, expected = member(base), member(current)
                if volume:
                    objects = scratch / "objects"
                    objects.mkdir()
                    base = Path(shutil.copyfile(base, objects / base.name))
                    base.chmod(0o440)
                shutil.copyfile(base, events)
                prior["event_blocks"] = bb_blocks.checkpoint(dest, prior, {})
                offers = bb_history.prefix_offer(prior, base.parent)
                prior.update(accept_prefix=offers, accept_event_blocks=True)
                shutil.copyfile(current, events)
                manifest = dest / "manifest.json"
                manifest.write_text(json.dumps(expected))
                bb_history.send_suffixes(dest, prior)
                sent = events.stat().st_size
                data = json.loads(manifest.read_bytes())
                if data.get("bb_splices"):
                    totals["edits"] += 1
                    invalid = json.loads(manifest.read_bytes())
                    invalid["bb_splices"][owner] *= 2
                    with self.assertRaises(ValueError):
                        bb_blocks.restore(dest, invalid, prior, base.parent, offers, 0)
                    wrong = json.loads(manifest.read_bytes())
                    wrong["member_pins"][owner]["events.json"] = base.name
                    with self.assertRaisesRegex(ValueError, "range result"):
                        bb_blocks.restore(dest, wrong, prior, base.parent, offers, 0)
                reused = bb_blocks.restore(dest, data, prior, base.parent, offers, 0)
                prefix = bb_history.restore_suffixes(dest, data, prior, base.parent, offers, 0)
                with events.open("rb") as result:
                    self.assertTrue(hashlib.file_digest(result, "sha256").hexdigest() == current.name)
                self.assertTrue(data == expected)
                self.assertEqual(sent + reused + prefix, current.stat().st_size)
                if volume:
                    import local_archive
                    obj = local_archive.import_member(objects, scratch, "receipt", "/sessions/" + name,
                                                      current.name, {})
                    self.assertFalse(base.samefile(obj) or events.samefile(obj))
                    events.unlink()
                    for file in (base, obj):
                        with file.open("rb") as stream:
                            os.fsync(stream.fileno())
                            self.assertTrue(hashlib.file_digest(stream, "sha256").hexdigest() == file.name)
                    result = subprocess.check_output(["btrfs", "filesystem", "du", "--raw", "-s", obj])
                    size, exclusive = map(int, result.splitlines()[-1].split()[:2])
                    totals.update(extent_bytes=size, exclusive_bytes=exclusive)
                totals.update(pairs=1, full=current.stat().st_size, payload=sent, ranges=reused,
                              prefixes=prefix, hints=len(json.dumps(prior["event_blocks"])),
                              instructions=manifest.stat().st_size - len(json.dumps(expected)))
        self.assertEqual(totals["pairs"], 10)
        self.assertGreater(totals["edits"], 0)
        self.assertGreater(totals["ranges"], totals["hints"] + totals["instructions"])
        if volume:
            self.assertLess(totals["exclusive_bytes"], totals["extent_bytes"])
        print("BB revision replay", json.dumps(totals, sort_keys=True))
