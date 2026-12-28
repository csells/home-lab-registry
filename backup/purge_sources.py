#!/usr/bin/env python3
"""Preview or erase a purged thread on the machine that recorded it.

Run as the user who owns the files, after the library purge has settled which
sessions belong to the thread. SCOPE is that purge's hashed scope on stdin.
Codex sessions go through `codex delete`. BB's own files are only reported.
"""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "exporters")]

import purge_filter
from purge_filter import BRIDGE, HISTORIES, PROVIDERS, TARGET, UNRESOLVED, fingerprint, session_token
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


def content(path):
    """Pin a file, or a folder with everything in it."""
    if path.is_symlink():
        return fingerprint("link", os.readlink(path))
    if path.is_file():
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    return fingerprint("folder", [(str(p.relative_to(path)), content(p) if p.is_file() or p.is_symlink() else "")
                                  for p in sorted(path.rglob("*"))])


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
    tokens = purge_filter.with_children(tokens, readable)
    codex, hits = set(), {}

    for name, path in readable:
        if name in HISTORIES:
            continue
        verdict = purge_filter.classify(tokens, "native", name, path, path=path)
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
                codex.add(owner[1])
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
                    codex |= shared.sessions()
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
    for session in codex:
        items["codex session " + session] = dict(store="codex", action="codex", pin=session)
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
    """Remove exactly the previewed items."""
    tokens = set(found["tokens"])
    # Codex first. It leaves some folders named after a session behind.
    for name, item in sorted(found["items"].items(), key=lambda pair: pair[1]["action"] != "codex"):
        path = home / name
        if item["action"] == "delete":
            if not path.exists() and not path.is_symlink():
                continue
            if path.parent.resolve() != path.parent or content(path) != item["pin"]:
                raise ValueError("A file changed after the preview")
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
        elif item["action"] == "edit":
            rewrite_live(path, name, tokens)
        elif name.startswith("codex session "):
            subprocess.run(["codex", "delete", "--force", item["pin"]], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=dict(os.environ, HOME=str(home), CODEX_HOME=str(home / ".codex")))


def report(found, state, digest):
    stores = {}
    for name, item in sorted(found["items"].items()):
        stores.setdefault(item["store"], []).append(name)
    return dict(state=state, digest=digest, erase=stores, blocked=found["problems"])


def purge(home, rules, scope, apply=None, scratch=None):
    found = survey(home, rules, scope, scratch)
    digest = fingerprint(str(home), sorted((n, i["action"], i["pin"]) for n, i in found["items"].items()))
    if not found["items"]:
        return report(found, "blocked" if found["problems"] else "erased", digest)
    if apply is None:
        return report(found, "preview", digest)
    if apply != digest:
        raise ValueError("The files changed. Review the current preview")
    erase(home, found)
    left = survey(home, rules, scope, scratch)
    return report(left, "partial" if left["items"] else "blocked" if left["problems"] else "erased", digest)


def bb_state(thread):
    """BB must have deleted the thread, or it will keep writing to it."""
    result = subprocess.run(["bb", "thread", "show", thread], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.returncode == 0:
        return "present"
    return "deleted" if "404" in result.stderr + result.stdout else "unknown"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("thread")
    parser.add_argument("--rules", type=Path, required=True, help="the collector's private selectors for this machine")
    parser.add_argument("--apply", metavar="DIGEST")
    args = parser.parse_args()
    if not re.fullmatch("thr_[A-Za-z0-9_-]{1,160}", args.thread):
        raise ValueError("Expected one exact BB thread ID")
    scope = json.load(sys.stdin)
    if session_token("bb", args.thread) not in scope["tokens"]:
        raise ValueError("This scope belongs to another thread")
    state = bb_state(args.thread)
    if args.apply and state != "deleted":
        raise ValueError(f"Delete the thread in BB first (it is {state})")
    result = purge(Path.home().resolve(), json.loads(args.rules.read_bytes()), scope, args.apply)
    print(json.dumps(dict(result, bb_thread=state)))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Source purge: {error}")
