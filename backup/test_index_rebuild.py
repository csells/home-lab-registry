"""Exercise segment updates and a rebuild with the real Recoll and Xapian tools."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock

from archive_index import FOLDED, indexed, register
import index_maintenance
from latest_search import edit_index, publish_latest, recoll_files

SOURCE = Path(__file__).parent / "recoll"


@unittest.skipUnless(sys.platform == "linux" and shutil.which("recollindex") and shutil.which("xapian-compact"),
                     "needs Recoll and Xapian tools on Linux")
class IndexRebuildTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name).resolve()
        self.conf, self.mount = self.work / "config", self.work / "mount"
        self.objects = self.work / "objects"
        for path in (self.conf, self.mount, self.objects):
            path.mkdir()
        (self.conf / "recoll.conf").write_text(
            (SOURCE / "recoll.conf").read_text().replace("${ARCHIVE_SNAPSHOT_MOUNT}", str(self.mount)))
        for name in ("mimemap", "mimeconf"):
            shutil.copyfile(SOURCE / name, self.conf / name)
        self.database = self.work / "locations.db"

    def receive(self, day, **sessions):
        sid = hashlib.sha256(str(day).encode()).hexdigest()
        rows = []
        for name, records in sessions.items():
            data = "".join(json.dumps(r) + "\n" for r in records).encode()
            pin = hashlib.sha256(data).hexdigest()
            (self.objects / pin).write_bytes(data)
            member = self.mount / sid / f"{name}.jsonl"
            member.parent.mkdir(exist_ok=True)
            member.write_bytes(data)
            rows.append((f"/mac/codex/2026-12-01/{name}/current/rollout.jsonl", f"/{name}.jsonl", pin))
        register(self.database, sid, sid, f"2026-12-{day:02}T00:00:00Z", rows, self.mount / sid)
        return sid

    def publish(self, **options):
        return publish_latest(self.database, self.conf, self.mount, objects=self.objects, **options)

    def hits(self, query):
        found = indexed(dict(op="collection-search", query=query), self.database, None, self.conf)
        return sorted(e["path"].split("/")[4] for e in found["entries"])

    def populate(self):
        blob = {"payload": {"image_url": "data:image/png;base64," + "Ab1/" * 5000}}
        a, b = [{"text": "alpha pelican"}, blob], [{"text": "beta heron"}]
        sid = self.receive(1, a=a, b=b)
        self.publish(segmented=False)
        self.receive(2, b=b + [{"text": "gamma flamingo"}], c=[{"text": "delta \"osprey nest\"", "sha256": "0123456789abcdef" * 4}])
        self.assertEqual(self.publish(segmented=True)["hidden_base_locations"], 1)
        # The receiver removes each transfer after publishing. Objects remain.
        shutil.rmtree(self.mount / sid)

    def check(self):
        self.assertEqual(self.hits("mime:*"), ["a", "b", "c"])
        self.assertEqual(self.hits("pelican"), ["a"])
        self.assertEqual(self.hits('"gamma flamingo"'), ["b"])
        self.assertEqual(self.hits('"osprey nest"'), ["c"])

    def test_rebuild_replaces_every_posting_and_later_updates_continue(self):
        self.populate()
        self.check()
        counts = self.publish(segmented=True, rebuild=True)
        self.assertEqual((counts["segments"], counts["added_locations"]), (1, 3))
        self.check()
        result = index_maintenance.maintain(self.work, counts, 0)
        self.assertEqual((result["state"], result["merged_segments"]), ("completed", 1))
        self.assertLess(result["input_bytes"], counts["addition"]["index_bytes"] * 2)
        self.check()
        self.assertEqual(self.hits("0123456789abcdef" * 4), ["c"])
        self.assertEqual(self.publish()["added_locations"], 0)
        self.receive(3, a=[{"text": "alpha pelican"}, {"text": "epsilon egret"}])
        counts = self.publish(segmented=True)
        self.assertEqual((counts["added_locations"], counts["hidden_base_locations"]), (1, 1))
        self.assertEqual(self.hits("egret"), ["a"])
        self.check()
        again = self.publish(segmented=True, rebuild=True)
        self.assertEqual(again["added_locations"], 3)
        self.check()

    def test_killed_rebuild_keeps_the_old_view_or_finishes_the_new_one(self):
        self.populate()
        for point, survives in ((edit_index, False), (index_maintenance.finish_fold, True)):
            with self.subTest(point=point.__name__):
                pid = os.fork()
                if not pid:
                    def stop(frame, event, arg):
                        if event == "call" and frame.f_code is point.__code__:
                            os._exit(77)
                    sys.settrace(stop)
                    try:
                        index_maintenance.maintain(self.work, self.publish(segmented=True, rebuild=True), 0)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 77)
                self.assertEqual((self.conf / "xapiandb" / FOLDED).exists(), survives)
                self.check()
        index_maintenance.cleanup(self.conf)
        self.publish(segmented=True)
        self.check()
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(recoll_files(self.conf), {r[0] for r in db.execute("SELECT local FROM search_files")})
        self.assertFalse(list((self.conf / "segments").iterdir()))

    def test_a_file_without_its_text_never_publishes(self):
        self.populate()
        self.receive(3, d=[{"text": "zeta kestrel"}])
        with unittest.mock.patch("searchable_text.configure", lambda scratch, settings: (
                (scratch / "mimeconf").write_text("[index]\ntext/plain = exec /bin/false\n"),
                (scratch / "recoll.conf").write_bytes(settings))):
            with self.assertRaisesRegex(ValueError, "without its text|Incomplete"):
                self.publish(segmented=True)
        self.check()
        self.publish(segmented=True)
        self.assertEqual(self.hits("kestrel"), ["d"])


if __name__ == "__main__":
    unittest.main()
