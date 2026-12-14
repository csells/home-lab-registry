"""Integrity and interruption boundaries for the Drive-backed library."""
import fcntl
import hashlib
import io
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest

from local_archive import retire_generations
from receive_search_receipt import local_library
from restore_drive import batches, checkpoint, ingest


class DriveRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.library = self.root / "library"
        self.library.mkdir()
        self.files = [Path(__file__), Path(__file__).with_name("restore_drive.py")]
        self.pins = [hashlib.sha256(p.read_bytes()).hexdigest() for p in self.files]

    def packed(self, path, name):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            archive.add(path, arcname=name)
        stream.seek(0)
        return stream

    def test_only_verified_bytes_can_appear_in_objects(self):
        source = self.files[0]
        for name in (self.pins[1], "../" + self.pins[0], "locations.db"):
            with self.assertRaises(ValueError):
                ingest(self.root, self.packed(source, name))
            self.assertFalse(list((self.library / "objects").iterdir()))
        self.assertEqual(ingest(self.root, self.packed(source, self.pins[0])), 1)
        file = self.library / "objects" / self.pins[0]
        self.assertEqual(file.read_bytes(), source.read_bytes())
        self.assertEqual(file.stat().st_mode & 0o777, 0o440)

    @unittest.skipUnless(shutil.which("findmnt"), "Linux filesystem identity check")
    def test_receiver_rejects_missing_or_wrong_volume(self):
        work = self.root / "work"
        (work / "config").mkdir(parents=True)
        cfg = dict(work=str(work), library=str(self.library))
        with self.assertRaisesRegex(ValueError, "not mounted"):
            local_library(dict(cfg, separate_index=True))
        for key in ("work_uuid", "index_uuid"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "filesystem"):
                local_library(dict(cfg, **{key: "not-the-expected-volume"}))

    def test_reject_unverified_and_escaping_checkpoints_before_publication(self):
        for name in ("locations.db", "../other", "config/../../other"):
            with self.assertRaises(ValueError):
                checkpoint(self.packed(self.files[0], name), self.root, sha256=self.pins[0])
            self.assertFalse((self.root / "work").exists())
            self.assertFalse((self.root / "other").exists())

    def test_restores_do_not_cross_snapshot_or_scratch_boundaries(self):
        rows = [(self.pins[0], str(p.resolve()), h, p.stat().st_size)
                for p, h in zip(self.files, self.pins, strict=True)]
        total = sum(r[3] for r in rows)
        self.assertEqual(list(batches(rows, total)), [rows])
        self.assertEqual(list(batches(rows, total - 1)), [[rows[0]], [rows[1]]])
        changed = (self.pins[1], *rows[1][1:])
        self.assertEqual(list(batches([rows[0], changed], total)), [[rows[0]], [changed]])
        for path in ("/[id]", "/multi\nline", "/query?", "/wild*"):
            row = (rows[0][0], path, *rows[0][2:])
            self.assertEqual(list(batches([row, rows[1]], total)), [[row], [rows[1]]])

    def test_pinned_reader_prevents_retirement(self):
        current, previous, other = (self.library / ("generation-" + p) for p in ("new", "old", "other"))
        for generation in (current, previous, other):
            generation.mkdir()
            (generation / "manifest.jsonl").touch()
        for generation in (current, previous):
            (generation / ".drive-managed").touch()
        (self.library / "current").symlink_to(current.name)
        fd = os.open(self.library, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            retire_generations(self.library)
            self.assertTrue(previous.is_dir())
        finally:
            os.close(fd)
        retire_generations(self.library)
        self.assertFalse(previous.exists())
        self.assertTrue(current.exists() and other.exists())
