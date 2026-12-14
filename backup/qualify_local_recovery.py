"""Reconstruct the native tree in scratch. No backup, repository, or restore receipt."""
import argparse
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

from archive_index import HEX, extra_indexes, search_paths, segments
from index_archive_receipts import file_digest
from latest_search import index_input, observations, search_members
from prompt_history import VIRTUAL
from local_archive import file_under, publish
from local_capture import preflight, verify_checkpoint
from search_checkpoint import members, verify


def qualify(config_path, *, restore_index=False, full_archive=False):
    config = json.loads(config_path.read_bytes())
    library = Path(config["library"]).resolve(strict=True)
    work = Path(config["work"]).resolve(strict=True)
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        if (work / "pending").exists():
            raise ValueError("Cannot qualify a partial publication")
        if restore_index and re.search(rb"(?m)^\s*(?:dbdir|cachedir)\s*=",
                                       (work / "config/recoll.conf").read_bytes()):
            raise ValueError("Use Recoll's default relative index location for this drill")
        key, inputs = verify_checkpoint(work, library, scrub=True)
        checkpoint = preflight(work, config, key)
        # Use the same exporter and controller verifier without a repository.
        # Consume the stream locally, without storing or transmitting the tar.
        generation = checkpoint["index_generation"]
        command = [sys.executable, "-B", Path(__file__).with_name("search_checkpoint.py"), config_path]
        command.extend(["--local-drill", generation])
        if full_archive:
            command.append("--full-archive")
        expected = file_digest(library / "current/manifest.jsonl")
        # Reuse the same-volume payloads after stream verification. A second
        # physical index is optional. publish() independently hashes each object.
        with (tempfile.TemporaryDirectory(dir=library) as directory,
              tempfile.TemporaryDirectory(dir=work) as recovered):
            scratch = Path(directory)
            locator = Path(recovered) / "locations.db"
            restore = {"locations.db": locator}
            archive = None
            if full_archive:
                archive = {}
                restore["local-capture.json"] = Path(recovered) / "local-capture.json"
            if restore_index:
                for member in members(work):
                    relative = member.relative_to(work)
                    destination = Path(recovered) / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    restore[str(relative)] = destination
            with subprocess.Popen(command, stdout=subprocess.PIPE) as export:
                checkpoint["checkpoint_members"] = verify(export.stdout, generation, restore=restore,
                                                          archive=archive)
                if export.wait():
                    raise ValueError("Checkpoint export failed")
            with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Restored locator integrity check failed")
                checkpoint["restored_search_paths"] = db.execute("SELECT count(*) FROM search_files").fetchone()[0]
                locations = {path for path, in db.execute("SELECT DISTINCT local FROM search_files")}
                active = segments(db)
                original = list(dict.fromkeys(search_paths(work / "config", "mime:*", active)))
                if not locations or not locations.issubset({path for path, in original}):
                    raise ValueError("Index locations differ from the restored locator")
                checkpoint["verified_index_locations"] = len(locations)
            if restore_index:
                conf = Path(recovered) / "config"
                for index in [conf / "xapiandb", *extra_indexes(conf, active)]:
                    subprocess.run(["xapian-check", index], stdout=subprocess.DEVNULL, check=True)
                if list(dict.fromkeys(search_paths(conf, "mime:*", active))) != original:
                    raise ValueError("Restored index changed result order")
                checkpoint["reopened_index"] = True
            objects = scratch / "objects"
            if full_archive:
                import archive_payload
                expected_map, sources = archive_payload.plan(work, library)
                if archive != expected_map:
                    raise ValueError("Restored archive differs from the published generation")
                archive_payload.materialize(archive, sources, Path(recovered) / "mount", objects)
                # Existing postings can mask a missing input until a sibling
                # changes and the writer repacks this segment.
                with closing(sqlite3.connect(locator.as_uri() + "?mode=ro", uri=True)) as db:
                    db.row_factory = sqlite3.Row
                    prompts = [r for r in search_members(observations(db))
                               if r["local_capture"] and r["member"].startswith(VIRTUAL)]
                    for row in prompts:
                        index_input(Path(recovered) / "mount", row, objects)
                    checkpoint["restored_prompt_inputs"] = len(prompts)
                checkpoint.update(raw_members=len(archive["raw"]), distinct_payloads=len(sources),
                                  payload_bytes=sum(p.stat().st_size for p in sources.values()))
            else:
                objects.mkdir()
                for obj in (library / "objects").iterdir():
                    if HEX.fullmatch(obj.name):
                        os.link(file_under(obj.parent, "/" + obj.name), objects / obj.name)
            result = publish(scratch, locator, scratch / "no-source-mount")
            if file_digest(scratch / "current/manifest.jsonl") != expected:
                raise ValueError("Reconstructed observation manifest differs from the live view")
            if verify_checkpoint(Path(recovered) if full_archive else work, scratch, scrub=full_archive) != (key, inputs):
                raise ValueError("Capture changed during reconstruction")
        return dict(capture=key, manifest=expected, **checkpoint, **inputs, **result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--restore-index", action="store_true",
                        help="also reconstruct and reopen a complete checkpoint in writer scratch")
    parser.add_argument("--full-archive", action="store_true",
                        help="verify the entire payload and reconstruct the raw receipt tree from its map")
    args = parser.parse_args()
    os.umask(0o027)
    print(json.dumps(qualify(args.config, restore_index=args.restore_index, full_archive=args.full_archive)))
