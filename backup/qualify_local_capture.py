"""Exercise actual writer process death in private scratch on a disposable review VM.

Pass a real pre-local locator, its matching object directory and a working
exporter configuration. Only the exporter inputs and reference data are read.
Use a dedicated, replayable read-only exporter, never a live side-effecting hook.
"""
import argparse
import json
import linecache
import os
from pathlib import Path
import shutil
import sys
import tempfile

from browse import BrowseError
from local_archive import publish
from local_capture import clone, commit, run, verify_checkpoint


def interrupt(cfg, statement):
    pid = os.fork()
    if pid == 0:
        def stop(frame, event, arg):
            if frame.f_code == commit.__code__ and event == "line":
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


def qualify(config, database, objects):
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
    args = parser.parse_args()
    os.umask(0o027)
    qualify(json.loads(args.config.read_bytes()), args.database.resolve(), args.objects.resolve())
