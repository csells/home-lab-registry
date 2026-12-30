"""Compare the registered private reader on each leg of a frozen handoff."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback


CLIENT = Path(__file__).resolve().parents[1] / ".bb/skills/agent-home-lab-search/scripts/archive.py"


def verify(review, target):
    def call(*args, reject=False):
        result = subprocess.run([sys.executable, "-B", CLIENT, *args, "--review", review],
                                capture_output=True, timeout=200)
        if reject:
            if not result.returncode or result.stdout:
                raise ValueError("Wrong pin released content")
            return
        if result.returncode:
            raise ValueError("Private operator query failed")
        return result.stdout if args[0] == "read" else json.loads(result.stdout)

    def status():
        result = call("status")
        if (result["archive"] != "local-review" or result["review_target"] != target
                or result["writer_busy"] or result["pending"]):
            raise ValueError("Private reader is not on the expected frozen archive")
        counts = {key: result[key] for key in ("session_index", "observations", "indexed_files", "logical_paths")}
        counts["accepted_gaps"] = sorted(result["fleet"]["accepted_gaps"])
        return counts

    initial = status()
    history = call("search", "mime:*", "--history")
    if (history["total"] <= initial["indexed_files"] or not history["entries"]
            or history["limitations"]["turn_coverage"] != initial["session_index"]["turn_coverage"]):
        raise ValueError("Missing history or conflicting coverage")
    current = call("search", "mime:*", "--provider", "bb")
    item = next(row for row in current["entries"] if row["path"].endswith("/thread.json")
                and row["session"]["current_fields"].get("working_dir") and 0 < row["bytes"] < 1024**2)
    session = item["session"]
    path, pin = item["path"], item["pin"]
    raw = call("read", path, pin)
    if len(raw) != item["bytes"] or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("Pinned bytes changed")
    original = json.loads(raw)
    directory = original["environment"]["path"]
    if original["thread"]["id"] != session["id"] or directory not in session["current_fields"]["working_dir"]:
        raise ValueError("Indexed metadata disagrees with pinned source")
    args = ("search", "mime:*", "--provider", "bb", "--machine", session["machine"],
            "--session-id", session["id"])
    matches = call(*args, "--working-dir=" + directory)
    if not any(row["path"] == path and row["pin"] == pin for row in matches["entries"]):
        raise ValueError("Missing workspace match")
    if call(*args, "--working-dir=" + directory + "/.")["total"]:
        raise ValueError("Incorrect workspace match")
    other = next(row["pin"] for row in current["entries"] if row["pin"] != pin and row["path"] != path)
    call("read", path, other, reject=True)
    if call("preview", path, pin)["kind"] != "text" or status() != initial:
        raise ValueError("Reader changed during the comparison")
    # Retain only the digest of private paths, pins and metadata. Compare
    # ordered first pages plus counts. The offline audit checks all records.
    pages = [{key: result[key] for key in ("total", "entries", "providers", "limitations")}
             for result in (history, current, matches)]
    data = json.dumps([initial, *pages], sort_keys=True).encode()
    return dict(current=initial["indexed_files"], history=history["total"],
                gaps=len(initial["accepted_gaps"]),
                providers=len(history["limitations"]["turn_coverage"]),
                evidence=hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review", required=True)
    parser.add_argument("target", choices=("unified", "independent"))
    evidence = parser.add_mutually_exclusive_group(required=True)
    evidence.add_argument("--record", type=Path)
    evidence.add_argument("--compare", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = verify(args.review, args.target)
        if args.record:
            with args.record.open("x") as stream:
                json.dump(result, stream)
        elif result != json.loads(args.compare.read_bytes()):
            raise ValueError("Reader evidence differs")
        result.pop("evidence")
        print(json.dumps(dict(result, target=args.target, compared=bool(args.compare))))
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        sys.exit(1)
