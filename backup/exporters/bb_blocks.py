"""Reuse verified event ranges across BB edits. Keep complete revisions on disk."""
import hashlib
import os
import shutil
import tempfile


LIMIT = 4096  # At most about 310 KiB of block inventory per receiver checkpoint.
MIN_FILE = 1024 * 1024
MAX_BLOCK = 256 * 1024


def blocks(stream):
    """BB writes one event per line. Anchor on content so edits can resynchronize."""
    pending = bytearray()
    while line := stream.readline(MAX_BLOCK):
        if pending and len(pending) + len(line) > MAX_BLOCK:
            yield pending
            pending = bytearray()
        pending.extend(line)
        if len(pending) == MAX_BLOCK or hashlib.sha256(line[:128]).digest()[0] < 4:
            yield pending
            pending = bytearray()
    if pending:
        yield pending


def checkpoint(root, manifest, previous):
    """Build hints locally, prioritizing recently changed large members."""
    result = {}
    budget = LIMIT
    for item in sorted(manifest["files"], key=lambda entry: -entry["bytes"]):
        if not budget or item["bytes"] < MIN_FILE or not item["path"].endswith("/events.json"):
            continue
        owner, leaf = item["path"].split("/", 1)
        if leaf != "events.json":
            continue
        hints = []
        with (root / item["path"]).open("rb") as stream:
            for block in blocks(stream):
                hints.append([len(block), hashlib.sha256(block).hexdigest()])
                budget -= 1
                if not budget:
                    break
        result[owner] = hints
    for owner, hints in previous.get("event_blocks", {}).items():
        if (owner not in result and len(hints) <= budget and owner in manifest["event_pins"]
                and manifest["event_pins"][owner] == previous["event_pins"][owner]):
            result[owner] = hints
            budget -= len(hints)
    return result


def encode(path, hints):
    """Record literal offsets and indices in the same owner's previous member."""
    lookup = {tuple(pair): i for i, pair in enumerate(hints)}
    reuse = []
    with path.open("rb") as stream, tempfile.TemporaryFile(dir=path.parent) as literals:
        for block in blocks(stream):
            index = lookup.get((len(block), hashlib.sha256(block).hexdigest()))
            if index is not None and (not reuse or index > reuse[-1][1]):
                reuse.append([literals.tell(), index])
            else:
                literals.write(block)
        if reuse and path.stat().st_size - literals.tell() > 32 * len(reuse):
            literals.seek(0)
            with path.open("wb") as output:
                shutil.copyfileobj(literals, output, 1024 * 1024)
            return reuse
    return []


def restore(root, manifest, previous, objects, offers, reserve):
    import session_copy
    import session_files
    sizes = {item["path"]: item["bytes"] for item in manifest["files"]}
    total = 0
    for owner, runs in manifest.pop("bb_splices", {}).items():
        name = owner + "/events.json"
        if (name not in offers or name not in sizes or name in manifest["bb_suffixes"]
                or not isinstance(runs, list) or not runs or len(runs) > LIMIT):
            raise ValueError("Unrequested BB event ranges")
        pin = previous["member_pins"][owner]["events.json"]
        obj = objects / pin
        if obj.resolve(strict=True) != obj or obj.stat().st_size != offers[name]:
            raise ValueError("Invalid BB range base")
        hints = previous["event_blocks"][owner]
        literals = root / name
        length = literals.stat().st_size
        prior_offset, prior_index, reused = 0, -1, 0
        for offset, index in runs:
            if (type(offset) is not int or type(index) is not int
                    or not prior_offset <= offset <= length or not prior_index < index < len(hints)):
                raise ValueError("Invalid BB event range")
            reused += hints[index][0]
            prior_offset, prior_index = offset, index
        if length + reused != sizes[name]:
            raise ValueError("Invalid reconstructed BB length")
        session_files.require_space(root, reserve, sizes[name])
        base_hash = hashlib.sha256()
        result_hash = hashlib.sha256()
        with (obj.open("rb") as base, literals.open("rb") as edits,
              tempfile.NamedTemporaryFile(dir=root) as output):
            cloned = session_copy.clone(base, output)
            def copy_edits(end):
                while edits.tell() < end:
                    chunk = edits.read(min(end - edits.tell(), MAX_BLOCK))
                    if not chunk:
                        raise ValueError("Short BB event range")
                    output.write(chunk)
                    result_hash.update(chunk)

            wanted = iter(runs)
            offset, index = next(wanted)
            position = 0
            for number, block in enumerate(blocks(base)):
                base_hash.update(block)
                if number == index:
                    if hints[index] != [len(block), hashlib.sha256(block).hexdigest()]:
                        raise ValueError("Changed BB event range")
                    copy_edits(offset)
                    if cloned and output.tell() == position:
                        output.seek(position + len(block))
                    else:
                        output.write(block)
                    result_hash.update(block)
                    offset, index = next(wanted, (None, None))
                position += len(block)
            copy_edits(length)
            output.truncate()
            if index is not None or base_hash.hexdigest() != pin:
                raise ValueError("Different BB range base")
            if result_hash.hexdigest() != manifest["member_pins"][owner]["events.json"]:
                raise ValueError("Different BB range result")
            output.flush()
            literals.unlink()
            os.link(output.name, literals)
        total += reused
    return total
