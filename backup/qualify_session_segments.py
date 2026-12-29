"""Replay real rollout prefixes at turn boundaries through the segmented index tests."""
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from archive_index import register
from latest_search import publish_latest
from exporters.session_files import capture, verify
from receive_search_receipt import register_sources
import searchable_text


def qualify(source, work):
    files = {}
    for path in (source / ".codex/sessions").rglob("rollout-*.jsonl"):
        if path.is_symlink() or path.stat().st_size > 16 * 1024**2:
            continue
        raw = path.read_bytes()
        offset = 0
        for line in raw.splitlines(keepends=True):
            offset += len(line)
            event = json.loads(line)
            if (event.get("type") == "event_msg" and event["payload"].get("type") == "task_complete"
                    and offset < len(raw)):
                files[path.relative_to(source)] = (raw[:offset], raw)
                break
        if len(files) == 2:
            break
    if len(files) != 2:
        raise ValueError("Need two rollouts with completed turns and subsequent activity")

    home, mount, conf = work / "input", work / "mount", work / "config"
    shutil.copytree(Path(__file__).parent / "recoll", conf)
    searchable_text.configure(conf, (conf / "recoll.conf").read_bytes().replace(
        b"${ARCHIVE_SNAPSHOT_MOUNT}", bytes(mount)))
    # Local registration starts with an initialized locator.
    prior = {}
    for step in (0, 1):
        for name, pair in files.items():
            (home / name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            (home / name).write_bytes(pair[step])
        folder = work / "incoming"
        folder.mkdir()
        manifest = capture(home, folder, dict(files=list(map(str, files))), prior)
        raw = json.dumps(manifest).encode()
        (folder / "manifest.json").write_bytes(raw)
        verify(folder)
        prior = manifest["revisions"]
        pin = hashlib.sha256(raw).hexdigest()
        destination = mount / pin / "capture"
        destination.mkdir(parents=True)
        folder.rename(destination / "native")
        cap = dict(sources={"native": dict(kind="native", sha256=pin)})
        stamp = datetime.now(UTC).isoformat()
        if not step:
            register(work / "locations.db", pin, pin, stamp, [], mount / pin, proof="local")
        register_sources(work, destination, Path("/capture"), cap, pin, pin,
                         stamp, {"native": dict(machine=os.uname().nodename, kind="native")},
                         {}, proof="local")
    publish_latest(work / "locations.db", conf, mount)
    config = work / "review.json"
    config.write_text(json.dumps(dict(work=str(work), library=str(work / "library"))))
    return subprocess.call([sys.executable, "-B", "-m", "unittest", "test_segmented_index"],
                           cwd=Path(__file__).resolve().parent,
                           env=dict(os.environ, ARCHIVE_REVIEW_CONFIG=str(config)))


if __name__ == "__main__":
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as scratch:
        sys.exit(qualify(Path(os.environ["SESSION_EXPORT_SOURCE"]).resolve(strict=True), Path(scratch).resolve()))
