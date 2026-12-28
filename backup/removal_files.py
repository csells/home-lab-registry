"""Check or delete an exact list of files. Runs here, or on another machine through SSH.

Standard library only, because the whole source travels to the other machine.
Reads {"apply": bool, "rows": [{"path", "pin"}]} and answers one state per row.
With "describe" it answers the pin, size and Git status of each path instead.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def content(path):
    """Pin a file, or a folder with everything in it."""
    if path.is_symlink():
        return hashlib.sha256(b"link\0" + os.fsencode(os.readlink(path))).hexdigest()
    if path.is_file():
        with path.open("rb") as stream:
            digest = hashlib.sha256()
            while block := stream.read(1024 * 1024):
                digest.update(block)
            return digest.hexdigest()
    if not path.is_dir():
        raise OSError(f"Not a file or folder: {path}")
    digest = hashlib.sha256(b"folder\0")
    for entry in sorted(path.rglob("*")):
        leaf = entry.is_file() or entry.is_symlink()
        if not leaf and not entry.is_dir():
            raise OSError(f"Not a file or folder: {entry}")
        digest.update(json.dumps([str(entry.relative_to(path)), content(entry) if leaf else ""]).encode())
    return digest.hexdigest()


def state(row):
    path = Path(row["path"])
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        return "refused"
    try:
        path.lstat()
    except FileNotFoundError:
        return "missing"
    try:
        # An unreadable folder must not pass for an empty one.
        if path.is_dir() and not path.is_symlink():
            def fail(error):
                raise error
            for _ in os.walk(path, onerror=fail):
                pass
        return "same" if content(path) == row["pin"] else "changed"
    except OSError:
        return "unreadable"


def describe(row):
    path = Path(row["path"])
    if state(dict(row, pin="")) != "changed":
        return dict(state=state(dict(row, pin="")))
    leaves = [path] if not path.is_dir() or path.is_symlink() else [p for p in path.rglob("*") if p.is_file()]
    with open(path, "rb") if path.is_file() else open(os.devnull, "rb") as stream:
        database = stream.read(15) == b"SQLite format 3"
    try:
        tracked = bool(subprocess.run(["git", "-C", str(path.parent), "ls-files", "--", path.name], capture_output=True,
                                      stdin=subprocess.DEVNULL).stdout)
    except FileNotFoundError:
        # Without Git nobody can tell, so any file inside a repository counts.
        tracked = any((parent / ".git").exists() for parent in path.parents)
    return dict(state="present", pin=content(path), files=len(leaves), bytes=sum(p.lstat().st_size for p in leaves),
                tracked=tracked, database=database)


def work(request):
    if request.get("describe"):
        return [describe(row) for row in request["rows"]]
    states = [state(row) for row in request["rows"]]
    if request.get("apply") and set(states) <= {"same", "missing"}:
        for number, row in enumerate(request["rows"]):
            path = Path(row["path"])
            # Check again right before each deletion. An earlier one takes time.
            now = state(row)
            if now == "same":
                shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
                now = "deleted"
            states[number] = now
    return states


if __name__ == "__main__":
    json.dump(work(json.load(sys.stdin)), sys.stdout)
