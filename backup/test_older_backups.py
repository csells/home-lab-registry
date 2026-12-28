"""Separate one thread from small backups in each earlier layout. Needs no restic."""
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from exporters import session_tree
from exporters.purge_filter import observation_token, session_token
from older_backups import Review, index_sources
import purge_history

T, U = (f"{n * 8}-0000-4000-8000-000000000000" for n in "12")
MINE, OTHER = "thr_target", "thr_other"
TOKENS = {session_token("bb", MINE), session_token("codex", T)}


def line(**row):
    return json.dumps(row) + "\n"


def rollout(identity, text="x"):
    return line(type="session_meta", payload=dict(id=identity)) + line(type="event", text=text)


def native(identity):
    return f".codex/sessions/2026/01/01/rollout-2026-01-01T00-00-00-{identity}.jsonl"


def pin(data):
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


ROWS = [(f"/mac/codex/2026-01-01/{T}.jsonl", "/m/t", pin(rollout(T))), (f"/mac/codex/2026-01-01/{U}.jsonl", "/m/u", pin(rollout(U)))]


class OlderBackupTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve() / "source"
        self.root.mkdir()

    def put(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def files(self):
        return {str(p.relative_to(self.root)): pin(p.read_bytes()) for p in self.root.rglob("*") if p.is_file()}

    def review(self, tokens=TOKENS, held=None):
        """Apply twice. The second pass must find nothing more to do."""
        first = Review(self.root, set(tokens), held or {})
        changed = first.apply()
        after = self.files()
        again = Review(self.root, set(tokens), held or {})
        self.assertFalse(again.apply())
        self.assertEqual(self.files(), after)
        self.assertEqual(again.unsettled, first.unsettled)
        return changed, {first.name(p) for p in first.unsettled}

    def capture(self, folder, sources, receipt=True):
        """A capture as the first collector wrote it."""
        pins = {}
        for name, (kind, entries) in sources.items():
            for member, data in entries.items():
                self.put(f"{folder}/{name}/{member}", data)
            rows = [dict(path=m, sha256=pin(d), bytes=len(d)) for m, d in sorted(entries.items())]
            manifest = dict(schema=1, files=rows, revisions={m: pin(d) for m, d in entries.items()})
            if kind == "bb":
                manifest.update(threads=2, revisions={m.split("/")[0]: "0" * 64 for m in entries})
            pins[name] = dict(kind=kind, scope=None, sha256=pin(self.put(
                f"{folder}/{name}/manifest.json", json.dumps(manifest)).read_bytes()))
        if receipt:
            self.put(folder + "/capture.json", json.dumps(dict(schema=1, archive="first-name", sources=pins)))

    def test_a_capture_kept_in_a_temporary_folder(self):
        for receipt in (True, False):
            with self.subTest(receipt=receipt):
                folder = f"var/tmp/agent-conversation-combined.Ab{receipt:d}/capture"
                self.capture(folder, dict(
                    mac=("native", {native(T): rollout(T), native(U): rollout(U, "quotes " + T)}),
                    bb=("bb", {MINE + "/events.json": "[]", MINE + "/thread.json": "{}",
                               OTHER + "/events.json": json.dumps([dict(text=MINE)]), OTHER + "/thread.json": "{}"})), receipt)
                before = self.files()
                self.assertEqual(self.review(), (True, set()))
                after = self.files()
                self.assertFalse([n for n in after if MINE in n or T in n])
                self.assertEqual(len(before) - len(after), 3)
                for name in (f"{folder}/mac/{native(U)}", f"{folder}/bb/{OTHER}/events.json"):
                    self.assertEqual(after[name], before[name])
                for name in ("mac", "bb"):
                    text = (self.root / folder / name / "manifest.json").read_text()
                    self.assertNotIn(T, text)
                    self.assertNotIn(MINE, text)
                    if receipt:
                        sealed = json.loads((self.root / folder / "capture.json").read_bytes())["sources"][name]["sha256"]
                        self.assertEqual(sealed, after[f"{folder}/{name}/manifest.json"])

    def test_a_damaged_manifest_is_refused(self):
        self.capture("old/capture", dict(mac=("native", {native(T): rollout(T)})))
        self.put("old/capture/mac/manifest.json", "{}")
        with self.assertRaises(ValueError):
            Review(self.root, TOKENS, {}).apply()

    def test_the_dated_session_tree(self):
        catalog = {}
        tree = self.root / "agent-sessions"
        with tempfile.TemporaryDirectory() as tmp:
            def add(agent, identity, member, data):
                source = Path(tmp).resolve() / "input"
                source.unlink(missing_ok=True)
                source.write_text(data)
                session_tree.add(tree, catalog, "mac", agent, identity, "2026-01-01", member, source, pin(data))
            add("codex", T, "rollout.jsonl", rollout(T))
            add("codex", U, "rollout.jsonl", rollout(U))
            add("codex", U, "rollout.jsonl", rollout(U, "rewritten"))
            add("codex", U, "streams/copy/sent.jsonl", rollout(T))
            add("bb", MINE, "thread.json", "{}")
            add("bb", OTHER, "thread.json", "{}")
        index = self.put("session-catalog.json", json.dumps(catalog))
        self.put("session-coverage.json", json.dumps(dict(mac=dict(other_files=[native(T), native(U)]))))
        self.put("capture.json", json.dumps(dict(
            schema=1, sources={}, session_catalog_sha256=pin(index.read_bytes()),
            session_coverage_sha256=pin((self.root / "session-coverage.json").read_bytes()))))
        before = self.files()
        # A stream of this thread inside another session's folder needs a decision.
        copy = f"agent-sessions/mac/codex/2026-01-01/{U}/current/streams/copy/sent.jsonl"
        self.assertEqual(self.review(TOKENS | {observation_token("/" + copy, before[copy])}), (True, set()))
        after = self.files()
        self.assertFalse([n for n in after if T in (self.root / n).read_text() or MINE in n])
        kept = {n for n in before if U in n and "streams" not in n} | {n for n in before if OTHER in n}
        self.assertEqual({n: before[n] for n in kept}, {n: after[n] for n in kept})
        receipt = json.loads((self.root / "capture.json").read_bytes())
        session_tree.verify(self.root, receipt["session_catalog_sha256"])
        self.assertEqual(receipt["session_coverage_sha256"], after["session-coverage.json"])

    def test_loose_copies_gathered_for_an_import(self):
        base = "var/tmp/agent-provider-audit.Xy/payload/"
        gone = {f"bb-latest/{MINE}/events.json": "[]", "mac/" + native(T): rollout(T),
                f".bb/thread-storage/{MINE}/notes.txt": "anything", f"mac/images/{T}/one.png": b"\x89PNG",
                "mac/renamed.jsonl": rollout(T), "Codex/hash/transcript.md": f"Source: {native(T)}\nSource SHA-256: {'0' * 64}\n"}
        kept = {f"bb-latest/{OTHER}/events.json": json.dumps([MINE]), "mac/" + native(U): rollout(U, T),
                "mac/other.jsonl": rollout(U, "quotes " + MINE), "mac/picture.png": b"\x89PNG"}
        for name, data in {**gone, **kept}.items():
            self.put(base + name, data)
        history = line(session_id=T, text="mine") + line(session_id=U, text="theirs " + T)
        self.put(base + "mac/.codex/history.jsonl", history)
        names = [*gone, *kept, "mac/.codex/history.jsonl"]
        self.put(base + "SHA256SUMS", "".join(f"{pin((self.root / base / n).read_bytes())}  {n}\n" for n in names))
        self.put(base + "files.txt", "".join(n + "\n" for n in names if n not in (
            "mac/renamed.jsonl", "Codex/hash/transcript.md")))
        self.put(base + "index.jsonl", line(path=native(T), bytes=1) + line(path=native(U), bytes=2))
        self.put(base + "state.json", json.dumps(dict(last=T, theme="dark", threads=[dict(id=MINE), dict(id=OTHER)])))
        before = self.files()
        self.assertEqual(self.review(), (True, set()))
        after = self.files()
        self.assertFalse(gone.keys() & {n.removeprefix(base) for n in after})
        self.assertEqual({n: before[base + n] for n in kept}, {n: after[base + n] for n in kept})
        self.assertEqual((self.root / base / "mac/.codex/history.jsonl").read_text(), line(session_id=U, text="theirs " + T))
        sums = dict(reversed(row.split("  ")) for row in (self.root / base / "SHA256SUMS").read_text().splitlines())
        self.assertEqual(sums, {n: after[base + n] for n in (*kept, "mac/.codex/history.jsonl")})
        self.assertEqual((self.root / base / "index.jsonl").read_text(), line(path=native(U), bytes=2))
        self.assertEqual(json.loads((self.root / base / "state.json").read_bytes()),
                         dict(theme="dark", threads=[dict(id=OTHER)]))
        self.assertFalse((self.root / base / "mac/images").exists())

    def test_what_two_sessions_could_claim_stays_and_is_reported(self):
        unclear = {f".bb/thread-storage/{OTHER}/evidence/{T}.jsonl": rollout(T),
                   f".bb/thread-storage/{MINE}/copy.jsonl": rollout(U),
                   "mixed.jsonl": rollout(U) + rollout(T), "also-mixed.jsonl": rollout(T) + rollout(U),
                   "essay.md": "I told " + MINE, "sealed.7z": b"7z", native(U): rollout(T),
                   "notes.gz": gzip.compress(MINE.encode())}
        for name, data in unclear.items():
            self.put(name, data)
        self.put("plain.gz", gzip.compress(b"nothing"))
        before = self.files()
        self.assertEqual(self.review(), (False, unclear.keys()))
        self.assertEqual(self.files(), before)

    def test_the_library_decides_exact_files(self):
        copied, listed = f".bb/thread-storage/{MINE}/copy.jsonl", "essay.md"
        self.put(copied, rollout(U))
        self.put(listed, "I told " + MINE)
        self.put("quoted.md", "I told " + MINE + " too")
        held = {"/" + copied: {pin(rollout(U))}, "/quoted.md": {pin("I told " + MINE + " too")}}
        tokens = TOKENS | {observation_token("/" + listed, pin("I told " + MINE))}
        self.assertEqual(self.review(tokens, held), (True, set()))
        self.assertEqual(self.files().keys(), {copied, "quoted.md"})

    def test_a_copy_in_the_threads_folder_goes_when_the_library_has_the_same_bytes(self):
        self.put(f".bb/thread-storage/{MINE}/copy.jsonl", rollout(U))
        self.assertEqual(self.review(held={"/elsewhere": {pin(rollout(U))}}), (True, set()))
        self.assertEqual(self.files(), {})

    def test_databases(self):
        def database(name, *statements):
            path = self.put(name, b"")
            with sqlite3.connect(path) as db:
                for sql, *values in statements:
                    db.execute(sql, values)
            db.close()
        database("mac/.codex/state_5.sqlite", ("CREATE TABLE threads(id TEXT PRIMARY KEY, title TEXT)",),
                 ("INSERT INTO threads VALUES(?,'a')", T), ("INSERT INTO threads VALUES(?,'b')", U))
        database("rollback/bb.db", ("CREATE TABLE threads(id TEXT PRIMARY KEY, title TEXT)",),
                 ("INSERT INTO threads VALUES(?,'a')", MINE))
        database("notes.db", ("CREATE TABLE notes(body TEXT)",), ("INSERT INTO notes VALUES(?)", "about " + MINE))
        before = self.files()
        self.assertEqual(self.review(), (True, {"rollback/bb.db"}))
        after = self.files()
        self.assertEqual({n for n in before if before[n] != after[n]}, {"mac/.codex/state_5.sqlite"})
        db = sqlite3.connect(self.root / "mac/.codex/state_5.sqlite")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT * FROM threads").fetchall(), [(U, "b")])

    def test_links_follow_what_they_name(self):
        self.put("store/" + native(T), rollout(T))
        self.put("store/" + native(U), rollout(U))
        (self.root / "latest").symlink_to("store/" + native(T))
        (self.root / "previous").symlink_to("store/" + native(U))
        self.assertEqual(self.review(), (True, set()))
        self.assertFalse((self.root / "latest").is_symlink())
        self.assertTrue((self.root / "previous").is_symlink())

    def test_an_early_search_index_names_its_sources(self):
        listed = ["a" * 64, "b" * 64]
        paths = {"/w/indexed-snapshots.json", "/w/index/agent_search.db", "/w/index/index/v9/meta.json"}
        self.assertEqual(index_sources(paths, lambda name: json.dumps(listed)), set(listed))
        self.assertIsNone(index_sources(paths | {"/w/notes.md"}, lambda name: json.dumps(listed)))
        self.assertIsNone(index_sources(paths, lambda name: json.dumps({"a": 1})))
        self.assertIsNone(index_sources({"/x"}, None))


class ReplacementTests(unittest.TestCase):
    """Save and prove a rewritten backup. Folders stand in for the repository; the drill uses restic."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.old, self.new = "a" * 64, "b" * 64
        for name, data in {"x/" + native(T): rollout(T), "x/" + native(U): rollout(U), "x/unclear.7z": "?"}.items():
            path = self.root / self.old / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data)
        self.saved = []

        def run(command, verb, *args, cwd=None):
            if verb == "restore":
                shutil.copytree(self.root / args[0], args[3])
                return b""
            self.saved.append([a for a in args if a.startswith("purge-origin:")])
            shutil.copytree(cwd, self.root / self.new)
            return json.dumps(dict(message_type="summary", snapshot_id=self.new)).encode()
        for name, value in dict(run=run, stored=lambda command, sid: purge_history.file_set(self.root / sid)).items():
            patcher = patch.object(purge_history, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def replace(self, keep=None, known=None, size=0):
        (self.root / "scratch").mkdir(exist_ok=True)
        return purge_history.replace_older([], dict(id=self.old), size, TOKENS, self.root / "scratch", known or {}, keep or {})

    def test_an_interrupted_rewrite_is_reused(self):
        self.assertEqual(self.replace(), (self.new, 1, 1))
        self.assertEqual(purge_history.file_set(self.root / self.new).keys(), {"/x/" + native(U), "/x/unclear.7z"})
        known = {self.new: dict(id=self.new, tags=["purge-origin:" + self.old])}
        self.assertEqual(self.replace(known=known)[0], self.new)
        self.assertEqual(self.saved, [["purge-origin:" + self.old]])

    def test_a_backup_that_only_quotes_the_thread_is_left_alone(self):
        for path in (self.root / self.old).rglob("*" + T + "*"):
            path.write_text("moved")
            path.rename(path.with_name("note.bin"))
        self.assertEqual(self.replace(), (None, 0, 1))
        self.assertEqual(self.saved, [])

    def test_refusals_save_nothing(self):
        # The manifest hands the file to this thread. The library kept it for another.
        folder = self.root / self.old / "x"
        (folder / "manifest.json").write_text(json.dumps(dict(schema=1, files=[
            dict(path=native(T), sha256=pin(rollout(T)), bytes=1)])))
        for options in (dict(keep={"/x/" + native(T): {pin(rollout(T))}}), dict(size=1 << 60)):
            with self.subTest(options), self.assertRaises(purge_history.Refused):
                self.replace(**options)
        self.assertEqual(self.saved, [])


class ExportTests(unittest.TestCase):
    """Tars derived from the library: an early index checkpoint and a full export."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.locator = self.root / "made.db"
        db = sqlite3.connect(self.locator)
        db.execute("CREATE TABLE files(path TEXT, member TEXT, hash TEXT)")
        db.executemany("INSERT INTO files VALUES(?,?,?)", ROWS)
        db.commit()
        db.close()
        self.members = {"locations.db": self.locator.read_bytes(), "config/xapiandb/iamglass": b"index",
                        "profiles.json": b"{}", "reference.json": b"{}"}

    def dump(self, members):
        """Stand in for `restic dump`, which writes the stored tar to its output."""
        file = self.root / "stored.tar"
        with tarfile.open(file, "w") as tar:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return ["sh", "-c", f"cat '{file}'"]

    def sums(self, members):
        return {**members, "SHA256SUMS": "".join(f"{pin(d)}  {n}\n" for n, d in members.items()).encode()}

    def test_an_index_checkpoint_from_before_generations(self):
        read = lambda members: purge_history.old_checkpoint(self.dump(members), "sid", self.root)
        self.assertEqual(read(self.sums(self.members)), set(ROWS))
        self.assertFalse((self.root / "locations.db").exists())
        for name, members in (("unknown", self.sums({**self.members, "diary.md": b"kept nowhere else"})),
                              ("damaged", {**self.sums(self.members), "profiles.json": b"[]"}), ("unsealed", self.members)):
            with self.subTest(name), self.assertRaises(purge_history.Refused):
                read(members)
            (self.root / "locations.db").unlink(missing_ok=True)

    def test_a_full_export(self):
        head = pin("receipt")
        raw = {f"{head}/capture/capture.json": "receipt", f"{head}/capture/mac/manifest.json": "manifest",
               f"{head}/capture/mac/{native(T)}": rollout(T), f"{head}/capture/mac/odd.bin": "unmapped"}
        objects = [rollout(T), rollout(U)]
        mapping = dict(schema=1, capture=head, objects=sorted(map(pin, objects)), raw={n: pin(d) for n, d in raw.items()})
        members = {**self.members, "local-capture.json": b"{}", "local-index.json": b"{}",
                   "archive-map.json": json.dumps(mapping).encode(),
                   **{"payload/" + pin(d): d.encode() for d in {*raw.values(), *objects}}}
        generation = "a" * 64
        sealed = {**members, "checkpoint.json": json.dumps(dict(
            generation=generation, members={n: pin(d) for n, d in members.items()})).encode()}
        rows, extra = purge_history.full_export(self.dump(sealed), "sid", generation, self.root, TOKENS)
        self.assertEqual((rows, extra), (set(ROWS), {pin(rollout(T)): True, pin("unmapped"): False}))
        with self.assertRaises(purge_history.Refused):
            purge_history.full_export(self.dump(sealed), "sid", "b" * 64, self.root, TOKENS)

    def test_an_export_goes_only_if_the_library_has_the_rest(self):
        tokens = TOKENS | {observation_token("/m/t", pin(rollout(T)))}
        theirs = pin(rollout(U))
        self.assertEqual(purge_history.derived_copy(ROWS, {}, tokens, {theirs}), (True, set()))
        self.assertEqual(purge_history.derived_copy(ROWS, {}, tokens, set()), (True, {theirs}))
        self.assertEqual(purge_history.derived_copy(ROWS, {"0" * 64: False}, tokens, {theirs}), (True, {"0" * 64}))
        self.assertEqual(purge_history.derived_copy(ROWS[1:], {}, tokens, {theirs}), (False, set()))


if __name__ == "__main__":
    unittest.main()
