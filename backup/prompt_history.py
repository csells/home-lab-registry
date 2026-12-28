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


def rows(machine, catalog, snapshot_root, physical, checksum, *, audit):
    from exporters.session_tree import claude_prompt_id, component, digest
    from browse import absolute

    physical = absolute(physical)
    source = snapshot_root / physical.lstrip("/")
    if source.resolve(strict=True) != source or digest(source) != checksum:
        raise ValueError("Unverified prompt aggregate")
    directory = snapshot_root / VIRTUAL.strip("/")
    paths = {}
    counts = {}
    withheld = set()
    audit.update(sha256=checksum, projected_rows=0, catalog_skipped_rows=0, invalid_rows=0, withheld_rows=0)
    with source.open("rb") as stream:
        for line in stream:
            identity = claude_prompt_id(line)
            if not identity:
                audit["invalid_rows"] += 1
                # Historical readback includes any display value for this
                # identity. Never publish a subset it cannot reproduce.
                withheld.add(prompt_id(line))
                continue
            entry = catalog.get(f"{machine}/claude-code/{identity}", {})
            if entry.get("members") and set(entry["members"]) != {"prompt-history.jsonl"}:
                audit["catalog_skipped_rows"] += 1
                continue
            counts[identity] = counts.get(identity, 0) + 1
            if identity not in paths:
                target = directory / identity / checksum / physical.lstrip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"")
                paths[identity] = target
            with paths[identity].open("ab") as f:
                f.write(line)
    for identity, path in paths.items():
        if identity in withheld:
            audit["withheld_rows"] += counts[identity]
            continue
        audit["projected_rows"] += counts[identity]
        day = component(catalog.get(f"{machine}/claude-code/{identity}", {}).get("date", "unknown-start"))
        visible = f"/{component(machine)}/claude-code/{day}/{identity}/current/prompt-history.jsonl"
        yield visible, "/" + str(path.relative_to(snapshot_root)), digest(path)
