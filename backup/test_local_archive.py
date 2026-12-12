"""Qualification against a real published archive. Run with a read-only account."""
from collections import Counter
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import unittest

from browse import BrowseError
from local_archive import file_under, serve
from prompt_history import location


@unittest.skipUnless(os.getenv("ARCHIVE_REVIEW_ROOT"), "needs a published review generation")
class PublishedArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["ARCHIVE_REVIEW_ROOT"]).resolve(strict=True)
        cls.live = (cls.root / "current").resolve(strict=True)
        with (cls.live / "manifest.jsonl").open() as src:
            cls.rows = [json.loads(line) for line in src]
        cls.versions = {(row["path"], row["hash"]): row for row in cls.rows}

    def test_all_links_digests_and_reader_permissions(self):
        latest = {}
        for row in self.rows:
            path = row["path"]
            rank = (row["stamp"], row["snapshot"])
            if path not in latest or latest[path][0] < rank:
                latest[path] = rank, row["hash"]
        objects = {}
        for (path, pin), row in self.versions.items():
            folder = (self.live / "agent-sessions" if latest[path][1] == pin
                      else self.live / "history" / pin)
            member = file_under(folder, path)
            self.assertFalse(os.access(member, os.W_OK))
            self.assertEqual(member.stat().st_size, row["bytes"])
            if pin in objects:
                self.assertTrue(member.samefile(objects[pin]))
            objects[pin] = member
        for row in self.rows:
            if projection := location(row["member"]):
                pin = projection["source_pin"]
                objects[pin] = file_under(self.live / "sources" / pin, "/history.jsonl")
        self.assertTrue(objects)
        for i, (pin, member) in enumerate(objects.items(), 1):
            with member.open("rb") as stream:
                self.assertEqual(hashlib.file_digest(stream, "sha256").hexdigest(), pin)
            if i % 500 == 0 or i == len(objects):
                print(f"Read and verified {i}/{len(objects)} objects", flush=True)
        for path, dirs, files in os.walk(self.live):
            self.assertFalse(os.access(path, os.W_OK))
            for name in dirs + files:
                self.assertFalse((Path(path) / name).is_symlink())
        self.assertEqual(sum(1 for p in (self.live / "agent-sessions").rglob("*") if p.is_file()),
                         len(latest))

    def test_retained_revisions_and_previews(self):
        counts = Counter(path for path, _ in self.versions)
        paths = [path for path, n in counts.items() if n > 1]
        if not paths:
            self.skipTest("No retained rewrites in this publication")
        largest = Counter()
        for row in self.rows:
            largest[row["path"]] = max(largest[row["path"]], row["bytes"])
        path = min(paths, key=largest.get)
        for (name, pin), row in self.versions.items():
            if name == path:
                data = BytesIO()
                serve(self.root, dict(op="collection-read", path=name, pin=pin), data)
                self.assertEqual(hashlib.sha256(data.getbuffer()).hexdigest(), pin)
                page = BytesIO()
                serve(self.root, dict(op="collection-preview", path=name, pin=pin), page)
                self.assertEqual(json.loads(page.getvalue())["bytes"], row["bytes"])

    def test_text_preview_matches_original(self):
        from browse import TEXT_LIMIT
        for large in (False, True):
            path = next(p for p in self.live.joinpath("agent-sessions").rglob("*.md")
                        if (TEXT_LIMIT < p.stat().st_size < 3 * TEXT_LIMIT if large
                            else 0 < p.stat().st_size < TEXT_LIMIT))
            data = path.read_bytes()
            name = "/" + str(path.relative_to(self.live / "agent-sessions"))
            digest = hashlib.sha256(data).hexdigest()
            pages = []
            for i in range((len(data) + TEXT_LIMIT - 1) // TEXT_LIMIT):
                out = BytesIO()
                serve(self.root, dict(op="collection-preview", path=name, pin=digest, chunk=i), out)
                page = json.loads(out.getvalue())
                self.assertEqual(page["kind"], "text")
                self.assertEqual(page["more"], (i + 1) * TEXT_LIMIT < len(data))
                pages.append(page["text"])
            self.assertEqual("".join(pages).encode(), data)

    def test_bad_bindings_do_not_release_data(self):
        path, pin = min(self.versions, key=lambda k: self.versions[k]["bytes"])
        other = next(p for _, p in self.versions if (path, p) not in self.versions)
        for name, digest in [(path, other), (path, ""), (path + "/..", pin), ("/", pin)]:
            for op in ("collection-read", "collection-preview"):
                if not digest and op == "collection-preview":
                    continue  # Browsing without a pin is supported.
                data = BytesIO()
                with self.assertRaises((BrowseError, OSError)):
                    serve(self.root, dict(op=op, path=name, pin=digest), data)
                self.assertEqual(data.getvalue(), b"")

    def tearDown(self):
        self.assertEqual(self.live, (self.root / "current").resolve(strict=True))
