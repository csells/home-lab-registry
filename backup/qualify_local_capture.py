"""Exercise actual writer process death in private scratch on a disposable review VM.

Pass a real pre-local locator, its matching object directory and a working
exporter configuration. Only the exporter inputs and reference data are read.
Use a dedicated, replayable read-only exporter, never a live side-effecting hook.
"""
import argparse
import errno
import json
import linecache
import os
from pathlib import Path
import shutil
import sys
import tempfile

from browse import BrowseError
from local_archive import publish
from local_capture import clone, collect, commit, run, verify_checkpoint


def interrupt(cfg, statement, target=commit):
    pid = os.fork()
    if pid == 0:
        def stop(frame, event, arg):
            if frame.f_code == target.__code__ and event == "line":
                if linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip().startswith(statement):
                    os._exit(77)
            return stop
        sys.settrace(stop)
        run(cfg, "capture")
        os._exit(1)
    if os.waitpid(pid, 0)[1] != 77 << 8:
        raise AssertionError("Expected interruption was never reached")


def refuse(action, expected):
    try:
        action()
    except (BrowseError, ValueError) as exc:
        if expected not in str(exc):
            raise
    else:
        raise AssertionError("Missing refusal: " + expected)


def full_disk(cfg):
    """Use only the caller's small, disposable tmpfs. Never fill the host filesystem."""
    work, library = Path(cfg["work"]), Path(cfg["library"])
    tmp = Path(tempfile.gettempdir()).resolve()
    is_tmpfs = any(line.split()[4] == str(tmp) and " - tmpfs " in line
                   for line in Path("/proc/self/mountinfo").read_text().splitlines())
    if (not is_tmpfs or shutil.disk_usage(tmp).total > 128 * 1024**2
            or not work.is_relative_to(tmp) or not library.is_relative_to(tmp)):
        raise ValueError("Run with a private tmpfs of at most 128 MiB as TMPDIR")
    segments = work / "config/segments"
    segments.mkdir(parents=True, exist_ok=True)
    abandoned = Path(tempfile.mkdtemp(prefix=".building-", dir=segments))
    with (abandoned / "unfinished").open("wb") as stream:
        os.posix_fallocate(stream.fileno(), 0, shutil.disk_usage(tmp).free - 12 * 1024**2)
    run(dict(cfg, minimum_free_bytes=16 * 1024**2), "daily")
    if abandoned.exists():
        raise AssertionError("Failed build still consumes the reserve")
    print("Verified automatic reclamation before the daily reserve check")
    before = (library / "current").resolve(strict=True)
    pointer = (work / "local-capture.json").read_bytes()
    # The writer has verified and staged this receipt. Leave no room for a
    # new tree. Close the filler even if the exercise fails unexpectedly.
    with tempfile.TemporaryFile(dir=tmp) as filler:
        filled = False

        def exhaust(frame, event, arg):
            nonlocal filled
            if frame.f_code == publish.__code__ and event == "line":
                if linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip().startswith("generation = Path("):
                    os.posix_fallocate(filler.fileno(), 0, shutil.disk_usage(tmp).free)
                    filled = True
            return exhaust

        try:
            sys.settrace(exhaust)
            run(cfg, "capture")
        except OSError as exc:
            if not filled or exc.errno != errno.ENOSPC:
                raise
        else:
            raise AssertionError("Expected ENOSPC during publication")
        finally:
            sys.settrace(None)
    key = (work / "pending/id").read_text()
    if ((library / "current").resolve(strict=True) != before
            or (work / "local-capture.json").read_bytes() != pointer):
        raise AssertionError("Failed publication changed the previous view")
    if run(cfg, "capture")["capture"] != key or verify_checkpoint(work, library, scrub=True)[0] != key:
        raise AssertionError("Recovery lost the verified pending input")
    print("Verified full disk refusal, preserved view and pending receipt replay")


def qualify(config, database, objects, *, exhaust=False):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        work, library = root / "work", root / "library"
        work.mkdir()
        library.mkdir()
        for name in ("profiles.json", "reference.json"):
            shutil.copyfile(Path(config["work"]) / name, work / name)
        clone(database, work / "locations.db")
        shutil.copytree(objects, library / "objects")
        publish(library, work / "locations.db", work / "mount")
        cfg = dict(config, work=str(work), library=str(library))
        # Simulate lost enrollment in the private copy. Failure occurs before
        # any pending receipt exists, while the last published view is usable.
        before = (library / "current").resolve(strict=True)
        refuse(lambda: run(dict(cfg, sources=[]), "daily"), "distinct capture sources")
        attempt = work / "daily-in-progress.json"
        if not attempt.exists() or (work / "pending").exists() or (library / "current").resolve() != before:
            raise AssertionError("Early collection failure was hidden or changed the previous view")
        for statement in ("collect_one(", "staged.rename("):
            interrupt(cfg, statement, collect)
            if (work / "pending").exists() or len(list(work.glob(".capture-*"))) != 1:
                raise AssertionError("Expected only one abandoned collection")
        run(cfg, "daily")
        if attempt.exists() or list(work.glob(".capture-*")):
            raise AssertionError("Successful daily capture did not resolve the failed attempt")
        print("Verified early failure detection and daily recovery")
        for statement in ("receipt = checked", "share_members(", "clone(candidate,", "save(work /", "pending.rename("):
            interrupt(cfg, statement)
            key = (work / "pending/id").read_text()
            refuse(lambda: run(cfg, "index"), "pending")
            profiles = work / "profiles.json"
            old = profiles.read_bytes()
            # Remove one existing binding in this private copy only.
            data = json.loads(old)
            del data[config["sources"][0]["id"]]
            profiles.write_text(json.dumps(data))
            refuse(lambda: run(cfg, "capture"), "original profiles")
            profiles.write_bytes(old)
            result = run(cfg, "capture")
            if result["capture"] != key or verify_checkpoint(work, library, scrub=True)[0] != key:
                raise AssertionError("Replay advanced a different receipt")
            print("Verified stop and retry before", statement, flush=True)
        stale = root / "older"
        stale.mkdir()
        clone(database, stale / "locations.db")
        shutil.copyfile(work / "local-capture.json", stale / "local-capture.json")
        refuse(lambda: verify_checkpoint(stale, library), "discard a retained observation")
        print("Rejected stale locator")
        if exhaust:
            full_disk(cfg)
        obj = next(p for p in (library / "objects").iterdir() if len(p.name) == 64
                   and p.stat().st_nlink > 1 and p.stat().st_size)
        obj.chmod(0o640)
        with obj.open("r+b") as stream:
            value = stream.read(1)
            stream.seek(0)
            stream.write(bytes([value[0] ^ 1]))
        obj.chmod(0o440)
        refuse(lambda: publish(library, work / "locations.db", work / "mount", reuse=True), "digest")
        print("Rejected changed object despite verified reuse")
        obj.unlink()
        refuse(lambda: publish(library, work / "locations.db", work / "mount", reuse=True), "missing")
        print("Rejected missing object")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("config", "database", "objects"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--full-disk", action="store_true")
    args = parser.parse_args()
    os.umask(0o027)
    qualify(json.loads(args.config.read_bytes()), args.database.resolve(), args.objects.resolve(),
            exhaust=args.full_disk)
