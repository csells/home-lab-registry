"""Erase one thread's provider files, and never claim more than was checked."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import archive_operator
from exporters.purge_filter import fingerprint, session_token
import purge_sources

T, U, INNER = (f"{n * 8}-0000-4000-8000-000000000000" for n in "123")
THREAD = "thr_target"
BRIDGE = ".bb/plugins/provider-pi/bridge-data/sessions/"
RULES = dict(file_globs=[BRIDGE + "*.jsonl", ".claude/projects/**/*.jsonl", ".claude/history.jsonl", "notes/*.jsonl"])


def line(**row):
    return json.dumps(row) + "\n"


class SourceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.scope = dict(tokens=[session_token("bb", THREAD), session_token("pi", T), session_token("pi", INNER),
                                  session_token("claude-code", T)], attachments=[fingerprint("attachment", hashlib.sha256(b"asset").hexdigest())])

    def write(self, name, text="x"):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def files(self):
        return {p.relative_to(self.home).as_posix() for p in self.home.rglob("*") if p.is_file()}

    def purge(self, apply=None):
        return purge_sources.purge(self.home, RULES, self.scope, apply)

    def test_erases_the_thread_and_nothing_else(self):
        pi = line(type="session", version=3, cwd="/", id=INNER)
        gone = {self.write(name, text).relative_to(self.home).as_posix() for name, text in {
            BRIDGE + f"pi_{T}.jsonl": pi, "notes/moved.jsonl": pi,
            f".claude/projects/p/{T}.jsonl": line(type="user", sessionId=T),
            f".claude/projects/p/{T}/subagents/agent-1.jsonl": line(type="user", sessionId=T),
            f".claude/file-history/{T}/one": "x"}.items()}
        kept = {
            BRIDGE + f"pi_{U}.jsonl": line(type="session", version=3, cwd="/", id=U),
            f".claude/projects/p/{U}.jsonl": line(type="user", sessionId=U, text=f"quotes {T} and {THREAD}"),
            f".claude/file-history/{U}/one": "x", f".claude/plans/about-{T}-work.md": "a name that only mentions it"}
        for name, text in kept.items():
            self.write(name, text)
        history = [line(display="a", sessionId=T), line(display="b " + T, sessionId=U), "damaged\n"]
        self.write(".claude/history.jsonl", "".join(history))
        before = self.files()
        preview = self.purge()
        self.assertEqual((preview["state"], self.files()), ("preview", before))
        with self.assertRaises(ValueError):
            self.purge("0" * 64)
        self.assertEqual(self.files(), before)
        result = self.purge(preview["digest"])
        self.assertEqual((result["state"], result["erase"], result["blocked"]), ("erased", {}, []))
        self.assertEqual(before - self.files(), gone)
        self.assertEqual({n: (self.home / n).read_text() for n in kept}, kept)
        self.assertEqual((self.home / ".claude/history.jsonl").read_text(), "".join(history[1:]))
        self.assertEqual(self.purge()["state"], "erased")

    def test_a_changed_file_is_not_deleted(self):
        path = self.write(BRIDGE + f"pi_{T}.jsonl", line(type="session", version=3, cwd="/", id=INNER))
        found = purge_sources.survey(self.home, RULES, self.scope)
        path.write_text(path.read_text() + "more")
        with self.assertRaisesRegex(ValueError, "changed"):
            purge_sources.erase(self.home, found)
        self.assertTrue(path.exists())

    def test_reports_what_only_bb_or_a_person_can_settle(self):
        self.write(f".bb/thread-storage/{THREAD}/report.md")
        self.write(".bb/attachments/project/stored-name.pdf", "asset")
        self.write(".bb/attachments/project/other.pdf")
        self.write("notes/unowned.jsonl", line(note=THREAD))
        before = self.files()
        result = self.purge()
        self.assertEqual(result["state"], "blocked")
        self.assertEqual({(row["store"], *row["paths"]) for row in result["blocked"]}, {
            ("bb", f".bb/thread-storage/{THREAD}"), ("bb", ".bb/attachments/project/stored-name.pdf"),
            ("files", "notes/unowned.jsonl")})
        self.assertEqual(self.files(), before)

    @unittest.skipIf(os.getuid() == 0, "root can read everything")
    def test_an_unreadable_folder_is_never_called_clean(self):
        folder = self.write(".claude/file-history/x/one").parent
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        result = self.purge()
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["blocked"][0]["reason"], "unreadable")

    def test_a_prompt_saved_during_the_rewrite_survives(self):
        path = self.write(".claude/history.jsonl", line(display="", sessionId=T) + line(display="", sessionId=U, n=1))
        late, replace = path.open("ab"), os.replace

        def swap(new, old):
            replace(new, old)
            late.write((line(display="", sessionId=U, n=2) + line(display="", sessionId=T)).encode())
            late.close()
        with patch.object(os, "replace", swap):
            purge_sources.rewrite_live(path, ".claude/history.jsonl", set(self.scope["tokens"]))
        self.assertEqual(path.read_text(), line(display="", sessionId=U, n=1) + line(display="", sessionId=U, n=2))


class LedgerTests(unittest.TestCase):
    def ledger(self, *, machines=("mac",), copies=(), catalog=False, sources=True, bb="deleted", state="erased", **result):
        found = sources and dict(state=state, digest="d", erase={}, blocked=[], bb_thread=bb)
        cfg = dict(sources=dict(machine="mac"), other_copies=list(copies))
        base = dict(state="already_purged", encrypted_history="purged", catalog_names_thread=catalog,
                    scope=dict(machines=list(machines)))
        return archive_operator.ledger(base | result, found, cfg)

    def test_complete_needs_every_store(self):
        self.assertTrue(self.ledger()["complete"])
        for change in (dict(state="preview"), dict(encrypted_history="partial", blocked={"older capture layout": 1}),
                       dict(encrypted_history="unchecked"), dict(machines=["mac", "server"]), dict(sources=False),
                       dict(catalog=True), dict(copies=[dict(store="old disk", reason="offline")]),
                       dict(bb="present"), dict(bb="unknown")):
            with self.subTest(change):
                self.assertFalse(self.ledger(**change)["complete"])


if __name__ == "__main__":
    unittest.main()
