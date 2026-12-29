"""Exercise real session-only exports in a new disposable archive. Emit counts only."""

import argparse
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

from archive_index import search_paths
from exporters.session_files import verify
from exporters.session_tree import UNKNOWN_START, identify, matchers
from index_archive_receipts import component, file_digest
from latest_search import publish_latest
from local_archive import publish
from receive_search_receipt import reconcile, register_sources
import searchable_text
import codex_source_check


def qualify(work, machine, exports, sources):
    if len(sources) != len(exports):
        raise ValueError("Supply one independent source snapshot per export")
    work.mkdir(mode=0o700)
    mount, conf, library = work / "mount", work / "config", work / "library"
    database = work / "locations.db"
    shutil.copytree(Path(__file__).parent / "recoll", conf)
    settings = (conf / "recoll.conf").read_bytes().replace(b"${ARCHIVE_SNAPSHOT_MOUNT}", bytes(mount))
    searchable_text.configure(conf, settings)
    profiles = {"native": dict(kind="native", machine=component(machine))}
    rules = matchers(profiles["native"], "native")
    prior = {}
    paths = {}
    for export, source in zip(exports, sources, strict=True):
        export = export.resolve(strict=True)
        with redirect_stdout(io.StringIO()):
            verify(export)
        raw = (export / "manifest.json").read_bytes()
        manifest = json.loads(raw)
        if ("codex_fingerprints" not in manifest["coverage"] or manifest["sqlite_databases"]
                or not all((session := identify(rules, name, UNKNOWN_START)) and session[0] == "codex"
                           for name in manifest["revisions"])):
            raise ValueError("Expected isolated Codex session exports")
        pins = manifest["revisions"]
        changed = {row["path"]: row["sha256"] for row in manifest["files"]}
        if not changed.items() <= pins.items() or any(changed.get(k, prior.get(k)) != v for k, v in pins.items()):
            raise ValueError("Missing export bytes")
        paths = {k: export / k if k in changed else paths[k] for k in pins}
        comparison = codex_source_check.compare(source, paths)
        stamp = datetime.now(timezone.utc).isoformat()
        pin = hashlib.sha256(raw).hexdigest()
        cap = dict(stamp=stamp, sources={"native": dict(kind="native", sha256=pin)})
        sid = hashlib.sha256(json.dumps(cap, sort_keys=True).encode()).hexdigest()
        root = Path("/sessions")
        dest = mount / sid / root.name
        # The receiver reads only the exports, with no source database access.
        dest.mkdir(parents=True)
        shutil.copytree(export, dest / "native", copy_function=os.link)
        inventory = {}
        gaps = register_sources(work, dest, root, cap, sid, sid, stamp, profiles, {}, inventory=inventory)
        if any(gaps.values()) or len(inventory) != len(pins):
            raise ValueError("Incomplete export mapping")
        stats = publish_latest(database, conf, mount)
        with redirect_stdout(io.StringIO()):
            publish(library, database, mount, reuse=True)
        reconcile(database, library, inventory)
        if not changed and stats["added_locations"]:
            raise ValueError("Unchanged input was reindexed")
        with closing(sqlite3.connect(database)) as db:
            # Verify a real conversation identifier is searchable in metadata.
            path, local, digest = db.execute("""
                SELECT path,local,hash FROM search_files WHERE path LIKE '%/current/metadata.json'
                ORDER BY path LIMIT 1
            """).fetchone()
            member = library / "current/agent-sessions" / path.lstrip("/")
            term = member.parent.parent.name.split("-")[0]
            if file_digest(member) != digest or (local,) not in search_paths(conf, term):
                raise ValueError("Metadata browse or search failed")
        print(json.dumps(dict(source=comparison, members=len(pins), sent=len(changed), searchable=stats["members"],
                              added=stats["added_locations"], bytes_indexed=stats["added_bytes"])))
        prior = pins
    print(json.dumps(codex_source_check.verify_index(sources[-1], work, machine)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--machine", required=True)
    parser.add_argument("--source", type=Path, action="append", required=True,
                        help="Frozen source home for each export in order, read only during qualification")
    parser.add_argument("exports", type=Path, nargs="+")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        qualify(args.work.resolve(), args.machine, args.exports, args.source)
    except Exception as exc:
        print(f"Session qualification failed at {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1)
