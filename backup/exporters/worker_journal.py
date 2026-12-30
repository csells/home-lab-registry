"""Preserve the exact worker event stream and reconcile it to the producer's exit record."""
import hashlib
import json
from pathlib import Path
import re
import tempfile

if __package__:
    from .session_files import capture_group, states
else:
    from session_files import capture_group, states


RUN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MEMBERS = ("launch.json", "events.jsonl", "exit.json")


def fingerprint(pins):
    return hashlib.sha256(json.dumps(pins, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def final_proof(parent):
    """Recheck a quiesced producer immediately before teardown, without exporting paths."""
    if parent.resolve(strict=True) != parent or parent.name != "worker-transcripts":
        raise ValueError("Invalid worker root")
    pins = {}
    for folder in parent.iterdir():
        if not RUN.fullmatch(folder.name) or folder.is_symlink():
            raise ValueError("Invalid worker")
        required = set(map(Path, MEMBERS))
        before = states(folder, required, set())
        if inspect(folder)["status"] != "sealed":
            raise ValueError("Incomplete worker")
        pins[folder.name] = {}
        for member in MEMBERS:
            with (folder / member).open("rb") as stream:
                pins[folder.name][member] = hashlib.file_digest(stream, "sha256").hexdigest()
        if before != states(folder, required, set()):
            raise ValueError("Worker changed during verification")
    if not pins or pins.keys() != {d.name for d in parent.iterdir()}:
        raise ValueError("Unstable worker inventory")
    return fingerprint(pins)


def receipt(manifest):
    runs = manifest["coverage"]["worker_runs"]
    pins = {}
    for member, pin in manifest["revisions"].items():
        path = Path(member)
        if path.parent.parent.name != "worker-transcripts":
            continue
        run = path.parent.name
        group = pins.setdefault(run, {})
        if not RUN.fullmatch(run) or path.name in group:
            raise ValueError("Ambiguous worker journal")
        group[path.name] = pin
    if not runs or runs.keys() != pins.keys() or any(
            row["status"] != "sealed" or pins[run].keys() != set(MEMBERS)
            or pins[run]["events.jsonl"] != row["sha256"] for run, row in runs.items()):
        return None
    return fingerprint(pins)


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
            if not RUN.fullmatch(entry.name) or entry.is_symlink():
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
