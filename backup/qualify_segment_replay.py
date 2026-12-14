"""Replay real local captures in private scratch on a disposable Linux writer."""
import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import sqlite3
from statistics import median
import subprocess
import sys
import tempfile
import time

from archive_index import indexed, segments
from index_maintenance import consolidate
from latest_search import publish_latest
from local_capture import clone

QUERIES = ('"Gemini CLI"', 'YouTube', 'allocator', 'archive', 'compression', 'migration', 'mime:*')


def snapshot(trial):
    with closing(sqlite3.connect(trial / "locations.db")) as db:
        if set(segments(db)) != {p.name for p in (trial / "config/segments").glob("*")}:
            raise ValueError("Unexpected segment inventory")
        return hashlib.sha256(json.dumps(db.execute(
            "SELECT path,hash,bytes FROM search_files ORDER BY path").fetchall()).encode()).hexdigest()


def worker(trial, mount, operation, floor):
    if not (trial / ".replay").is_file():
        raise ValueError("Expected private replay directory")
    database, conf = trial / "locations.db", trial / "config"
    start = time.monotonic()
    if operation == "fold":
        # Exercise the same replacement even when this sample is too small
        # to trigger scheduled maintenance. Only possible in replay scratch.
        prior = json.loads((trial / "prior.json").read_bytes())
        report = consolidate(trial, prior, floor, "replay")
        if report["state"] != "completed":
            raise OSError("Insufficient maintenance space")
        result = dict(members=prior["members"], segments=0, maintenance=report,
                      write_bytes=resource.getrusage(resource.RUSAGE_CHILDREN).ru_oublock * 512)
    elif operation in ("base", "update", "retry"):
        result = publish_latest(database, conf, mount, segmented=operation in ("update", "retry"),
                                flush_mb=512)
    else:
        page = indexed(dict(op="collection-search", query=operation), database, None, conf)
        result = dict(total=page["total"], top=[
            hashlib.sha256((e["path"] + "\0" + e["pin"]).encode()).hexdigest() for e in page["entries"][:10]
        ])
    result.update(ms=round(1000 * (time.monotonic() - start), 2),
                  rss_kib=max(resource.getrusage(who).ru_maxrss for who in
                              (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)),
                  fds=len(os.listdir("/proc/self/fd")) - 1)
    return result


def run(trial, mount, operation, floor):
    # Isolate Recoll descriptors per request, as in the deployed reader.
    start_free = lowest = shutil.disk_usage(trial).free
    peak_fds = 0
    if lowest < floor:
        raise OSError("Insufficient scratch space")
    with subprocess.Popen([sys.executable, "-B", __file__, "--worker", trial, mount, operation, str(floor)],
                          stdout=subprocess.PIPE, start_new_session=True) as child:
        while True:
            try:
                out, _ = child.communicate(timeout=0.01 if operation in QUERIES else 0.05)
                break
            except subprocess.TimeoutExpired:
                try:
                    peak_fds = max(peak_fds, len(os.listdir(f"/proc/{child.pid}/fd")))
                except (FileNotFoundError, PermissionError):
                    # Linux may deny /proc reads as a worker exits.
                    pass
                lowest = min(lowest, shutil.disk_usage(trial).free)
                if lowest < floor:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.communicate()
                    raise OSError("Scratch reserve reached")
        if child.returncode:
            raise RuntimeError(f"{operation} worker exited {child.returncode}")
    result = json.loads(out)
    result["fds"] = max(peak_fds, result["fds"])
    if operation not in QUERIES:
        result.update(peak_growth=start_free - min(lowest, shutil.disk_usage(trial).free),
                      index_bytes=int(subprocess.check_output(
                          ["du", "-sB1", trial / "config"]).split()[0]))
    return result


def replay(work, trial, limit, floor, base_flush):
    mount = work / "mount"
    conf = trial / "config"
    conf.mkdir()
    (trial / ".replay").touch(exist_ok=False)
    for name in ("recoll.conf", "backends", "mimeconf", "mimemap", "mimeview", "ptrans"):
        if (work / "config" / name).is_file():
            shutil.copyfile(work / "config" / name, conf / name)
    if re.search(rb"(?im)^\s*(?:\[|(?:dbdir|cachedir)\s*=)", (conf / "recoll.conf").read_bytes()):
        raise ValueError("Replay requires flat relative Recoll defaults")
    if base_flush:
        settings = conf / "recoll.conf"
        clean = re.sub(rb"(?im)^\s*idxflushmb\s*=.*$", b"", settings.read_bytes())
        settings.write_bytes(clean + f"\nidxflushmb = {base_flush}\n".encode())
    database = trial / "locations.db"
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        if (work / "pending").exists():
            raise ValueError("Finish publication before replay")
        clone(work / "locations.db", database)
    with closing(sqlite3.connect(database)) as db:
        db.executescript("""
            DROP TABLE IF EXISTS search_segments;
            DELETE FROM search_files;
            ALTER TABLE files RENAME TO retained;
            CREATE TABLE files AS SELECT * FROM retained WHERE 0;
        """)
        db.execute("""CREATE TEMP TABLE sample AS SELECT f.* FROM retained f
            JOIN attestations a USING(snapshot) WHERE a.proof='local' AND path IN (
              SELECT path FROM retained JOIN attestations USING(snapshot)
              WHERE proof='local' GROUP BY path HAVING max(bytes)<=?)""", (limit,))
        captures = [row[0] for row in db.execute("""SELECT DISTINCT snapshot,stamp FROM sample
                    JOIN publications USING(snapshot) ORDER BY stamp,snapshot""")]
        if len(captures) < 4:
            raise ValueError("Need at least four retained local captures")
        steps = [("base", captures[:2])] + [("update", [s]) for s in captures[2:]]
        print(json.dumps(dict(captures=len(captures), max_path_bytes=limit, base_flush_mb=base_flush,
                              observations=db.execute("SELECT count(*) FROM sample").fetchone()[0])), flush=True)
        before = {}
        previous = None
        for i, (operation, inputs) in enumerate(steps + [("retry", []), ("fold", [])]):
            db.executemany("INSERT INTO files SELECT * FROM sample WHERE snapshot=?", [(s,) for s in inputs])
            db.commit()
            stats = run(trial, mount, operation, floor)
            print(json.dumps(dict(step=i, phase=operation, **stats)), flush=True)
            fingerprint = snapshot(trial)
            if not inputs and previous != fingerprint:
                raise ValueError("Published paths, pins or sizes changed")
            previous = fingerprint
            if operation == "retry" and (stats["added_locations"] or stats["repacked_locations"]):
                raise ValueError("Retry rebuilt postings")
            if operation == "retry":
                (trial / "prior.json").write_text(json.dumps(stats))
            if operation == "fold" and stats["segments"]:
                raise ValueError("Consolidation left active indexes")
            for term in QUERIES:
                samples = [run(trial, mount, term, floor) for _ in range(3)]
                first = samples[0]
                if any((s["total"], s["top"]) != (first["total"], first["top"]) for s in samples):
                    raise ValueError("Unstable results")
                if term == "mime:*" and first["total"] != stats["members"]:
                    raise ValueError("Incomplete search")
                info = dict(step=i, query=term, total=first["total"],
                            ms=median(s["ms"] for s in samples),
                            rss_kib=max(s["rss_kib"] for s in samples), fds=max(s["fds"] for s in samples))
                if operation == "retry":
                    before[term] = first
                if operation == "fold":
                    prior = before[term]
                    if prior["total"] != first["total"]:
                        raise ValueError("Query total changed")
                    info.update(same_positions=sum(a == b for a, b in zip(prior["top"], first["top"])),
                                retained=sum(a in first["top"] for a in prior["top"]))
                print(json.dumps(info), flush=True)
        subprocess.run(["xapian-check", conf / "xapiandb"], stdout=subprocess.DEVNULL, check=True)
        print(json.dumps(dict(xapian_check=True, unchanged_manifest=True)), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        print(json.dumps(worker(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], int(sys.argv[5]))))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("config", type=Path)
        parser.add_argument("--max-path-mb", type=int, required=True)
        parser.add_argument("--reserve-gib", type=int, required=True)
        parser.add_argument("--base-flush-mb", type=int, help="Override Recoll flushing for the private base")
        args = parser.parse_args()
        if args.base_flush_mb is not None and args.base_flush_mb <= 0:
            parser.error("Specify a positive flush threshold")
        if args.max_path_mb <= 0 or args.reserve_gib <= 0:
            parser.error("Specify a positive path limit and free space reserve")
        os.umask(0o077)
        work = Path(json.loads(args.config.read_bytes())["work"]).resolve(strict=True)
        with tempfile.TemporaryDirectory() as scratch:
            floor = args.reserve_gib * 2**30
            if shutil.disk_usage(scratch).free < floor + (work / "locations.db").stat().st_size * 3:
                raise OSError("Insufficient space for a scratch locator")
            replay(work, Path(scratch).resolve(), args.max_path_mb * 10**6, floor, args.base_flush_mb)
