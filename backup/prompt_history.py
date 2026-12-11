"""Locate exact Claude prompt records inside a retained aggregate without storing a second archive."""
import hashlib
import json
import re
from pathlib import Path

VIRTUAL = "/.session-search/claude-prompts/"
UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def prompt_id(line):
    try:
        row = json.loads(line)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if isinstance(row, dict) and "display" in row:
        identity = row.get("sessionId")
        if isinstance(identity, str) and UUID.fullmatch(identity):
            return identity
    return None


def location(member):
    if not member.startswith(VIRTUAL):
        return None
    identity, checksum, original = member[len(VIRTUAL):].split("/", 2)
    if not UUID.fullmatch(identity) or not DIGEST.fullmatch(checksum) or Path(original).name != "history.jsonl":
        raise ValueError("Malformed prompt history location")
    return {"path": "/" + original, "identity": identity, "source_pin": checksum}


def project(stream, destination, identity, source_pin, pin):
    if not UUID.fullmatch(identity) or not DIGEST.fullmatch(source_pin) or not DIGEST.fullmatch(pin):
        raise ValueError("Invalid prompt history pin")
    source = hashlib.sha256()
    selected = hashlib.sha256()
    for line in stream:
        source.update(line)
        if prompt_id(line) == identity:
            selected.update(line)
            destination.write(line)
    if not destination.tell() or source.hexdigest() != source_pin or selected.hexdigest() != pin:
        raise ValueError("Prompt history differs from verified source")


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
