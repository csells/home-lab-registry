"""Exercise a real receiver subset on a disposable Linux guest, in a private copy."""
from contextlib import closing
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from archive_index import register
from browse import BrowseError
from latest_search import recoll_files
from local_archive import publish, serve
from prompt_history import location
from receive_search_receipt import clone
from thread_purge import pending, purge, require_idle


@unittest.skipUnless(os.getenv("PURGE_REVIEW_ROOT") and os.getenv("PURGE_REVIEW_SESSIONS"),
                     "needs an offline review subset and the sessions of a BB thread with a retained mirror")
class PurgeTests(unittest.TestCase):
    def test_retry_and_replay(self):
        root = Path(os.environ["PURGE_REVIEW_ROOT"]).resolve(strict=True)
        sessions = os.environ["PURGE_REVIEW_SESSIONS"].split()
        thread = sessions[0].removeprefix("bb:")
        listed = dict(root=sessions[0], sessions=sessions)
        with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
            work = Path(tmp) / "work"
            library = Path(tmp) / "library"
            work.mkdir()
            (work / "locations.lock").touch()
            (work / "mount").mkdir()
            shutil.copytree(root / "work/config", work / "config")
            shutil.copyfile(root / "work/drive-index.json", work / "drive-index.json")
            clone(root / "work/locations.db", work / "locations.db")
            shutil.copytree(root / "library/objects", library / "objects")
            publish(library, work / "locations.db", work / "mount", managed=True)
            config = dict(work=str(work), library=str(library))
            before = list(map(json.loads, (library / "current/manifest.jsonl").read_text().splitlines()))
            preview = purge(config, listed)
            self.assertEqual(preview["state"], "preview")
            self.assertGreater(len(preview["providers"]), 1)
            digest = preview["digest"]
            with self.assertRaises(ValueError):
                purge(config, dict(listed, apply=hashlib.sha256(digest.encode()).hexdigest()))
            self.assertFalse(pending(work).exists())
            config["minimum_free_bytes"] = shutil.disk_usage(work).total + 1
            with self.assertRaisesRegex(ValueError, "consolidation"):
                purge(config, dict(listed, apply=digest))
            with self.assertRaises(ValueError):
                require_idle(work)
            self.assertEqual(purge(config, listed)["state"], "pending")
            del config["minimum_free_bytes"]
            self.assertEqual(purge(config, dict(listed, apply=digest))["state"], "purged")
            self.assertEqual(purge(config, dict(listed, apply=digest))["state"], "already_purged")
            require_idle(work)
            after = list(map(json.loads, (library / "current/manifest.jsonl").read_text().splitlines()))
            self.assertEqual(len(before) - len(after), preview["observations"])
            self.assertTrue(after)
            for row in before:
                output = BytesIO()
                request = dict(op="collection-read", path=row["path"], pin=row["hash"])
                if row in after:
                    self.assertNotIn(thread, Path(row["path"]).parts)
                    serve(library, request, output)
                    self.assertEqual(hashlib.sha256(output.getvalue()).hexdigest(), row["hash"])
                else:
                    with self.assertRaises((BrowseError, FileNotFoundError)):
                        serve(library, request, output)
                    base = work / "mount" / row["snapshot"]
                    member = base / row["member"].lstrip("/")
                    member.parent.mkdir(parents=True, exist_ok=True)
                    os.link(root / "library/objects" / row["hash"], member)
                    register(work / "locations.db", row["snapshot"], row["manifest_sha256"],
                             row["stamp"], [(row["path"], row["member"], row["hash"])], base,
                             proof="capture")
            with closing(sqlite3.connect(work / "locations.db")) as db:
                self.assertCountEqual(db.execute("SELECT path,hash FROM files"),
                                      [(r["path"], r["hash"]) for r in after])
                self.assertEqual(recoll_files(work / "config"),
                                 {r[0] for r in db.execute("SELECT local FROM search_files")})
            self.assertEqual({p.name for p in (library / "objects").glob("?" * 64)},
                             {r["hash"] for r in after} | {
                                 found["source_pin"] for r in after if (found := location(r["member"]))})


@unittest.skipUnless(os.getenv("PURGE_REVIEW_CAPTURE") and os.getenv("PURGE_REVIEW_POLICY")
                     and shutil.which("restic"), "needs a real mixed raw capture and purge policy")
class EncryptedCaptureTests(unittest.TestCase):
    def test_replacement_is_recoverable_and_retry_reuses_it(self):
        from exporters.purge_filter import OTHER, TARGET
        from purge_history import inspect, inventory, replace_capture, run
        from restore_drive import replacement_ids

        capture = Path(os.environ["PURGE_REVIEW_CAPTURE"]).resolve(strict=True)
        tokens = set(json.loads(Path(os.environ["PURGE_REVIEW_POLICY"]).read_bytes()))
        with tempfile.TemporaryDirectory(dir=capture.parent) as directory:
            scratch = Path(directory)
            password = scratch / "password"
            password.write_text(os.urandom(32).hex())
            command = ["restic", "--repo", str(scratch / "repository"), "--password-file", str(password)]
            run(command, "init")
            run(command, "backup", str(capture))
            original, = inventory(command).values()
            old_id = original["id"]
            self.assertEqual(inspect(command, old_id, capture, tokens, scratch, {}), TARGET)
            new_id = replace_capture(command, original, capture, tokens, scratch, inventory(command))
            self.assertEqual(new_id, replace_capture(command, original, capture, tokens, scratch, inventory(command)))
            self.assertEqual(inspect(command, new_id, capture, tokens, scratch, {}), OTHER)
            run(command, "forget", old_id)
            run(command, "prune", "--max-unused", "0")
            run(command, "check", "--read-data")
            remaining = inventory(command)
            self.assertEqual(set(remaining), {new_id})
            self.assertEqual(replacement_ids(remaining.values()), {old_id: new_id})
