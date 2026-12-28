"""Preview or erase the listed sessions on the machine that recorded them.

SCOPE is the archive's hashed scope. Codex sessions go through `codex delete`.
BB's own files are only reported, because BB deletes them with the thread.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "exporters")]

import purge_filter
from purge_filter import BRIDGE, HISTORIES, PROVIDERS, TARGET, UNRESOLVED, fingerprint, session_token
from removal_files import content, work as handle_files
import session_files

# Every folder here in which a BB provider keeps state about a session.
STATE = (".bb", ".pi", ".codex", ".claude", ".local/share")
# Programs, source checkouts and caches, none of them named after a session.
SKIP = {"node_modules", ".git", "app-versions", "worktrees", "install-cache"}
# Each folder in here is one thread's own. Another thread's files are not ours
# to judge, and the collector's selectors already cover sessions kept there.
PER_THREAD = {".bb/thread-storage", ".bb/plugins/environment-personal-workspace/host-data/workspaces"}
CODEX_STORES = (".codex/*.sqlite", ".codex/sqlite/*.sqlite")


def names_session(name, tokens):
    """The thread's session that a file or folder is named after, if any."""
    for found in purge_filter.MENTION.findall(name.encode()):
        found = found.decode()
        plain = name.split(".")[0]
        if (plain == found or plain.endswith(("_" + found, "-" + found))) and any(
                session_token(p, found) in tokens for p in ("bb", *PROVIDERS)):
            return found
    return None


def survey(home, rules, scope, scratch=None):
    """List what the thread still has here, and what could not be read or settled."""
    tokens, items, problems = set(scope["tokens"]), {}, {}

    def problem(store, reason, path):
        problems.setdefault((store, reason), set()).add(str(path))

    files, databases, coverage = session_files.discover(home, rules)
    for selector in coverage.get("blocked_selectors", ()):
        problem("files", "unreadable", selector)
    databases |= {p.relative_to(home) for pattern in CODEX_STORES for p in home.glob(pattern)}
    streams = [(rel.as_posix(), home / rel) for rel in sorted(files - databases) if (home / rel).is_file()]
    readable = []
    for name, path in streams:
        if os.access(path, os.R_OK):
            readable.append((name, path))
        else:
            problem("files", "unreadable", name)
    everyone = purge_filter.with_children(tokens, readable)
    codex, hits = {}, {}

    for name, path in readable:
        if name in HISTORIES:
            continue
        verdict = purge_filter.classify(tokens, "native", name, path, path=path)
        if everyone != tokens and verdict != TARGET and name.endswith(".jsonl") and (
                said := purge_filter.declared_identity(path)) and session_token(*said) in everyone:
            problem("sessions", "started by a listed session but not listed", ":".join(said))
        if verdict == TARGET:
            hits[name] = purge_filter.declared_identity(path) if name.endswith(".jsonl") else None
        elif verdict == UNRESOLVED:
            problem("files", "unsettled owner", name)

    def denied(error):
        if not isinstance(error, FileNotFoundError):
            problem("files", "unreadable", Path(error.filename).relative_to(home))

    for root in STATE:
        for folder, folders, leaves in os.walk(home / root, onerror=denied):
            folders[:] = sorted(d for d in folders if d not in SKIP)
            for leaf in [*folders, *leaves]:
                found = names_session(leaf, tokens)
                name = (Path(folder) / leaf).relative_to(home).as_posix()
                if found and name not in hits and name not in problems.get(("files", "unsettled owner"), ()):
                    hits[name] = ("codex", found) if root == ".codex" else None
                if found and leaf in folders:
                    folders.remove(leaf)
            if Path(folder).relative_to(home).as_posix() in PER_THREAD:
                folders.clear()

    wanted = set(scope.get("attachments", ()))
    for path in sorted((home / ".bb/attachments").rglob("*")) if wanted else ():
        if path.is_file() and fingerprint("attachment", content(path)) in wanted:
            # Another thread may have sent the same bytes. BB knows, this does not.
            problem("bb", "BB keeps these attachment bytes and has no command to delete them", path.relative_to(home))

    for name, owner in hits.items():
        inside = next((other for other in hits if name.startswith(other + "/")), None)
        if inside:
            continue
        if name.startswith((".codex/sessions/", ".codex/archived_sessions/")):
            if owner and owner[0] == "codex":
                codex.setdefault(owner[1], []).append(content(home / name))
            else:
                problem("codex", "not a Codex session file", name)
        elif name.startswith(".bb/") and not (home / name).is_file():
            problem("bb", "BB keeps this folder for the thread", name)
        elif name.startswith(".bb/") and not BRIDGE.fullmatch(name) and not name.startswith(".bb/plugins/"):
            problem("bb", "BB keeps this file for the thread", name)
        else:
            items[name] = dict(store=name.split("/")[0].lstrip("."), action="delete", pin=content(home / name))

    for rel in sorted(databases):
        name = rel.as_posix()
        store = "codex" if name.startswith(".codex/") else "database"
        try:
            with session_files.sqlite_source_copy(home / rel, scratch) as copy, \
                    closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as db:
                db.text_factory = lambda b: b.decode(errors="surrogateescape")
                shared = purge_filter.SharedDatabase(db, tokens)
                owned, strange = shared.owned(), shared.unexplained()
                if store == "codex":
                    for session in shared.sessions():
                        if session_token("codex", session) in tokens:
                            codex.setdefault(session, [])
                        else:
                            problem("sessions", "started by a listed session but not listed", "codex:" + session)
                if strange or owned and store != "codex":
                    problem(store, "rows only its own program can remove", name)
                elif owned:
                    items[name] = dict(store="codex", action="codex", pin=fingerprint(sorted(owned.items())))
        except (OSError, sqlite3.Error, session_files.Changed):
            problem(store, "unreadable", name)
    for name in sorted(HISTORIES):
        path = home / name
        if path.is_file():
            with path.open("rb") as stream:
                lines = [line for line in stream if (owner := purge_filter.history_owner(name, line))
                         and session_token(*owner) in tokens]
            if lines:
                items[name] = dict(store="history", action="edit", pin=hashlib.sha256(b"".join(lines)).hexdigest())
    for session, seen in codex.items():
        items["codex session " + session] = dict(store="codex", action="codex", pin=session, seen=sorted(seen))
    return dict(items=items, tokens=sorted(tokens), problems=[
        dict(store=store, reason=reason, paths=sorted(paths)) for (store, reason), paths in sorted(problems.items())])


def rewrite_live(path, name, tokens):
    """Drop the thread's lines while other sessions may still append to the file."""
    def owned(line):
        owner = purge_filter.history_owner(name, line)
        return bool(owner) and session_token(*owner) in tokens

    with path.open("rb") as old, tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as new:
        os.fchmod(new.fileno(), path.stat().st_mode & 0o7777)
        new.writelines(line for line in old if not owned(line))
        new.flush()
        os.fsync(new.fileno())
        os.replace(new.name, path)
        # A session that opened the old file just before the swap wrote here.
        with path.open("ab") as late:
            late.writelines(line for line in old if not owned(line))


def erase(home, found):
    """Remove exactly the approved items. Return what a program said when it failed."""
    tokens, errors = set(found["tokens"]), set()
    # Codex first. It leaves some folders named after a session behind.
    for name, item in sorted(found["items"].items(), key=lambda pair: pair[1]["action"] != "codex"):
        path = home / name
        if item["action"] == "delete":
            if handle_files(dict(apply=True, rows=[dict(path=str(path), pin=item["pin"])]))[0] not in ("deleted", "missing"):
                raise ValueError("A file changed after the preview")
        elif item["action"] == "edit":
            rewrite_live(path, name, tokens)
        elif name.startswith("codex session "):
            done = subprocess.run(["codex", "delete", "--force", item["pin"]], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                  env=dict(os.environ, HOME=str(home), CODEX_HOME=str(home / ".codex")))
            if done.returncode:
                errors.add("codex delete: " + (done.stderr.decode(errors="replace").strip().splitlines() or ["failed"])[-1])
    return sorted(errors)


def unapproved(found, approved):
    """Items that differ from the approved ones. Codex's own row counts move as it deletes."""
    return [name for name, item in found["items"].items() if name not in approved
            or item["action"] != approved[name]["action"]
            or item["pin"] != approved[name]["pin"] and not (item["action"] == "codex" and "/" in name)
            or not set(item.get("seen", ())) <= set(approved[name].get("seen", ()))]


def purge(home, rules, scope, approved, scratch=None):
    """Erase what is left of the approved items, then look again."""
    found = survey(home, rules, scope, scratch)
    if unapproved(found, approved):
        raise ValueError("The files on this machine changed. Review the current list")
    if found["items"]:
        errors = erase(home, found)
        # Codex also fails on a session it has already removed. Only what is left counts.
        found = survey(home, rules, scope, scratch)
        if found["items"]:
            found["errors"] = errors
    return found
