import io
import unittest

from unittest.mock import patch

from browse import BrowseError, TEXT_LIMIT, browse, preview


class RepositoryUnlock(unittest.TestCase):
    def test_standalone_reader_projects_exact_prompt_bytes(self):
        import hashlib
        import json
        import subprocess
        import sys
        from pathlib import Path

        reader = Path(__file__).with_name("browse.py")
        script = """
import io, json, runpy, sys
reader = runpy.run_path(sys.argv[1])
data, identity, original, pin = json.load(sys.stdin)
result = io.BytesIO()
reader['project'](io.BytesIO(data.encode()), result, identity, original, pin)
sys.stdout.buffer.write(result.getvalue())
"""
        identity = "12345678-1234-1234-1234-123456789abc"
        first = json.dumps({"display": "first", "sessionId": identity}) + "\n"
        raw = first + '{"display":"unrelated"}\n'
        pin = lambda text: hashlib.sha256(text.encode()).hexdigest()
        result = subprocess.check_output([sys.executable, "-I", "-c", script, str(reader.resolve())],
                                         input=json.dumps([raw, identity, pin(raw), pin(first)]).encode())
        self.assertEqual(result, first.encode())

    def test_reads_use_the_configured_repository_credential(self):
        repo = {"id": "repo", "password": "controller-only"}
        config = {"repos": [repo], "plans": []}
        for extra in ({}, {"repositoryPassword": "obsolete-client-input"}):
            with self.subTest(extra=extra), patch("browse.versions", return_value=[]) as versions:
                result = browse({"op": "versions", "repo": "repo", "plan": "plan", **extra}, config)
                versions.assert_called_once_with(repo, config, "plan")
                self.assertEqual(result, {"entries": [], "total": 0})

    def test_plan_catalog_contains_only_public_fields(self):
        config = {"repos": [{"id": "repo", "password": "controller-only"}], "plans": []}
        row, = browse({"op": "roots"}, config)["entries"]
        self.assertEqual(set(row), {"name", "repo", "plan", "kind"})


class TextPages(unittest.TestCase):
    def test_unicode_character_split_at_each_possible_byte(self):
        for lead_bytes in range(5):
            with self.subTest(lead_bytes=lead_bytes):
                data = b'a' * (TEXT_LIMIT - lead_bytes) + '🎶é𐍈'.encode()
                first, second = [preview(io.BytesIO(data), len(data), i) for i in (0, 1)]
                self.assertTrue(first['more'])
                self.assertFalse(second['more'])
                self.assertEqual(first['text'] + second['text'], data.decode())

    def test_empty_file_and_out_of_range_page(self):
        self.assertEqual(preview(io.BytesIO(), 0)['text'], '')
        with self.assertRaises(BrowseError):
            preview(io.BytesIO(b'abc'), 3, 1)


if __name__ == '__main__':
    unittest.main()


class ReadableCollection(unittest.TestCase):
    def test_revision_search_preview_and_containment(self):
        from pathlib import Path
        import tempfile
        from browse import collection

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "agent-sessions"
            version = root / "session/versions/old/messages.md"
            version.parent.mkdir(parents=True)
            version.write_text("previous turn")
            outside = base / "secret"
            outside.write_text("previous turn outside archive")
            (root / "escape").symlink_to(outside)
            result = collection({"op": "collection-search", "path": "/", "query": "PREVIOUS turn"}, root)
            self.assertEqual([r["path"] for r in result["entries"]], ["/session/versions/old/messages.md"])
            self.assertEqual(collection({"op": "collection-preview", "path": result["entries"][0]["path"]}, root)["text"], "previous turn")
            for path in ("/../secret", "/escape"):
                with self.assertRaises(BrowseError):
                    collection({"op": "collection-preview", "path": path}, root)
