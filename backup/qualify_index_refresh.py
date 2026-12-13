"""Measure a real historical delta on a separate disposable Linux index volume."""
import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

from archive_index import HEX, search_paths, segments
from latest_search import path_list, recoll_files
from local_archive import file_under

QUERIES = ("mime:*", "allocator", "YouTube", '"Gemini CLI"')


def inventory(config):
    return {q: list(dict.fromkeys(path for path, in search_paths(config, q))) for q in QUERIES}


def sample(previous, work, library, budget):
    """Choose the same largest superseded pin per provider within the byte budget."""
    with closing(sqlite3.connect(previous.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("ATTACH ? AS live", ((work / "locations.db").as_uri() + "?mode=ro",))
        rows = db.execute("""
            SELECT path,hash,bytes FROM main.search_files
            EXCEPT SELECT path,hash,bytes FROM live.search_files
            ORDER BY bytes DESC,path
        """)
        selected = {}
        root = (library / "current").resolve(strict=True)
        for path, pin, size in rows:
            provider = path.split("/")[2]
            if size > budget or provider in selected or not HEX.fullmatch(pin):
                continue
            target = file_under(root / "history" / pin, path)
            with target.open("rb") as src:
                if target.stat().st_size != size or hashlib.file_digest(src, "sha256").hexdigest() != pin:
                    raise ValueError("Historical input mismatch")
            selected[provider] = str(target)
            budget -= size
    if not selected:
        raise ValueError("No superseded files within the budget")
    return set(selected.values())


def measure(config, database, flags, paths):
    # Linux accounts child block writes in 512-byte units, including filter children.
    with tempfile.TemporaryFile() as src:
        src.write(path_list(paths))
        src.seek(0)
        start = time.monotonic()
        with subprocess.Popen(["recollindex", "-c", config, *flags], stdin=src,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            low = shutil.disk_usage(database).free
            while True:
                pid, status, usage = os.wait4(child.pid, os.WNOHANG)
                if pid:
                    break
                time.sleep(0.25)
                low = min(low, shutil.disk_usage(database).free)
            child.returncode = os.waitstatus_to_exitcode(status)
            if child.returncode:
                raise RuntimeError(f"Index update exited {child.returncode}, minimum sampled free bytes {low}. "
                                   "Discard the scratch copy")
        subprocess.run(["sync", "-f", database], check=True)
        free = shutil.disk_usage(database).free
        return dict(seconds=round(time.monotonic() - start, 2), block_write_bytes=usage.ru_oublock * 512,
                    peak_rss_kib=usage.ru_maxrss, free_bytes=free, minimum_sampled_free_bytes=min(low, free),
                    table_bytes=sum(f.stat().st_size for f in database.glob("*.glass")))


def qualify(config, scratch, previous, budget, flushes):
    work = Path(config["work"]).resolve(strict=True)
    live = work / "config"
    if scratch.stat().st_dev in {work.stat().st_dev, live.stat().st_dev,
                                 (live / "xapiandb").stat().st_dev}:
        raise ValueError("Use a separate disposable volume")
    for item in [scratch / "xapiandb", *(scratch / "xapiandb").iterdir(), *scratch.iterdir()]:
        if item.resolve(strict=True) != item or item.stat().st_dev != scratch.stat().st_dev:
            raise ValueError("Unexpected scratch mount or link")
    conf = scratch / "recoll.conf"
    original = conf.read_bytes()
    if original != (live / "recoll.conf").read_bytes():
        raise ValueError("Start with the installed Recoll configuration")
    if re.search(rb"(?m)^\s*(?:\[|(?:dbdir|cachedir)\s*=)", original):
        raise ValueError("Use a flat Recoll configuration with relative defaults")
    settings = re.sub(rb"(?m)^\s*idxflushmb\s*=.*$", b"", original)
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        if (work / "pending").exists():
            raise ValueError("Finish publication before testing")
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            if segments(db):
                raise ValueError("This single-index benchmark requires an unsegmented source")
        paths = sample(previous, work, Path(config["library"]), budget)
        before = inventory(live)
        expected = set(before["mime:*"])
        if paths & expected or not all(before.values()) or inventory(scratch) != before:
            raise ValueError("Need a matching populated copy and historical inputs outside the live index")
        print(json.dumps(dict(files=len(paths), input_bytes=sum(Path(p).stat().st_size for p in paths),
                              hits={q: len(v) for q, v in before.items()},
                              table_bytes=sum(f.stat().st_size for f in (scratch / "xapiandb").glob("*.glass")),
                              free_bytes=shutil.disk_usage(scratch).free)), flush=True)
        # Start each threshold at the same compaction state. A full disk
        # during an update can only corrupt the per-trial clone.
        for mb in flushes:
            if mb < 1:
                raise ValueError("Use an explicit positive flush threshold")
            with tempfile.TemporaryDirectory(dir=scratch) as tmp:
                trial = Path(tmp)
                database = trial / "xapiandb"
                subprocess.run(["cp", "-R", "--reflink=always", scratch / "xapiandb", database], check=True)
                for name in ("backends", "mimeconf", "mimemap", "mimeview", "ptrans"):
                    if (scratch / name).is_file():
                        shutil.copyfile(scratch / name, trial / name)
                (trial / "recoll.conf").write_bytes(settings + f"\nidxflushmb = {mb}\n".encode())
                if recoll_files(trial) != expected:
                    raise ValueError("Trial configuration did not open the scratch database")
                print(json.dumps(dict(idxflushmb=mb, phase="start",
                                      free_bytes=shutil.disk_usage(database).free)), flush=True)
                for phase, flags in (("add", ["-i", "-f"]), ("prune", ["-e"])):
                    result = measure(trial, database, flags, paths)
                    wanted = expected | paths if phase == "add" else expected
                    if recoll_files(trial) != wanted:
                        raise AssertionError("Unexpected location set after " + phase)
                    print(json.dumps(dict(idxflushmb=mb, phase=phase, **result)), flush=True)
                if inventory(trial) != before:
                    raise AssertionError("Ordered results changed after pruning")
            subprocess.run(["sync", "-f", scratch], check=True)
        if inventory(live) != before or inventory(scratch) != before:
            raise AssertionError("Rollback comparison failed")
        print(json.dumps(dict(ordered_results_restored=True)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("scratch_config", type=Path)
    parser.add_argument("prior_locator", type=Path)
    parser.add_argument("--input-mib", type=int, required=True)
    parser.add_argument("--flush-mb", type=int, nargs="+", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    qualify(json.loads(args.config.read_bytes()), args.scratch_config.resolve(strict=True),
            args.prior_locator.resolve(strict=True), args.input_mib * 1024**2, args.flush_mb)
