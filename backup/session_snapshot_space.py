"""Admit a private Btrfs drill only with current physical backing evidence."""
import argparse
import json
from pathlib import Path
import shutil
import sys
import time


GIB = 1024 ** 3


def measure(source):
    # Input is the single device-mapper thin pool backing the verified guest.
    # Field 3 is the pool length in sectors. Report only aggregate capacity.
    lines = source.strip().splitlines()
    if len(lines) != 1:
        raise ValueError("Expected exactly one backing pool")
    fields = lines[0].split()
    if (len(fields) < 10 or fields[1] != "0" or fields[3] != "thin-pool"
            or fields[8] != "rw" or "needs_check" in fields):
        raise ValueError("Backing pool is not healthy and writable")
    meta, meta_total = map(int, fields[5].split("/"))
    used, total = map(int, fields[6].split("/"))
    sectors = int(fields[2])
    if not (0 <= meta < meta_total * 0.9 and 0 <= used < total and sectors >= total):
        raise ValueError("Backing pool is full or metadata is low")
    return dict(measured=int(time.time()), free=(total - used) * (sectors // total) * 512)


def check(volume, report):
    if (set(report) != {"measured", "free"} or any(type(v) is not int for v in report.values())
            or not -5 <= time.time() - report["measured"] <= 60):
        raise ValueError("Missing or stale backing pool measurement")
    # The writable snapshot can consume all remaining space on this volume.
    # Leave headroom for the guest OS and other writers on the shared pool.
    available = shutil.disk_usage(volume).free
    if available < 2 * GIB or report["free"] < available + 8 * GIB:
        raise ValueError("Insufficient physical space for snapshot and reserve")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--measure", action="store_true")
    mode.add_argument("--check", type=Path)
    args = parser.parse_args()
    try:
        if args.measure:
            print(json.dumps(measure(sys.stdin.read())))
        else:
            check(args.check, json.load(sys.stdin))
    except (OSError, ValueError, TypeError, AttributeError):
        sys.exit("Snapshot refused. Check backing pool health, measurement age and free space.")
