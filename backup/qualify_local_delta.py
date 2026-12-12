"""Replay two real member revisions and an unchanged sibling, without touching the live index."""
from collections import defaultdict
import json
from pathlib import Path
import shutil
import sys
import tempfile

from index_archive_receipts import file_digest, raw_members
from latest_search import select_latest


def qualify(config):
    work = Path(config["work"])
    profiles = json.loads((work / "profiles.json").read_bytes())
    library = Path(config["library"])
    groups = defaultdict(lambda: defaultdict(list))
    with (library / "current/manifest.jsonl").open() as manifest:
        for line in manifest:
            row = json.loads(line)
            if "goose/sessions/" in row["member"]:
                identity, leaf = row["member"].split("goose/sessions/")[1].split("/", 1)
                groups[identity][leaf].append(row)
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
