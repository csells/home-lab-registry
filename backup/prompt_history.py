"""Locate exact Claude prompt records inside a retained aggregate without storing a second archive."""
from pathlib import Path

from browse import DIGEST, UUID, prompt_id

VIRTUAL = "/.session-search/claude-prompts/"


def location(member):
    if not member.startswith(VIRTUAL):
        return None
    identity, checksum, original = member[len(VIRTUAL):].split("/", 2)
    if not UUID.fullmatch(identity) or not DIGEST.fullmatch(checksum) or Path(original).name != "history.jsonl":
        raise ValueError("Malformed prompt history location")
    return {"path": "/" + original, "identity": identity, "source_pin": checksum}


def rows(machine, catalog, snapshot_root, physical, checksum):
    from exporters.session_tree import component, digest
    from browse import absolute

    physical = absolute(physical)
    source = snapshot_root / physical.lstrip("/")
    if source.resolve(strict=True) != source or digest(source) != checksum:
        raise ValueError("Unverified prompt aggregate")
    directory = snapshot_root / VIRTUAL.strip("/")
    paths = {}
    with source.open("rb") as stream:
        for line in stream:
            identity = prompt_id(line)
            if not identity:
                continue
            entry = catalog.get(f"{machine}/claude-code/{identity}", {})
            if entry and set(entry["members"]) != {"prompt-history.jsonl"}:
                continue
            if identity not in paths:
                target = directory / identity / checksum / physical.lstrip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"")
                paths[identity] = target
            with paths[identity].open("ab") as f:
                f.write(line)
    for identity, path in paths.items():
        day = component(catalog.get(f"{machine}/claude-code/{identity}", {}).get("date", "unknown-start"))
        visible = f"/{component(machine)}/claude-code/{day}/{identity}/current/prompt-history.jsonl"
        yield visible, "/" + str(path.relative_to(snapshot_root)), digest(path)
