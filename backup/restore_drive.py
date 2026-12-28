"""Reconstruct a disposable local reader from a verified Drive index and original snapshots."""
import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

from archive_index import HEX, REPO, extra_indexes, segments
from archive_coverage import coverage
from browse import CONFIG, absolute, complete, restic
from index_archive_receipts import checked, file_digest
from index_maintenance import exchange, execute
from local_archive import check_history, file_under, publish
from prompt_history import location
from receive_search_receipt import adopt_receipts, require_populated_index
from restore_local_archive import output_path
from search_checkpoint import MeasuredReader, verify
from thread_purge import exclusions, without_prompts


def checkpoint(stream, root, *, sha256=None, generation=None):
    """Use the original whole-tar digest or a newer checkpoint's generation manifest."""
    work = root / "work"
    if work.exists() or work.is_symlink() or bool(sha256) == bool(generation):
        raise ValueError("Expected a new offline work directory and one checkpoint identity")
    if not HEX.fullmatch(sha256 or generation):
        raise ValueError("Invalid checkpoint identity")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp).resolve()
        for folder in ("work/applied", "work/config/xapiandb", "work/mount"):
            (stage / folder).mkdir(parents=True)
        if generation:
            verify(stream, generation, destination=lambda name: output_path(stage, name))
        else:
            reader = MeasuredReader(stream)
            sums = None
            actual = {}
            with tarfile.open(fileobj=reader, mode="r|*", bufsize=1024**2) as tar:
                for item in tar:
                    name = Path(item.name)
                    if name.is_absolute() or ".." in name.parts:
                        raise ValueError("Unsafe checkpoint member")
                    if item.isdir():
                        continue
                    if not item.isreg():
                        raise ValueError("Unexpected checkpoint member type")
                    if item.name == "SHA256SUMS":
                        if sums is not None or item.size > 1024**2:
                            raise ValueError("Unexpected digest manifest")
                        sums = tar.extractfile(item).read().decode().splitlines()
                        continue
                    target = output_path(stage, str(name))
                    with target.open("xb") as out, tar.extractfile(item) as data:
                        measured = MeasuredReader(data)
                        shutil.copyfileobj(measured, out, 1024**2)
                        actual[item.name] = measured.digest.hexdigest()
            while reader.read(1024**2):
                pass
            if reader.digest.hexdigest() != sha256:
                raise ValueError("Drive checkpoint digest mismatch")
            if sorted(sums or []) != sorted(f"{digest}  {name}" for name, digest in actual.items()):
                raise ValueError("Drive checkpoint member digest mismatch")
            (stage / "work/legacy-checkpoint.sha256").write_text(sha256)
        locator = stage / "work/locations.db"
        with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Locator integrity check failed")
            if db.execute("SELECT 1 FROM attestations WHERE proof='local' LIMIT 1").fetchone():
                raise ValueError("A local-only observation cannot be recovered from Drive receipts")
        (stage / "work").rename(work)


def recover_mappings(root, data, digest):
    """Apply a pinned, additive repair made after a legacy index checkpoint.

    Only offline, before the object plan. Every added member still has to
    come from a known Drive snapshot and pass verification at publication.
    """
    if (root / "library/current").exists():
        raise ValueError("Cannot repair an active library")
    work = root / "work"
    repair = checked(data, digest)
    if repair["checkpoint"] != (work / "legacy-checkpoint.sha256").read_text().strip():
        raise ValueError("Repair belongs to another checkpoint")
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=rw", uri=True)) as db, db:
        snapshots = {r[0] for r in db.execute("SELECT snapshot FROM publications")}
        for sid, proof, pin in repair["proofs"]:
            if sid not in snapshots or proof == "local" or not HEX.fullmatch(pin):
                raise ValueError("Invalid supplemental proof")
            db.execute("INSERT OR IGNORE INTO attestations VALUES(?,?,?)", (sid, proof, pin))
            if db.execute("SELECT manifest FROM attestations WHERE snapshot=? AND proof=?",
                          (sid, proof)).fetchone() != (pin,):
                raise ValueError("Conflicting proof")
        for path, member, pin, sid, size in repair["members"]:
            if (sid not in snapshots or not HEX.fullmatch(pin) or type(size) is not int or size < 0
                    or absolute(path) == "/" or absolute(member) == "/"):
                raise ValueError("Invalid supplemental member")
            prior = db.execute("SELECT hash,bytes FROM files WHERE path=? AND member=? AND snapshot=?",
                               (path, member, sid)).fetchone()
            if prior:
                if prior != (pin, size):
                    raise ValueError("Repair conflicts with existing history")
                continue
            shared = db.execute("SELECT local FROM files WHERE hash=? LIMIT 1", (pin,)).fetchone()
            local = shared[0] if shared else str(work / "mount" / sid / member[1:])
            db.execute("INSERT INTO files(path,member,hash,snapshot,bytes,local) VALUES(?,?,?,?,?,?)",
                       (path, member, pin, sid, size, local))


def originals(work):
    """One real Drive member per unique digest. Regenerate prompt slices from their aggregate."""
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        seen = set()
        for sid, name, pin, size in db.execute("""
            SELECT snapshot, member, hash, bytes FROM files JOIN publications USING(snapshot)
            ORDER BY stamp DESC, snapshot, member"""):
            descriptor = location(name)
            if descriptor:
                name, pin, size = descriptor["path"], descriptor["source_pin"], None
            if pin not in seen:
                if not HEX.fullmatch(pin) or not HEX.fullmatch(sid):
                    raise ValueError("Invalid Drive identity")
                seen.add(pin)
                yield sid, absolute(name), pin, size


def missing(root):
    objects = root / "library/objects"
    for row in originals(root / "work"):
        target = objects / row[2]
        if target.exists():
            with file_under(objects, "/" + row[2]).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != row[2]:
                    raise ValueError("Damaged existing object in offline restore")
        else:
            yield row


def batches(rows, limit):
    """Bound controller scratch. Stream large or pattern-sensitive names individually."""
    batch = []
    size = 0
    for row in rows:
        sid, name, pin, length = row
        if not HEX.fullmatch(sid) or not HEX.fullmatch(pin) or absolute(name) == "/":
            raise ValueError("Invalid restore selection")
        if length is not None and (type(length) is not int or length < 0):
            raise ValueError("Invalid object size")
        direct = length is None or length > limit or name.strip() != name or any(c in name for c in "[]*?\\\n\r$")
        if batch and (direct or batch[0][0] != sid or size + length > limit):
            yield batch
            batch, size = [], 0
        if direct:
            yield [row]
        else:
            batch.append(row)
            size += length
    if batch:
        yield batch


def replacement_ids(snapshots):
    """Resolve historical locator IDs through verified replacement snapshots.

    A capture purged twice is replaced twice. Between the second replacement
    and the removal of the first, both name the same original. The earlier
    one is still complete, so it stays the answer until it is gone.
    """
    present = {s["id"] for s in snapshots}
    claims, origins = {}, {}
    for snapshot in snapshots:
        for tag in snapshot.get("tags") or []:
            if not tag.startswith("purge-origin:"):
                continue
            original = tag.removeprefix("purge-origin:")
            if not HEX.fullmatch(original) or not HEX.fullmatch(snapshot["id"]):
                raise ValueError("Invalid replacement identity")
            origins.setdefault(snapshot["id"], set()).add(original)
            if original not in present:
                claims.setdefault(original, set()).add(snapshot["id"])
    result = {}
    for original, candidates in claims.items():
        first = [c for c in candidates if not origins[c] & candidates]
        if len(first) != 1:
            raise ValueError("Ambiguous replacement snapshot")
        result[original], = first
    return result


def fetch(rows, limit, output, scratch=Path("/var/tmp")):
    """Controller only. Accept a private operator plan, never an exposed service request."""
    if limit <= 0 or not scratch.is_dir():
        raise ValueError("Supply a positive scratch budget and an existing disk directory")
    # The controller's default /tmp may be a host-sized tmpfs inside a
    # small container. Its reported free space cannot protect the service.
    filesystem = subprocess.check_output(["stat", "-f", "-c", "%T", scratch], text=True).strip()
    if filesystem in ("tmpfs", "ramfs"):
        raise ValueError("Recovery needs disk-backed scratch")
    repo = next(r for r in json.loads(CONFIG.read_bytes())["repos"] if r["id"] == REPO)
    with restic(repo, "snapshots", "--json") as proc:
        replacements = replacement_ids(json.load(proc.stdout) or [])
        complete(proc)
    with tarfile.open(fileobj=output, mode="w|", dereference=True) as tar:
        for batch in batches(rows, limit):
            sid, name, pin, length = batch[0]
            sid = replacements.get(sid, sid)
            if len(batch) == 1:
                with restic(repo, "dump", sid, "--", name) as proc:
                    if length is None:
                        # Prompt source length is absent from older locators.
                        with tempfile.TemporaryFile(dir=scratch) as tmp:
                            while chunk := proc.stdout.read(1024**2):
                                if tmp.tell() + len(chunk) > limit:
                                    raise ValueError("Prompt aggregate exceeds recovery scratch budget")
                                tmp.write(chunk)
                            info = tarfile.TarInfo(pin)
                            info.size = tmp.tell()
                            tmp.seek(0)
                            tar.addfile(info, tmp)
                    else:
                        info = tarfile.TarInfo(pin)
                        info.size = length
                        tar.addfile(info, proc.stdout)
                        if proc.stdout.read(1):
                            raise ValueError("Unexpected member size")
                    complete(proc)
                continue
            with tempfile.TemporaryDirectory(dir=scratch) as tmp:
                root = Path(tmp).resolve()
                if shutil.disk_usage(root).free < sum(r[3] for r in batch):
                    raise ValueError("Insufficient restore scratch")
                include = root / "include"
                include.write_text("".join(r[1] + "\n" for r in batch))
                with restic(repo, "restore", sid, "--target", str(root / "files"),
                            "--include-file", str(include), "--quiet") as proc:
                    for line in proc.stdout:
                        pass
                    complete(proc)
                for _, name, pin, length in batch:
                    path = file_under(root / "files", name)
                    if path.stat().st_size != length:
                        raise ValueError("Unexpected restored member size")
                    tar.add(path, arcname=pin, recursive=False)


def recorded_exclusions(locator):
    if not locator.is_file():
        return set()
    with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
        return exclusions(db)


def ingest(root, stream):
    objects = root / "library/objects"
    objects.mkdir(mode=0o700, exist_ok=True)
    count = 0
    tokens = None
    with tarfile.open(fileobj=stream, mode="r|*", bufsize=1024**2) as tar:
        for entry in tar:
            if not entry.isreg() or not HEX.fullmatch(entry.name):
                raise ValueError("Unexpected recovery member")
            with tempfile.NamedTemporaryFile(dir=objects) as tmp:
                shutil.copyfileobj(tar.extractfile(entry), tmp, 1024**2)
                tmp.seek(0)
                if hashlib.file_digest(tmp, "sha256").hexdigest() != entry.name:
                    # A snapshot from before a purge can hold the longer shared
                    # prompt history. Reapply the purge and check it again.
                    if tokens is None:
                        tokens = recorded_exclusions(root / "work/locations.db")
                    tmp.flush()
                    kept = without_prompts(Path(tmp.name), tokens) if tokens else None
                    if kept is None or hashlib.sha256(kept).hexdigest() != entry.name:
                        raise ValueError("Restored member digest mismatch")
                    tmp.seek(0)
                    tmp.truncate()
                    tmp.write(kept)
                    tmp.flush()
                os.fchmod(tmp.fileno(), 0o440)
                os.link(tmp.name, objects / entry.name)
            count += 1
    while stream.read(1024**2):
        pass
    return count


def prepare_index(root, *, compact=False):
    if (root / "library/current").exists():
        raise ValueError("Use an offline recovery area without a published tree")
    work = root / "work"
    conf = work / "config"
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        indexes = [conf / "xapiandb", *extra_indexes(conf, segments(db))]
    for index in indexes:
        subprocess.run(["xapian-check", index], check=True, stdout=subprocess.DEVNULL)
    # Keep the historical URLs in Recoll. Only new indexing uses the new mount.
    path = conf / "recoll.conf"
    settings, changed = re.subn(r"(?m)^topdirs\s*=.*$", lambda _: f"topdirs = {work / 'mount'}", path.read_text())
    if changed != 1:
        raise ValueError("Expected one Recoll mount setting")
    path.write_text(settings)
    require_populated_index(work)
    if compact:
        pack_index(work)
    (work / "locations.lock").touch()


def pack_index(work, reserve=0):
    """Offline only. Preserve document IDs and keep the source until the copy reopens."""
    conf = work / "config"
    with tempfile.TemporaryDirectory(dir=conf) as directory:
        scratch = Path(directory)
        base, packed = conf / "xapiandb", scratch / "packed"
        execute(scratch, reserve, ["xapian-compact", "--no-renumber", base, packed])
        execute(scratch, reserve, ["xapian-check", packed])
        exchange(base, packed)
        try:
            require_populated_index(work)
        except BaseException:
            exchange(base, packed)
            raise


def finish(root, *, compact=False):
    prepare_index(root, compact=compact)
    work = root / "work"
    previous = os.umask(0o027)
    try:
        result = publish(root / "library", work / "locations.db", work / "mount", managed=True)
        adopt_receipts(work, root / "library")
        return result
    finally:
        os.umask(previous)


def audit(root):
    """Check every published version and return a path-free comparison at a fixed cutoff."""
    work, library = root / "work", root / "library"
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        if (work / "drive-pending.json").exists():
            raise ValueError("Finish applying the interrupted receipt before comparing archives")
        require_populated_index(work)
        current = (library / "current").resolve(strict=True)
        manifest = current / "manifest.jsonl"
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            observations = check_history(library / "current", db)
            if observations != db.execute("SELECT count(*) FROM files").fetchone()[0]:
                raise ValueError("Published history does not cover the locator")
            search = list(db.execute("SELECT path,hash FROM search_files ORDER BY path"))
        pins, versions, paths = set(), set(), set()

        def verify_link(name, pin):
            if not HEX.fullmatch(pin):
                raise ValueError("Invalid object pin")
            obj = file_under(library / "objects", "/" + pin)
            if not file_under(current, name).samefile(obj):
                raise ValueError("Archive link differs from pinned object")
            if pin not in pins:
                if file_digest(obj) != pin:
                    raise ValueError("Archive object digest mismatch")
                pins.add(pin)

        with manifest.open() as stream:
            for row in map(json.loads, stream):
                name, pin = row["path"], row["hash"]
                if (name, pin) not in versions:
                    prefix = "/history/" + pin if name in paths else "/agent-sessions"
                    verify_link(prefix + name, pin)
                    versions.add((name, pin))
                    paths.add(name)
                source = location(row["member"])
                if source:
                    original = source["source_pin"]
                    verify_link("/sources/" + original + "/history.jsonl", original)
        if not search or not versions.issuperset(search):
            raise ValueError("A searchable pin is missing from the verified archive")
        report = coverage(work, library)
        if any(r["missing_or_stale"] for r in report.values()):
            raise ValueError("A required native stream is stale or missing")
        return dict(observations=observations, paths=len(paths), versions=len(versions),
                    objects=len(pins), indexed_files=len(search), providers=len(report),
                    history_sha256=file_digest(manifest),
                    search_sha256=hashlib.sha256(json.dumps(search, separators=(",", ":")).encode()).hexdigest())


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="op", required=True)
    restore = commands.add_parser("checkpoint")
    restore.add_argument("root", type=Path)
    identity = restore.add_mutually_exclusive_group(required=True)
    identity.add_argument("--sha256")
    identity.add_argument("--generation")
    repairs = commands.add_parser("mappings")
    repairs.add_argument("root", type=Path)
    repairs.add_argument("--sha256", required=True, help="trusted repair manifest digest")
    for name in ("plan", "ingest", "publish", "audit"):
        operation = commands.add_parser(name)
        operation.add_argument("root", type=Path)
        if name == "publish":
            operation.add_argument("--compact", action="store_true", help="pack a fragmented base offline")
    controller = commands.add_parser("fetch")
    controller.add_argument("--scratch-bytes", type=int, required=True)
    controller.add_argument("--scratch-directory", type=Path, default=Path("/var/tmp"))
    args = parser.parse_args()
    if args.op == "fetch":
        fetch(map(json.loads, sys.stdin), args.scratch_bytes, sys.stdout.buffer, args.scratch_directory)
    else:
        root = args.root.resolve(strict=True)
        if args.op == "checkpoint":
            checkpoint(sys.stdin.buffer, root, sha256=args.sha256, generation=args.generation)
        elif args.op == "mappings":
            recover_mappings(root, sys.stdin.buffer.read(), args.sha256)
        elif args.op == "plan":
            for row in missing(root):
                print(json.dumps(row))
        elif args.op == "ingest":
            print(ingest(root, sys.stdin.buffer))
        elif args.op == "audit":
            print(json.dumps(audit(root), sort_keys=True))
        else:
            print(json.dumps(finish(root, compact=args.compact)))
