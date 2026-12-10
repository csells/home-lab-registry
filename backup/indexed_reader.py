#!/usr/bin/env python3
"""Dashboard helper for a local index and a separately authorized restic reader."""

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from archive_index import indexed
from browse import BrowseError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recoll-config", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument(
        "--review-collection",
        help="Limit the staged candidate to this collection selector",
    )
    parser.add_argument("reader", nargs="+")
    args = parser.parse_args()

    def forward(request):
        result = subprocess.run(
            args.reader,
            input=json.dumps(request).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=105,
        )
        return json.loads(result.stdout)

    try:
        data = sys.stdin.buffer.readline(16385)
        if len(data) > 16384:
            raise BrowseError("Request too large.")
        request = json.loads(data)
        use_index = (
            not args.review_collection
            or request.get("collection") == args.review_collection
        )
        if use_index and request.get("op") in (
            "collection-list",
            "collection-preview",
            "collection-search",
        ):
            result = indexed(request, Path(args.database), forward, args.recoll_config)
        else:
            result = forward(request)
    except BrowseError as err:
        result = {"error": str(err)}
    except (
        ImportError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ):
        result = {"error": "The backup index or repository reader is unavailable."}
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
