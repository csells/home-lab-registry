"""Preserve the exact worker event stream and reconcile it to the producer's exit record."""
import hashlib
import json
from pathlib import Path
import re
import tempfile

from session_files import capture_group


def inspect(folder):
    launch = json.loads((folder / "launch.json").read_bytes())
    if launch["run_id"] != folder.name:
        raise ValueError("Worker launch identity differs from its directory")
    count = 0
    digest = hashlib.sha256()
    stream = folder / "events.jsonl"
    if stream.exists():
        with stream.open("rb") as events:
            for count, line in enumerate(events, 1):
                digest.update(line)
                try:
                    row = json.loads(line)
                    if row["seq"] != count or not isinstance(row["event"]["type"], str):
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    return {"status": "invalid-event", "first_bad_sequence": count}
    result = {"events": count, "sha256": digest.hexdigest(), "status": "unsealed"}
    exit_file = folder / "exit.json"
    if exit_file.exists():
        seal = json.loads(exit_file.read_bytes())
        if (seal["events"], seal["sha256"]) != (count, result["sha256"]):
            result["status"] = "seal-mismatch"
        elif count:
            result.update(status="sealed" if seal["exit_code"] == 0 else "failed-exit", exit_code=seal["exit_code"])
        else:
            result["status"] = "empty"
    return result


def capture(root, directory, output, previous, manifest):
    parent = root / directory
    if parent.resolve() != parent or not parent.is_dir():
        raise ValueError("Worker journal root is unavailable")
    runs = {}
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        for entry in sorted(parent.iterdir()):
            if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", entry.name):
                raise ValueError("Unrecognized worker journal entry")
            rel = directory / entry.name
            launch = rel / "launch.json"
            if not (root / launch).is_file():
                runs[entry.name] = {"status": "missing-launch"}
                continue
            files, _, deferred = capture_group(root, Path(tmp), {launch},
                                               {rel / "events.jsonl", rel / "exit.json"}, {}, False)
            if deferred:
                manifest["deferred"].append(str(rel))
                runs[entry.name] = {"status": "changing"}
                continue
            runs[entry.name] = inspect(Path(tmp) / rel)
            for item in files:
                path = item["path"]
                checksum = manifest["revisions"][path] = item["sha256"]
                if previous.get(path) != checksum:
                    destination = output / path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    (Path(tmp) / path).rename(destination)
                    manifest["files"].append(item)
    manifest["coverage"]["worker_runs"] = runs
