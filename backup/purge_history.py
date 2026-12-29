"""Restricted controller operation for the dedicated encrypted conversation repository."""
from contextlib import closing, contextmanager, ExitStack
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

from archive_index import HEX, REPO
from exporters import purge_filter
from exporters.purge_filter import OTHER, TARGET, UNRESOLVED, session_token
from exporters.session_tree import digest
import older_backups
from purge_scan import Index, publish
from restore_drive import originals, replacement_ids
from restore_local_archive import output_path
import search_checkpoint
from thread_purge import excluded, exclusions, remapped

FULL = "agent-session-local-archive.tar"


def run(command, *args, cwd=None):
    return subprocess.check_output([*command, *args], cwd=cwd, stdin=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)


def inventory(command):
    snapshots = json.loads(run(command, "snapshots", "--json")) or []
    if not snapshots or any(not HEX.fullmatch(r["id"]) for r in snapshots):
        raise ValueError("Missing archive snapshot inventory")
    return {r["id"]: r for r in snapshots}


def files(command, sid):
    """Every file in a snapshot, with its size. A link or special file has none."""
    rows = map(json.loads, run(command, "ls", "--json", sid).splitlines())
    result = {}
    for row in rows:
        if row.get("type") == "file":
            result[row["path"]] = row.get("size", 0)
        elif row.get("type") not in (None, "dir", "snapshot"):
            result[row["path"]] = None
    return result


def checkpoint_rows(command, sid, folder, generation):
    locator = folder / "locations.db"
    with subprocess.Popen([*command, "dump", sid, "/" + search_checkpoint.NAME],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        search_checkpoint.verify(proc.stdout, generation, restore={"locations.db": locator})
        if proc.wait():
            raise ValueError("Checkpoint read failed")
    return read_locator(folder)


def read_locator(folder):
    locator = folder / "locations.db"
    with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
        rows = set(db.execute("SELECT path,member,hash FROM files"))
        tokens = exclusions(db)
    needed = list(originals(folder))
    locator.unlink()
    return rows, tokens, needed


def file_set(root):
    result = {}
    for path in root.rglob("*"):
        name = "/" + path.relative_to(root).as_posix()
        if path.is_symlink():
            result[name] = "link:" + os.readlink(path)
        elif path.is_file():
            result[name] = digest(path)
        elif not path.is_dir():
            raise ValueError("Unexpected special file in a backup")
    return result


def stored(command, sid):
    """The same set, read back from the encrypted repository without a second copy on disk."""
    result = {}
    with subprocess.Popen([*command, "dump", "--archive", "tar", sid, "/"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for info in tar:
                name = "/" + info.name.strip("/")
                if info.isfile():
                    result[name] = hashlib.file_digest(tar.extractfile(info), "sha256").hexdigest()
                elif info.issym():
                    result[name] = "link:" + info.linkname
                elif not info.isdir():
                    raise ValueError("Unexpected special file in a backup")
        while proc.stdout.read(1024**2):
            pass
        if proc.wait():
            raise ValueError("Snapshot read failed")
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


class Refused(ValueError):
    """This backup cannot be separated. Nothing about it has changed."""


def replace(command, snapshot, edit, scratch, known, keep=None):
    """Save an edited copy of a backup and prove it before the original can go.

    EDIT changes a restored copy and says whether anything went. KEEP maps a
    path to the digests that must survive there.
    """
    sid = snapshot["id"]
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        root = Path(directory).resolve()
        source = root / "source"
        run(command, "restore", sid, "--verify", "--target", str(source))
        before = file_set(source)
        if not edit(source):
            return None
        if edit(source):
            raise ValueError("Excluded content survived filtering")
        expected = file_set(source)
        if not expected.keys() <= before.keys():
            raise ValueError("Filtering added files to a backup")
        if any(pin in (keep or {}).get(name, ()) and expected.get(name) != pin for name, pin in before.items()):
            raise Refused("a file the library keeps for another session")
        origin = "purge-origin:" + sid
        for candidate in sorted(s for s, info in known.items() if origin in (info.get("tags") or [])):
            if stored(command, candidate) == expected:
                return candidate
        tags = dict.fromkeys([*(snapshot.get("tags") or []), origin])
        args = [arg for tag in tags for arg in ("--tag", tag)]
        output = run(command, "backup", "--json", "--force", *args, ".", cwd=source)
        replacement = next(row["snapshot_id"] for row in map(json.loads, output.splitlines())
                           if row.get("message_type") == "summary")
        if not HEX.fullmatch(replacement) or replacement == sid:
            raise ValueError("Missing replacement snapshot")
        if stored(command, replacement) != expected:
            raise ValueError("Recovery verification failed")
        return replacement


def replace_capture(command, snapshot, physical, tokens, scratch, known, keep=None):
    def edit(source):
        if any(p.is_symlink() for p in source.rglob("*")):
            raise ValueError("Unexpected symbolic link in capture")
        return filter_capture(source / physical.relative_to("/"), physical, tokens)
    replacement = replace(command, snapshot, edit, scratch, known, keep)
    if not replacement:
        raise ValueError("The selected capture holds nothing to remove")
    return replacement


def replace_older(command, snapshot, size, tokens, scratch, known, keep):
    """Rewrite a backup of any other layout. Return its replacement, how many files went and how many stay undecided."""
    if shutil.disk_usage(scratch).free < size + 1024**3:
        raise Refused("larger than the free scratch space")
    unsettled = removed = 0

    def edit(source):
        nonlocal unsettled, removed
        try:
            review = older_backups.Review(source, tokens, keep)
            changed = review.apply()
        except (KeyError, TypeError, AttributeError, OSError, sqlite3.Error):
            raise Refused("a file in a form this code does not know") from None
        except ValueError as error:
            raise Refused(str(error)) from None
        unsettled = len(review.unsettled)
        removed += sum(path not in review.folders for path in review.removed)
        return changed
    return replace(command, snapshot, edit, scratch, known, keep), removed, unsettled


def inspect(command, sid, physical, tokens, scratch, seen):
    """Look for the thread in a capture's files, reports and shared stores."""
    result = OTHER
    receipt = json.loads(run(command, "dump", sid, str(physical / "capture.json")))
    if receipt["archive"] != REPO or receipt["schema"] != 1 or receipt.get("session_catalog_sha256"):
        raise ValueError("Invalid capture receipt")
    pending, sizes = [], {}
    for source, spec in receipt["sources"].items():
        if not re.fullmatch("[a-zA-Z0-9_-]+", source):
            raise ValueError("Invalid capture source")
        directory = physical / source
        raw = run(command, "dump", sid, str(directory / "manifest.json"))
        if hashlib.sha256(raw).hexdigest() != spec["sha256"] or spec["kind"] not in ("native", "bb"):
            raise ValueError("Invalid capture manifest")
        data = json.loads(raw)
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
        # A report can name files that this capture no longer holds.
        reports = {key: data[key] for key in ("coverage", "deferred", "conversation_folders") if key in data}
        if purge_filter.scrub(reports, lambda name: name not in members and purge_filter.classify(
                tokens, spec["kind"], name, directory / name) == TARGET) != reports:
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
            key = (str(directory), name, name in databases, tuple((item, members[item]) for item in group))
            pending.append(key)
        sizes.update({(str(directory), row["path"]): row["bytes"] for row in data["files"]})
    # Check all cheap manifest claims before retrieving even one shared store.
    for batch in batches(pending, sizes):
        missing = [key for key in batch if key not in seen]
        if len(batch) != len(missing) and hasattr(tokens, "opaque"):
            # These verdicts were computed in a different snapshot's probe.
            tokens.opaque = True
        if missing:
            read_batch(command, sid, scratch, missing, tokens, seen)
        if any(seen[key] == TARGET for key in batch):
            return TARGET
        if any(seen[key] == UNRESOLVED for key in batch):
            result = UNRESOLVED
    return result


def batches(pending, sizes):
    batch, total = [], 0
    for key in pending:
        directory, _, _, group = key
        size = sum(sizes[directory, name] for name, _ in group)
        if batch and (total + size > 256 * 1024**2 or len(batch) == 128):
            yield batch
            batch, total = [], 0
        batch.append(key)
        total += size
    if batch:
        yield batch


@contextmanager
def restore_batch(command, sid, scratch, batch):
    """One verified restore per batch, keeping SQLite sidecars with their database."""
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        root = Path(tmp).resolve() / "files"
        paths = {}
        for directory, _, _, group in batch:
            for name, checksum in group:
                member = directory + "/" + name
                if (not name or Path(name).is_absolute() or ".." in Path(name).parts
                        or str(Path(member)) != member or not HEX.fullmatch(checksum)):
                    raise ValueError("Unsafe capture member")
                paths[member] = checksum
        args = []
        for member in paths:
            # Restic uses Go filepath.Match syntax. Pass argv directly, never a shell or list file.
            literal = "".join(("\\" if ch in "*?[]\\" else "") + ch for ch in member)
            args.extend(("--include", literal))
        run(command, "restore", sid, "--verify", "--target", str(root), *args)
        for member, checksum in paths.items():
            local = root / member.lstrip("/")
            if local.resolve(strict=True) != local or not local.is_file() or digest(local) != checksum:
                raise ValueError("Capture readback differs from manifest")
        yield root


def read_batch(command, sid, scratch, batch, tokens, seen):
    with restore_batch(command, sid, scratch, batch) as root:
        for key in batch:
            directory, name, database, _ = key
            seen[key] = holds_thread(root / directory.lstrip("/") / name, name, database, tokens)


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


def old_checkpoint(command, sid, folder):
    """The rows of an index checkpoint made before checkpoints named their generation."""
    locator, sums, actual = folder / "locations.db", None, {}
    with subprocess.Popen([*command, "dump", sid, "/" + search_checkpoint.NAME],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|*") as tar:
            for item in tar:
                if item.isdir():
                    continue
                if not item.isreg() or item.name in actual:
                    raise Refused("an index checkpoint with an unknown member")
                with tar.extractfile(item) as data:
                    if item.name == "SHA256SUMS":
                        sums = data.read().decode().splitlines()
                        continue
                    try:
                        output_path(folder / "unused", item.name)
                    except ValueError:
                        raise Refused("an index checkpoint with an unknown member") from None
                    if item.name == "locations.db":
                        with locator.open("xb") as out:
                            shutil.copyfileobj(data, out)
                        actual[item.name] = digest(locator)
                    else:
                        actual[item.name] = hashlib.file_digest(data, "sha256").hexdigest()
        while proc.stdout.read(1024**2):
            pass
        if proc.wait():
            raise ValueError("Checkpoint read failed")
    if "locations.db" not in actual or sorted(sums or ()) != sorted(f"{pin}  {name}" for name, pin in actual.items()):
        raise Refused("an index checkpoint that fails its own checksums")
    return rows_of(locator)


def derived_copy(rows, extra, tokens, pins):
    """Whether an export holds the thread, and which other files nothing else would keep."""
    mine = {row for row in rows if excluded(tokens, *row)}
    only = {pin for _, _, pin in set(rows) - mine if pin not in pins}
    only |= {pin for pin, target in extra.items()
             if not target and pin not in pins and purge_filter.source_token(pin) not in tokens}
    return bool(mine) or any(extra.values()), only


def rows_of(locator):
    with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
        rows = set(db.execute("SELECT path,member,hash FROM files"))
    locator.unlink()
    return rows


def full_export(command, sid, generation, folder, tokens):
    """The rows of a full archive export, and the digests it holds outside them."""
    mapping, locator = {}, folder / "locations.db"
    with subprocess.Popen([*command, "dump", sid, "/" + FULL], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            search_checkpoint.verify(proc.stdout, generation, restore={"locations.db": locator}, archive=mapping)
        except (ValueError, KeyError, tarfile.TarError):
            raise Refused("an export that fails its own checks") from None
        if proc.wait():
            raise ValueError("Export read failed")
    extra = {}
    for name, pin in mapping["raw"].items():
        _, _, source, *rest = name.split("/", 3)
        if rest and rest[0] != "manifest.json":  # receipts and manifests describe the other files
            kinds = ("bb", "native")
            extra[pin] = any(purge_filter.classify(tokens, kind, rest[0], "/" + name, pin) == TARGET for kind in kinds)
    return rows_of(locator), extra


def mentioned(command, sid, tokens):
    """Look for the thread's IDs in every byte of a snapshot. A file it cannot read counts too."""
    with subprocess.Popen([*command, "dump", "--archive", "tar", sid, "/"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for info in tar:
                if info.isfile() and older_backups.stream_mentions(info.name, tar.extractfile(info), tokens) is not False:
                    proc.kill()
                    return True
        if proc.wait():
            raise ValueError("Snapshot read failed")
    return False


class Sizes(dict):
    """Retain the exact path and length test for recovery without persisting private names."""

    def __contains__(self, name):
        return super().__contains__(hashlib.sha256(name.encode()).hexdigest())

    def __getitem__(self, name):
        return super().__getitem__(hashlib.sha256(name.encode()).hexdigest())


def layout(command, sid, snapshot, physical, cache, tokens):
    """List each immutable tree once. Tags are part of the snapshot's Restic ID."""
    with cache.lookup(["layout", sid], tokens) as (value, probe, record):
        if value is not None:
            return value
        paths = files(command, sid)
        tags = snapshot.get("tags") or []
        info = dict(sizes={hashlib.sha256(path.encode()).hexdigest(): n for path, n in paths.items()})
        if paths.keys() == {"/archive-verified.json"} and "archive-verified:" + REPO in tags:
            marker = json.loads(run(command, "dump", sid, "/archive-verified.json"))
            if not HEX.fullmatch(marker["snapshot"]) or "archive-capture:" + marker["snapshot"] not in tags:
                raise ValueError("Invalid capture marker")
            info.update(marker=marker["snapshot"])
        elif paths.keys() == {"/" + search_checkpoint.NAME}:
            generation = next((v[17:] for v in tags if v.startswith("index-generation:")), "")
            if HEX.fullmatch(generation):
                info.update(checkpoint=generation)
            else:
                info.update(derived=None)
        elif paths.keys() == {"/" + FULL}:
            info.update(derived=next((v[17:] for v in tags if v.startswith("index-generation:")), ""))
        elif index := older_backups.index_sources(paths, lambda name: run(command, "dump", sid, name)):
            info.update(sources=sorted(index))
        elif str(physical / "capture.json") in paths and str(physical / "session-catalog.json") not in paths:
            if None in paths.values():
                raise ValueError("Unsupported archive member")
            info.update(capture=True)
        else:
            info.update(foreign=foreign(paths, probe))
        record(info)
        return info


def resolves(needed, contents, snapshots):
    """The required originals that restore_drive can find in these snapshots."""
    moved = replacement_ids(snapshots)
    present = {info["id"]: contents[info["id"]] for info in snapshots}
    return {(sid, name, pin) for sid, name, pin, size in needed
            if name in (held := present.get(moved.get(sid, sid), {})) and size in (None, held[name])}


@contextmanager
def exclusive(path, *, wait=True):
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield


@contextmanager
def writers(config):
    with ExitStack() as stack:
        if "delivery_lock" in config:
            stack.enter_context(exclusive(Path(config["delivery_lock"])))
        stack.enter_context(exclusive(Path(config["capture_root"]).parent / "prepare.lock"))
        yield


def committed(config):
    return (Path(config["capture_root"]).parent / "committed-snapshot").read_text().strip()


def check_repository(config):
    command = config["restic_command"]
    physical = Path(config["capture_root"])
    if (not physical.is_absolute() or physical.name != "current" or not HEX.fullmatch(config["repository_id"])
            or json.loads(run(command, "cat", "config"))["id"] != config["repository_id"]):
        raise ValueError("Wrong conversation repository")


def install(config, scope, key):
    if key not in scope["tokens"] or any(not HEX.fullmatch(token) for token in scope["tokens"]):
        raise ValueError("Invalid receiver exclusions")
    policy = Path(config["purge_policy"])
    with exclusive(Path(config["capture_root"]).parent / "prepare.lock"):
        tokens = set(json.loads(policy.read_bytes())) | set(scope["tokens"])
        publish(policy, sorted(tokens))
    return tokens


def erase(config, scope, key):
    check_repository(config)
    tokens = install(config, scope, key)
    with ExitStack() as locks:
        return process(config, scope, tokens, locks)


def process(config, scope, tokens, locks):
    command = config["restic_command"]
    physical = Path(config["capture_root"])
    scratch = Path(config["scratch"]).resolve(strict=True)
    policy = Path(config["purge_policy"])
    current = committed(config)
    before = inventory(command)
    if current not in before:
        raise ValueError("Missing committed capture")
    cache = Index(config)
    seen = {}

    def capture(sid):
        with cache.lookup(["capture", sid], tokens) as (value, probe, record):
            if value is None:
                value = inspect(command, sid, physical, probe, scratch, seen)
                record(value)
            return value

    def mentions(sid):
        with cache.lookup(["legacy", sid], set(scope["tokens"])) as (value, probe, record):
            if value is None:
                value = mentioned(command, sid, probe)
                record(value)
            return value

    # The committed baseline cannot be retired. Check only this capture and its
    # verification marker before starting the historical repository walk.
    requested = set(scope["tokens"])
    baseline = layout(command, current, before[current], physical, cache, requested)
    if baseline.get("capture") and capture(current) == TARGET:
        applied = set(json.loads(run(config["receiver"], "status")))
        delivered = any(mid in applied and "archive-capture:" + current in (row.get("tags") or [])
                        for mid, row in before.items())
        return dict(encrypted_history="awaiting_clean_capture" if delivered else "awaiting_delivery",
                    captures=1, blocked={}, baseline=current)
    contents = {}
    captures, checkpoints, markers, blocked = [], [], {}, {}
    older, derived, sources = [], [], {}
    reviewed = set(scope["snapshots"])

    def block(reason):
        blocked[reason] = blocked.get(reason, 0) + 1

    for sid, snapshot in before.items():
        info = baseline if sid == current else layout(command, sid, snapshot, physical, cache, requested)
        contents[sid] = Sizes(info["sizes"])
        if "marker" in info:
            markers[sid] = info["marker"]
        elif "checkpoint" in info:
            checkpoints.append((sid, info["checkpoint"]))
        elif "derived" in info:
            derived.append((sid, info["derived"]))
        elif "sources" in info:
            sources[sid] = set(info["sources"])
        elif info.get("capture"):
            verdict = capture(sid)
            if verdict == TARGET:
                captures.append(sid)
            elif verdict == UNRESOLVED:
                block("capture with an unsettled owner")
        # Only this thread. An earlier purge already dealt with its own.
        elif sid in reviewed or info["foreign"]:
            older.append(sid)
        elif not config.get("search_older_layouts"):
            block("older backup, not searched")
        elif mentions(sid):
            older.append(sid)
    # Dropping the marker of a capture that has not arrived would lose
    # everything else in it, and stop the deliveries that build on it.
    applied = set(json.loads(run(config["receiver"], "status")))
    newest = max((before[mid]["time"] for mid in markers if mid in applied), default="")
    if any(sid in {*captures, *older} and mid not in applied and before[mid]["time"] > newest for mid, sid in markers.items()):
        return dict(encrypted_history="awaiting_delivery", captures=len(captures), blocked=blocked)
    if current in older:
        return dict(encrypted_history="awaiting_clean_capture", captures=0, blocked=blocked, baseline=current)
    drop = set()
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        root = Path(directory).resolve()
        # Reuse the verified stream instead of downloading the latest checkpoint twice.
        latest = search_checkpoint.save(config, restore={"locations.db": root / "locations.db"})
        retained, policy_tokens, needed = read_locator(root)
        if not set(scope["tokens"]) <= policy_tokens or any(excluded(tokens, *row) for row in retained):
            raise ValueError("Checkpoint missing the completed purge")
        cache.checkpoint(latest["snapshot"], retained)
        for sid, generation in checkpoints:
            if sid == latest["snapshot"]:
                continue
            with cache.lookup(["checkpoint", sid], tokens) as (value, probe, record):
                if value is False:
                    continue
                # A positive decision also depends on the exact verified successor.
                proof = ["superseded", sid, latest["snapshot"], scope["histories"]]
                with cache.lookup(proof, tokens) as (verified, check, retire):
                    if verified is None:
                        old, _, _ = checkpoint_rows(command, sid, root, generation)
                        if not any(excluded(probe, *row) for row in old):
                            record(False)
                            continue
                        kept = {(path, remapped(member, scope["histories"]), pin) for path, member, pin in old}
                        if any(row not in retained and not excluded(policy_tokens, *row) for row in kept):
                            raise ValueError("New checkpoint lacks unrelated history")
                        check.opaque = True
                        retire(True)
                    drop.add(sid)
        keep, pins = {}, {pin for _, _, pin in retained}
        for _, member, pin in retained:
            keep.setdefault(member, set()).add(pin)

        for sid, generation in derived:
            try:
                if generation is None:
                    old, extra = old_checkpoint(command, sid, root), {}
                elif HEX.fullmatch(generation):
                    old, extra = full_export(command, sid, generation, root, tokens)
                else:
                    raise Refused("an export without a generation")
            except Refused as reason:
                block(f"older backup: {reason}")
                continue
            holds, only = derived_copy(old, extra, tokens, pins)
            if holds and only:
                block("older backup: an export with files the library no longer has")
            elif holds:
                drop.add(sid)
    # Old search indexes can be large too. Only the rewrite result determines
    # whether an index of a legacy backup should be dropped.
    index_hits = {sid for sid, index in sources.items() if index.intersection(captures) or mentions(sid)}
    # No delivery or capture lock during the scan. A changed baseline, receipt,
    # policy or generation invalidates this plan, never the immutable scan cache.
    locks.enter_context(writers(config))

    def unchanged():
        return (not (physical.parent / "active-attempt").exists() and current == committed(config)
                and tokens == set(json.loads(policy.read_bytes()))
                and applied == set(json.loads(run(config["receiver"], "status")))
                and latest["generation"] == run(config["reader_command"], "checkpoint-state").decode().strip())

    if not unchanged() or inventory(command).keys() != before.keys() | {latest["snapshot"]}:
        return dict(encrypted_history="retry", blocked={})
    replacements = {}
    # Rewrite the newest generation first. An interrupted predecessor then
    # finds its finished copy instead of making a competing one.
    def newest_generation(items):
        return sorted(items, key=lambda s: -sum(t.startswith("purge-origin:") for t in before[s].get("tags") or []))
    for sid in newest_generation(captures):
        replacements[sid] = replace_capture(command, before[sid], physical, tokens, scratch, before, keep)
        drop.add(sid)
        verdict = capture(replacements[sid])
        if verdict == TARGET:
            raise ValueError("Replacement still holds excluded content")
        if verdict == UNRESOLVED:
            block("capture with an unsettled owner")
    rewritten = {}
    for sid in newest_generation(older):
        try:
            replacement, removed, unsettled = replace_older(command, before[sid], sum(filter(None, contents[sid].values())),
                                                            tokens, scratch, before, keep)
        except Refused as reason:
            block(f"older backup: {reason}")
            continue
        if replacement:
            replacements[sid] = replacement
            rewritten[sid] = removed
            drop.add(sid)
        if unsettled:
            block("older backup with an unsettled owner")
    for sid, index in sources.items():
        # An early search index holds nothing but text from the backups it lists.
        if index.intersection(rewritten) or sid in index_hits:
            if index <= before.keys() | replacement_ids(before.values()).keys():
                drop.add(sid)
            else:
                block("older backup: a search index whose sources are gone")
    drop.update(mid for mid, sid in markers.items() if sid in {*captures, *rewritten})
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
    if not unchanged():
        return dict(encrypted_history="retry", blocked={})
    if drop:
        run(command, "forget", *sorted(drop))
    run(command, "prune", "--max-unused", "0")
    run(command, "check")
    if inventory(command).keys() != verified.keys() - drop:
        raise ValueError("Unexpected post-purge snapshot inventory")
    blocked = dict(sorted(blocked.items()))
    return dict(encrypted_history="partial" if blocked else "purged", blocked=blocked, replaced=len(replacements),
                older_replaced=len(rewritten), older_files_removed=sum(rewritten.values()),
                retired=len(drop), recoverable=len(reachable), unrecoverable=len(needed) - len(reachable),
                recovery_checkpoint=latest["snapshot"], scanned=cache.scanned, reused=cache.hits)


def approved(config, key, digest):
    scope = json.loads(run(config["receiver"], "purge-scope-" + key))
    if not HEX.fullmatch(digest) or digest != scope["digest"] or key not in scope["tokens"]:
        raise ValueError("History requires a completed matching library purge")
    return scope


def queue_path(config):
    return Path(config["purge_policy"]).with_name("history-queue.json")


def submit(config, request):
    """Acknowledge only durable exclusions and a separately authenticated job."""
    key = session_token(*purge_filter.session(request["root"]))
    scope = approved(config, key, request["apply"])
    path = queue_path(config)
    with exclusive(path.with_suffix(".lock")):
        jobs = json.loads(path.read_bytes()) if path.exists() else {}
        if key in jobs:
            job = jobs[key]
            if job["digest"] != scope["digest"] or job["repository"] != config["repository_id"]:
                raise ValueError("Queued purge identity changed")
            return job["result"]
        check_repository(config)
        install(config, scope, key)
        result = dict(encrypted_history="queued", blocked={})
        jobs[key] = dict(digest=scope["digest"], repository=config["repository_id"], result=result)
        publish(path, jobs)
        return result


def combine(scopes):
    """Combine only receiver-approved scopes. Resolve successive edits to a shared history."""
    tokens, snapshots, histories = set(), set(), {}
    for scope in scopes:
        tokens.update(scope["tokens"])
        snapshots.update(scope["snapshots"])
        for old, new in scope["histories"].items():
            if histories.setdefault(old, new) != new:
                raise ValueError("Conflicting history revisions")
    for old, new in histories.items():
        seen = {old}
        while new in histories:
            if new in seen:
                raise ValueError("Cyclic history revisions")
            seen.add(new)
            new = histories[new]
        histories[old] = new
    return dict(tokens=sorted(tokens), snapshots=sorted(snapshots), histories=histories)


def drain(config):
    path = queue_path(config)
    if not path.exists():
        return
    with exclusive(path.with_suffix(".worker"), wait=False):
        with exclusive(path.with_suffix(".lock")):
            jobs = json.loads(path.read_bytes())
            tokens = set(json.loads(Path(config["purge_policy"]).read_bytes()))
        pending = {k: v for k, v in jobs.items() if v["result"]["encrypted_history"] not in ("purged", "partial")}
        if not pending:
            return
        current = committed(config)
        if all(v["result"]["encrypted_history"] == "awaiting_clean_capture" and
               v["result"].get("baseline") == current for v in pending.values()):
            return
        scopes = []
        for key, job in pending.items():
            if not HEX.fullmatch(key) or job["repository"] != config["repository_id"]:
                raise ValueError("Invalid queue identity")
            scopes.append(approved(config, key, job["digest"]))
        scope = combine(scopes)
        if not set(scope["tokens"]) <= tokens or not all(HEX.fullmatch(token) for token in tokens):
            raise ValueError("Collector policy no longer covers queued exclusions")
        check_repository(config)
        with ExitStack() as locks:
            result = process(config, scope, tokens, locks)
        with exclusive(path.with_suffix(".lock")):
            latest = json.loads(path.read_bytes())
            for key, job in pending.items():
                if latest.get(key) != job:
                    raise ValueError("Queue changed during purge")
                latest[key]["result"] = result
            publish(path, latest)
        return result


def main():
    local = (sys.argv[1:] == ["--drain"] and "SSH_ORIGINAL_COMMAND" not in os.environ and os.geteuid() == 0)
    if not local and (os.environ.get("SSH_ORIGINAL_COMMAND") != "purge-history" or len(sys.argv) != 1):
        raise ValueError("Use the dedicated history operator")
    config = json.loads(Path("/etc/agent-conversation-archive/history.json").read_bytes())
    if local:
        result = drain(config)
        if result:
            print(result["encrypted_history"])
    else:
        request = json.loads(sys.stdin.buffer.read(16 * 1024**2))
        print(json.dumps(submit(config, request)))


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["RCLONE_DRIVE_USE_TRASH"] = "false"
    try:
        main()
    except subprocess.CalledProcessError as exc:
        # The arguments can hold paths, so name the program only.
        sys.exit(f"Encrypted purge failed ({Path(exc.cmd[0]).name} exited {exc.returncode})")
    except Exception as exc:
        sys.exit(f"Encrypted purge failed ({type(exc).__name__})")
