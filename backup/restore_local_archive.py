"""Restore a verified full archive from stdin into an empty, offline recovery area."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from archive_index import HEX, extra_indexes, segments
from archive_payload import PREFIX, materialize, plan
from index_archive_receipts import component
from local_archive import publish
from local_capture import verify_checkpoint
from receive_search_receipt import require_populated_index
from search_checkpoint import verify


def output_path(root, name):
    if name.startswith(PREFIX) and HEX.fullmatch(name[len(PREFIX):]):
        return root / name
    if name in {"locations.db", "profiles.json", "reference.json", "local-capture.json",
                "local-index.json", "daily-marker-reference.json", "drive-index.json", "config/recoll.conf",
                "config/mimemap", "config/mimeconf", "config/ptrans", "config/backends",
                "config/mimeview", "config/xapiandb/iamglass"}:
        return root / "work" / name
    if name.startswith("applied/") and HEX.fullmatch(name[len("applied/"):]):
        return root / "work" / name
    if name.startswith("config/xapiandb/") and name.endswith(".glass"):
        component(name[len("config/xapiandb/"):])
        return root / "work" / name
    parts = name.split("/")
    if (len(parts) == 5 and parts[:2] == ["config", "segments"] and HEX.fullmatch(parts[2])
            and parts[3] == "xapiandb" and (parts[4] == "iamglass" or parts[4].endswith(".glass"))):
        component(parts[4])
        destination = root / "work" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        return destination
    raise ValueError("Unexpected full archive member")


def restore(stream, generation, destination):
    if not HEX.fullmatch(generation) or destination.exists() or destination.is_symlink():
        raise ValueError("Supply the verified generation and a new destination")
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        root = Path(directory).resolve()
        work, library = root / "work", root / "library"
        for subdir in ("work/applied", "work/config/xapiandb", "library", "payload"):
            (root / subdir).mkdir(parents=True)
        mapping = {}
        count = verify(stream, generation, archive=mapping,
                       destination=lambda name: output_path(root, name))
        locator = work / "locations.db"
        with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Restored locator integrity check failed")
            active = segments(db)
        if {p.name for p in (work / "config/segments").glob("*")} != set(active):
            raise ValueError("Restored search segments differ from locator")
        for pointer in ("local-capture.json", "local-index.json"):
            if json.loads((work / pointer).read_bytes())["capture"] != mapping["capture"]:
                raise ValueError("Restored heads differ from the recovery map")
        for index in [work / "config/xapiandb", *extra_indexes(work / "config", active)]:
            subprocess.run(["xapian-check", index], check=True, stdout=subprocess.DEVNULL)
        require_populated_index(work)
        files = {p.name: p for p in (root / "payload").iterdir()}
        for pin in mapping["objects"]:
            files[pin].chmod(0o440)
        materialize(mapping, files, work / "mount", library / "objects")
        if plan(work, library)[0] != mapping:
            raise ValueError("Restored content does not match the locator and capture chain")
        result = publish(library, locator, work / "mount")
        key, inputs = verify_checkpoint(work, library, scrub=True)
        (work / "locations.lock").touch(exist_ok=False)
        for file in files.values():
            file.unlink()
        (root / "payload").rmdir()
        root.rename(destination)
        return dict(capture=key, checked_members=count, **inputs, **result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("generation")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    print(json.dumps(restore(sys.stdin.buffer, args.generation, args.destination)))
