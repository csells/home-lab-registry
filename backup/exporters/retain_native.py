#!/usr/bin/env python3
"""Retain a native CLI hook and its observable transcript before the daily upload."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import uuid

from session_files import FileState, read_exact
from session_tree import extends


def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def retain(folder, path):
    current = folder / "latest.jsonl"
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        fresh = Path(tmp) / "new"
        checksum = read_exact(path, FileState.from_stat(path.lstat()), fresh)
        if current.exists() and extends(current, fresh):
            if current.stat().st_size == fresh.stat().st_size:
                return checksum
        elif current.exists():
            with current.open("rb") as stream:
                old = hashlib.file_digest(stream, "sha256").hexdigest()
            version = folder / (old + ".jsonl")
            if not version.exists():
                os.link(current, version)
                sync_dir(folder)
        with fresh.open("rb") as stream:
            os.fsync(stream.fileno())
        fresh.replace(current)
        sync_dir(folder)
        return checksum


def append_hook(folder, record):
    with (folder / "hooks.jsonl").open("ab") as stream:
        stream.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())


# Identifiers a new process inherits from whatever started it. Copy these names
# only: the same environment also holds access tokens.
INHERITED = {"BB_THREAD_ID": "bb", "CODEX_THREAD_ID": "codex", "CLAUDE_CODE_SESSION_ID": "claude-code"}
MARKER = "AGENT_ARCHIVE_SESSION"


def launch(agent, identity):
    """Every session above this one that the environment names."""
    found = {name + ":" + os.environ.get(key, "") for key, name in INHERITED.items()}
    found.add(os.environ.get(MARKER, ""))
    found.discard(agent + ":" + identity)
    return {"session": agent + ":" + identity, "inherited": sorted(v for v in found if re.fullmatch(r"[a-z-]{1,40}:[a-zA-Z0-9_-]{1,180}", v))}


def mark_shells(agent, identity):
    """Claude replaces its own ID in a nested Claude, so give its shells another one."""
    path = os.environ.get("CLAUDE_ENV_FILE")
    if agent == "claude-code" and path:
        with open(path, "a") as stream:
            stream.write(f"export {MARKER}={agent}:{identity}\n")


def run(agent, source_roots, spool, event):
    identity = event["session_id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,180}", identity):
        raise ValueError("Invalid hook session identity")
    if spool.resolve() != spool or any(not r.is_absolute() or r.resolve() != r for r in source_roots):
        raise ValueError("Use absolute archive and source paths without symlinks")
    spool.mkdir(parents=True, exist_ok=True, mode=0o700)
    if spool.stat().st_uid != os.getuid() or spool.stat().st_mode & 0o077:
        raise ValueError("Hook spool must be private and owned by the invoking account")
    folder = spool / agent / identity
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if folder.resolve() != folder:
        raise ValueError("Invalid hook spool directory")
    hook_id = uuid.uuid4().hex
    record = {"phase": "finished", "hook_id": hook_id,
              "hook": {"session_id": identity, "hook_event_name": event.get("hook_event_name")}, "observations": {}}
    with (folder / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = {"phase": "started", "hook_id": hook_id, "hook": event, "observations": {}}
        if event.get("hook_event_name") == "SessionStart":
            started["launch"] = launch(agent, identity)
            try:
                mark_shells(agent, identity)
            except OSError as problem:
                started["launch"]["unmarked"] = type(problem).__name__
        append_hook(folder, started)
        for directory in (folder, folder.parent, spool):
            sync_dir(directory)
        error = False
        for field in ("transcript_path", "agent_transcript_path"):
            value = event.get(field)
            if not value:
                continue
            path = Path(value).expanduser()
            if (not path.is_absolute() or path.resolve() != path or path.suffix != ".jsonl"
                    or not any(path.is_relative_to(root) for root in source_roots)):
                raise ValueError("Transcript is outside the enrolled native profile")
            destination = folder
            if field == "agent_transcript_path":
                child = event.get("agent_id", "")
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,150}", child):
                    raise ValueError("Invalid subagent identity")
                destination = folder / "subagents" / child
                destination.mkdir(parents=True, exist_ok=True)
                if destination.resolve() != destination:
                    raise ValueError("Invalid subagent spool path")
            try:
                record["observations"][field] = retain(destination, path)
            except FileNotFoundError:
                record["observations"][field] = "absent"
            except (OSError, RuntimeError):
                record["observations"][field] = "incomplete"
                error = True
        append_hook(folder, record)
        if error:
            raise RuntimeError("Native observation requires retry")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=("codex", "claude-code"), required=True)
    parser.add_argument("--source-root", type=Path, action="append", required=True)
    parser.add_argument("--spool", type=Path, required=True)
    parser.add_argument("--print-hooks", action="store_true", help="emit hook definitions for this enrolled profile")
    args = parser.parse_args()
    os.umask(0o077)
    if args.print_hooks:
        events = ["SessionStart", "UserPromptSubmit", "PostToolUse", "SubagentStop", "Stop",
                  "PreCompact", "PostCompact", "SessionEnd"]
        command = [sys.executable, str(Path(__file__).resolve()), "--agent", args.agent,
                   "--spool", str(args.spool.resolve())]
        for root in args.source_root:
            command.extend(["--source-root", str(root.resolve())])
        settings = {event: [{"hooks": [{"type": "command", "command": shlex.join(command)}]}] for event in events}
        print(json.dumps({"hooks": settings}, indent=2))
    else:
        run(args.agent, args.source_root, args.spool, json.load(sys.stdin))
