"""Replay two real member revisions and an unchanged sibling, without touching the live index."""
from collections import defaultdict
import json
from pathlib import Path
import shutil
import sys
import tempfile

from index_archive_receipts import file_digest, raw_members
from latest_search import search_members, select_latest


def qualify_folder(row, profiles, library):
    machine, provider = row["path"].split("/")[1:3]
    profile = next(p for p in profiles.values() if p["kind"] == "native" and p["machine"] == machine)
    name = row["member"].lstrip("/")
    if ".." in Path(name).parts:
        raise ValueError("Invalid source member")
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        target = base / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(library / "objects" / row["hash"], target)
        if file_digest(target) != row["hash"]:
            raise ValueError("Member digest mismatch")
        batch = dict(files=[dict(path=name, sha256=row["hash"])])
        (mapped,) = raw_members(profile, batch, Path("/"), {}, base, local_days={})
        path, member, pin = mapped
        candidate = dict(row, path=path, member=member, hash=pin, local_capture=True)
        if (path.split("/")[2] != provider or "/current/" not in path
                or list(search_members([candidate])) != [candidate]):
            raise ValueError(f"New {provider} session lost from search")


def qualify(config):
    work = Path(config["work"])
    profiles = json.loads((work / "profiles.json").read_bytes())
    library = Path(config["library"])
    groups = defaultdict(lambda: defaultdict(list))
    folders = {}
    with (library / "current/manifest.jsonl").open() as manifest:
        for line in manifest:
            row = json.loads(line)
            provider = row["path"].split("/")[2]
            if provider in {"spork", "vscode-chat", "copilot", "pi-worker"} and row["bytes"]:
                if provider != "pi-worker" or row["member"].endswith("/events.jsonl"):
                    folders.setdefault(provider, row)
            if "goose/sessions/" in row["member"]:
                identity, leaf = row["member"].split("goose/sessions/")[1].split("/", 1)
                groups[identity][leaf].append(row)
    for row in folders.values():
        qualify_folder(row, profiles, library)
    print("Verified first-seen folder layouts:", sorted(folders))
    tested = 0
    for identity, leaves in groups.items():
        versions = sorted(leaves["transcript.md"], key=lambda r: r["stamp"])
        if len({r["hash"] for r in versions}) < 2:
            continue
        first = versions[0]
        sibling = next(r for r in leaves["session.json"] if r["snapshot"] == first["snapshot"])
        later = next(r for r in versions if r["stamp"] > first["stamp"] and r["hash"] != first["hash"])
        machine = first["path"].split("/")[1]
        profile = next(p for p in profiles.values() if p["kind"] == "native" and p["machine"] == machine)
        days, history = {}, []
        for batch in ([first, sibling], [later]):
            with tempfile.TemporaryDirectory() as folder:
                base = Path(folder)
                inputs = []
                for row in batch:
                    name = row["member"].lstrip("/")
                    target = base / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(library / "objects" / row["hash"], target)
                    if file_digest(target) != row["hash"]:
                        raise ValueError("Member digest mismatch")
                    inputs.append(dict(path=name, sha256=row["hash"]))
                # Hold out this identity to exercise recognition after the reference date.
                mapped = raw_members(profile, dict(files=inputs), Path("/"), {}, base, local_days=days)
                for row, (path, member, pin) in zip(batch, mapped, strict=True):
                    day = path.split("/")[3]
                    days.setdefault(f"{machine}/goose/{identity}", day)
                    history.append(dict(row, path=path, member=member, hash=pin, local_capture=True))
        if history[0]["path"] != history[2]["path"] or not history[0]["path"].endswith("/current/transcript.md"):
            raise ValueError("Partial delta changed the member identity")
        expected = {sibling["hash"], later["hash"]}
        if {r["hash"] for r in select_latest(history)} != expected:
            raise ValueError("Lost the unchanged sibling or retained the wrong version")
        tested += 1
    if not tested:
        raise ValueError("No multi-version Goose session available")
    print("Verified partial deltas with an unchanged sibling:", tested)


if __name__ == "__main__":
    qualify(json.loads(Path(sys.argv[1]).read_bytes()))
