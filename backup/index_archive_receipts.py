#!/usr/bin/env python3
"""Consume verified restic receipts and index their retained conversation members."""

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import quote

from archive_index import HEX, REPO, register
from latest_search import publish_latest, supplemental_member
from browse import CONFIG, absolute, complete, restic

from exporters.session_tree import catalog_files, component, digest as file_digest, identify, identify_stream, matchers, member_start, UNKNOWN_START


def checked(raw, digest):
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Manifest differs from its verified receipt")
    return json.loads(raw)


def members(manifest, root):
    root = Path(absolute(root))
    sessions = root / "agent-sessions"
    if isinstance(manifest, list):
        files = (
            (root / item["folder"] / name, digest)
            for item in manifest
            for name, digest in item["files"].items()
        )
    else:
        files = catalog_files(manifest, sessions).items()
    for path, digest in files:
        yield "/" + path.relative_to(sessions).as_posix(), str(path), digest


@contextmanager
def decrypted(repo, snapshot, member):
    with restic(repo, "dump", snapshot, "--", member) as proc:
        yield proc.stdout
        complete(proc)


def read(repo, snapshot, path):
    with decrypted(repo, snapshot, path) as stream:
        return stream.read()


def index_receipt(database, confdir, mount, sid, raw, pin, root, stamp):
    if not HEX.fullmatch(sid):
        raise ValueError("Expected a full snapshot ID")
    catalog = checked(raw, pin)
    index_rows(database, confdir, mount, sid, pin, stamp, list(members(catalog, str(root))), proof="catalog")


def raw_members(source, manifest, root, catalog, mounted_root=None, *, local_days=None):
    """Resolve by producer, session ID and member. A matching digest alone is ambiguous."""
    rules = matchers(source, source["kind"])
    seen = set()
    identified = []
    discovered = {}
    for row in manifest["files"]:
        name = row["path"]
        absolute("/" + name)
        if name in seen or not HEX.fullmatch(row["sha256"]):
            raise ValueError("Duplicate source member or invalid digest")
        seen.add(name)
        local = mounted_root / name if mounted_root else None
        if local is not None and local.resolve() != local:
            raise ValueError("Unexpected symbolic link inside pinned source")
        session = identify(rules, name, UNKNOWN_START)
        if session is None and local is not None and source["kind"] != "bb" and "rules" not in source:
            session = identify_stream(name, local, UNKNOWN_START)
        if session is None:
            identified.append(None)
            continue
        agent, identity, _, leaf = session
        key = "/".join(component(value) for value in (source["machine"], agent, identity))
        member = "/".join(quote(part, safe="._-") for part in leaf.split("/"))
        identified.append((key, member))
        if local is not None and key not in catalog:
            prior_day = local_days.get(key, UNKNOWN_START) if local_days is not None else UNKNOWN_START
            new = discovered.setdefault(key, {"date": prior_day, "members": {}, "revisions": {}})
            new["members"][member] = row["sha256"]
            day = member_start(local, agent, leaf, identity)
            if day:
                new["date"] = min(day, new["date"])
    for key, session in discovered.items():
        # One changed member is not evidence of a single-file session.
        # New local identities always keep their native member name.
        if local_days is None and len(session["members"]) == 1:
            suffix = Path(next(iter(session["members"]))).suffix
            if suffix:
                session["single"] = key.rsplit("/", 1)[-1] + suffix
    for row, pair in zip(manifest["files"], identified, strict=True):
        if pair is None:
            yield None
            continue
        key, member = pair
        _, agent, identity = key.split("/")
        known = catalog.get(key) or discovered.get(key)
        if known is None:
            yield None
            continue
        if local_days is None and "single" in known and member not in known["members"]:
            recovered_native = (agent == "claude-code" and set(known["members"]) == {"prompt-history.jsonl"}
                                and (member in {"session.jsonl", "latest.jsonl"} or member.startswith("streams/")))
            if not recovered_native and not supplemental_member(agent, identity, row["path"]):
                yield None
                continue
        base = Path("/") / source["machine"] / agent / component(known["date"])
        if row["sha256"] in known["revisions"].get(member, []):
            path = base / identity / "versions" / row["sha256"] / member
        elif "single" in known and member in known["members"]:
            path = base / component(known["single"])
        else:
            path = base / identity / "current" / member
        yield absolute(str(path)), absolute(str(root / row["path"])), row["sha256"]


def index_rows(database, confdir, mount, sid, pin, stamp, rows, proof="legacy", *, session_root=None, sparse_bb=False):
    """Register verified inputs; publish search once the receipt batch is complete."""
    if not HEX.fullmatch(sid) or not HEX.fullmatch(pin):
        raise ValueError("Invalid snapshot or receipt digest")
    snapshot_root = mount / sid
    for _, member, checksum in rows:
        local = snapshot_root / absolute(member).lstrip("/")
        if (local.resolve(strict=True) != local or not local.is_file()
                or "\n" in str(local) or "\r" in str(local)):
            raise ValueError("Expected a mounted regular snapshot member")
        if file_digest(local) != checksum:
            raise ValueError("Snapshot member differs from its pinned source manifest")
    register(database, sid, pin, stamp, rows, snapshot_root, proof=proof, session_root=session_root, sparse_bb=sparse_bb)


def refresh(database, confdir, mount, repo, root, profiles=None, catalog=None):
    """Follow immutable verification markers in order, retry outstanding generations."""
    with restic(
        repo, "snapshots", "--json", "--tag", "archive-verified:" + REPO
    ) as proc:
        markers = json.load(proc.stdout) or []
        complete(proc)
    refresh_markers(database, confdir, mount, markers, lambda sid, path: read(repo, sid, path),
                    root, profiles, catalog)


def refresh_markers(database, confdir, mount, markers, load, root, profiles, catalog):
    if not markers:
        raise ValueError("No verified archive receipts")
    missing = []
    for item in sorted(markers, key=lambda row: row["time"]):
        if "archive-verified:" + REPO not in item.get("tags", ()) or not HEX.fullmatch(item["id"]):
            raise ValueError("Unexpected verification marker inventory")
        marker = json.loads(load(item["id"], "/archive-verified.json"))
        sid = marker["snapshot"]
        if marker["schema"] != 1 or not HEX.fullmatch(sid) or "archive-capture:" + sid not in item["tags"]:
            raise ValueError("Verification marker does not identify this capture")
        capture = checked(
            load(sid, str(root / "capture.json")), marker["capture_sha256"]
        )
        if capture["archive"] != REPO or capture["schema"] != 1:
            raise ValueError("Wrong capture archive")
        pin = capture.get("session_catalog_sha256")
        if not pin:
            rows = []
            unresolved = 0
            for name, descriptor in capture["sources"].items():
                base = root / component(name)
                manifest = checked(load(sid, str(base / "manifest.json")), descriptor["sha256"])
                profile = (profiles or {}).get(name)
                if not profile or profile["kind"] != descriptor["kind"]:
                    unresolved += len(manifest["files"])
                    continue
                before = len(rows)
                source_missing = 0
                for row in raw_members(profile, manifest, base, catalog or {}, mount / sid / base.relative_to("/")):
                    if row is None:
                        source_missing += 1
                    else:
                        rows.append(row)
                unresolved += source_missing
                print(json.dumps({"snapshot": sid, "source": name, "mapped": len(rows) - before,
                                  "unclassified": source_missing}), flush=True)
            if rows:
                index_rows(database, confdir, mount, sid, marker["capture_sha256"], item["time"], rows, proof="capture")
            if unresolved:
                missing.append((sid, unresolved))
            continue
        if database.exists():
            with closing(sqlite3.connect(database)) as db:
                has_attestations = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='attestations'"
                ).fetchone()
                if has_attestations and db.execute(
                    "SELECT 1 FROM attestations WHERE proof='catalog' AND snapshot=? AND manifest=?",
                    (sid, pin),
                ).fetchone():
                    continue
        index_receipt(
            database,
            confdir,
            mount,
            sid,
            load(sid, str(root / "session-catalog.json")),
            pin,
            root,
            item["time"],
        )
    if database.exists():
        print(json.dumps(publish_latest(database, confdir, mount)), flush=True)
    if missing:
        raise ValueError(
            f"{sum(n for _, n in missing)} source members across {len(missing)} raw receipts remain unclassified"
        )


def backfill(database, confdir, mount, plan, catalog):
    """Import an operator-verified historical inventory against read-only snapshot mounts."""
    unresolved = 0
    for snapshot in plan:
        sid = snapshot["snapshot"]
        if not HEX.fullmatch(sid):
            raise ValueError("Invalid historical snapshot ID")
        rows, pins = [], {}
        missing = 0
        for source in snapshot["sources"]:
            manifest_member = absolute(source["manifest_member"])
            manifest_path = mount / sid / manifest_member.lstrip("/")
            if manifest_path.resolve(strict=True) != manifest_path or not manifest_path.is_file():
                raise ValueError("Historical manifest must be a regular file on the pinned mount")
            if manifest_member in pins:
                raise ValueError("Duplicate historical source manifest")
            pins[manifest_member] = source["sha256"]
            manifest = checked(manifest_path.read_bytes(), source["sha256"])
            for row in raw_members(source, manifest, Path(manifest_member).parent, catalog, manifest_path.parent):
                if row is None:
                    missing += 1
                else:
                    rows.append(row)
        if rows:
            pin = hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()
            index_rows(database, confdir, mount, sid, pin, snapshot["time"], rows, proof="inventory")
        print(json.dumps({"snapshot": sid, "mapped": len(rows), "unclassified": missing}), flush=True)
        unresolved += missing
    if database.exists():
        print(json.dumps(publish_latest(database, confdir, mount)), flush=True)
    if unresolved:
        raise ValueError(f"{unresolved} historical source members remain unclassified")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--capture-root", help="Root of the daily capture inside its restic snapshot")
    parser.add_argument("--recoll-config", required=True, type=Path)
    parser.add_argument("--snapshot-mount", required=True, type=Path)
    parser.add_argument("--repository-config", type=Path, default=CONFIG, help="Archive-scoped restic reader configuration")
    parser.add_argument("--marker-inventory", type=Path, help="Read restic marker listing and members from the private reader's mounted snapshots")
    parser.add_argument("--source-profiles", type=Path, help="JSON object keyed by capture source ID")
    parser.add_argument("--reference-catalog", type=Path, help="Verified cumulative catalog for historical path identities")
    parser.add_argument("--reference-sha256", help="Digest pinned by the reference catalog receipt")
    parser.add_argument("--history-plan", type=Path, help="Replay a pinned inventory in place of scanning daily receipts")
    parser.add_argument("--history-sha256", help="Digest of the independently verified historical inventory")
    args = parser.parse_args()
    if not (args.history_plan or args.capture_root):
        parser.error("Choose a daily capture root or historical plan")
    if bool(args.history_plan) != bool(args.history_sha256):
        parser.error("Historical replay requires a pinned plan")
    if bool(args.reference_catalog) != bool(args.reference_sha256):
        parser.error("The reference catalog requires its receipt digest")
    if (args.source_profiles or args.history_plan) and not args.reference_catalog:
        parser.error("Raw mapping requires a reference catalog")
    profiles = json.loads(args.source_profiles.read_bytes()) if args.source_profiles else {}
    catalog = checked(args.reference_catalog.read_bytes(), args.reference_sha256) if args.reference_catalog else {}
    os.umask(0o077)
    confdir, mount = args.recoll_config.resolve(), args.snapshot_mount.resolve(strict=True)
    with args.database.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.history_plan:
            plan = checked(args.history_plan.read_bytes(), args.history_sha256)
            backfill(args.database, confdir, mount, plan, catalog)
        elif args.marker_inventory:
            def load(sid, member):
                path = mount / sid / absolute(member).lstrip("/")
                if path.resolve(strict=True) != path or not path.is_file():
                    raise ValueError("Expected a regular mounted receipt")
                return path.read_bytes()
            markers = json.loads(args.marker_inventory.read_bytes())
            refresh_markers(args.database, confdir, mount, markers, load,
                            Path(absolute(args.capture_root)), profiles, catalog)
        else:
            repo = next(r for r in json.loads(args.repository_config.read_bytes())["repos"] if r["id"] == REPO)
            refresh(args.database, confdir, mount, repo, Path(absolute(args.capture_root)), profiles, catalog)


if __name__ == "__main__":
    main()
