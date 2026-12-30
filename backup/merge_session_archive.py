"""Assemble a new, unpublished catalog from a verified seed and enrolled exports."""
import argparse
from contextlib import ExitStack, closing, chdir
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import traceback

import archive_index
import local_archive
import prepare_session_archive as seed
import session_fleet as fleet
import session_seed
import thread_purge
from exporters.session_tree import component
from receive_search_receipt import require_populated_index, save


def inputs(stack, work, library):
    lock = stack.enter_context((work / "locations.lock").open("rb"))
    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    thread_purge.require_idle(work)
    if any((work / p).exists() for p in ("fleet-pending", "pending", "drive-pending.json")):
        raise ValueError("Unfinished publication")
    require_populated_index(work)
    db = stack.enter_context(closing(sqlite3.connect((work / "locations.db").as_uri()+"?mode=ro", uri=True)))
    db.execute("BEGIN")
    if local_archive.check_history(library / "current", db) != db.execute("SELECT count(*) FROM files").fetchone()[0]:
        raise ValueError("Incomplete source library")
    return db


def rows(db):
    db.row_factory = sqlite3.Row
    for row in db.execute("""SELECT path,hash,bytes,snapshot,member,stamp,manifest AS manifest_sha256
                              FROM files JOIN publications USING(snapshot)"""):
        session_seed.checked(row)
        yield dict(row)


def transfer(source, dest, pin, size, shared):
    obj = source / "objects" / pin
    if obj.is_symlink() or not obj.is_file() or obj.stat().st_size != size or obj.stat().st_mode & 0o222:
        raise ValueError("Unexpected mutable or missing input")
    target = dest / pin
    if target.exists():
        if target.stat().st_size != size:
            raise ValueError("Conflicting object size")
        return
    if shared:
        os.link(obj, target)
    else:
        shutil.copyfile(obj, target)
        target.chmod(0o440)


def ordered(rows, origins):
    rows.sort(key=lambda r: origins.get((r["snapshot"], r["member"]), r["member"]))
    rows.sort(key=lambda r: (r["stamp"], r["snapshot"]), reverse=True)
    rows.sort(key=lambda r: r["path"])
    return rows


def resume_verification(config, target):
    """Recover an interruption after publication and before releasing the import manifest."""
    target = target.resolve(strict=True)
    work, library = target / "work", target / "library"
    with ExitStack() as stack, chdir(library):
        for path in (".prepare.lock", ".metadata.lock", ".seed.lock"):
            lock = stack.enter_context(open(path, "rb"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        history = inputs(stack, Path(config["history"]), Path(config["history_library"]))
        new = inputs(stack, work, library)
        if thread_purge.exclusions(new) != set(json.loads(Path(config["policy"]).read_bytes())):
            raise ValueError("Reconcile exclusions first")
        seed.catalog(work)  # checks the original import digest
        origins = {(s,m):o for s,m,o in history.execute("SELECT snapshot,member,original FROM origins")}
        manifest = ordered(list(session_seed.inventory()), origins)
        if len(manifest) != new.execute("SELECT count(*) FROM files").fetchone()[0]:
            raise ValueError("New receipts have arrived")
        stats = dict(paths=new.execute("SELECT count(DISTINCT path) FROM files").fetchone()[0],
                     versions=new.execute("SELECT count(*) FROM (SELECT DISTINCT path,hash FROM files)").fetchone()[0])
        seed.verify_generation(library, stats, manifest)
        if thread_purge.indexed_scope(new, set()) is None:
            raise ValueError("Incomplete ownership")
        (library / "manifest.jsonl").unlink()
        print(json.dumps(stats))


def assemble(config, target, shared):
    original, live = (Path(config[k]).resolve(strict=True) for k in ("history", "live"))
    oldlib = Path(config["history_library"]).resolve(strict=True)
    settings = json.loads((live / "receiver.json").read_bytes())
    livework, livelib = (Path(settings[k]).resolve(strict=True) for k in ("work","library"))
    target = target.resolve()
    if any(target.is_relative_to(p) for p in (original, oldlib, livework, livelib)):
        raise ValueError("Use an independent destination")
    target.mkdir(mode=0o700)
    work, library = target / "work", target / "library"
    if shared:
        (target / ".shared-rehearsal").touch()
    work.mkdir()
    library.mkdir()
    objects = library / "objects"
    objects.mkdir()
    with ExitStack() as stack:
        history = inputs(stack, original, oldlib)
        source = inputs(stack, livework, livelib)
        policy = thread_purge.exclusions(history)
        if policy != thread_purge.exclusions(source) or policy != set(json.loads(Path(config["policy"]).read_bytes())):
            raise ValueError("Reconcile exclusions before merging")
        save(target / "policy.json", sorted(policy))
        old = list(rows(history))
        origins = {(s,m):o for s,m,o in history.execute("SELECT snapshot,member,original FROM origins")}
        observed = set()
        sessions = {}
        for row in old:
            key = archive_index.session_key(row["path"])
            sessions.setdefault(key, set()).add(row["hash"])
            observed.add(row["snapshot"])
            transfer(oldlib, objects, row["hash"], row["bytes"], shared)
        profiles = {}
        checkpoints = list(source.execute("SELECT source,binding,receipt,stamp,manifest FROM fleet_sources"))
        if {r[0] for r in checkpoints} != config["machines"].keys() or settings["sources"].keys() != config["machines"].keys():
            raise ValueError("Incomplete producer mapping")
        for name, prior, _, _, raw in checkpoints:
            profile = fleet.binding(settings, name)
            if prior != fleet.digest(profile) or not raw:
                raise ValueError("Invalid source checkpoint")
            fleet.verify_idle(livework / "locations.db", livelib, name, profile["kind"], json.loads(raw))
            profiles[name] = dict(profile, machine=component(config["machines"][name]))
        direct, omitted, matched, additions = set(), set(), set(), []
        for row in rows(source):
            parts = row["member"].split("/")
            sid = row["snapshot"]
            if len(parts) < 4 or parts[1] != "sessions" or parts[2] not in profiles:
                omitted.add(sid)
                continue
            name = parts[2]
            path = row["path"].split("/")
            if path[1] != settings["sources"][name]["machine"] or sid in observed:
                raise ValueError("Wrong producer or overlapping receipt")
            path[1] = profiles[name]["machine"]
            row["path"] = "/".join(path)
            if row["hash"] in sessions.get(archive_index.session_key(row["path"]), ()):
                matched.add(name)
            direct.add(sid)
            additions.append(row)
            transfer(livelib, objects, row["hash"], row["bytes"], shared)
        if omitted & direct or len(omitted) != config.get("prior_seed_snapshots", 0) or matched != profiles.keys():
            raise ValueError("Check prior seed scope and source continuity")
        # Only an explicitly identified rehearsal seed can be omitted.
        if omitted and {s for s, in source.execute("SELECT DISTINCT snapshot FROM origins")} != omitted:
            raise ValueError("Unaccounted live observations")
        combined = ordered(old + additions, origins)
        with chdir(library):
            with open("manifest.jsonl","x") as out:
                for row in combined:
                    out.write(json.dumps(row)+"\n")
            database = seed.catalog(work, direct_snapshots=direct, origins=origins)
        seed.import_exclusions(work, target / "policy.json")
        for name, _, receipt, _, raw in checkpoints:
            if receipt not in direct and json.loads(raw)["files"]:
                raise ValueError("Missing committed publication")
            fleet.checkpoint(database,name,profiles[name])
            fleet.remember(database,name,profiles[name],receipt,raw)
        save(target / "receiver.json",dict(work=str(work),library=str(library),sources=profiles,
                                          minimum_free_bytes=config.get("minimum_free_bytes", 2**30)))
        print(json.dumps(dict(historical=len(old),live=len(additions),sources=len(profiles),
                              objects=len(set(r["hash"] for r in combined)),shared=shared)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config",type=Path)
    parser.add_argument("target",type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--share-rehearsal-objects",action="store_true")
    mode.add_argument("--resume-verification", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        config = json.loads(args.config.read_bytes())
        if args.resume_verification:
            resume_verification(config, args.target)
        else:
            assemble(config, args.target, args.share_rehearsal_objects)
    except Exception as exc:
        print(type(exc).__name__,[f.lineno for f in traceback.extract_tb(exc.__traceback__)],file=sys.stderr)
        sys.exit(1)
