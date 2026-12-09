#!/usr/bin/env python3
"""Replay ordered, manifest-pinned source observations into cumulative ordinary files."""
import argparse
import hashlib
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

import session_tree as tree

# Bump when an existing plan would produce different identities or members.
REPLAY_FORMAT = 3


def observations(plan):
    previous = None
    seen = set()
    for snapshot in plan:
        sid = snapshot["snapshot"]
        stamp = datetime.fromisoformat(snapshot["time"])
        if not re.fullmatch(r"[a-f0-9]{64}", sid) or sid in seen or not stamp.tzinfo:
            raise ValueError("Invalid snapshot identity or time")
        if previous is not None and stamp < previous:
            raise ValueError("Replay requires chronological snapshot order")
        previous = stamp
        seen.add(sid)
        yield snapshot


def entries(snapshot, objects=None):
    for source in snapshot["sources"]:
        manifest = Path(source["manifest"])
        if tree.digest(manifest) != source["sha256"]:
            raise ValueError("Pinned source manifest differs")
        rules = tree.matchers(source, source["kind"])
        paths = set()
        for row in json.loads(manifest.read_bytes())["files"]:
            name, checksum = row["path"], row["sha256"]
            if (name in paths or Path(name).is_absolute() or ".." in Path(name).parts
                    or not re.fullmatch("[a-f0-9]{64}", checksum) or row["bytes"] < 0):
                raise ValueError("Invalid source manifest entry")
            paths.add(name)
            day = snapshot["time"][:10]
            session = tree.identify(rules, name, day)
            if session is None and objects is not None and source["kind"] != "bb" and "rules" not in source:
                session = tree.identify_stream(name, objects / checksum[:2] / checksum, day)
            yield source, row, session


def replay(plan, objects, output):
    plan = list(observations(plan))
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (output / "replay.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pointer = output / "current"
        last = pointer.resolve(strict=True) if pointer.is_symlink() else None
        history = json.loads((last / "history.json").read_bytes()) if last else []
        def fingerprint(snapshot):
            return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        if last and (last.parent != output or not history or last.name not in (history[-1]["snapshot"], history[-1]["snapshot"] + ".start-v3")):
            raise ValueError("Invalid replay checkpoint")
        if len(history) > len(plan) or any(
            row.get("format", 1) not in (1, 2, REPLAY_FORMAT) or row.get("plan_sha256") != fingerprint(source)
            for source, row in zip(plan, history)
        ):
            raise ValueError("Historical inputs do not extend this replay")
        if last:
            tree.verify(last, history[-1]["catalog_sha256"])
        catalog = json.loads((last / "session-catalog.json").read_bytes()) if last else {}
        if last and len(history) == len(plan) and history[-1].get("format", 1) < REPLAY_FORMAT:
            # Preserve the immutable checkpoint that existing daily collectors may pin.
            with tempfile.TemporaryDirectory(dir=output) as tmp:
                gen = Path(tmp) / "generation"
                shutil.copytree(last, gen, copy_function=os.link)
                root = gen / "agent-sessions"
                tree.flatten_singletons(root, catalog)
                tree.date_sessions(root, catalog)
                cat = gen / "session-catalog.json"
                cat.unlink()
                cat.write_text(json.dumps(catalog, sort_keys=True) + "\n")
                pin = tree.digest(cat)
                tree.verify(gen, pin)
                history[-1].update(format=REPLAY_FORMAT, catalog_sha256=pin)
                receipt = gen / "history.json"
                receipt.unlink()
                receipt.write_text(json.dumps(history, indent=2))
                dest = output / (history[-1]["snapshot"] + ".start-v3")
                if dest.exists():
                    if dest.is_symlink() or (dest / "history.json").read_bytes() != receipt.read_bytes():
                        raise ValueError("Conflicting transcript-start migration")
                    tree.verify(dest, pin)
                    if tree.digest(dest / "provenance.jsonl") != tree.digest(gen / "provenance.jsonl"):
                        raise ValueError("Conflicting replay provenance")
                else:
                    gen.rename(dest)
                link = Path(tmp) / "next"
                link.symlink_to(dest.name)
                link.replace(pointer)
        for snapshot in plan[len(history):]:
            with tempfile.TemporaryDirectory(dir=output) as tmp:
                gen = Path(tmp) / "generation"
                gen.mkdir()
                root = gen / "agent-sessions"
                if last:
                    shutil.copytree(last / root.name, root, copy_function=os.link)
                    if history[-1].get("format", 1) == 1:
                        tree.flatten_singletons(root, catalog)
                else:
                    root.mkdir()
                counts = {"session_members": 0, "source_only": 0}
                with (gen / "provenance.jsonl").open("w") as provenance:
                    for source, row, session in entries(snapshot, objects):
                        checksum = row["sha256"]
                        if session:
                            blob = objects / checksum[:2] / checksum
                            if blob.stat().st_size != row["bytes"]:
                                raise ValueError("Historical file size mismatch")
                            tree.add(root, catalog, source["machine"], *session, blob, checksum)
                        groups = []
                        if session is None and source["kind"] == "native" and "rules" not in source:
                            groups = tree.add_prompt_history(root, catalog, source["machine"], row["path"],
                                                             objects / checksum[:2] / checksum,
                                                             snapshot["time"][:10], checksum)
                        state = "session_members" if session or groups else "source_only"
                        counts[state] += 1
                        provenance.write(json.dumps(dict(source=source["id"], **row, state=state,
                            session=[source["machine"], *session] if session else None, grouped=groups)) + "\n")
                tree.date_sessions(root, catalog)
                cat = gen / "session-catalog.json"
                cat.write_text(json.dumps(catalog, sort_keys=True) + "\n")
                tree.verify(gen, tree.digest(cat))
                history.append(dict(format=REPLAY_FORMAT, plan_sha256=fingerprint(snapshot), snapshot=snapshot["snapshot"], time=snapshot["time"],
                                    catalog_sha256=tree.digest(cat), **counts))
                (gen / "history.json").write_text(json.dumps(history, indent=2))
                # Publish only whole generations. A crash before pointer replacement
                # can leave an unreferenced complete generation, safe to rebuild.
                dest = output / snapshot["snapshot"]
                if dest.exists():
                    if dest.is_symlink() or (dest / "history.json").read_bytes() != (gen / "history.json").read_bytes():
                        raise ValueError("Conflicting replay output directory")
                    tree.verify(dest, history[-1]["catalog_sha256"])
                    if tree.digest(dest / "provenance.jsonl") != tree.digest(gen / "provenance.jsonl"):
                        raise ValueError("Conflicting replay provenance")
                else:
                    gen.rename(dest)
                link = Path(tmp) / "next"
                link.symlink_to(dest.name)
                link.replace(pointer)
                last = dest
                print(snapshot["snapshot"][:12], len(catalog), counts, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--objects", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    replay(list(observations(json.loads(args.plan.read_bytes()))), args.objects, args.output.absolute())


if __name__ == "__main__":
    main()
