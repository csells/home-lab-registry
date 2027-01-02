#!/usr/bin/env python3
"""Capture readable BB history and exact BB response and attachment bytes."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import shutil

if __package__:
    from . import session_files
else:
    import session_files


def bb_bytes(*args: str) -> bytes:
    result = subprocess.run(["bb", *args], check=False, capture_output=True, timeout=300)
    if result.returncode:
        raise RuntimeError(f"bb {args[0]} {args[1]} failed with exit {result.returncode}")
    return result.stdout


def identifier(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("BB emitted an unsupported identifier")
    return value


def inventory(db: Path, selected: list[str]) -> list[tuple[str, str]]:
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        threads = conn.execute(
            "SELECT id, project_id FROM threads WHERE deleted_at IS NULL ORDER BY created_at, id"
        ).fetchall()
    if selected and set(selected) - {thread for thread, _ in threads}:
        raise ValueError("A requested BB thread is missing from the server inventory")
    return [(thread, project) for thread, project in threads if not selected or thread in selected]


# How BB relates one thread to another. Older databases lack some of these.
LINKS = {"parent_thread_id": "parentThreadId", "lifecycle_owner_thread_id": "lifecycleOwnerThreadId",
         "source_thread_id": "sourceThreadId", "origin_kind": "originKind"}


def link_columns(conn) -> list[str]:
    present = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
    return [column for column in LINKS if column in present]


def thread_inventory(db: Path, thread: str):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        digest = hashlib.sha256()

        def add(row):
            payload = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            digest.update(len(payload).to_bytes(8, "big"))
            digest.update(payload)

        metadata = conn.execute(
            f"""
            SELECT {", ".join(["project_id, environment_id, provider_id, title, archived_at, updated_at",
                               *link_columns(conn)])}
            FROM threads WHERE id = ? AND deleted_at IS NULL
            """,
            (thread,),
        ).fetchone()
        if metadata is None:
            raise RuntimeError("BB thread disappeared during capture")
        add(metadata)
        events = []
        for event, seq, kind, data in conn.execute(
            "SELECT id, sequence, type, data FROM events WHERE thread_id = ? ORDER BY sequence, id",
            (thread,),
        ):
            add((event, seq, kind, data))
            events.append((event, seq))
        attachments = conn.execute(
            """
            SELECT a.id, a.stored_path, a.original_name, a.size_bytes, a.ready_at, a.deletion_claimed_at
            FROM project_attachments a
            JOIN project_attachment_threads t ON t.attachment_id = a.id
            WHERE t.thread_id = ? ORDER BY a.id
            """,
            (thread,),
        ).fetchall()
        outputs = conn.execute(
            """
            SELECT o.event_id, o.value FROM retained_event_outputs o
            JOIN events e ON e.id = o.event_id
            WHERE e.thread_id = ? ORDER BY o.event_id
            """,
            (thread,),
        ).fetchall()
        add(attachments)
        add(outputs)
    return events, attachments, outputs, digest.hexdigest()


def capture(db: Path, root: Path, thread: str, project: str) -> str:
    thread_dir = root / identifier(thread)
    thread_dir.mkdir()
    metadata = bb_bytes("thread", "show", thread, "--json")
    if json.loads(metadata)["thread"]["id"] != thread:
        raise RuntimeError("BB returned metadata for the wrong thread")
    expected, attachments, outputs, revision = thread_inventory(db, thread)
    events = bb_bytes("thread", "log", thread, "--all", "--json")
    log = json.loads(events)
    if not isinstance(log, list) or any(event["threadId"] != thread for event in log):
        raise RuntimeError("BB returned events for the wrong thread or an invalid response")
    if [(event["id"], event["seq"]) for event in log] != expected:
        raise RuntimeError("BB event coverage changed or is incomplete")
    readable = bb_bytes("thread", "log", thread, "--all", "--format", "verbose")
    (thread_dir / "thread.json").write_bytes(metadata)
    (thread_dir / "events.json").write_bytes(events)
    links = []
    for asset, stored, original, size, ready, deleting in attachments:
        if ready is None or deleting is not None:
            raise RuntimeError("BB attachment is unavailable")
        path = thread_dir / "attachments" / identifier(asset)
        path.parent.mkdir(exist_ok=True)
        bb_bytes("project", "attachment", "download", "--client-file", str(path), "--json", "--", project, stored)
        if path.stat().st_size != size:
            raise RuntimeError("BB attachment bytes differ from the server's recorded size")
        links.append({"path": path.relative_to(thread_dir).as_posix(), "name": original})
    for event, value in outputs:
        path = thread_dir / "outputs" / identifier(event)
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(value.encode("utf-8") if isinstance(value, str) else value)
        links.append({"path": path.relative_to(thread_dir).as_posix(), "name": f"Tool output {event}"})
    if thread_inventory(db, thread)[3] != revision:
        raise RuntimeError("BB history or assets changed during capture")
    appendix = ""
    if links:
        appendix = "\n\n## Captured assets\n\n" + "".join(
            f"- [{asset['path']}]({asset['path']})\n" for asset in links
        )
    (thread_dir / "transcript.md").write_bytes(readable + appendix.encode("utf-8"))
    (thread_dir / "assets.json").write_text(json.dumps(links, ensure_ascii=False) + "\n", encoding="utf-8")
    return revision


def manifest_files(root: Path) -> list[dict]:
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise RuntimeError("A BB capture must not contain symlinks")
        if path.is_file() and path != root / "manifest.json":
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            files.append({"path": path.relative_to(root).as_posix(), "bytes": path.stat().st_size, "sha256": digest})
    return files


def prefix_offer(previous, objects):
    """Only offer previously acknowledged, locally available bases."""
    sizes = {}
    for thread, pins in previous.get("member_pins", {}).items():
        for leaf in ("events.json", "transcript.md"):
            pin = pins.get(leaf)
            if pin is None:
                continue
            if not re.fullmatch("[a-f0-9]{64}", pin):
                raise ValueError("Invalid prior BB pin")
            path = objects / pin
            if path.exists() and path.resolve(strict=True) == path and path.is_file():
                sizes[f"{identifier(thread)}/{leaf}"] = path.stat().st_size
    return sizes


def copy_prefix(source, length, output=None):
    digest = hashlib.sha256()
    while length:
        block = source.read(min(length, 1024 * 1024))
        if not block:
            raise ValueError("Truncated BB member")
        digest.update(block)
        if output is not None:
            output.write(block)
        length -= len(block)
    return digest


def omit_prefix(path, length, ending, pin):
    with path.open("rb") as stream, tempfile.TemporaryFile(dir=path.parent) as tmp:
        digest = copy_prefix(stream, length)
        digest.update(ending)
        if digest.hexdigest() != pin:
            return False
        shutil.copyfileobj(stream, tmp, 1024 * 1024)
        tmp.seek(0)
        with path.open("wb") as out:
            shutil.copyfileobj(tmp, out, 1024 * 1024)
    return True


def send_suffixes(root, previous):
    """Prefer exact appends. For edited histories reuse matching event ranges."""
    manifest = root / "manifest.json"
    full = json.loads(manifest.read_bytes())
    suffixes = {}
    splices = {}
    for entry in full["files"]:
        name = entry["path"]
        thread, leaf = name.split("/", 1)
        size = previous["accept_prefix"].get(name)
        if leaf not in ("events.json", "transcript.md") or type(size) is not int or size <= 2:
            continue
        pin = previous["member_pins"][thread][leaf]
        ending = b"]\n" if leaf == "events.json" else b""
        length = size - len(ending)
        path = root / name
        if size < entry["bytes"] and omit_prefix(path, length, ending, pin):
            suffixes[name] = length
        elif (leaf == "events.json" and previous.get("accept_event_blocks") is True
              and thread in previous.get("event_blocks", {})):
            import bb_blocks
            if runs := bb_blocks.encode(path, previous["event_blocks"][thread]):
                splices[thread] = runs
    if splices:
        full["bb_splices"] = splices
    manifest.write_text(json.dumps(dict(full, bb_suffixes=suffixes)))


def restore_suffixes(root, manifest, previous, objects, offers, reserve):
    """Verify both old and new pins before accepting an append."""
    import session_files
    import session_copy
    sizes = {entry["path"]: entry["bytes"] for entry in manifest["files"]}
    skipped = 0
    for name, length in manifest.pop("bb_suffixes").items():
        if name not in offers or name not in sizes or type(length) is not int or length <= 0:
            raise ValueError("Unrequested BB append")
        owner, leaf = name.split("/", 1)
        ending = b"]\n" if leaf == "events.json" else b""
        tail = root / name
        if length + len(ending) != offers[name] or length + tail.stat().st_size != sizes[name]:
            raise ValueError("Invalid BB append length")
        pin = previous["member_pins"][owner][leaf]
        obj = objects / pin
        if obj.resolve(strict=True) != obj:
            raise ValueError("Invalid BB append base")
        session_files.require_space(root, reserve, sizes[name])
        with obj.open("rb") as source, tempfile.NamedTemporaryFile(dir=root) as tmp:
            cloned = session_copy.clone(source, tmp)
            digest = copy_prefix(source, length, None if cloned else tmp)
            digest.update(ending)
            if source.read(len(ending)+1) != ending or digest.hexdigest() != pin:
                raise ValueError("Different BB append base")
            if cloned:
                tmp.seek(length)
            with tail.open("rb") as stream:
                shutil.copyfileobj(stream, tmp, 1024 * 1024)
            tmp.flush()
            tmp.seek(0)
            if hashlib.file_digest(tmp, "sha256").hexdigest() != manifest["member_pins"][owner][leaf]:
                raise ValueError("Different BB append result")
            tail.unlink()
            os.link(tmp.name, tail)
        skipped += length
    return skipped


def verify_members(manifest, files):
    pins = manifest["member_pins"]
    seen = set(manifest["event_ledgers"])
    if set(pins) != seen or type(manifest["sparse"]) is not bool:
        raise ValueError("Incomplete BB member inventory")
    delivered = {}
    for entry in files:
        owner, leaf = entry["path"].split("/", 1)
        delivered.setdefault(owner, {})[leaf] = entry["sha256"]
        if pins.get(owner, {}).get(leaf) != entry["sha256"]:
            raise ValueError("Unpinned BB export")
    for owner, members in pins.items():
        identifier(owner)
        if (not {"thread.json", "events.json", "assets.json", "transcript.md"} <= members.keys()
                or manifest["event_pins"][owner] != members["events.json"]
                or not manifest["attachment_ledgers"][owner].items() <= members.items()
                or any(not re.fullmatch(r"(?:[a-z-]+\.(?:json|md)|(?:attachments|outputs)/[A-Za-z0-9_.-]+)", k)
                       or ".." in Path(k).parts or not re.fullmatch("[a-f0-9]{64}", v) for k, v in members.items())
                or (owner in delivered and not manifest["sparse"] and delivered[owner] != members)):
            raise ValueError("BB member inventory disagrees with its source")
    return set(delivered)


def verify(root: Path) -> int:
    manifest = json.loads((root / "manifest.json").read_bytes())
    files = manifest_files(root)
    if manifest["schema"] != 1 or files != manifest["files"]:
        raise RuntimeError("BB capture does not match its manifest")
    if ("member_pins" in manifest) != bool(manifest.get("coverage", {}).get("session_export")) or (
            "member_pins" in manifest and "event_ledgers" not in manifest):
        raise ValueError("Invalid BB session export")
    count = sum(entry["path"].endswith("/thread.json") for entry in files)
    if "event_ledgers" in manifest:
        import bb_event_ledger
        seen = set(manifest["event_ledgers"])
        exported = {e["path"].split("/")[0] for e in files if e["path"].endswith("/thread.json")}
        if manifest.get("coverage", {}).get("session_export"):
            exported = verify_members(manifest, files)
            count = len(exported)
        if (len(seen) != manifest["observed_threads"] or seen != set(manifest["attachment_ledgers"])
                or seen != exported | manifest["revisions"].keys()):
            raise ValueError("Incomplete BB thread census")
        hashes = {entry["path"]: entry["sha256"] for entry in files}
        if "attachment_associations" in manifest:
            census = [(thread, asset) for thread, assets in manifest["attachment_associations"].items()
                      for asset in assets]
            linked = {(thread, Path(path).name) for thread, assets in manifest["attachment_ledgers"].items()
                      for path in assets}
            missing = set(census) - linked
            unresolved = manifest["coverage"].get("missing_assets")
            if (len(census) != len(set(census)) or len(census) != manifest["association_count"]
                    or linked - set(census) or len(missing) != manifest["missing_attachments"]
                    or (unresolved is not None and
                        not {thread + "/" + asset for thread, asset in missing} <= set(unresolved))):
                raise ValueError("BB attachment associations differ from the reported census")
        if "member_pins" in manifest:
            for name in hashes:
                if name.endswith("/events.json"):
                    owner = name.split("/")[0]
                    bb_event_ledger.verify(root / name, owner, manifest["event_ledgers"][owner])
            if count != manifest["threads"] or set(manifest["event_pins"]) != seen:
                raise ValueError("Incorrect BB export counts")
            return 0
        if "event_pins" in manifest and (set(manifest["event_pins"]) != seen or any(
                manifest["event_pins"][thread] != hashes.get(f"{thread}/events.json") for thread in exported)):
            raise ValueError("BB event pins differ from the source census")
        for entry in files:
            path = Path(entry["path"])
            if len(path.parts) == 2 and path.name == "thread.json":
                thread = path.parts[0]
                bb_event_ledger.verify(root / thread / "events.json", thread, manifest["event_ledgers"][thread])
                for member, checksum in manifest.get("attachment_ledgers", {}).get(thread, {}).items():
                    if hashes.get(f"{thread}/{member}") != checksum:
                        raise ValueError("BB attachment differs from its source ledger")
    if count != manifest["threads"]:
        raise RuntimeError("BB capture thread count differs from its manifest")
    print(f"Verified {count} BB threads and {len(files)} files")
    return 0


def export(db: Path, root: Path, selected: list[str], since: dict | None) -> int:
    threads = inventory(db, selected)
    revisions = {}
    if since is not None:
        for number, (thread, _) in enumerate(threads, 1):
            revisions[thread] = thread_inventory(db, thread)[3]
            if number % 25 == 0 or number == len(threads):
                print(f"[{number}/{len(threads)}] BB thread revisions identified", file=sys.stderr)
        if inventory(db, selected) != threads:
            raise RuntimeError("BB thread inventory changed during enumeration")
    changed = threads
    if since is not None:
        previous = since
        if previous.get("schema") != 1 or not isinstance(previous.get("revisions"), dict):
            raise ValueError("Expected a previous capture manifest with revision digests")
        changed = [(thread, project) for thread, project in threads
                   if previous["revisions"].get(thread) != revisions[thread]]
        print(f"{len(changed)}/{len(threads)} BB threads need capture", file=sys.stderr)
    root.mkdir(mode=0o700)
    failed = 0
    for number, (thread, project) in enumerate(changed, 1):
        for attempt in range(3):
            try:
                revisions[thread] = capture(db, root, thread, project)
            except (RuntimeError, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired) as error:
                if attempt < 2:
                    shutil.rmtree(root / identifier(thread), ignore_errors=True)
                    time.sleep(0.2)
                    continue
                failed += 1
                reason = str(error) if type(error) is RuntimeError else type(error).__name__
                print(f"[{number}/{len(changed)}] BB capture failed for {identifier(thread)}: {reason}", file=sys.stderr)
            else:
                print(f"[{number}/{len(changed)}] BB thread captured", file=sys.stderr)
            break
    if failed:
        return 1
    if inventory(db, selected) != threads:
        print("BB thread inventory changed during capture", file=sys.stderr)
        return 1
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        providers = dict(conn.execute("SELECT coalesce(provider_id, 'unknown'), count(*) FROM threads "
                                      "WHERE deleted_at IS NULL GROUP BY provider_id"))
    (root / "manifest.json").write_text(
        json.dumps(
            {"schema": 1, "threads": len(changed), "coverage": {"server_provider_threads": providers}, "revisions": revisions, "files": manifest_files(root)},
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    return 0



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path, help="new private capture directory")
    mode.add_argument("--tar", action="store_true", help="stream a verified capture tar to stdout")
    mode.add_argument("--verify", type=Path, help="verify an existing capture with its manifest")
    mode.add_argument("--inventory", action="store_true", help="emit thread IDs and content revisions as JSON")
    parser.add_argument("--thread", action="append", default=[], help="one thread ID; repeat to select several")
    parser.add_argument("--since", type=Path, help="revision manifest from the last durable capture, or - for stdin")
    args = parser.parse_args()
    if args.since is not None and not (args.output or args.tar):
        parser.error("--since requires --output or --tar")
    os.umask(0o077)
    if args.verify is not None:
        if args.thread:
            parser.error("--thread selects capture input only")
        return verify(args.verify.absolute())
    db = (Path(json.loads(bb_bytes("status", "--json"))["dataDir"]) / "bb.db").resolve(strict=True)
    if args.inventory:
        with session_files.sqlite_source_copy(db) as private_db:
            threads = inventory(private_db, args.thread)
            revisions = {thread: thread_inventory(private_db, thread)[3] for thread, _ in threads}
        print(json.dumps({"schema": 1, "revisions": revisions}))
        return 0
    since = None
    if args.since is not None:
        since = json.load(sys.stdin) if args.since == Path("-") else json.loads(args.since.read_bytes())
    if args.output:
        return export(db, args.output.absolute(), args.thread, since)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "bb"
        result = export(db, root, args.thread, since)
        if result:
            return result
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file() and path != root / "manifest.json":
                    archive.add(path, arcname=path.relative_to(root), recursive=False)
            archive.add(root / "manifest.json", arcname="manifest.json", recursive=False)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        reason = str(error) if type(error) is RuntimeError else type(error).__name__
        print(f"BB capture failed: {reason}", file=sys.stderr)
        raise SystemExit(1) from None
