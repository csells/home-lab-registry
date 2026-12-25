import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import searchable_text
from searchable_text import pages, texts


class SearchableTextTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def file(self, name, content):
        path = self.root / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return str(path)

    def lines(self, *rows):
        return self.file("s.jsonl", "".join(json.dumps(r) + "\n" for r in rows))

    def test_every_name_and_value_is_kept_except_encoded_data(self):
        image = "iVBORw0KGgo" + "A1b2C3d4" * 400
        path_value = "/srv/" + "Some-Long_folder/name" * 20
        out = "\n".join(texts(self.lines(
            {"type": "response_item", "timestamp": "2026-12-25T01:02:03Z", "exit_code": 137, "ok": False,
             "payload": {"role": "user", "id": "thr_a1b2c3d4e5", "sha": "ab12" * 16, "content": [{"text": "yes"}]}},
            {"payload": {"output": f"exit 0 \u00e9t\u00e9\nsaved {image} to disk", "signature": "def lease(host, days)"}},
            {"payload": {"image_url": "data:image/png;base64," + image, "encrypted_content": image, "file": path_value}},
            {"arguments": json.dumps({"cmd": "rg allocator /srv/lab", "limit": 25})},
            {"output": r"first\nsecond C:\new"})))
        for kept in ("type response_item", "2026-12-25T01:02:03Z", "exit_code 137", "ok false", "role user",
                     "id thr_a1b2c3d4e5", "ab12" * 16, "text yes", "exit 0 \u00e9t\u00e9\nsaved", "to disk",
                     "def lease(host, days)", "encrypted_content", path_value, "cmd rg allocator /srv/lab",
                     "limit 25", "first second", r"C:\new"):
            self.assertTrue(kept in out, kept)
        for dropped in ("iVBOR", "A1b2"):
            self.assertFalse(dropped in out, dropped)
        self.assertEqual(list(texts(self.file("image", b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR words"))), [])

    def test_a_replay_is_indexed_once_but_unseen_history_is_kept(self):
        first, inherited = "The pool ran out of space during the build", "Only the parent session recorded this"
        out = list(texts(self.lines(
            {"payload": {"content": first}},
            {"type": "compacted", "payload": {"replacement_history": [{"content": first}, {"content": inherited}]}})))
        self.assertEqual(out.count(first), 1)
        self.assertEqual(out.count(inherited), 1)

    def test_arrays_decode_across_every_window_boundary(self):
        rows = [{"text": f"row {n} \u6f22 ]" + "x " * n, "n": n * 1.5} for n in range(40)] + [12345, "tail words"]
        path = self.file("events.json", json.dumps(rows, indent=1, ensure_ascii=False))
        for window in (1, 7, 64, 1 << 20):
            with mock.patch.object(searchable_text, "WINDOW", window):
                self.assertEqual(list(searchable_text.records(path)), rows)
        self.assertEqual(list(searchable_text.records(self.file("e.json", "[]"))), [])

    def test_unknown_or_torn_content_stays_searchable(self):
        for name, data in (("a.jsonl", '{"text":"good words"}\n{"text":"torn wor'), ("b.json", '[{"text":"good words"}, {"torn wor'),
                           ("c.json", "good words, torn wor"), ("d.md", "good words\ntorn wor"),
                           ("e.jsonl", b'\xff\xfe good words torn wor')):
            with self.subTest(name=name):
                out = "\n".join(texts(self.file(name, data)))
                self.assertIn("good words", out)
                self.assertIn("torn wor", out)

    def test_pages_split_between_words_and_lose_nothing(self):
        words = [f"word{n}" for n in range(500)]
        path = self.lines({"text": " ".join(words)}, {"text": "short"}, {"text": "z" * 90})
        with mock.patch.object(searchable_text, "PAGE", 100):
            found = list(pages(path))
        self.assertGreater(len(found), 5)
        self.assertEqual(" ".join(found).split(), ["text", *words, "text", "short", "z" * 90])
        self.assertEqual(list(pages(self.file("empty.jsonl", ""))), [""])


if __name__ == "__main__":
    unittest.main()
