#!/usr/bin/env python3
"""Read one JSON browse request on stdin in the Backrest controller's trust boundary."""
import base64
import codecs
import hashlib
from contextlib import contextmanager
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import shutil
import subprocess
import sys
import tarfile
import tempfile

CONFIG = Path("/opt/backrest/config/config.json")
TEXT_LIMIT = 512 * 1024
IMAGE_LIMIT = 8 * 1024 * 1024
ARCHIVE_LIMIT = 128 * 1024 * 1024
PAGE = 200
HOURLY_PREFIX = "session-hourly-"
ARCHIVES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")


class BrowseError(Exception):
    pass


def absolute(value):
    if not isinstance(value, str) or len(value) > 4096 or not value.startswith("/") or "\0" in value:
        raise BrowseError("Invalid archive path.")
    if value != "/" and any(p in ("", ".", "..") for p in value[1:].split("/")):
        raise BrowseError("Invalid archive path.")
    return value


@contextmanager
def restic(repo, *args):
    env = dict(os.environ)
    env.update(dict(entry.split("=", 1) for entry in repo.get("env", [])))
    for name in ("RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND"):
        env.pop(name, None)
    env.update(RESTIC_REPOSITORY=repo["uri"], RESTIC_PASSWORD=repo["password"], GOMAXPROCS="2", GOMEMLIMIT="100MiB")
    with subprocess.Popen(["/usr/bin/restic", "--no-lock", *args], env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def complete(proc):
    code = proc.wait()
    if code == 12:
        raise BrowseError("The backup controller could not unlock this repository with its configured credential.")
    if code != 0:
        raise BrowseError("The repository could not be read. Try again.")


def page(rows, req):
    term = req.get("filter", "")
    offset = req.get("offset", 0)
    if not isinstance(term, str) or len(term) > 256 or type(offset) is not int or offset < 0:
        raise BrowseError("Invalid page.")
    rows = [r for r in rows if term.casefold() in r["name"].casefold()]
    return {"entries": rows[offset:offset+PAGE], "total": len(rows)}


def browsable(config):
    """Keep hourly payloads and markers private before commit and after retirement."""
    repos = config["repos"]
    private = {r["uri"] for r in repos if r["id"].startswith(HOURLY_PREFIX)}
    return [r for r in repos if not r["id"].startswith(HOURLY_PREFIX) and r.get("uri") not in private]


def roots(config):
    rows = []
    for repo in browsable(config):
        ident = repo["id"]
        plans = [p for p in config["plans"] if p["repo"] == ident]
        for p in plans:
            rows.append({"name": p["id"], "repo": ident, "plan": p["id"], "kind": "plan"})
        if len(plans) != 1:
            rows.append({"name": ident + " · other snapshots", "repo": ident, "plan": "", "kind": "manual"})
    return sorted(rows, key=lambda r: r["name"].casefold())


def versions(repo, config, plan):
    with restic(repo, "snapshots", "--json") as proc:
        raw = proc.stdout.read()
        complete(proc)
        snaps = json.loads(raw) or []
    plans = {p["id"] for p in config["plans"] if p["repo"] == repo["id"]}
    if plan not in plans and (plan or len(plans) == 1):
        raise BrowseError("Unknown backup plan.")
    rows = []
    for s in sorted(snaps, key=lambda s: s["time"], reverse=True):
        tags = s.get("tags") or []
        owners = {t[5:] for t in tags if t.startswith("plan:")} & plans
        if len(plans) != 1 and ((plan and plan not in owners) or (not plan and owners)):
            continue
        paths = s.get("paths") or []
        # Begin at the parent so a snapshot of a single file also opens correctly.
        root = os.path.commonpath(paths) if paths and all(v.startswith("/") for v in paths) else "/"
        if len(paths) == 1:
            root = str(PurePosixPath(root).parent)
        rows.append({"name": " ".join([s["time"], s["id"][:8], *tags]), "id": s["id"],
                     "time": s["time"], "tags": tags, "root": root, "kind": "snapshot"})
    return rows


def nodes(repo, snapshot, path):
    with restic(repo, "ls", "--json", snapshot, "--", path) as proc:
        for line in proc.stdout:
            node = json.loads(line)
            if node.get("struct_type") == "node":
                yield node
        complete(proc)


def entry(name, path, kind, size):
    if kind == "file" and name.lower().endswith(ARCHIVES):
        kind = "archive"
    return {"name": name, "path": path, "kind": kind, "bytes": size}


def preview(stream, size, chunk=0):
    if type(chunk) is not int or chunk < 0 or chunk * TEXT_LIMIT >= max(1, size):
        raise BrowseError("Invalid text page.")
    prefix = stream.read(min(size, 16))
    mime = None
    for signature, media in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                             (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif")):
        if prefix.startswith(signature):
            mime = media
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP":
        mime = "image/webp"
    if mime and size > IMAGE_LIMIT:
        return {"kind": "unavailable", "message": "This image exceeds the 8 MiB preview limit.", "bytes": size}
    offset = chunk * TEXT_LIMIT
    if offset and mime:
        raise BrowseError("Images have a single preview.")
    limit = IMAGE_LIMIT if mime else TEXT_LIMIT
    length = min(size - offset, limit)
    if offset:
        # A page starts at the beginning of a UTF-8 character split by the boundary.
        remaining = offset - 3 - len(prefix)
        while remaining > 0:
            block = stream.read(min(remaining, 64 * 1024))
            if not block:
                raise BrowseError("The file ended before its recorded size.")
            remaining -= len(block)
        context = stream.read(3 + length)
        if len(context) != 3 + length:
            raise BrowseError("The file ended before its recorded size.")
        start = 3
        while start and context[start] & 0xc0 == 0x80:
            start -= 1
        data = context[start:]
    else:
        data = prefix + stream.read(length - len(prefix))
        if len(data) != length:
            raise BrowseError("The file ended before its recorded size.")
    if mime:
        return {"kind": "image", "mime": mime, "data": base64.b64encode(data).decode(), "bytes": size}
    if b"\0" not in data:
        try:
            text = codecs.getincrementaldecoder("utf-8")().decode(data, final=offset + length == size)
            return {"kind": "text", "text": text, "bytes": size, "more": offset + length < size}
        except UnicodeDecodeError:
            pass
    return {"kind": "unavailable", "message": "Binary file. An inline preview is unavailable.", "bytes": size}


def packed(stream, req):
    target = absolute(req.get("member", "/"))
    rows = {}
    found = target == "/"
    size = 0
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for count, item in enumerate(archive):
            size += max(512, item.size)
            if size > 512 * 1024 * 1024 or count >= 100000:
                raise BrowseError("This archive exceeds the inspection limit.")
            rel = PurePosixPath(item.name)
            if rel.is_absolute() or ".." in rel.parts or not rel.parts:
                continue
            name = "/" + rel.as_posix()
            if name == target:
                found = True
                if req["op"] == "preview" and item.isfile():
                    return preview(archive.extractfile(item), item.size, req.get("chunk", 0))
            head = target.rstrip("/") + "/"
            if not name.startswith(head):
                continue
            found = True
            child, slash, _ = name[len(head):].partition("/")
            kind = "dir" if slash or item.isdir() else "file" if item.isfile() else "special"
            rows[child] = {"name": child, "path": head+child, "kind": kind, "bytes": None if slash else item.size}
    if not found or req["op"] != "list":
        raise BrowseError("Archive member is unavailable.")
    return page(sorted(rows.values(), key=order), req)


def order(row):
    return (row["kind"] != "dir", row["name"].casefold(), row["name"])


def collection(req, configured):
    if not configured or not Path(configured).is_absolute():
        raise BrowseError("The session collection is unavailable.")
    root = Path(configured).resolve(strict=True)
    path = absolute(req.get("path", "/"))
    target = root / path.lstrip("/")
    if target.resolve(strict=True) != target or not root.is_dir():
        raise BrowseError("Invalid collection path.")
    op = req["op"]
    if op == "collection-preview" and target.is_file():
        with target.open("rb") as stream:
            return preview(stream, os.fstat(stream.fileno()).st_size, req.get("chunk", 0))
    if not target.is_dir():
        raise BrowseError("This session folder is unavailable.")
    if op == "collection-list":
        rows = []
        for item in target.iterdir():
            if item.is_symlink() or not (item.is_dir() or item.is_file()):
                continue
            rows.append({"name": item.name, "path": "/" + item.relative_to(root).as_posix(),
                         "kind": "dir" if item.is_dir() else "file", "bytes": item.stat().st_size})
        result = page(sorted(rows, key=order), req)
        if target == root:
            report = root.parent / "session-coverage.json"
            if report.is_file() and not report.is_symlink():
                result["coverage"] = [v["reconciliation"] for v in json.loads(report.read_bytes()).values()
                                      if "reconciliation" in v]
        return result
    if op != "collection-search":
        raise BrowseError("Unknown session operation.")
    query = req.get("query")
    if not isinstance(query, str) or not 2 <= len(query.strip()) <= 256 or any(ord(c) < 32 for c in query):
        raise BrowseError("Enter between 2 and 256 characters of text.")
    binary = shutil.which("rg")
    if not binary:
        raise BrowseError("The session search executable is unavailable.")
    with subprocess.Popen([binary, "--no-config", "--threads", "2", "--hidden", "--no-ignore",
                           "--fixed-strings", "--ignore-case", "--files-with-matches", "--null",
                           "--", query, "."], cwd=target, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            data = proc.communicate(timeout=90)[0]
        finally:
            if proc.poll() is None:
                proc.kill()
    if proc.returncode not in (0, 1):
        raise BrowseError("Search could not read the whole folder.")
    rows = []
    for rel in data.split(b"\0"):
        if rel:
            item = target / os.fsdecode(rel)
            rows.append({"name": item.relative_to(target).as_posix(), "kind": "file",
                         "path": "/" + item.relative_to(root).as_posix()})
    return page(sorted(rows, key=order), req)


def browse(req, config):
    op = req["op"]
    if op == "roots":
        return page(roots(config), req)
    repo = next((r for r in browsable(config) if r["id"] == req.get("repo")), None)
    if not repo:
        raise BrowseError("Unknown backup repository.")
    if op == "versions":
        return page(versions(repo, config, req.get("plan")), req)
    sid = req["snapshot"]
    if op not in ("list", "preview") or not isinstance(sid, str) or not re.fullmatch("[0-9a-f]{64}", sid):
        raise BrowseError("Invalid snapshot request.")
    path = absolute(req["path"])
    if op == "list" and "member" not in req:
        rows = []
        exists = path == "/"
        for n in nodes(repo, sid, path):
            if n["path"] == path:
                exists = n["type"] == "dir"
            elif str(PurePosixPath(n["path"]).parent) == path:
                rows.append(entry(n["name"], n["path"], n["type"], n.get("size")))
                exists = True
        if not exists:
            raise BrowseError("This folder is unavailable in the snapshot.")
        return page(sorted(rows, key=order), req)
    node = next((n for n in nodes(repo, sid, path) if n["path"] == path), None)
    if not node or node["type"] != "file":
        raise BrowseError("A regular snapshot file is required.")
    size = node["size"]
    if "prompt" in req:
        with prompt_bytes(repo, sid, path, req["prompt"]) as part:
            return preview(part, os.fstat(part.fileno()).st_size, req.get("chunk", 0))
    if "member" in req and (not path.lower().endswith(ARCHIVES) or size > ARCHIVE_LIMIT):
        raise BrowseError("Tar previews support archives up to 128 MiB.")
    with restic(repo, "dump", sid, "--", path) as proc:
        result = packed(proc.stdout, req) if "member" in req else preview(proc.stdout, size, req.get("chunk", 0))
        if "member" not in req and result["kind"] != "unavailable" and not result.get("more"):
            complete(proc)
        return result


UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def prompt_id(line):
    try:
        row = json.loads(line)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if isinstance(row, dict) and "display" in row:
        identity = row.get("sessionId")
        if isinstance(identity, str) and UUID.fullmatch(identity):
            return identity
    return None


def project(stream, destination, identity, source_pin, pin):
    if not UUID.fullmatch(identity) or not DIGEST.fullmatch(source_pin) or not DIGEST.fullmatch(pin):
        raise ValueError("Invalid prompt history pin")
    source = hashlib.sha256()
    selected = hashlib.sha256()
    for line in stream:
        source.update(line)
        if prompt_id(line) == identity:
            selected.update(line)
            destination.write(line)
    if not destination.tell() or source.hexdigest() != source_pin or selected.hexdigest() != pin:
        raise ValueError("Prompt history differs from verified source")


@contextmanager
def prompt_bytes(repo, sid, path, descriptor):
    if repo["id"] != "agent-conversation-archive" or descriptor["path"] != path or PurePosixPath(path).name != "history.jsonl":
        raise BrowseError("Invalid prompt history source.")
    with tempfile.TemporaryFile() as part:
        with restic(repo, "dump", sid, "--", path) as proc:
            project(proc.stdout, part, descriptor["identity"], descriptor["source_pin"], descriptor["pin"])
            complete(proc)
        part.seek(0)
        yield part


def write_session_member(request, config, dest):
    """Read the regular archive member resolved by the session index in one dump."""
    if request.get("repo") != "agent-conversation-archive":
        raise BrowseError("Invalid session repository.")
    sid = request["snapshot"]
    if not isinstance(sid, str) or not re.fullmatch("[0-9a-f]{64}", sid):
        raise BrowseError("Invalid snapshot.")
    path = absolute(request["path"])
    repo = next((r for r in browsable(config) if r["id"] == request["repo"]), None)
    if repo is None:
        raise BrowseError("Unknown backup repository.")
    node = next((n for n in nodes(repo, sid, path) if n["path"] == path), None)
    if not node or node["type"] != "file":
        raise BrowseError("Expected a regular archive member.")
    if "prompt" in request:
        with prompt_bytes(repo, sid, path, request["prompt"]) as part:
            shutil.copyfileobj(part, dest, 1024 * 1024)
        return
    with restic(repo, "dump", sid, "--", path) as proc:
        shutil.copyfileobj(proc.stdout, dest, 1024 * 1024)
        complete(proc)


def main():
    def expired(signum, frame):
        raise TimeoutError("Backup read timed out")

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(100)
    try:
        data = sys.stdin.buffer.readline(16385)
        if len(data) > 16384:
            raise BrowseError("Request too large.")
        req = json.loads(data)
        if req.get("op") == "read-session-member":
            write_session_member(req, json.loads(CONFIG.read_bytes()), sys.stdout.buffer)
            return
        if req.get("op") in ("collection-list", "collection-search", "collection-preview"):
            result = collection(req, os.environ.get("ARCHIVE_SESSION_COLLECTION"))
        else:
            result = browse(req, json.loads(CONFIG.read_bytes()))
    except BrowseError as err:
        if isinstance(locals().get("req"), dict) and req.get("op") == "read-session-member":
            raise SystemExit(1) from None
        result = {"error": str(err)}
    except (ValueError, TypeError, KeyError, OSError, subprocess.TimeoutExpired, tarfile.TarError, EOFError):
        if isinstance(locals().get("req"), dict) and req.get("op") == "read-session-member":
            raise SystemExit(1) from None
        result = {"error": "Unable to read the requested backup."}
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
