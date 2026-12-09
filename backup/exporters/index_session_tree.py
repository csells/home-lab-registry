#!/usr/bin/env python3
"""Publish a CASS index of a verified cumulative file collection."""
import argparse
from collections import Counter
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from index_archive import CODEX_SOURCE_LIMIT, index_codex_rollout, mirror_key
import session_tree


INDEX_FORMAT = 2


def lexical_ready(index):
    return any((manifest.parent / "MANIFEST").is_file()
               for manifest in index.glob("index/*/lexical-generation-manifest.json"))


def active_catalog(generation):
    receipt = generation / "active-layout.json"
    if not receipt.is_file():
        return generation / "collection"
    pin = json.loads(receipt.read_bytes())["catalog_sha256"]
    if len(pin) != 64 or any(c not in "0123456789abcdef" for c in pin):
        raise ValueError("Invalid archive layout receipt")
    return generation / "layouts" / pin


def reusable(generation, pin):
    if (not generation or not (generation / "index/agent_search.db").is_file()
            or not lexical_ready(generation / "index")):
        return False
    report = json.loads((generation / "coverage.json").read_bytes())
    if report.get("index_format") != INDEX_FORMAT:
        return False
    active = active_catalog(generation)
    if active == generation / "collection":
        return report.get("catalog_sha256") == pin
    return active.name == pin and (active / "session-catalog.json").is_file()


def native_path(agent, identity, date, member):
    if agent == "codex" and member == "rollout.jsonl":
        return Path(".codex/sessions") / date.replace("-", "/") / f"rollout-{date}T00-00-00-{identity}.jsonl"
    if agent == "goose" and member == identity + ".jsonl":
        return Path(".local/share/goose/sessions") / (identity + ".jsonl")
    if agent == "pi" and (member == "session.jsonl" or member.startswith("streams/")):
        return Path(".pi/agent/sessions/archive") / (identity + ".jsonl")
    if agent == "claude-code" and member == "session.jsonl":
        return Path(".claude/projects/archive") / (identity + ".jsonl")
    return None


def prepare_mirrors(data, generation, catalog):
    sources = {}
    locations = {}
    for key, item in catalog.items():
        machine, agent, identity = key.split("/")
        folder = generation / "agent-sessions" / machine / agent / item["date"]
        for member, latest in item["members"].items():
            relative = native_path(agent, identity, item["date"], member)
            if not relative:
                continue
            current = folder / item["single"] if "single" in item else folder / identity / "current" / member
            versions = [(latest, current), *((h, folder / identity / "versions" / h / member)
                                             for h in item["revisions"].get(member, []))]
            for digest, original in versions:
                source_id = machine if original == current else f"{machine}-revision-{digest}"
                def destination(source):
                    return data / "remotes" / source / "mirror" / mirror_key("~") / relative
                target = destination(source_id)
                if str(target) in locations and locations[str(target)]["sha256"] != digest:
                    source_id = f"{machine}-revision-{digest}"
                    target = destination(source_id)
                sources[source_id] = machine
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if agent == "codex" and original.stat().st_size > CODEX_SOURCE_LIMIT:
                        index_codex_rollout(original, target)
                    else:
                        session_tree.link_or_copy(original, target)
                locations[str(target)] = {"session": key, "path": str(original), "sha256": digest}
    return sources, locations


def pin_collection(generation, pinned, pin, previous):
    """Reuse an unchanged pinned file even when the collector is on another mount."""
    pinned.mkdir()
    catalog_path = pinned / "session-catalog.json"
    shutil.copyfile(generation / "session-catalog.json", catalog_path)
    catalog = json.loads(catalog_path.read_bytes())
    existing = {}
    if previous:
        previous_root = previous / "collection"
        old = json.loads((previous_root / "session-catalog.json").read_bytes())
        existing = {checksum: path for path, checksum in
                    session_tree.catalog_files(old, previous_root / "agent-sessions").items()}
    source = generation / "agent-sessions"
    target = pinned / "agent-sessions"
    target.mkdir()
    for path, checksum in session_tree.catalog_files(catalog, source).items():
        dest = target / path.relative_to(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        session_tree.link_or_copy(existing.get(checksum, path), dest)
    session_tree.verify(pinned, pin)
    return catalog


def admit_layout(previous, generation, pin):
    """Reuse search postings for path-only moves with identical retained observations."""
    if (not previous or not (previous / "index/agent_search.db").is_file()
            or not lexical_ready(previous / "index")):
        return False
    report = json.loads((previous / "coverage.json").read_bytes())
    if report.get("index_format") != INDEX_FORMAT:
        return False
    prior_path = previous / "collection/session-catalog.json"
    if session_tree.digest(prior_path) != report["catalog_sha256"]:
        raise ValueError("Indexed collection differs from its receipt")
    prior = json.loads(prior_path.read_bytes())
    observed = json.loads((generation / "session-catalog.json").read_bytes())
    if prior.keys() != observed.keys():
        return False
    for key, old in prior.items():
        new = observed[key]
        if old == new:
            continue
        layout_keys = {"single", "date", "date_basis"}
        if ({k: v for k, v in old.items() if k not in layout_keys}
                != {k: v for k, v in new.items() if k not in layout_keys}):
            return False
        if old.get("single") != new.get("single") and (len(old["members"]) != 1 or old["revisions"]):
            return False
    layouts = previous / "layouts"
    layouts.mkdir(exist_ok=True)
    dest = layouts / pin
    with tempfile.TemporaryDirectory(dir=layouts) as temp:
        tmp = Path(temp)
        if not dest.exists():
            tree = tmp / "collection"
            pin_collection(generation, tree, pin, previous)
            tree.rename(dest)
        else:
            session_tree.verify(dest, pin)
        receipt = tmp / "active-layout.json"
        receipt.write_text(json.dumps({"catalog_sha256": pin, "indexed_catalog_sha256": report["catalog_sha256"],
                                       "source_ids": len(observed), "indexed_ids": report["indexed_ids"]}) + "\n")
        receipt.replace(previous / receipt.name)
    print("Verified new file layout with unchanged indexed contents", flush=True)
    return True


def build(work, generation, pin, cass, importer, previous):
    data = work / "index"
    private = work / "config/cass"
    private.mkdir(parents=True)
    home = work / "home"
    home.mkdir()
    pinned = work / "collection"
    catalog = pin_collection(generation, pinned, pin, previous)
    print(f"Preparing native mirrors for {len(catalog)} archive records", flush=True)
    sources, locations = prepare_mirrors(data, pinned, catalog)
    (private / "sources.toml").write_text("\n".join(
        f'[[sources]]\nname = {json.dumps(name)}\ntype = "ssh"\nhost = {json.dumps(machine)}\npaths = ["~"]\n'
        for name, machine in sorted(sources.items())))
    (work / "native-locations.json").write_text(json.dumps(locations))
    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(work / "config"), XDG_DATA_HOME=str(work / "data"),
               CASS_RAW_MIRROR="0", CASS_AUTO_REFRESH="0", CASS_CODEX_MAX_SOURCE_BYTES=str(CODEX_SOURCE_LIMIT))
    subprocess.run([importer, "--data-dir", data, "import-session-text", "--catalog-sha256", pin, pinned],
                   check=True, env=env)
    subprocess.run([cass, "index", "--data-dir", data, "--full", "--rebuild-profile", "bounded", "--json"], check=True, env=env)
    if not lexical_ready(data):
        raise ValueError("CASS did not publish a lexical generation")
    accounted = set()
    dbpath = (data / "agent_search.db").as_uri() + "?mode=ro"
    direct = {str(path): key for key, value in catalog.items()
              for path in session_tree.catalog_files({key: value}, pinned / "agent-sessions")}
    with closing(sqlite3.connect(dbpath, uri=True)) as db:
        for (source,) in db.execute("SELECT source_path FROM conversations"):
            if source in locations:
                accounted.add(locations[source]["session"])
            if source in direct:
                accounted.add(direct[source])
    missing = sorted(set(catalog) - accounted)
    return {"index_format": INDEX_FORMAT, "catalog_sha256": pin, "source_ids": len(catalog), "indexed_ids": len(accounted),
            "native_inputs": len(locations), "unindexed_ids": missing,
            "unindexed_by_agent": dict(Counter(s.split("/")[1] for s in missing))}


def publish(args):
    output = args.published.absolute()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    if output.is_symlink() or output.stat().st_mode & 0o077:
        raise ValueError("Use a private directory for the index")
    with (output / "index.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        generation = args.generation.resolve(strict=True)
        pin = args.catalog_sha256
        if not pin:
            receipt = json.loads((generation / "verification.json").read_bytes())
            if receipt.get("schema") != 1 or receipt.get("snapshot") != generation.name:
                raise ValueError("Invalid collector verification receipt")
            pin = receipt["catalog_sha256"]
        pointer = output / "current"
        old = pointer.resolve(strict=True) if pointer.is_symlink() else None
        if old and old.parent != output:
            raise ValueError("Invalid published index pointer")
        marker = ".cass-session-index-build"
        for path in output.glob("generation-*"):
            if (path != old and not path.is_symlink() and (path / marker).is_file()
                    and (path / marker).read_bytes() == b"cass-session-index-v1\n"
                    and not (path / "coverage.json").exists()):
                shutil.rmtree(path)
        if reusable(old, pin):
            return
        session_tree.verify(generation, pin)
        if admit_layout(old, generation, pin):
            return
        if shutil.disk_usage(output).free < args.min_free_bytes:
            raise ValueError("Index volume has insufficient free space")
        # CASS stores absolute paths, so the directory keeps its final name throughout.
        work = Path(tempfile.mkdtemp(dir=output, prefix="generation-"))
        (work / marker).write_bytes(b"cass-session-index-v1\n")
        try:
            report = build(work, generation, pin, args.cass, args.importer, old)
            (work / "coverage.json").write_text(json.dumps(report, indent=2) + "\n")
            with tempfile.TemporaryDirectory(dir=output) as temp:
                link = Path(temp) / "current"
                link.symlink_to(work.name)
                link.replace(pointer)
        except BaseException:
            if not pointer.is_symlink() or pointer.resolve() != work:
                shutil.rmtree(work)
            raise
        for path in output.glob("generation-*"):
            if (path not in (work, old) and not path.is_symlink() and (path / marker).is_file()
                    and (path / marker).read_bytes() == b"cass-session-index-v1\n"
                    and (path / "coverage.json").is_file()):
                shutil.rmtree(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("generation", "published", "cass", "importer"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--catalog-sha256", help="independently pinned digest for a historical generation")
    parser.add_argument("--min-free-bytes", type=int, required=True)
    args = parser.parse_args()
    if args.min_free_bytes < 1:
        parser.error("a positive free-space floor is required")
    os.umask(0o077)
    publish(args)


if __name__ == "__main__":
    main()
