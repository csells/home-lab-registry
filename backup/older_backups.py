"""Remove listed sessions from a restored backup of any earlier layout.

Backups made before the current capture layout hold the same kinds of files
under other folders: source captures with manifests, a dated session tree with
a catalog, and loose copies gathered for an import. Nothing here depends on a
list of those layouts. Each file is judged by what the library decided about its
exact bytes, then by the IDs in its path and in its own records.

A file two sessions could claim stays, and the caller reports the backup as
unsettled. The caller must work on a restored copy and prove the result.
"""
import bz2
import gzip
import json
import lzma
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import zipfile

from archive_index import HEX
from exporters import purge_filter
from exporters.purge_filter import OTHER, TARGET, UNRESOLVED, session_token
from exporters.session_tree import CLAUDE_HISTORY, CODEX_HISTORY, UUID, catalog_files, digest, verify

SESSION_TREE = re.compile(r"(?:.*/)?agent-sessions/[^/]+/(?P<agent>[^/]+)/[^/]+/(?P<rest>.+)")
# BB deletes these folders together with their thread.
THREAD_FOLDER = re.compile(r"(?:.*/)?\.bb/(?:thread-storage|plugins/environment-personal-workspace/host-data/workspaces)"
                           r"/(?P<id>thr_[A-Za-z0-9_-]+)/.+")
SQLITE = b"SQLite format 3\0"
SIDES = ("-wal", "-shm", "-journal")
PACKED = {".gz": gzip.open, ".tgz": gzip.open, ".bz2": bz2.open, ".xz": lzma.open}
UNREAD = (".zst", ".7z", ".zip")
UNOWNED = "unowned"  # nobody's file, but it may name this session
SUM = re.compile(r"([0-9a-f]{64}) [ *](.+)")
NAMING = ("path", "member", "name", "file", "source", "id", "thread", "thread_id", "threadId", "session", "session_id",
          "sessionId")


def session_ids(text):
    """Every ID written in a name, whatever surrounds it."""
    return set(re.findall(UUID, text)) | set(re.findall("thr_[A-Za-z0-9_-]+", text)) | set(
        re.findall("thr_[A-Za-z0-9]+", text))


def is_target(value, tokens):
    return any(session_token(agent, value) in tokens for agent in ("bb", *purge_filter.PROVIDERS)) or (
        value.startswith("spork_") and session_token("spork", value) in tokens)


def transcript(name):
    """The session a transcript belongs to, by its place in a native store or a session tree."""
    if match := SESSION_TREE.fullmatch(name):
        first, _, inside = match["rest"].partition("/")
        return purge_filter.native_identity(match["agent"], first if inside else Path(first).stem)
    return purge_filter.path_identity(name)


def claims(name, tokens):
    """Who a path names: this session, another one, both or nobody."""
    owner = transcript(name)
    mine = any(is_target(value, tokens) for value in session_ids(name))
    other = False
    if owner:
        if session_token(*owner) in tokens:
            mine = True
        else:
            other = True
    # A UUID can name anything, so only a BB thread or a known store counts here.
    other = other or any(value.startswith("thr_") and not any(is_target(v, tokens) for v in session_ids(value))
                         for part in PurePosixPath(name).parts for value in re.findall("^thr_[A-Za-z0-9_-]+", part))
    return mine, other


def stream_mentions(name, stream, tokens):
    """Look for the session in one file. None means its format could not be read."""
    suffix = Path(name).suffix.lower()
    if suffix in UNREAD:
        return None
    try:
        if suffix in PACKED:
            with PACKED[suffix](stream) as content:
                return purge_filter.mentions_in(content, tokens)
        return purge_filter.mentions_in(stream, tokens)
    except (OSError, EOFError, lzma.LZMAError):
        return None


def mentions(path, tokens):
    """The same for a file on disk, where more formats can be read."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".zip":
            with zipfile.ZipFile(path) as archive:
                return any(is_named(i.filename, tokens) or purge_filter.mentions_in(archive.open(i), tokens)
                           for i in archive.infolist())
        if suffix == ".zst" and (tool := shutil.which("zstd")):
            with subprocess.Popen([tool, "-dcq", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                found = purge_filter.mentions_in(proc.stdout, tokens)
            return found if found or not proc.returncode else None
    except (OSError, EOFError, RuntimeError, ValueError, zipfile.BadZipFile):
        return None
    with path.open("rb") as stream:
        return stream_mentions(path.name, stream, tokens)


def is_named(text, tokens):
    return any(is_target(value, tokens) for value in session_ids(text))


def shared_history(name, path):
    """The prompt history a file is a copy of, wherever the copy is."""
    for known in (CLAUDE_HISTORY, *CODEX_HISTORY):
        if name == known or name.endswith("/" + known):
            return known
    if Path(name).name not in ("history.jsonl", "session_index.jsonl"):
        return None
    with path.open("rb") as stream:
        try:
            row = json.loads(stream.readline(1024**2))
        except (ValueError, UnicodeError, RecursionError):
            return None
    if not isinstance(row, dict):
        return None
    if Path(name).name == "session_index.jsonl":
        return ".codex/session_index.jsonl" if "thread_name" in row else None
    return CLAUDE_HISTORY if "display" in row else ".codex/history.jsonl" if "session_id" in row else None


def is_database(path):
    with path.open("rb") as stream:
        return stream.read(len(SQLITE)) == SQLITE


class Review:
    """One restored backup. HELD maps a member to the digests the library keeps there."""

    def __init__(self, root, tokens, held):
        self.root, self.held = root, held
        self.pins = {pin for pins in held.values() for pin in pins}
        self.removed, self.edited, self.unsettled, self.folders = set(), {}, set(), set()
        self.sealed = {}  # folders whose own manifest accounts for their files
        self.sums = set()
        self.files = [p for p in sorted(root.rglob("*")) if p.is_symlink() or not p.is_dir()]
        for path in self.files:
            if not path.is_symlink() and not path.is_file():
                raise ValueError("a special file")
        plain = [p for p in self.files if not p.is_symlink()]
        self.tokens = purge_filter.with_children(tokens, ((self.name(p), p) for p in plain
                                                          if not shared_history(self.name(p), p)))

    def name(self, path):
        return path.relative_to(self.root).as_posix()

    def keeps(self, path, checksum):
        return checksum in self.held.get("/" + self.name(path), ())

    def drop(self, path):
        path.unlink()
        self.removed.add(path)

    def apply(self):
        """Return whether anything went. Everything else keeps its bytes."""
        self.captures()
        self.trees()
        self.loose()
        self.receipts()
        self.checksums()
        self.empty_folders()
        return bool(self.removed or self.edited)

    # Captures, whose manifests list every file.

    def source(self, folder, kind):
        """Filter one captured source. Leave it untouched if only the notes would differ."""
        manifest = folder / "manifest.json"
        original = manifest.read_bytes()
        before = json.loads(original)
        purge_filter.filter_source(folder, Path("/") / self.name(folder), kind, self.tokens)
        after = json.loads(manifest.read_bytes())
        unsure = set(after.get("coverage", {}).pop("purge_unresolved", ()))
        before.get("coverage", {}).pop("purge_unresolved", None)
        self.unsettled.update(folder / row["path"] for row in after["files"]
                              if purge_filter.fingerprint(row["path"]) in unsure
                              and not self.keeps(folder / row["path"], row["sha256"]))
        self.sealed[folder] = {folder / row["path"] for row in after["files"]} | {manifest}
        if after == before:
            manifest.write_bytes(original)
            return
        self.removed.update(p for row in before["files"] if not (p := folder / row["path"]).exists())
        self.edited[manifest] = digest(manifest)

    def captures(self):
        for receipt in [p for p in self.files if p.name == "capture.json" and not p.is_symlink()]:
            capture = read_json(receipt)
            if not (isinstance(capture, dict) and capture.get("schema") == 1 and isinstance(capture.get("sources"), dict)
                    and all(isinstance(s, dict) and s.get("kind") in ("bb", "native") for s in capture["sources"].values())):
                continue
            for name, spec in capture["sources"].items():
                folder = receipt.parent / name
                if not re.fullmatch("[a-zA-Z0-9_-]+", name) or digest(folder / "manifest.json") != spec["sha256"]:
                    raise ValueError("a damaged manifest")
                self.source(folder, spec["kind"])
        manifests = [p for p in self.files if p.name == "manifest.json" and not p.is_symlink()]
        for manifest in sorted(manifests, key=lambda p: len(p.parts)):
            folder = manifest.parent
            data = None if any(f in self.sealed for f in (folder, *folder.parents)) else read_json(manifest)
            if (not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("files"), list)
                    or any(not isinstance(r, dict) or not {"path", "sha256"} <= r.keys() for r in data["files"])
                    or any(claims(self.name(manifest), self.tokens))):
                continue
            self.source(folder, "bb" if "threads" in data else "native")

    # The dated tree of session files and its catalog.

    def trees(self):
        for index in [p for p in self.files if p.name == "session-catalog.json" and not p.is_symlink()]:
            tree = index.parent / "agent-sessions"
            verify(index.parent, digest(index))
            catalog = json.loads(index.read_bytes())
            gone = set()
            for key, session in list(catalog.items()):
                _, agent, identity = key.split("/")
                mine = session_token(*purge_filter.native_identity(agent, identity)) in self.tokens
                for path, checksum in catalog_files({key: session}, tree).items():
                    if mine and self.keeps(path, checksum):
                        raise ValueError("a file the library keeps for another session")
                    verdict = TARGET if mine else self.verdict(path)
                    if verdict == TARGET:
                        gone.add(path)
                    elif verdict != OTHER:
                        self.unsettled.add(path)
                # Name each file again without the ones that go.
                left = dict(session, members={m: c for m, c in session["members"].items() if self.placed(
                    tree, key, session, m) not in gone}, revisions={m: kept for m, cs in session["revisions"].items()
                            if (kept := [c for c in cs if self.placed(tree, key, session, m, c) not in gone])})
                if left["members"] or left["revisions"]:
                    catalog[key] = left
                else:
                    del catalog[key]
            for path in gone:
                self.drop(path)
            self.sealed[tree] = {index, *catalog_files(catalog, tree)}
            if gone:
                index.write_text(json.dumps(catalog, sort_keys=True, separators=(",", ":")) + "\n")
                self.empty_folders()
                self.edited[index] = digest(index)
                verify(index.parent, self.edited[index])

    def placed(self, tree, key, session, member, revision=None):
        only = dict(session, members={} if revision else {member: ""}, revisions={member: [revision]} if revision else {})
        path, = catalog_files({key: only}, tree)
        return path

    # Files no manifest accounts for.

    def loose(self):
        accounted = set().union(*self.sealed.values())
        waiting = [p for p in self.files if p not in accounted and p not in self.removed]
        databases = [p for p in waiting if not p.is_symlink() and is_database(p)]
        beside = {db.with_name(db.name + side): db for db in databases for side in SIDES}
        later = []
        for path in waiting:
            if path in beside or not (path.exists() or path.is_symlink()):
                continue  # goes with its database
            verdict = self.link(path) if path.is_symlink() else self.verdict(path)
            if verdict == TARGET:
                self.drop(path)
                for side in (s for s, db in beside.items() if db == path and s.exists()):
                    self.drop(side)
            elif verdict == UNRESOLVED:
                self.unsettled.add(path)
            elif verdict == UNOWNED:
                later.append(path)
        for path in later:
            if self.is_checksums(path):
                self.sums.add(path)
            elif not self.report(path):
                self.unsettled.add(path)

    def link(self, path):
        mine, other = claims(self.name(path), self.tokens)
        if mine:
            return UNRESOLVED if other else TARGET
        # A link to something of this session points nowhere once that is gone.
        return TARGET if claims(os.readlink(path), self.tokens) == (True, False) else OTHER

    def verdict(self, path):
        name, member = self.name(path), "/" + self.name(path)
        checksum = digest(path)
        if purge_filter.observation_token(member, checksum) in self.tokens:
            return TARGET
        if self.keeps(path, checksum):
            return OTHER
        if known := shared_history(name, path):
            if purge_filter.filter_history(path, known, self.tokens):
                self.edited[path] = digest(path)
            return OTHER
        owner = transcript(name)
        said = purge_filter.declared_identity(path) if name.endswith(".jsonl") else None
        if inside := THREAD_FOLDER.fullmatch(name):
            if is_target(inside["id"], self.tokens):
                # A copy of another session's transcript goes too, if it is not the only one.
                others = [i for i in (owner, said) if i and session_token(*i) not in self.tokens]
                return UNRESOLVED if others and checksum not in self.pins else TARGET
        mine, other = claims(name, self.tokens)
        if is_database(path):
            return UNRESOLVED if mine and other else TARGET if mine else self.database(path)
        said_mine = bool(said) and session_token(*said) in self.tokens
        if mine or said_mine:
            if other or said and not said_mine and not purge_filter.BRIDGE.fullmatch(name):
                return UNRESOLVED
            if not mine and not set(purge_filter.declared_identities(path)) <= {None, said}:
                return UNRESOLVED  # several sessions in one file
            return TARGET
        if other or owner:
            return OTHER  # another session that may quote this one
        if said:
            mixed = purge_filter.mentions(path, self.tokens) and any(
                i and session_token(*i) in self.tokens for i in purge_filter.declared_identities(path))
            return UNRESOLVED if mixed else OTHER
        rendering = purge_filter.rendering_source(path) if name.endswith(".md") else None
        if rendering and (source := transcript(rendering[0].lstrip("/"))):
            return TARGET if session_token(*source) in self.tokens else OTHER
        return OTHER if mentions(path, self.tokens) is False else UNOWNED

    def database(self, path):
        try:
            if purge_filter.filter_database(path, self.tokens):
                self.edited[path] = digest(path)
                return OTHER
            return UNRESOLVED if purge_filter.names_thread(path, self.tokens) else OTHER
        except (ValueError, sqlite3.Error):
            return UNRESOLVED

    # Lists and reports about the files above.

    def is_checksums(self, path):
        lines = text_lines(path)
        return bool(lines) and all(SUM.fullmatch(line) for line in lines)

    def checksums(self):
        """Keep a list of checksums true for the files that remain."""
        self.sums.update(p for p in self.files if "sha256" in p.name.lower() and p.is_file() and not p.is_symlink()
                         and self.is_checksums(p))
        for path in sorted(self.sums):
            before, kept = text_lines(path), []
            for line in before:
                name = SUM.fullmatch(line)[2]
                target = Path(os.path.normpath(path.parent / name))
                if target not in self.removed and claims(name, self.tokens) != (True, False):
                    kept.append(f"{self.edited[target]}  {name}" if target in self.edited else line)
            if kept != before:
                path.write_text("".join(line + "\n" for line in kept))
                self.edited[path] = digest(path)
            if any(is_named(line, self.tokens) for line in kept) and not claims(self.name(path), self.tokens)[1]:
                self.unsettled.add(path)

    def report(self, path):
        """Drop what a report nobody owns says about this session, if that is all it says."""
        if (data := read_json(path)) is not None:
            cleaned = without_entries(data, self.gone)
            text = json.dumps(cleaned) + "\n"
        elif lines := text_lines(path):
            try:
                data = [json.loads(line) for line in lines]
                kept = [line for line, row in zip(lines, data) if without_entries([row], self.gone)]
            except (ValueError, RecursionError):
                if not all("/" in line for line in lines):
                    return False  # prose, not a list of files
                kept = [line for line in lines if not is_named(line, self.tokens)]
            text = "".join(line + "\n" for line in kept)
        else:
            return False
        if is_named(text, self.tokens) or path.suffix.lower() in (*PACKED, *UNREAD):
            return False
        path.write_text(text)
        self.edited[path] = digest(path)
        return True

    def gone(self, value):
        return is_target(value, self.tokens) or ("/" in value and claims(value.lstrip("/"), self.tokens) == (True, False))

    def receipts(self):
        """Point each receipt at the manifests and catalog as they are now."""
        for path in [p for p in self.files if p.name in ("capture.json", "verification.json") and p.is_file()
                     and not p.is_symlink()]:
            data = read_json(path)
            if not isinstance(data, dict):
                continue
            before = json.dumps(data)
            here = path.parent
            sources = data.get("sources")
            for name, spec in sources.items() if isinstance(sources, dict) else ():
                if isinstance(spec, dict) and here / name / "manifest.json" in self.edited:
                    spec["sha256"] = self.edited[here / name / "manifest.json"]
            for field, name in (("session_catalog_sha256", "session-catalog.json"), ("catalog_sha256", "session-catalog.json"),
                                ("session_coverage_sha256", "session-coverage.json")):
                if field in data and here / name in self.edited:
                    data[field] = self.edited[here / name]
            if json.dumps(data) != before:
                path.write_text(json.dumps(data) + "\n")
                self.edited[path] = digest(path)

    def empty_folders(self):
        """Remove a folder that this emptied, or an empty one named after the session."""
        emptied = {parent for path in self.removed for parent in path.parents if parent.is_relative_to(self.root)}
        folders = [p for p in self.root.rglob("*") if p.is_dir() and not p.is_symlink()]
        for folder in sorted(folders, key=lambda p: -len(p.parts)):
            if not any(folder.iterdir()) and (folder in emptied or claims(self.name(folder) + "/x", self.tokens)[0]):
                folder.rmdir()
                self.removed.add(folder)
                self.folders.add(folder)


def without_entries(value, gone):
    """A report without the entries that name something gone. Other values stay as they are."""
    if isinstance(value, dict):
        return {k: without_entries(v, gone) for k, v in value.items()
                if not gone(k) and not (isinstance(v, str) and gone(v))}
    if isinstance(value, list):
        return [without_entries(v, gone) for v in value if not (
            isinstance(v, str) and gone(v)
            or isinstance(v, dict) and any(isinstance(v.get(k), str) and gone(v[k]) for k in NAMING))]
    return value


def read_json(path):
    if path.stat().st_size > 64 * 1024**2:
        return None
    try:
        return json.loads(path.read_bytes())
    except (ValueError, UnicodeError, RecursionError):
        return None


def text_lines(path):
    if path.stat().st_size > 64 * 1024**2:
        return []
    try:
        return path.read_text().splitlines()
    except UnicodeError:
        return []


def index_sources(paths, read):
    """The backups an early search index was built from. None if this is not such an index."""
    lists = [p for p in paths if p.endswith("/indexed-snapshots.json")]
    if len(lists) != 1:
        return None
    root = lists[0].rpartition("/")[0]
    if f"{root}/index/agent_search.db" not in paths or any(
            not p.startswith(root + "/index/") and p not in (lists[0], root + "/.archive-generation") for p in paths):
        return None
    listed = json.loads(read(lists[0]))
    if not isinstance(listed, list) or not listed or any(not isinstance(s, str) or not HEX.fullmatch(s) for s in listed):
        return None
    return set(listed)
