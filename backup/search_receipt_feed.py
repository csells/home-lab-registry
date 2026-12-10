#!/usr/bin/env python3
"""Send newly verified daily captures from Backrest to a restricted search receiver."""
import argparse
import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from archive_index import HEX, REPO
from browse import CONFIG, absolute, complete, restic
from index_archive_receipts import read


def deliver(config):
    repo = next(r for r in json.loads(CONFIG.read_bytes())["repos"] if r["id"] == REPO)
    peer = config["receiver"]
    since = datetime.fromisoformat(config["after"])
    root = absolute(config["capture_root"])
    known = set(json.loads(subprocess.check_output([*peer, "status"])))
    with restic(repo, "snapshots", "--json", "--tag", "archive-verified:" + REPO) as proc:
        markers = json.load(proc.stdout) or []
        complete(proc)
    for entry in sorted(markers, key=lambda item: datetime.fromisoformat(item["time"])):
        mid = entry["id"]
        if datetime.fromisoformat(entry["time"]) <= since or mid in known:
            continue
        if not HEX.fullmatch(mid) or "archive-verified:" + REPO not in entry["tags"]:
            raise ValueError("Invalid receipt inventory")
        marker = json.loads(read(repo, mid, "/archive-verified.json"))
        sid = marker["snapshot"]
        if not HEX.fullmatch(sid) or "archive-capture:" + sid not in entry["tags"]:
            raise ValueError("Invalid verified capture identity")
        header = dict(id=mid, time=entry["time"], marker=marker, root=root)
        print("Transferring verified capture", sid[:12], flush=True)
        # Only signal EOF to the receiver after the restic reader exits cleanly.
        with subprocess.Popen([*peer, "receive"], stdin=subprocess.PIPE) as sink:
            try:
                sink.stdin.write(json.dumps(header).encode() + b"\n")
                with restic(repo, "dump", sid, "--", root) as proc:
                    shutil.copyfileobj(proc.stdout, sink.stdin, 1024 * 1024)
                    complete(proc)
                sink.stdin.close()
                if sink.wait():
                    raise RuntimeError("Search receiver failed")
            except BaseException:
                sink.kill()
                raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    deliver(json.loads(parser.parse_args().config.read_bytes()))
