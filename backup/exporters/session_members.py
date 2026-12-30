"""Produce individually pinned members, including prompts in shared history files."""
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import time

if __package__:
    from . import mac_conversations, session_tree, session_files
else:
    import mac_conversations, session_tree, session_files


def generation(state, pin):
    """Bind the exact verified digest to device, inode, size, mtime and ctime."""
    return hashlib.sha256(f"settled-v1:{state}:{pin}".encode()).hexdigest()


def capture_file(root, output, rel, previous, checkpoint, manifest, reserve, force):
    name = rel.as_posix()
    # Multiple writes can share the same filesystem clock tick. An edit may
    # also restore mtime. Never issue a reuse receipt inside that window.
    settled_before = time.time_ns() - 2_000_000_000
    before = session_files.states(root, {rel}, set())[rel]
    coverage = manifest["coverage"]
    prior = previous.get(name)
    settled = before.changed_ns < settled_before
    if (settled and not force and prior and coverage["member_pass"] != 0
            and checkpoint.get("member_generations", {}).get(name) == generation(before, prior)):
        files, revisions, deferred = [], {name: prior}, False
    else:
        files, revisions, deferred = session_files.capture_group(
            root, output, {rel}, set(), previous, False, force=force, reserve=reserve)
    if rel.name == "precompact.json" and files:
        data = json.loads((output / rel).read_bytes())
        if not isinstance(data, dict) or data.get("sessionId") != rel.parent.name:
            raise ValueError("Claude compaction summary belongs to another session")
    # A write between the initial stat and the copy invalidates the shortcut.
    # The verified bytes can still be published under their own digest.
    if settled and not deferred and session_files.states(root, {rel}, set())[rel] == before:
        coverage["member_generations"][name] = generation(before, revisions[name])
    return files, revisions, deferred


def claude_prompts(root, output, previous, manifest, reserve, checkpoint):
    name = Path(session_tree.CLAUDE_HISTORY)
    settled_before = time.time_ns() - 2_000_000_000
    before = session_files.states(root, {name}, set())
    coverage = manifest["coverage"]
    settled = before[name].changed_ns < settled_before

    def prompt_pins(revisions):
        return {k: v for k, v in revisions.items() if k.startswith("claude-prompts/")}

    def receipt(pins):
        return generation(before[name], json.dumps(pins, sort_keys=True, separators=(",", ":")))

    old = prompt_pins(previous)
    if (settled and coverage["member_pass"] and checkpoint.get("prompt_generation") == receipt(old)
            and session_files.states(root, {name}, set()) == before):
        coverage["prompt_generation"] = checkpoint["prompt_generation"]
        manifest["revisions"].update(old)
        return
    # Hash the shared log in one pass. On changes, stream only the required
    # groups to scratch. Memory depends on the owner count and largest line.
    groups = defaultdict(hashlib.sha256)
    sizes = defaultdict(int)

    def records():
        fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if session_files.FileState.from_stat(os.fstat(fd)) != before[name]:
                raise session_files.Changed("Claude history was replaced")
            for line in source:
                owner = session_tree.claude_prompt_id(line)
                if not owner:
                    raise ValueError("Unassigned Claude prompt")
                yield owner, line
        if session_files.states(root, {name}, set()) != before:
            raise session_files.Changed("Claude history changed during export")

    for owner, line in records():
        groups[owner].update(line)
        sizes[owner] += len(line)
    changed = {}
    for owner, digest in sorted(groups.items()):
        key = f"claude-prompts/{owner}/prompts.jsonl"
        pin = digest.hexdigest()
        manifest["revisions"][key] = pin
        if previous.get(key) == pin:
            continue
        path = output / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=False)
        changed[owner] = path
        manifest["files"].append(dict(path=key, bytes=sizes[owner], sha256=pin))
    if changed:
        session_files.require_space(output, reserve, sum(sizes[o] for o in changed))
        for owner, line in records():
            if owner in changed:
                with changed[owner].open("ab") as dest:
                    dest.write(line)
    if settled:
        coverage["prompt_generation"] = receipt(prompt_pins(manifest["revisions"]))


def inventory(manifest):
    if manifest.get("sqlite_databases"):
        raise ValueError("Session exports cannot include runtime databases")
    rules = session_tree.matchers({}, "native")
    owners = {}
    for name, pin in manifest["revisions"].items():
        path = session_files.relative_path(name)
        if (path.as_posix() != name or any(mac_conversations.secret(p) for p in path.parts)
                or not re.fullmatch("[0-9a-f]{64}", pin) or
                re.search(r"\.(sqlite\d*|db)(-(wal|shm|journal))?$", name, re.I)):
            raise ValueError("Invalid session revision")
        match = session_tree.identify(rules, name, session_tree.UNKNOWN_START)
        if not match:
            raise ValueError("Unmapped session member")
        agent, identity, _, leaf = match
        owner = agent, identity, leaf
        if owner in owners:
            raise ValueError("Overlapping session member names")
        owners[owner] = name
    return owners
