"""Unattended maintenance of a published local Recoll index, under locations.lock."""
from contextlib import closing, contextmanager
import ctypes
import errno
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from archive_index import FOLDED, extra_indexes, index_lock, segments
from latest_search import finish_fold, path_list, recoll_files, retire_segments, sync_directory


def trigger(publication):
    # Scheduling heuristics, never limits on publication or concurrent readers.
    if publication["segments"] >= 8:
        return "segment count"
    hidden = publication["hidden_base_locations"]
    if hidden and hidden * 10 >= publication["indexed_locations"]:
        return "obsolete locations"
    return None


def cleanup(conf):
    # A killed worker may leave an entire generation behind. Reclaim it
    # before the next capture checks its free-space reserve.
    for parent in (conf, conf.parent):
        for entry in parent.glob(".fold-*"):
            if (re.fullmatch(r"\.fold-[a-z0-9_]{8}", entry.name) and not entry.is_symlink()
                    and (entry / ".maintenance").is_file()):
                shutil.rmtree(entry)
    if (conf / "segments").exists():
        # Under the writer lock, only the committed locator may name a
        # live segment. Reclaim failed builds before enforcing the reserve.
        uri = (conf.parent / "locations.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            retire_segments(conf, segments(db))


def exchange(old, new):
    """Linux renameat2(RENAME_EXCHANGE) never leaves xapiandb absent."""
    switch = ctypes.CDLL(None, use_errno=True).renameat2
    if switch(-100, os.fsencode(old), -100, os.fsencode(new), 2):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    sync_directory(old.parent)
    sync_directory(new.parent)


def execute(scratch, reserve, args, data=b""):
    with tempfile.TemporaryFile(dir=scratch) as src:
        src.write(data)
        src.seek(0)
        with subprocess.Popen(args, stdin=src, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env=dict(os.environ, TMPDIR=str(scratch))) as child:
            while child.poll() is None:
                if shutil.disk_usage(scratch).free < reserve:
                    child.kill()
                    child.wait()
                    raise OSError(errno.ENOSPC, "Maintenance would consume capture reserve")
                try:
                    child.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
            if child.returncode:
                print(f"Index maintenance {args[0]} failed (exit {child.returncode})", file=sys.stderr)
                raise subprocess.CalledProcessError(child.returncode, args)


@contextmanager
def workspace(parent):
    with tempfile.TemporaryDirectory(dir=parent, prefix=".fold-") as directory:
        path = Path(directory)
        (path / ".maintenance").touch(exist_ok=False)
        yield path


def build(conf, scratch, indexes, obsolete, reserve, merge_root):
    settings = (conf / "recoll.conf").read_bytes()
    if re.search(rb"(?im)^\s*(?:\[|(?:dbdir|cachedir)\s*=)", settings):
        raise ValueError("Maintenance requires flat relative Recoll defaults")
    def configure(directory):
        for name in ("recoll.conf", "backends", "mimeconf", "mimemap", "mimeview", "ptrans"):
            if (conf / name).is_file():
                shutil.copyfile(conf / name, directory / name)

    configure(scratch)
    candidate = scratch / "xapiandb"
    # Merge existing postings directly. Original absolute URLs can belong
    # to an offline host after restore, and must not be reopened as files.
    if obsolete:
        # Only the final packed database must share a filesystem with
        # the live index. Prune in a private, disposable working copy.
        with workspace(merge_root) as merge:
            configure(merge)
            interim = merge / "xapiandb"
            execute(merge, reserve, ["xapian-compact", *indexes, interim])
            execute(merge, reserve, ["recollindex", "-c", merge, "-e"], path_list(obsolete))
            execute(scratch, reserve, ["xapian-compact", "--no-renumber", interim, candidate])
    else:
        execute(scratch, reserve, ["xapian-compact", *indexes, candidate])
    execute(scratch, reserve, ["xapian-check", candidate])
    return candidate


def maintain(work, publication, reserve):
    """Only replace a verified, already published generation. Never change pins."""
    reason = trigger(publication)
    if not reason:
        return dict(state="idle")
    return consolidate(work, publication, reserve, reason)


def consolidate(work, publication, reserve, reason):
    conf = work / "config"
    original = conf / "xapiandb"
    with closing(sqlite3.connect(work / "locations.db", timeout=60)) as db:
        active = segments(db)
        indexes = [original, *map(Path, extra_indexes(conf, active))]
        if original.resolve(strict=True) != original or (original / FOLDED).exists():
            raise ValueError("Unexpected maintenance source")
        wanted = {r[0] for r in db.execute("SELECT DISTINCT local FROM search_files")}
        base = recoll_files(conf)
        obsolete = base - wanted
        if not wanted or len(obsolete) != publication["hidden_base_locations"]:
            raise ValueError("Unexpected publication before maintenance")
        purged = len(obsolete)
        if active and obsolete == base:
            # After a rebuild nothing in the old base is visible. Leave it out
            # of the merge instead of copying and pruning all of it.
            indexes, obsolete = indexes[1:], set()
        size = sum(p.stat().st_size for index in indexes for p in index.glob("*.glass"))
        # Allow one merge plus a second packed copy after pruning. Guard
        # the reserve while the tools run too, as allocation can vary.
        pruning = bool(obsolete)
        split = pruning and work.stat().st_dev != conf.stat().st_dev
        required = reserve + size * (2 if pruning and not split else 1)
        report = dict(reason=reason, required_free_bytes=required, input_bytes=size)
        if split:
            report["required_work_free_bytes"] = reserve + size
        if shutil.disk_usage(conf).free < required or (split and shutil.disk_usage(work).free < reserve + size):
            return dict(report, state="deferred")
        with workspace(conf) as scratch:
            try:
                candidate = build(conf, scratch, indexes, obsolete, reserve, work if split else conf)
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    return dict(report, state="deferred")
                raise
            if recoll_files(scratch) != wanted:
                raise ValueError("Consolidated locations differ from published search")
            output = sum(p.stat().st_size for p in candidate.glob("*.glass"))
            if shutil.disk_usage(conf).free < reserve:
                return dict(report, state="deferred")
            (candidate / FOLDED).touch(exist_ok=False)
            for path in candidate.iterdir():
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
            sync_directory(candidate)
            with index_lock(conf, exclusive=True):
                exchange(original, candidate)
                finish_fold(db, conf)
            retire_segments(conf, {})
            return dict(report, state="completed", output_bytes=output,
                        purged_locations=purged, merged_segments=len(active))
