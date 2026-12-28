"""Restricted controller operation for the dedicated encrypted conversation repository."""
from contextlib import closing, ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

from archive_index import HEX, REPO
from exporters import purge_filter
from exporters.purge_filter import OTHER, TARGET, UNRESOLVED, session_token
from exporters.session_tree import digest
from receive_search_receipt import save
from restore_drive import originals, replacement_ids
import search_checkpoint
from thread_purge import excluded, exclusions, remapped


def run(command, *args, cwd=None):
    return subprocess.check_output([*command, *args], cwd=cwd, stdin=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)


def inventory(command):
    snapshots = json.loads(run(command, "snapshots", "--json")) or []
    if not snapshots or any(not HEX.fullmatch(r["id"]) for r in snapshots):
        raise ValueError("Missing archive snapshot inventory")
    return {r["id"]: r for r in snapshots}


def files(command, sid):
    """Every regular file in a snapshot, with its size."""
    rows = map(json.loads, run(command, "ls", "--json", sid).splitlines())
    result = {}
    for row in rows:
        if row.get("type") == "file":
            result[row["path"]] = row.get("size", 0)
        elif row.get("type") not in (None, "dir", "snapshot"):
            raise ValueError("Unsupported archive member")
    return result


def checkpoint_rows(command, sid, folder, generation):
    locator = folder / "locations.db"
    with subprocess.Popen([*command, "dump", sid, "/" + search_checkpoint.NAME],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        search_checkpoint.verify(proc.stdout, generation, restore={"locations.db": locator})
        if proc.wait():
            raise ValueError("Checkpoint read failed")
    with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
        rows = set(db.execute("SELECT path,member,hash FROM files"))
        tokens = exclusions(db)
    needed = list(originals(folder))
    locator.unlink()
    return rows, tokens, needed


def file_set(root):
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("Unexpected symbolic link in capture")
        if path.is_file():
            result["/" + path.relative_to(root).as_posix()] = digest(path)
    return result


def filter_capture(folder, physical, tokens):
    """Apply the collector's own rules to a restored capture and reseal its manifests."""
    receipt = folder / "capture.json"
    capture = json.loads(receipt.read_bytes())
    if capture["archive"] != REPO or capture.get("session_catalog_sha256") or capture["schema"] != 1:
        raise ValueError("Only raw Drive captures can be rewritten")
    changed = False
    for name, spec in capture["sources"].items():
        if not re.fullmatch("[a-zA-Z0-9_-]+", name) or spec["kind"] not in ("bb", "native"):
            raise ValueError("Unsupported source")
        manifest = folder / name / "manifest.json"
        if digest(manifest) != spec["sha256"]:
            raise ValueError("Damaged capture manifest")
        if purge_filter.filter_source(folder / name, physical / name, spec["kind"], tokens):
            changed = True
            spec["sha256"] = digest(manifest)
    if changed:
        receipt.write_text(json.dumps(capture) + "\n")
    return changed


def replace_capture(command, snapshot, physical, tokens, scratch, known):
    """Save a filtered copy of a capture and prove it before the original can go."""
    sid = snapshot["id"]
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        root = Path(directory).resolve()
        source = root / "source"
        run(command, "restore", sid, "--verify", "--target", str(source))
        before = file_set(source)
        folder = source / physical.relative_to("/")
        if not filter_capture(folder, physical, tokens):
            raise ValueError("The selected capture holds nothing to remove")
        if filter_capture(folder, physical, tokens):
            raise ValueError("Excluded content survived capture filtering")
        expected = file_set(source)
        if not expected.keys() <= before.keys():
            raise ValueError("Filtering added files to a capture")

        def restored(candidate):
            with tempfile.TemporaryDirectory(dir=root) as check:
                run(command, "restore", candidate, "--verify", "--target", check)
                return file_set(Path(check).resolve()) == expected

        origin = "purge-origin:" + sid
        for candidate in sorted(s for s, info in known.items() if origin in (info.get("tags") or [])):
            if restored(candidate):
                return candidate
        tags = dict.fromkeys([*(snapshot.get("tags") or []), origin])
        args = [arg for tag in tags for arg in ("--tag", tag)]
        output = run(command, "backup", "--json", "--force", *args, ".", cwd=source)
        replacement = next(row["snapshot_id"] for row in map(json.loads, output.splitlines())
                           if row.get("message_type") == "summary")
        if not HEX.fullmatch(replacement) or replacement == sid:
            raise ValueError("Missing replacement snapshot")
        if not restored(replacement):
            raise ValueError("Recovery verification failed")
        return replacement


def inspect(command, sid, physical, tokens, scratch, seen):
    """Look for the thread in a capture's files, reports and shared stores."""
    result = OTHER
    receipt = json.loads(run(command, "dump", sid, str(physical / "capture.json")))
    for source, spec in receipt["sources"].items():
        if not re.fullmatch("[a-zA-Z0-9_-]+", source):
            raise ValueError("Invalid capture source")
        directory = physical / source
        data = json.loads(run(command, "dump", sid, str(directory / "manifest.json")))
        members = {row["path"]: row["sha256"] for row in data["files"]}
        pinned = {k: v for k, v in data.get("revisions", {}).items() if isinstance(v, str)} | members
        # The filter already examined these and could not settle their owner.
        unsettled = set(data.get("coverage", {}).get("purge_unresolved", ()))
        if unsettled:
            result = UNRESOLVED
        named = set(pinned)
        for field in ("event_ledgers", "absent_ledgers", "attachment_ledgers", "attachment_associations"):
            named.update(data.get(field, {}))
        if any(purge_filter.classify(tokens, spec["kind"], name, directory / name, pinned.get(name)) == TARGET
               for name in named if purge_filter.fingerprint(name) not in unsettled):
            return TARGET
        if spec["kind"] == "bb":
            continue
        databases = set(data.get("sqlite_databases", []))
        groups = {db + suffix for db in databases for suffix in ("", "-wal", "-journal")}
        for name, checksum in members.items():
            shared = name in databases or name in purge_filter.HISTORIES
            if purge_filter.fingerprint(name) in unsettled or name in groups - databases or not shared and (
                    purge_filter.path_identity(name) or not name.endswith((".jsonl", ".md"))):
                continue
            group = [name, *(name + s for s in ("-wal", "-journal") if name in databases and name + s in members)]
            key = tuple(members[item] for item in group)
            if key not in seen:
                with tempfile.TemporaryDirectory(dir=scratch) as tmp:
                    for item in group:
                        local = Path(tmp).resolve() / item
                        local.parent.mkdir(parents=True, exist_ok=True)
                        with local.open("wb") as out:
                            subprocess.run([*command, "dump", sid, str(directory / item)], stdout=out,
                                           stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                    seen[key] = holds_thread(Path(tmp).resolve() / name, name, name in databases, tokens)
            if seen[key] == TARGET:
                return TARGET
            if seen[key] == UNRESOLVED:
                result = UNRESOLVED
    return result


def holds_thread(path, name, database, tokens):
    if not database and name not in purge_filter.HISTORIES:
        return purge_filter.classify(tokens, "native", name, path, path=path)
    try:
        edit = purge_filter.filter_database(path, tokens) if database else purge_filter.filter_history(path, name, tokens)
    except (ValueError, sqlite3.Error):
        return UNRESOLVED
    return TARGET if edit else OTHER


def foreign(paths, tokens):
    """Find the thread by name in a layout this procedure cannot rewrite."""
    for path in paths:
        found = purge_filter.path_identity(path.lstrip("/"))
        if (found and session_token(*found) in tokens
                or any(session_token("bb", part) in tokens for part in Path(path).parts)):
            return True
    return False


def resolves(needed, contents, snapshots):
    """The required originals that restore_drive can find in these snapshots."""
    moved = replacement_ids(snapshots)
    present = {info["id"]: contents[info["id"]] for info in snapshots}
    return {(sid, name, pin) for sid, name, pin, size in needed
            if name in (held := present.get(moved.get(sid, sid), {})) and size in (None, held[name])}


def erase(config, scope, key):
    command = config["restic_command"]
    physical = Path(config["capture_root"])
    scratch = Path(config["scratch"]).resolve(strict=True)
    policy = Path(config["purge_policy"])
    if (not physical.is_absolute() or physical.name != "current" or not HEX.fullmatch(config["repository_id"])
            or json.loads(run(command, "cat", "config"))["id"] != config["repository_id"]):
        raise ValueError("Wrong conversation repository")
    if key not in scope["tokens"] or any(not HEX.fullmatch(token) for token in scope["tokens"]):
        raise ValueError("Invalid receiver exclusions")
    # Earlier purges stay in force, so repeated rewrites converge.
    tokens = set(json.loads(policy.read_bytes())) | set(scope["tokens"])
    save(policy, sorted(tokens))
    before = inventory(command)
    current = (physical.parent / "committed-snapshot").read_text().strip()
    if current not in before:
        raise ValueError("Missing committed capture")
    contents = {sid: files(command, sid) for sid in before}
    captures, checkpoints, markers, blocked, seen = [], [], {}, {}, {}
    reviewed = set(scope["snapshots"])

    def block(reason):
        blocked[reason] = blocked.get(reason, 0) + 1

    for sid, snapshot in before.items():
        paths = contents[sid]
        tags = snapshot.get("tags") or []
        if paths.keys() == {"/archive-verified.json"} and "archive-verified:" + REPO in tags:
            marker = json.loads(run(command, "dump", sid, "/archive-verified.json"))
            if "archive-capture:" + marker["snapshot"] not in tags:
                raise ValueError("Invalid capture marker")
            markers[sid] = marker["snapshot"]
        elif paths.keys() == {"/" + search_checkpoint.NAME}:
            generation = next((v[17:] for v in tags if v.startswith("index-generation:")), "")
            if HEX.fullmatch(generation):
                checkpoints.append((sid, generation))
            else:
                block("checkpoint without a generation")
        elif "/agent-session-local-archive.tar" in paths:
            block("full archive export")
        elif str(physical / "capture.json") in paths:
            verdict = inspect(command, sid, physical, tokens, scratch, seen)
            if verdict == TARGET:
                captures.append(sid)
            elif verdict == UNRESOLVED:
                block("capture with an unsettled owner")
        elif sid in reviewed or foreign(paths, set(scope["tokens"])):
            # Only this thread. An earlier purge already reported its own.
            block("older capture layout")
    # The next capture must start from a baseline without the thread.
    if current in captures:
        return dict(encrypted_history="awaiting_clean_capture", captures=len(captures), blocked=blocked)
    latest = search_checkpoint.save(config)
    drop = set()
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        root = Path(directory).resolve()
        retained, policy_tokens, needed = checkpoint_rows(command, latest["snapshot"], root, latest["generation"])
        if not set(scope["tokens"]) <= policy_tokens or any(excluded(tokens, *row) for row in retained):
            raise ValueError("Checkpoint missing the completed purge")
        for sid, generation in checkpoints:
            if sid == latest["snapshot"]:
                continue
            old, prior, _ = checkpoint_rows(command, sid, root, generation)
            if key in prior:
                continue
            if any(excluded(tokens, *row) for row in old):
                kept = {(path, remapped(member, scope["histories"]), pin) for path, member, pin in old}
                if any(row not in retained and not excluded(policy_tokens, *row) for row in kept):
                    raise ValueError("New checkpoint lacks unrelated history")
                drop.add(sid)
    replacements = {}
    # Rewrite the newest generation first. An interrupted predecessor then
    # finds its finished copy instead of making a competing one.
    generations = sorted(captures, key=lambda s: -sum(t.startswith("purge-origin:") for t in before[s].get("tags") or []))
    for sid in generations:
        known = inventory(command)
        replacements[sid] = replace_capture(command, before[sid], physical, tokens, scratch, known)
        drop.add(sid)
        if inspect(command, replacements[sid], physical, tokens, scratch, seen) == UNRESOLVED:
            block("capture with an unsettled owner")
    drop.update(mid for mid, sid in markers.items() if sid in captures)
    verified = inventory(command)
    if (verified.keys() != before.keys() | set(replacements.values()) | {latest["snapshot"]}
            or drop & (set(replacements.values()) | {latest["snapshot"], current})):
        raise ValueError("Snapshot inventory changed during purge")
    contents.update({sid: files(command, sid) for sid in verified.keys() - contents.keys()})
    remaining = [info for sid, info in verified.items() if sid not in drop]
    # Compare against what could be recovered before this purge began, so an
    # older gap is reported and never blamed on or hidden by the purge.
    reachable = resolves(needed, contents, remaining)
    if lost := resolves(needed, contents, list(verified.values())) - reachable:
        raise ValueError(f"Forgetting these snapshots would strand {len(lost)} other files")
    if drop:
        run(command, "forget", *sorted(drop))
    run(command, "prune", "--max-unused", "0")
    run(command, "check")
    if inventory(command).keys() != verified.keys() - drop:
        raise ValueError("Unexpected post-purge snapshot inventory")
    blocked = dict(sorted(blocked.items()))
    return dict(encrypted_history="partial" if blocked else "purged", blocked=blocked, replaced=len(replacements),
                retired=len(drop), recoverable=len(reachable), unrecoverable=len(needed) - len(reachable),
                recovery_checkpoint=latest["snapshot"])


def main():
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "purge-history" or len(sys.argv) != 1:
        raise ValueError("Use the dedicated history operator")
    config = json.loads(Path("/etc/agent-conversation-archive/history.json").read_bytes())
    request = json.loads(sys.stdin.buffer.readline(1024))
    if not re.fullmatch("thr_[A-Za-z0-9_-]{1,160}", request["thread"]):
        raise ValueError("Invalid BB identifier")
    key = session_token("bb", request["thread"])
    with ExitStack() as locks:
        for file in (Path(config["delivery_lock"]), Path(config["capture_root"]).parent / "prepare.lock"):
            lock = locks.enter_context(file.open("r"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        scope = json.loads(run(config["receiver"], "purge-scope-" + key))
        if request["apply"] != scope["digest"]:
            raise ValueError("History requires a completed matching library purge")
        print(json.dumps(erase(config, scope, key)))


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["RCLONE_DRIVE_USE_TRASH"] = "false"
    try:
        main()
    except Exception as exc:
        sys.exit(f"Encrypted purge failed ({type(exc).__name__})")
