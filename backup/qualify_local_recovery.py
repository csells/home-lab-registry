"""Reconstruct the native tree in scratch. No backup, repository, or restore receipt."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from archive_index import HEX
from index_archive_receipts import file_digest
from local_archive import file_under, publish
from local_capture import preflight, verify_checkpoint
from search_checkpoint import verify


def qualify(config_path):
    config = json.loads(config_path.read_bytes())
    library = Path(config["library"]).resolve(strict=True)
    work = Path(config["work"]).resolve(strict=True)
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        if (work / "pending").exists():
            raise ValueError("Cannot qualify a partial publication")
        key, inputs = verify_checkpoint(work, library, scrub=True)
        checkpoint = preflight(work, config, key)
        # Exercise the actual restricted export command and controller verifier.
        # Consume the stream locally, without storing or transmitting the tar.
        generation = checkpoint["index_generation"]
        command = [sys.executable, "-B", Path(__file__).with_name("search_checkpoint.py"), config_path]
        env = dict(os.environ, SSH_ORIGINAL_COMMAND="checkpoint-export-" + generation)
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE) as export:
            checkpoint["checkpoint_members"] = verify(export.stdout, generation)
            if export.wait():
                raise ValueError("Checkpoint export failed")
        expected = file_digest(library / "current/manifest.jsonl")
        # Same-volume links keep this exercise independent of the amount of
        # spare disk. No existing generation, source mount or cache is used
        # to build the new view. publish() independently hashes each object.
        with tempfile.TemporaryDirectory(dir=library) as directory:
            scratch = Path(directory)
            objects = scratch / "objects"
            objects.mkdir()
            for obj in (library / "objects").iterdir():
                if HEX.fullmatch(obj.name):
                    os.link(file_under(obj.parent, "/" + obj.name), objects / obj.name)
            result = publish(scratch, work / "locations.db", scratch / "no-source-mount")
            if file_digest(scratch / "current/manifest.jsonl") != expected:
                raise ValueError("Reconstructed observation manifest differs from the live view")
            if verify_checkpoint(work, scratch)[0] != key:
                raise ValueError("Capture changed during reconstruction")
        return dict(capture=key, manifest=expected, **checkpoint, **inputs, **result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    os.umask(0o027)
    print(json.dumps(qualify(args.config)))
