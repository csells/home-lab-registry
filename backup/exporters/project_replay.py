#!/usr/bin/env python3
"""Add readable Goose and Codex projections to a pinned historical replay plan."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

import codex_projection
import goose_sessions
from session_tree import digest, link_or_copy
from replay_sessions import observations


def project(source, database, objects, output):
    manifest = Path(source["manifest"])
    if digest(manifest) != source["sha256"]:
        raise ValueError("Source manifest differs from its pin")
    names = {database, database + "-wal", database + "-journal"}
    raw = json.loads(manifest.read_bytes())
    group = {r["path"]: r for r in raw["files"] if r["path"] in names}
    if database not in group:
        return None
    if any(name in raw.get("revisions", {}) and name not in group for name in names):
        raise ValueError("Database observation is missing a recorded journal")
    provider = "codex" if database == ".codex/thread_history_1.sqlite" else "goose"
    with tempfile.TemporaryDirectory(dir=output) as scratch:
        directory = Path(scratch)
        files_dir = directory / "files"
        files_dir.mkdir()
        db_file = directory / Path(database).name
        for name, row in group.items():
            checksum = row["sha256"]
            if len(checksum) != 64 or any(c not in "0123456789abcdef" for c in checksum):
                raise ValueError("Invalid database member digest")
            blob = objects / checksum[:2] / checksum
            if blob.stat().st_size != row["bytes"] or digest(blob) != checksum:
                raise ValueError("Archived database member differs from its manifest")
            # SQLite may update its journal. Only open disposable, independent copies.
            shutil.copyfile(blob, directory / Path(name).name)
        with closing(sqlite3.connect(db_file)) as conn:
            if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("Archived database failed its consistency check")
            if provider == "codex":
                files = codex_projection.export(conn, files_dir)["files"]
            else:
                files = goose_sessions.capture(db_file, files_dir, Path("goose/sessions"), {})[0]
        for row in files:
            checksum = row["sha256"]
            blob = objects / checksum[:2] / checksum
            blob.parent.mkdir(exist_ok=True)
            if not blob.exists():
                link_or_copy(files_dir / row["path"], blob)
        projected = directory / "manifest.json"
        projected.write_text(json.dumps({"files": files, "database_members": group}))
        pin = digest(projected)
        path = output / (pin + ".json")
        projected.replace(path)
    return dict(id=source["id"] + "-" + provider + "-database-rows", machine=source["machine"],
                kind="projection", manifest=str(path), sha256=pin, database_source=source["id"],
                database_files={name: row["sha256"] for name, row in group.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("plan", "objects", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    output = args.output.absolute()
    output.mkdir(parents=True, exist_ok=True)
    plan = list(observations(json.loads(args.plan.read_bytes())))
    for snapshot in plan:
        for src in list(snapshot["sources"]):
            if src["kind"] != "native":
                continue
            for database in (".codex/thread_history_1.sqlite", ".local/share/goose/sessions/sessions.db"):
                projected = project(src, database, args.objects, output)
                if projected:
                    snapshot["sources"].append(projected)
    with tempfile.NamedTemporaryFile(mode="w", dir=output, delete=False) as tmp:
        json.dump(plan, tmp)
    Path(tmp.name).replace(output / "plan.json")


if __name__ == "__main__":
    main()
