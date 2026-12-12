"""Save and independently verify a consistent Recoll checkpoint using the configured restic repository."""
import argparse
import fcntl
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from archive_index import HEX
from receive_search_receipt import require_populated_index

TAG = "agent-session-search-checkpoint"
NAME = "agent-session-search-checkpoint.tar"


def members(work):
    files = [work / n for n in ("profiles.json", "reference.json", "config/recoll.conf")]
    capture = work / "local-capture.json"
    index = work / "local-index.json"
    if (work / "pending").exists():
        raise ValueError("Cannot checkpoint a pending publication")
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        local = {row[0] for row in db.execute("SELECT snapshot FROM attestations WHERE proof='local'")}
    if local or capture.exists() or index.exists():
        key = json.loads(capture.read_bytes())["capture"]
        if key not in local or key != json.loads(index.read_bytes())["capture"]:
            raise ValueError("Cannot checkpoint an index behind the local capture")
        # The controller collects original inputs and the immutable object
        # store separately. Preserve the matching heads alongside SQLite.
        files.extend((capture, index))
    for n in ("daily-marker-reference.json", "config/mimemap", "config/mimeconf", "config/ptrans",
              "config/backends", "config/mimeview"):
        if (work / n).is_file():
            files.append(work / n)
    files.extend((work / "config/xapiandb").glob("*.glass"))
    files.append(work / "config/xapiandb/iamglass")
    files.extend(f for f in (work / "applied").glob("*") if HEX.fullmatch(f.name))
    for file in sorted(files):
        if file.resolve(strict=True) != file or not file.is_file():
            raise ValueError("Invalid checkpoint member")
        yield file


def generation(work):
    h = hashlib.sha256()
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        for table in ("publications", "attestations", "files", "search_files"):
            for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                h.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
    for file in members(work):
        h.update(str(file.relative_to(work)).encode() + b"\0")
        if "xapiandb" in file.parts:
            stat = file.stat()
            h.update(f"{stat.st_size}/{stat.st_mtime_ns}".encode())
        else:
            h.update(file.read_bytes())
    return h.hexdigest()


class MeasuredReader:
    def __init__(self, source):
        self.source = source
        self.digest = hashlib.sha256()

    def read(self, size):
        data = self.source.read(size)
        self.digest.update(data)
        return data


def export(work, expected, output):
    require_populated_index(work)
    if generation(work) != expected:
        raise ValueError("Published index changed while scheduling its checkpoint")
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        locator = Path(tmp) / "locations.db"
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as src, closing(sqlite3.connect(locator)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("Locator integrity check failed")
        checks = {}
        with tarfile.open(fileobj=output, mode="w|") as tar:
            for file in [locator, *members(work)]:
                name = "locations.db" if file == locator else str(file.relative_to(work))
                info = tar.gettarinfo(str(file), arcname=name)
                with file.open("rb") as source:
                    stream = MeasuredReader(source)
                    tar.addfile(info, stream)
                    checks[name] = stream.digest.hexdigest()
            content = json.dumps(dict(generation=expected, members=checks), sort_keys=True).encode()
            info = tarfile.TarInfo("checkpoint.json")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))


def verify(stream, expected):
    actual = {}
    manifest = None
    with tarfile.open(fileobj=stream, mode="r|*") as tar:
        for item in tar:
            name = Path(item.name)
            if not item.isreg() or name.is_absolute() or ".." in name.parts or item.name in actual or manifest is not None:
                raise ValueError("Unexpected checkpoint member")
            with tar.extractfile(item) as data:
                if item.name == "checkpoint.json":
                    manifest = json.load(data)
                else:
                    actual[item.name] = hashlib.file_digest(data, "sha256").hexdigest()
    while stream.read(1024 * 1024):
        pass
    if manifest != dict(generation=expected, members=actual) or not {"locations.db","config/xapiandb/iamglass","profiles.json","reference.json"} <= actual.keys():
        raise ValueError("Checkpoint readback differs from the writer manifest")
    return len(actual)


def save(config):
    restic, reader = config["restic_command"], config["reader_command"]
    gen = subprocess.check_output([*reader, "checkpoint-state"], text=True).strip()
    if not HEX.fullmatch(gen):
        raise ValueError("Invalid checkpoint generation")
    tag = "index-generation:" + gen
    snapshots = json.loads(subprocess.check_output([*restic, "snapshots", "--json", "--tag", TAG + "," + tag])) or []
    snapshot = next((r["id"] for r in snapshots if {TAG, tag}.issubset(r["tags"])), None)
    if not snapshot:
        with tempfile.TemporaryFile() as log:
            subprocess.run([*restic, "backup", "--json", "--tag", TAG, "--tag", tag, "--stdin-filename", NAME,
                            "--stdin-from-command", "--", *reader, "checkpoint-export-" + gen], stdout=log, check=True)
            log.seek(0)
            snapshot = next(r["snapshot_id"] for r in map(json.loads, log) if r.get("message_type") == "summary")
    with subprocess.Popen([*restic, "dump", snapshot, "/" + NAME], stdout=subprocess.PIPE) as read:
        count = verify(read.stdout, gen)
        if read.wait():
            raise RuntimeError("Checkpoint repository read failed")
    return dict(snapshot=snapshot, generation=gen, checked_members=count)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--save", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.config.read_bytes())
    os.umask(0o077)
    if args.save:
        print(json.dumps(save(config)))
    else:
        work = Path(config["work"])
        command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
        with (work / "locations.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            if command == "checkpoint-state":
                print(generation(work))
            elif command.startswith("checkpoint-export-") and HEX.fullmatch(command.removeprefix("checkpoint-export-")):
                export(work, command.removeprefix("checkpoint-export-"), sys.stdout.buffer)
            else:
                raise SystemExit("Invalid checkpoint request")
