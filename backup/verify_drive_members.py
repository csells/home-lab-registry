"""Privately rehash bounded members from an operator-verified inventory.

The controller accepts only operator-supplied pins. Keep the input and
result on private pipes. Never expose this as a general request handler.
"""
from collections import defaultdict
import json
from pathlib import Path, PurePosixPath
import sys

from drive_inventory import pin, require, unique


def select(archive, daily, history):
    """Only projected prompts and declared attachments outside daily file matches."""
    from recovery_provenance import provenance
    daily, history = list(daily), list(history)
    provenance(archive, daily, history)
    captures = {r["snapshot"]: r for r in map(json.loads, daily) if r["kind"] == "daily"}
    older = {r["snapshot"]: r for r in map(json.loads, history) if "membership" in r}
    known = set().union(*(r["files"] for r in captures.values()))
    requests = defaultdict(dict)
    for digest, size, sid, role, _, key, source in archive["references"]:
        if digest in known or not key:
            continue
        if role == "aggregate" and sid in captures:
            capture = captures[sid]
            require(capture["members"][key] == source)
            item = [source, capture["files"][source], role]
        elif role == "attachment" and sid in older:
            require(older[sid]["membership"][key] == [digest, size])
            item = [digest, size, role]
        else:
            continue
        require(requests[sid].setdefault(key, item) == item)
    require(requests)
    return requests


def verify_members(repo, requests, policy):
    """Hash selected small inputs in controller memory. Never export shared histories."""
    import io
    from browse import complete, prompt_id, restic
    from exporters import purge_filter
    from exporters.session_tree import claude_prompt_id

    initial = policy.read_bytes()
    tokens = set(map(pin, json.loads(initial)))
    require(tokens)
    for sid, targets in requests.items():
        names = {}
        with restic(repo, "ls", "--json", pin(sid)) as proc:
            for line in proc.stdout:
                row = json.loads(line, object_pairs_hook=unique)
                if row.get("type") == "file":
                    key = hashlib.sha256(row["path"].encode()).hexdigest()
                    if key in targets:
                        require(key not in names and row["size"] == targets[key][1])
                        names[key] = row["path"]
            complete(proc)
        require(names.keys() == targets.keys())
        for key, path in names.items():
            digest, size, role = targets[key]
            require(role in {"aggregate", "attachment"} and 0 < size <= 4 << 20)
            require(purge_filter.source_token(pin(digest)) not in tokens and
                    purge_filter.observation_token(path, digest) not in tokens and
                    not purge_filter.mentions_in(io.BytesIO(path.encode()), tokens))
            require(policy.read_bytes() == initial)
            with restic(repo, "dump", sid, "--", path) as proc:
                raw = proc.stdout.read(size + 1)
                require(len(raw) == size and hashlib.sha256(raw).hexdigest() == digest)
                complete(proc)
            projected = {}
            if role == "aggregate":
                require(PurePosixPath(path).name == "history.jsonl")
                parts, withheld = defaultdict(bytearray), set()
                for line in io.BytesIO(raw):
                    identity = claude_prompt_id(line)
                    if not identity:
                        withheld.add(prompt_id(line))
                    elif purge_filter.session_token("claude-code", identity) not in tokens:
                        parts[identity].extend(line)
                for identity, blob in parts.items():
                    if identity in withheld or purge_filter.mentions_in(io.BytesIO(blob), tokens):
                        continue
                    checksum = hashlib.sha256(blob).hexdigest()
                    if purge_filter.source_token(checksum) not in tokens:
                        projected[checksum] = len(blob)
            else:
                require(not purge_filter.mentions_in(io.BytesIO(raw), tokens))
            require(policy.read_bytes() == initial)
            yield dict(snapshot=sid, key=key, digest=digest, size=size, role=role, projected=projected)
    require(policy.read_bytes() == initial)


def check(archive, requests, stream):
    """Join each readback to the exact snapshot, member and expected output."""
    read, done = {}, False
    for line in stream:
        require(not done)
        row = json.loads(line, object_pairs_hook=unique)
        if row == {"complete": True}:
            done = True
            continue
        sid, key = pin(row["snapshot"]), pin(row["key"])
        require((sid, key) not in read)
        require(requests[sid][key] == [pin(row["digest"]), row["size"], row["role"]])
        read[sid, key] = row
    require(done and len(read) == sum(map(len, requests.values())))
    confirmed, matched = defaultdict(set), set()
    for digest, size, sid, role, _, key, source in archive["references"]:
        row = read.get((sid, key))
        if not row:
            continue
        require(row["role"] == role and row["digest"] == (source or digest))
        if role == "aggregate":
            require(row["projected"].get(digest) == size)
        else:
            require(role == "attachment" and row["size"] == size)
        confirmed[role].add(digest)
        matched.add((sid, key))
    require(matched and matched == read.keys())
    return dict(inputs=len(read), outputs={k: len(v) for k, v in confirmed.items()}, restore_verified=False)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "select":
            require(not sys.stdout.isatty())
            reader, daily, history = map(Path, sys.argv[2:])
            with daily.open("rb") as captures, history.open("rb") as older:
                print(json.dumps(select(json.loads(reader.read_bytes(), object_pairs_hook=unique), captures, older)))
        elif sys.argv[1] == "controller":
            from archive_index import REPO
            from browse import CONFIG
            require(not sys.stdout.isatty())
            repo, = [r for r in json.loads(CONFIG.read_bytes())["repos"] if r["id"] == REPO]
            require(repo["uri"].startswith("rclone:"))
            for row in verify_members(repo, json.load(sys.stdin, object_pairs_hook=unique), Path(sys.argv[2])):
                print(json.dumps(row), flush=True)
            print(json.dumps(dict(complete=True)))
        else:
            require(sys.argv[1] == "check")
            reader, requests = (json.loads(Path(p).read_bytes(), object_pairs_hook=unique) for p in sys.argv[2:])
            print(json.dumps(check(reader, requests, sys.stdin)))
    except Exception as exc:
        sys.exit("Readback incomplete (" + type(exc).__name__ + ")")
