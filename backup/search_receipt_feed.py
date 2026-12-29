#!/usr/bin/env python3
"""Send newly verified daily captures from Backrest to a restricted search receiver."""
import argparse
from contextlib import contextmanager
import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from archive_index import HEX, REPO
from browse import CONFIG, absolute, complete, restic
from exporters.purge_receipt import receipt


@contextmanager
def source(config, *args):
    """Use the controller's archive repository or its configured read-only command."""
    if "restic_command" in config:
        with subprocess.Popen([*config["restic_command"], *args], stdout=subprocess.PIPE) as proc:
            try:
                yield proc.stdout
                complete(proc)
            finally:
                if proc.poll() is None:
                    proc.kill()
    else:
        repo = next(r for r in json.loads(CONFIG.read_bytes())["repos"] if r["id"] == REPO)
        with restic(repo, *args) as proc:
            yield proc.stdout
            complete(proc)


def deliver(config):
    peer = config["receiver"]
    since = datetime.fromisoformat(config["after"])
    root = absolute(config["capture_root"])
    known = set(json.loads(subprocess.check_output([*peer, "status"])))
    with source(config, "snapshots", "--json", "--tag", "archive-verified:" + REPO) as stream:
        markers = json.load(stream) or []
    if not markers:
        # A purge can replace every capture, including the last one delivered.
        # Require proof on both the receiver and the encrypted repository.
        staging = Path(root).parent
        current = (staging / "committed-snapshot").read_text().strip()
        proof = receipt(staging, current)
        if not proof or proof["marker"] not in known:
            raise ValueError("No verified Drive receipts")
        with source(config, "cat", "snapshot", current) as stream:
            if "purge-origin:" + proof["original"] not in json.load(stream).get("tags", []):
                raise ValueError("Missing delivered capture replacement")
    for entry in sorted(markers, key=lambda item: datetime.fromisoformat(item["time"])):
        mid = entry["id"]
        if datetime.fromisoformat(entry["time"]) <= since or mid in known:
            continue
        if not HEX.fullmatch(mid) or "archive-verified:" + REPO not in entry["tags"]:
            raise ValueError("Invalid receipt inventory")
        with source(config, "dump", mid, "--", "/archive-verified.json") as stream:
            marker = json.load(stream)
        sid = marker["snapshot"]
        if not HEX.fullmatch(sid) or "archive-capture:" + sid not in entry["tags"]:
            raise ValueError("Invalid verified capture identity")
        header = dict(id=mid, time=entry["time"], marker=marker, root=root)
        print("Transferring verified capture", sid[:12], flush=True)
        # Only signal EOF to the receiver after the restic reader exits cleanly.
        with subprocess.Popen([*peer, "receive"], stdin=subprocess.PIPE) as sink:
            try:
                sink.stdin.write(json.dumps(header).encode() + b"\n")
                with source(config, "dump", sid, "--", root) as stream:
                    shutil.copyfileobj(stream, sink.stdin, 1024 * 1024)
                sink.stdin.close()
                if sink.wait():
                    raise RuntimeError("Search receiver failed")
            except BaseException:
                sink.kill()
                raise
    if config.get("local_library"):
        subprocess.run([*peer, "maintain"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    deliver(json.loads(parser.parse_args().config.read_bytes()))
