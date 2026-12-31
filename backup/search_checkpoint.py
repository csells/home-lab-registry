"""Save and independently verify a consistent Recoll checkpoint using the configured restic repository."""
import argparse
import fcntl
import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from archive_index import FOLDED, HEX, extra_indexes, segments
from receive_search_receipt import local_library, require_populated_index

TAG = "agent-session-search-checkpoint"
NAME = "agent-session-search-checkpoint.tar"


def require_persistent_source(config):
    """Check the local writer's own registered service before controller access."""
    work = Path(config["work"])
    if not (work / "local-capture.json").exists() and "library" not in config:
        return  # Existing encrypted receipt index.
    service = config.get("service_id")
    if not service:
        raise ValueError("Missing local archive service identity")
    command = config["producer_inventory"]["registry_list_command"]
    if not isinstance(command, list) or not command:
        raise ValueError("Missing registry inventory command")
    records = json.loads(subprocess.check_output(command, timeout=60))["services"]
    matches = [r["spec"] for r in records if r["id"] == service]
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous archive service")
    record = matches[0]
    capabilities = set(record["capabilities"])
    resources = record.get("resources")
    if (record.get("lifecycle") != "active" or "agent-session-index" not in capabilities
            or any(c.endswith("-staging") for c in capabilities)
            or not isinstance(resources, dict) or resources.get("lease_id")):
        raise ValueError("Ineligible archive service for encrypted checkpoint")


def members(work):
    from thread_purge import require_idle
    require_idle(work)
    files = [work / n for n in ("profiles.json", "reference.json", "config/recoll.conf")]
    capture = work / "local-capture.json"
    index = work / "local-index.json"
    if ((work / "pending").exists() or (work / "drive-pending.json").exists()
            or (work / "config/xapiandb" / FOLDED).exists()):
        raise ValueError("Cannot checkpoint a pending publication")
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        local = {row[0] for row in db.execute("SELECT snapshot FROM attestations WHERE proof='local'")}
        indexes = extra_indexes(work / "config", segments(db))
    if local or capture.exists() or index.exists():
        key = json.loads(capture.read_bytes())["capture"]
        if key not in local or key != json.loads(index.read_bytes())["capture"]:
            raise ValueError("Cannot checkpoint an index behind the local capture")
        # Both the derived checkpoint and the full archive need these heads.
        files.extend((capture, index))
    for n in ("daily-marker-reference.json", "drive-index.json", "config/mimemap", "config/mimeconf", "config/ptrans",
              "config/backends", "config/mimeview"):
        if (work / n).is_file():
            files.append(work / n)
    for index in [work / "config/xapiandb", *map(Path, indexes)]:
        files.extend(index.glob("*.glass"))
        files.append(index / "iamglass")
    files.extend(f for f in (work / "applied").glob("*") if HEX.fullmatch(f.name))
    for file in sorted(files):
        if file.resolve(strict=True) != file or not file.is_file():
            raise ValueError("Invalid checkpoint member")
        yield file


def generation(work):
    from thread_purge import exclusions
    h = hashlib.sha256()
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        for table in ("publications", "attestations", "files", "search_files"):
            for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                h.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
        for table in ("session_fields", "search_versions", "turn_settings", "session_objects", "turn_ranges", "turn_events",
                      "revision_format", "revision_info", "revision_links", "revision_facts", "revision_stream_inputs"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                h.update(table.encode())
                order = {"revision_links": "1,2,3,4,5", "revision_facts": "1,2,3,4,5",
                         "revision_format": "1"}.get(table, "1,2,3,4")
                for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                    h.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
        for token in sorted(exclusions(db)):
            h.update(b"excluded:" + token.encode() + b"\n")
        for key, locations in segments(db).items():
            h.update(json.dumps([key, sorted(locations)]).encode() + b"\n")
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


def export(work, expected, output, *, library=None):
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
        entries = {"locations.db": locator, **{str(p.relative_to(work)): p for p in members(work)}}
        if library is not None:
            import archive_payload as payload
            mapping, sources = payload.plan(work, library)
            manifest = Path(tmp) / payload.MAP
            manifest.write_text(json.dumps(mapping, sort_keys=True))
            entries[payload.MAP] = manifest
            entries.update({payload.PREFIX + pin: sources[pin] for pin in sorted(sources)})
        with tarfile.open(fileobj=output, mode="w|", dereference=True) as tar:
            for name, file in entries.items():
                info = tar.gettarinfo(str(file), arcname=name)
                with file.open("rb") as source:
                    stream = MeasuredReader(source)
                    tar.addfile(info, stream)
                    checks[name] = stream.digest.hexdigest()
                    if (library is not None and name.startswith(payload.PREFIX)
                            and checks[name] != name.removeprefix(payload.PREFIX)):
                        raise ValueError("Archive source differs from its expected digest")
            content = json.dumps(dict(generation=expected, members=checks), sort_keys=True).encode()
            info = tarfile.TarInfo("checkpoint.json")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))


def verify(stream, expected, *, restore=None, archive=None, destination=None):
    """Restore only caller-selected members to explicit private scratch paths."""
    restore = restore or {}
    actual = {}
    manifest = None
    mapping = None
    if archive is not None:
        import archive_payload as payload
    with tarfile.open(fileobj=stream, mode="r|*") as tar:
        for item in tar:
            name = Path(item.name)
            if not item.isreg() or name.is_absolute() or ".." in name.parts or item.name in actual or manifest is not None:
                raise ValueError("Unexpected checkpoint member")
            if destination and item.name not in ("checkpoint.json", "archive-map.json"):
                restore[item.name] = destination(item.name)
            with tar.extractfile(item) as data:
                if item.name == "checkpoint.json":
                    manifest = json.load(data)
                elif archive is not None and item.name == payload.MAP:
                    content = data.read()
                    actual[item.name] = hashlib.sha256(content).hexdigest()
                    mapping = json.loads(content)
                elif item.name in restore:
                    digest = hashlib.sha256()
                    with restore[item.name].open("xb") as out:
                        while chunk := data.read(1024 * 1024):
                            digest.update(chunk)
                            out.write(chunk)
                    actual[item.name] = digest.hexdigest()
                else:
                    actual[item.name] = hashlib.file_digest(data, "sha256").hexdigest()
    while stream.read(1024 * 1024):
        pass
    if manifest != dict(generation=expected, members=actual) or not {"locations.db","config/xapiandb/iamglass","profiles.json","reference.json"} <= actual.keys():
        raise ValueError("Checkpoint readback differs from the writer manifest")
    if not restore.keys() <= actual.keys():
        raise ValueError("Missing requested checkpoint members")
    if archive is not None:
        if not mapping or not {"local-capture.json", "local-index.json"} <= actual.keys():
            raise ValueError("Missing archive recovery map or publication heads")
        payload.validate(mapping, {k.removeprefix(payload.PREFIX): v for k, v in actual.items()
                                   if k.startswith(payload.PREFIX)})
        archive.update(mapping)
    for name, path in restore.items():
        with path.open("rb") as check:
            if hashlib.file_digest(check, "sha256").hexdigest() != actual[name]:
                raise ValueError("Restored file differs from checkpoint")
    return len(actual)


def save(config, *, full=False, restore=None):
    if not full and restore is None and config.get("index_checkpoints"):
        from purge_scan import Index

        with tempfile.TemporaryDirectory(dir=config["scratch"]) as scratch:
            locator = Path(scratch).resolve() / "locations.db"
            result = save(config, restore={"locations.db": locator})
            with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
                Index(config).checkpoint(result["snapshot"], db.execute("SELECT path,member,hash FROM files"))
            return result
    restic, reader = config["restic_command"], config["reader_command"]
    if full:
        op, tag_name, filename = "archive", "agent-session-local-archive", "agent-session-local-archive.tar"
    else:
        op, tag_name, filename = "checkpoint", TAG, NAME
    gen = subprocess.check_output([*reader, op + "-state"], text=True).strip()
    if not HEX.fullmatch(gen):
        raise ValueError("Invalid checkpoint generation")
    tag = "index-generation:" + gen
    snapshots = json.loads(subprocess.check_output([*restic, "snapshots", "--json", "--tag", tag_name + "," + tag])) or []
    snapshot = next((r["id"] for r in snapshots if {tag_name, tag}.issubset(r["tags"])), None)
    if not snapshot:
        with tempfile.TemporaryFile() as log:
            subprocess.run([*restic, "backup", "--json", "--tag", tag_name, "--tag", tag, "--stdin-filename", filename,
                            "--stdin-from-command", "--", *reader, op + "-export-" + gen], stdout=log, check=True)
            log.seek(0)
            snapshot = next(r["snapshot_id"] for r in map(json.loads, log) if r.get("message_type") == "summary")
    archive = {} if full else None
    with subprocess.Popen([*restic, "dump", snapshot, "/" + filename], stdout=subprocess.PIPE) as read:
        count = verify(read.stdout, gen, archive=archive, restore=restore)
        if read.wait():
            raise RuntimeError("Checkpoint repository read failed")
    result = dict(snapshot=snapshot, generation=gen, checked_members=count)
    if full:
        result.update(capture=archive["capture"], objects=len(archive["objects"]), raw=len(archive["raw"]))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--full-archive", action="store_true", help="include original receipts and all retained objects")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--save", action="store_true")
    mode.add_argument("--local-drill", metavar="GENERATION", help="local pipe only, no repository access")
    args = parser.parse_args()
    config = json.loads(args.config.read_bytes())
    os.umask(0o077)
    if args.save:
        print(json.dumps(save(config, full=args.full_archive)))
    else:
        work = Path(config["work"])
        command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
        drive = "library" in config and not (work / "local-capture.json").exists()
        if drive:
            local_library(config)
        with (work / "locations.lock").open("r" if drive else "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            if args.local_drill:
                if command or not HEX.fullmatch(args.local_drill) or not stat.S_ISFIFO(os.fstat(1).st_mode):
                    raise SystemExit("Local qualification requires a private pipe")
                export(work, args.local_drill, sys.stdout.buffer,
                       library=Path(config["library"]) if args.full_archive else None)
                sys.exit(0)
            require_persistent_source(config)
            if command.startswith("archive-"):
                library = Path(config["library"])
                if not (work / "local-capture.json").is_file():
                    raise SystemExit("Missing local capture")
                command = "checkpoint-" + command.removeprefix("archive-")
            else:
                library = None
            if command == "checkpoint-state":
                print(generation(work))
            elif command.startswith("checkpoint-export-") and HEX.fullmatch(command.removeprefix("checkpoint-export-")):
                export(work, command.removeprefix("checkpoint-export-"), sys.stdout.buffer, library=library)
            else:
                raise SystemExit("Invalid checkpoint request")
