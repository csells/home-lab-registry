"""Decide which captured files belong to a purged thread, and remove only those.

The collector, the archive writer and the backup controller share these rules.
They see hashed tokens, never the thread or session IDs themselves.

A filename is never enough to delete a file. Ownership comes from an ID in the
path, the ID the file itself records, or the exact bytes seen in the reviewed
purge. If those disagree the file stays and is reported as unresolved.
"""
from contextlib import closing, contextmanager
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

if __package__:
    from . import session_tree
else:
    import session_tree

TARGET, OTHER, UNRESOLVED = "target", "other", "unresolved"
NATIVE = session_tree.matchers({}, "native")
HISTORIES = {session_tree.CLAUDE_HISTORY, *session_tree.CODEX_HISTORY}
BRIDGE = re.compile(rf"(?:.*/)?pi_{session_tree.UUID}\.jsonl")
MENTION = re.compile(rb"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|thr_[A-Za-z0-9_-]{1,160}")
PROVIDERS = ("codex", "claude-code", "pi")
# Records that precede the first one naming its session, for example a
# Claude file-history snapshot. A stream that never names one has no claim.
HEADER_RECORDS = 200


def fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def session_token(provider, identity):
    return fingerprint("session", (provider, identity))


def observation_token(member, checksum):
    """One reviewed file at one place. New bytes there are judged afresh."""
    return fingerprint("observation", str(member), checksum)


def source_token(checksum):
    """A superseded shared file. Its replacement keeps the other sessions."""
    return fingerprint("source", checksum)


def session(value):
    """Read AGENT:ID. Only an ID that is unique everywhere can stand for a session."""
    agent, _, identity = value.partition(":")
    pattern = {"bb": "thr_[A-Za-z0-9_-]{1,160}", "spork": "spork_" + session_tree.UUID}.get(
        agent, session_tree.UUID if agent in PROVIDERS else None)
    if not pattern or not re.fullmatch(pattern, identity):
        raise ValueError("Not a unique session ID. List the files of this session instead")
    return agent, identity


def provider_session(providers, value):
    """The native session behind an ID that BB recorded for a thread of these providers."""
    if value.startswith("pi_") and re.fullmatch(session_tree.UUID, value[3:]):
        return "pi", value[3:]
    if re.fullmatch("spork_" + session_tree.UUID, value):
        return "spork", value
    if not re.fullmatch(session_tree.UUID, value):
        raise ValueError("Unsupported provider session identifier")
    compatible = set(providers) & set(PROVIDERS)
    if len(compatible) != 1:
        raise ValueError("Ambiguous native session ownership")
    return compatible.pop(), value


def native_identity(provider, name):
    prefix, _, suffix = name.partition(".")
    if re.fullmatch("[a-f0-9]{64}", prefix) and suffix:
        name = suffix
    return provider, name


def path_identity(name):
    found = session_tree.identify(NATIVE, name, session_tree.UNKNOWN_START)
    return native_identity(*found[:2]) if found else None


def declared_identities(path):
    """The IDs a native stream records about itself, in order."""
    with path.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                row = None
            yield session_tree.stream_identity(row) if isinstance(row, dict) else None


def declared_identity(path):
    return next(filter(None, itertools.islice(declared_identities(path), HEADER_RECORDS)), None)


def declared_parent(path):
    """The Codex session that started this one, as a sub-agent or a reviewer.

    A fork records its origin elsewhere. It is a conversation of its own.
    """
    with path.open("rb") as stream:
        for line in itertools.islice(stream, HEADER_RECORDS):
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if isinstance(row, dict) and row.get("type") == "session_meta" and isinstance(row.get("payload"), dict):
                parent = row["payload"].get("parent_thread_id")
                return ("codex", parent) if isinstance(parent, str) else None
    return None


def descendants(links, roots):
    """Everything started by ROOTS, at any depth. LINKS maps a child to its parent."""
    children = {}
    for child, parent in links.items():
        children.setdefault(parent, set()).add(child)
    found, waiting = set(), list(roots)
    while waiting:
        for child in children.get(waiting.pop(), ()):
            if child not in found and child not in roots:
                found.add(child)
                waiting.append(child)
    return found


def with_children(tokens, files):
    """Add sessions the thread started that no earlier capture had shown."""
    links = {}
    for name, path in files:
        if (name.endswith(".jsonl") and name not in HISTORIES and Path(name).name != "projection.jsonl"
                and (parent := declared_parent(path)) and (child := declared_identity(path))):
            links[session_token(*child)] = session_token(*parent)
    return set(tokens) | descendants(links, tokens)


def rendering_source(path):
    """A rendered transcript names the native file and digest it came from."""
    with path.open("rb") as stream:
        head = stream.read(4096).decode(errors="replace").splitlines()[:6]
    fields = dict(line.split(": ", 1) for line in head if ": " in line)
    checksum = fields.get("Source SHA-256", "")
    if "Source" not in fields or not re.fullmatch("[0-9a-f]{64}", checksum):
        return None
    return fields["Source"], checksum


def mentions(path, tokens):
    """Whether a file nobody owns contains a purged ID. Never proof of ownership."""
    with path.open("rb") as stream:
        return mentions_in(stream, tokens)


def mentions_in(stream, tokens):
    seen = set()
    tail = b""
    found = False
    while block := stream.read(1024 * 1024):
        if found:
            continue  # Finish the stream, including compressed integrity checks.
        data = tail + block
        for match in MENTION.finditer(data):
            value = match[0]
            if value in seen:
                continue
            if any(session_token(provider, value.decode()) in tokens for provider in ("bb", *PROVIDERS)):
                found = True
                break
            # Rechecking a repeated identifier costs CPU, never correctness.
            if len(seen) >= 32768:
                seen.clear()
            seen.add(value)
        tail = data[-256:]
    return found


def classify(tokens, kind, name, member, checksum=None, path=None):
    """Name the owner of one captured file. PATH allows its own claim to be checked."""
    if checksum and observation_token(member, checksum) in tokens:
        return TARGET
    if kind == "bb":
        # Files are THREAD/file. Coverage reports also use "THREAD after ...".
        return TARGET if session_token("bb", re.split("[/ ]", name, maxsplit=1)[0]) in tokens else OTHER
    if name in HISTORIES:
        return OTHER  # edited by record, see filter_history
    named = path_identity(name)
    said = declared_identity(path) if path and name.endswith(".jsonl") else None
    named_target = bool(named) and session_token(*named) in tokens
    said_target = bool(said) and session_token(*said) in tokens
    if named and said and named != said and named_target != said_target:
        # BB names Pi files with its own ID. Pi records another one inside.
        if named_target and BRIDGE.fullmatch(name):
            return TARGET
        return UNRESOLVED
    if said_target and not named:
        # Several sessions can share one unnamed export.
        return TARGET if set(declared_identities(path)) <= {said, None} else UNRESOLVED
    if named_target or said_target:
        return TARGET
    if path and not named and not said:
        rendering = rendering_source(path) if name.endswith(".md") else None
        if rendering:
            source = path_identity(rendering[0])
            if source and session_token(*source) in tokens:
                return TARGET
        if mentions(path, tokens):
            return UNRESOLVED
    return OTHER


def history_owner(name, line):
    if name == session_tree.CLAUDE_HISTORY:
        identity = session_tree.claude_prompt_id(line)
        return ("claude-code", identity) if identity else None
    try:
        row = json.loads(line)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(row, dict):
        return None
    identity = row.get("id" if Path(name).name == "session_index.jsonl" else "session_id")
    return ("codex", identity) if isinstance(identity, str) else None


def filter_history(path, name, tokens):
    """Drop the thread's prompts from a shared history. Keep every other byte."""
    def owned(line):
        owner = history_owner(name, line)
        return bool(owner) and session_token(*owner) in tokens

    with path.open("rb") as stream:
        if not any(map(owned, stream)):
            return False
    info = path.stat()
    with path.open("rb") as stream, tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.writelines(line for line in stream if not owned(line))
    os.chmod(out.name, info.st_mode & 0o7777)
    # A deterministic time keeps a repeated rewrite byte-identical in restic.
    os.utime(out.name, ns=(info.st_atime_ns, info.st_mtime_ns))
    Path(out.name).replace(path)
    return True


OWNER_COLUMNS = {"thread_id", "session_id", "parent_thread_id", "child_thread_id"}
PATH_COLUMNS = {"rollout", "rollout_path"}
# Another thread's row, or a scan position, can point at the purged ID.
REFERENCE_COLUMNS = {"last_checked_thread_id", "attached_thread_parent_id"}


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


class SharedDatabase:
    """Remove one thread's rows from a database it shares with other sessions."""

    def __init__(self, db, tokens):
        self.db = db
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "thread_spawn_edges" in tables:
            links = {session_token("codex", child): session_token("codex", parent) for parent, child in
                     db.execute("SELECT parent_thread_id,child_thread_id FROM thread_spawn_edges")}
            tokens = set(tokens) | descendants(links, tokens)
        db.create_function("purge_id", 1, lambda v: isinstance(v, str) and any(
            session_token(p, v) in tokens for p in PROVIDERS), deterministic=True)

        def owned_path(value):
            # One Codex table keeps the bare session ID here instead of a path.
            if isinstance(value, str) and re.fullmatch(session_tree.UUID, value):
                return session_token("codex", value) in tokens
            found = path_identity(value.lstrip("/")) if isinstance(value, str) else None
            return bool(found) and session_token(*found) in tokens
        db.create_function("purge_path", 1, owned_path, deterministic=True)
        self.columns = {}
        for name, sql in db.execute("SELECT name,sql FROM sqlite_master WHERE type='table'").fetchall():
            if name.startswith("sqlite_"):
                continue
            if (sql or "").upper().startswith("CREATE VIRTUAL"):
                self.columns[name] = None
                continue
            self.columns[name] = [r[1] for r in db.execute(f"PRAGMA table_xinfo({quoted(name)})") if r[6] == 0]
        self.conditions = {t: self.condition(t) for t, cols in self.columns.items() if cols}

    def condition(self, table, seen=()):
        columns = self.columns[table]
        parts = [f"purge_id({quoted(c)})" for c in columns
                 if c in OWNER_COLUMNS or (table, c) == ("threads", "id")]
        parts += [f"purge_path({quoted(c)})" for c in columns if c in PATH_COLUMNS]
        for key in self.db.execute(f"PRAGMA foreign_key_list({quoted(table)})").fetchall():
            parent, here, there, action = key[2], key[3], key[4], key[6]
            if action == "CASCADE" and there and parent in self.columns and parent not in (*seen, table):
                above = self.condition(parent, (*seen, table))
                if above:
                    parts.append(f"{quoted(here)} IN (SELECT {quoted(there)} FROM {quoted(parent)} WHERE {above})")
        return " OR ".join(parts)

    def owned(self):
        return {t: n for t, where in self.conditions.items() if where
                and (n := self.db.execute(f"SELECT count(*) FROM {quoted(t)} WHERE {where}").fetchone()[0])}

    def sessions(self):
        """The raw IDs of the thread's sessions that this database knows."""
        return {value for table, columns in self.columns.items() for column in columns or ()
                if column in OWNER_COLUMNS or (table, column) == ("threads", "id")
                for value, in self.db.execute(f"SELECT DISTINCT {quoted(column)} FROM {quoted(table)}"
                                              f" WHERE purge_id({quoted(column)})")}

    def unexplained(self):
        """A purged ID in someone else's row, where this code does not know what it means."""
        found = []
        # Unlike length(), this does not read a large value to measure it.
        size = "octet_length" if sqlite3.sqlite_version_info >= (3, 43) else "length"
        for table, columns in self.columns.items():
            for column in columns or ():
                if column in REFERENCE_COLUMNS:
                    continue
                # Session IDs are UUIDs. A few old Pi files use the BB thread ID.
                where = (f"typeof({quoted(column)})='text' AND ({size}({quoted(column)})=36 OR"
                         f" {size}({quoted(column)})<200 AND substr({quoted(column)},1,4)='thr_')")
                if mine := self.conditions.get(table):
                    where += f" AND NOT coalesce(({mine}),0)"
                if self.db.execute(f"SELECT 1 FROM {quoted(table)} WHERE {where} AND purge_id({quoted(column)})"
                                   " LIMIT 1").fetchone():
                    found.append(f"{table}.{column}")
        return found

    def survivors(self, table, where=""):
        """Order-independent proof of every remaining row."""
        columns = ",".join(map(quoted, self.columns[table]))
        total = count = 0
        for row in self.db.execute(f"SELECT {columns} FROM {quoted(table)}"
                                   + (f" WHERE NOT coalesce(({where}),0)" if where else "")):
            total += int.from_bytes(hashlib.sha256(repr(row).encode()).digest(), "big")
            count += 1
        return count, total % (1 << 256)

    def purge(self):
        before = {t: self.survivors(t, w) for t, w in self.conditions.items()}
        with self.db:
            # Children first, so each condition can still see its parent.
            order = sorted(self.conditions, key=lambda t: -self.conditions[t].count(" IN (SELECT "))
            for table in order:
                if self.conditions[table]:
                    self.db.execute(f"DELETE FROM {quoted(table)} WHERE {self.conditions[table]}")
        if {t: self.survivors(t) for t in self.conditions} != before:
            raise ValueError("Removing the thread changed another session's rows")
        if self.owned() or self.unexplained():
            raise ValueError("The database still holds rows of the purged thread")


@contextmanager
def unchanged_folder(path):
    """Even a read-only connection creates files beside a database in WAL mode."""
    created = [side for suffix in ("-wal", "-shm") if not (side := path.with_name(path.name + suffix)).exists()]
    try:
        yield
    finally:
        for side in created:
            side.unlink(missing_ok=True)


def filter_database(path, tokens):
    """Return whether PATH held rows of the thread. Raise if it cannot be separated."""
    with unchanged_folder(path), closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.text_factory = lambda b: b.decode(errors="surrogateescape")
        shared = SharedDatabase(db, tokens)
        owned, strange = shared.owned(), shared.unexplained()
    if not owned and not strange:
        return False
    if strange:
        raise ValueError("The database names the thread in a column this code does not know")
    if any(columns is None for columns in shared.columns.values()):
        raise ValueError("A shared database with virtual tables needs its own review")
    info = path.stat()
    # Work on a copy. A refusal must leave the capture exactly as it was.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".purge-") as directory:
        for suffix in ("", "-wal"):
            if (side := path.with_name(path.name + suffix)).exists():
                shutil.copyfile(side, Path(directory) / side.name)
        copy = Path(directory) / path.name
        with closing(sqlite3.connect(copy)) as db:
            db.text_factory = lambda b: b.decode(errors="surrogateescape")
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("PRAGMA secure_delete=ON")
            if db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("The captured database is in use")
            SharedDatabase(db, tokens).purge()
            db.execute("VACUUM")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("The rewritten database failed its integrity check")
        os.chmod(copy, info.st_mode & 0o7777)
        os.utime(copy, ns=(info.st_atime_ns, info.st_mtime_ns))
        copy.replace(path)
    for suffix in ("-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    return True


def names_thread(path, tokens):
    """Whether a database outside the captured stores has a BB thread's ID as a value."""
    journal = path.with_name(path.name + "-wal")
    if not mentions(path, tokens) and not (journal.exists() and mentions(journal, tokens)):
        return False
    with unchanged_folder(path), closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.text_factory = lambda b: b.decode(errors="surrogateescape")
        db.create_function("purge_thread", 1, lambda v: isinstance(v, str) and session_token("bb", v) in tokens)
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return any(db.execute(f"SELECT 1 FROM {quoted(table)} WHERE substr({quoted(column)},1,4)='thr_'"
                              f" AND purge_thread({quoted(column)}) LIMIT 1").fetchone()
                   for table in tables for column in [r[1] for r in db.execute(f"PRAGMA table_info({quoted(table)})")])


def scrub(value, gone):
    """Remove deleted members from a coverage report of any shape."""
    if isinstance(value, dict):
        return {k: scrub(v, gone) for k, v in value.items() if not gone(k)}
    if isinstance(value, list):
        return [scrub(v, gone) for v in value if not (isinstance(v, str) and gone(v))]
    return value


def filter_source(folder, physical, kind, tokens):
    """Remove the thread from one captured source. Return whether anything changed."""
    manifest = folder / "manifest.json"
    original = manifest.read_bytes()
    data = json.loads(original)
    revisions = data.get("revisions", {})
    databases = set(data.get("sqlite_databases", []))
    groups = {db + suffix for db in databases for suffix in ("", "-wal", "-journal")}
    removed, unresolved, kept = set(), [], []
    if kind != "bb":
        tokens = with_children(tokens, ((row["path"], folder / row["path"]) for row in data["files"]
                                        if row["path"] not in groups))

    def verified(name, checksum):
        path = folder / name
        if (path.resolve(strict=True) != path or not path.is_relative_to(folder)
                or session_tree.digest(path) != checksum):
            raise ValueError("Invalid purge member")
        return path

    for row in data["files"]:
        name, checksum = row["path"], row["sha256"]
        verdict = OTHER
        if name not in groups:
            verdict = classify(tokens, kind, name, physical / name, checksum, folder / name)
        if verdict == TARGET:
            path = verified(name, checksum)
            path.unlink()
            removed.add(name)
            parent = path.parent
            while parent != folder and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
            continue
        if verdict == UNRESOLVED:
            unresolved.append(name)
        kept.append(row)

    rewritten = {}
    if kind != "bb":
        rows = {row["path"]: row for row in kept}
        for name in sorted(HISTORIES & rows.keys()):
            path = verified(name, rows[name]["sha256"])
            if filter_history(path, name, tokens):
                rewritten[name] = path
        for name in sorted(databases & rows.keys()):
            path = folder / name
            try:
                changed = filter_database(path, tokens)
            except (ValueError, sqlite3.Error):
                # Keep the store whole. The purge cannot report completion.
                if session_tree.digest(path) != rows[name]["sha256"]:
                    raise
                unresolved.append(name)
                continue
            if changed:
                rewritten[name] = path
                for suffix in ("-wal", "-journal"):
                    if rows.pop(name + suffix, None):
                        removed.add(name + suffix)
        kept = [row for row in kept if row["path"] in rows]
    for row in kept:
        if row["path"] in rewritten:
            path = rewritten[row["path"]]
            row.update(sha256=session_tree.digest(path), bytes=path.stat().st_size)
            if row["path"] in revisions:
                revisions[row["path"]] = row["sha256"]

    scrub_manifest(data, physical, kind, tokens, kept, removed, rewritten, unresolved)
    if data == json.loads(original):
        return False
    manifest.write_text(json.dumps(data) + "\n")
    return True


def scrub_manifest(data, physical, kind, tokens, kept, removed, rewritten, unresolved):
    """Apply the same owner predicates to transfer and checkpoint metadata."""
    revisions = data.get("revisions", {})
    retained = {row["path"] for row in kept}

    def gone(name):
        if name in removed or name in retained:
            return name in removed
        checksum = revisions.get(name)
        return classify(tokens, kind, name, physical / name,
                        checksum if isinstance(checksum, str) else None) == TARGET

    removed.update(name for name in revisions if gone(name))
    data["files"] = kept
    for key in ("revisions", "conversation_folders", "event_ledgers", "event_pins", "absent_ledgers",
                "attachment_ledgers", "attachment_associations", "member_pins", "event_blocks"):
        if key in data:
            data[key] = {k: v for k, v in data[key].items() if not gone(k)}
    coverage = scrub(data.get("coverage", {}), gone)
    if removed or rewritten:
        coverage.pop("goose_stores", None)
        coverage.pop("store_generation", None)
        coverage.pop("prompt_generation", None)
    if kind == "bb":
        data["threads"] = sum(r["path"].endswith("/thread.json") for r in kept)
        if "member_pins" in data:
            data["threads"] = len({r["path"].split("/")[0] for r in kept})
        if "event_ledgers" in data:
            data["observed_threads"] = len(data["event_ledgers"])
        if "attachment_associations" in data:
            data["association_count"] = sum(map(len, data["attachment_associations"].values()))
            data["missing_attachments"] = data["association_count"] - sum(map(len, data["attachment_ledgers"].values()))
    else:
        if "deferred" in data:
            data["deferred"] = [name for name in data["deferred"] if not gone(name)]
        if "member_generations" in coverage:
            coverage["member_generations"] = {name: version for name, version in coverage["member_generations"].items()
                                              if name in data["revisions"]}
        if "codex_inventory" in coverage:
            if __package__:
                from .session_files import codex_inventory
            else:
                from session_files import codex_inventory
            coverage["codex_inventory"] = codex_inventory(data["revisions"])
        if "codex-projection" in coverage:
            coverage["codex-projection"] = sum(Path(name).name == "projection.jsonl" and
                                               name.startswith("codex-projection/") for name in data["revisions"])
        history = session_tree.CLAUDE_HISTORY
        if history in rewritten and "claude_history" in coverage.get("mac_conversations", {}):
            coverage["mac_conversations"]["claude_history"] = session_tree.claude_census(
                rewritten[history], data["revisions"][history])
        coverage.pop("purge_unresolved", None)
        if unresolved:
            coverage["purge_unresolved"] = sorted(fingerprint(name) for name in unresolved)
    if coverage or "coverage" in data:
        data["coverage"] = coverage
