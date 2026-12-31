"""Private, bounded recovery drill for verified daily session exports.

Pipe the controller output directly to the isolated receiver. Never log it.
No reader, source workstation, stored index or application database is used.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile

from drive_inventory import manifests, pin, repository_reader, require, timestamp, unique, verified_captures


LIMIT = 4 << 20
FORMATS = {"bb": {"events.json"}, "codex": {"projection.jsonl", "rollout.jsonl"},
           "claude-code": {"session.jsonl"}, "goose": {"session.jsonl"}}


def select(manifest, kind, base, tokens):
    from exporters import purge_filter, session_tree
    require(kind in ("native", "bb"))
    rules = session_tree.matchers({}, kind)
    for item in manifest["files"]:
        name, digest, size = item["path"], pin(item["sha256"]), item["bytes"]
        require(type(size) is int and size >= 0)
        if not 1024 <= size <= LIMIT or Path(name).is_absolute() or ".." in Path(name).parts:
            continue
        identified = session_tree.identify(rules, name, session_tree.UNKNOWN_START)
        if not identified:
            continue
        provider, identity, _, leaf = identified
        if provider == "goose":
            if leaf != identity + ".jsonl":
                continue
            leaf = "session.jsonl"
        if leaf not in FORMATS.get(provider, ()):
            continue
        member = str(base / name)
        if (purge_filter.source_token(digest) not in tokens
                and purge_filter.classify(tokens, kind, name, member, digest) == purge_filter.OTHER):
            yield provider, (size, member, digest, Path(leaf).suffix)


def send(policy, output, capture_time=None):
    """Verify the full chain from the encrypted marker before releasing any bytes."""
    from exporters import purge_filter
    require(not output.isatty())
    initial = policy.read_bytes()
    policy_rows = json.loads(initial)
    require(isinstance(policy_rows, list))
    tokens = {pin(t) for t in policy_rows}
    repo, listing, dump = repository_reader()
    snapshots = listing()
    if capture_time:
        # Select an exact, unique historical payload. Still require the
        # encrypted verification marker and the complete digest chain.
        payload, = [s for s in snapshots if timestamp(s["time"]) == timestamp(capture_time)]
        tag = "archive-capture:" + pin(payload["id"])
        snapshots = [payload] + [s for s in snapshots if tag in (s.get("tags") or ())]
    record, daily = next((r, d) for r, d in verified_captures(snapshots, dump, repo) if d is not None)
    require(not record["catalog"])
    sid = record["snapshot"]
    choices = {}
    for base, kind, manifest in manifests(sid, *daily, dump):
        for family, candidate in select(manifest, kind, base, tokens):
            choices.setdefault(family, []).append(candidate)
        del manifest
    files = []
    for family, candidates in sorted(choices.items()):
        for size, member, digest, suffix in sorted(candidates)[:3]:
            require(policy.read_bytes() == initial)
            raw = dump(sid, member, size)
            require(len(raw) == size and hashlib.sha256(raw).hexdigest() == digest)
            require(b"\0" not in raw and raw.lstrip().startswith((b"{", b"[")))
            if purge_filter.mentions_in(io.BytesIO(raw), tokens):
                continue
            files.append((dict(provider=family, size=size, digest=digest, suffix=suffix), raw))
            break
    families = {f["provider"] for f, _ in files}
    require("bb" in families and len(families) >= 2 and policy.read_bytes() == initial)
    output.write(json.dumps(dict(stamp=record["stamp"], files=[f for f, _ in files])).encode() + b"\n")
    for _, raw in files:
        output.write(raw)
    require(policy.read_bytes() == initial)
    output.write(b"complete\n")


def receive(stream, folder):
    header = json.loads(stream.readline(8192), object_pairs_hook=unique)
    timestamp(header["stamp"])
    require(2 <= len(header["files"]) <= len(FORMATS))
    restored = {}
    for f in header["files"]:
        family, size, digest = f["provider"], f["size"], pin(f["digest"])
        require(family in FORMATS and family not in restored and type(size) is int and 1024 <= size <= LIMIT)
        require(f["suffix"] in {Path(name).suffix for name in FORMATS[family]})
        data = stream.read(size)
        require(len(data) == size and hashlib.sha256(data).hexdigest() == digest)
        path = folder / (digest + f["suffix"])
        with path.open("xb") as target:
            target.write(data)
        restored[family] = path
    require("bb" in restored and stream.read(10) == b"complete\n")
    return header["stamp"], restored


def verify(stream, scratch):
    import archive_index
    import latest_search
    import searchable_text

    require(os.geteuid() != 0 and not stream.isatty())
    require(subprocess.check_output(["stat", "-f", "-c", "%T", scratch]).strip() == b"tmpfs")
    require(len(Path("/proc/swaps").read_text().splitlines()) == 1)
    require({name for _, name in socket.if_nameindex()} == {"lo"})
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        base = Path(temp).resolve()
        os.environ.update(HOME=temp, TMPDIR=temp, XDG_CACHE_HOME=temp, XDG_CONFIG_HOME=temp)
        files = base / "files"
        files.mkdir()
        stamp, restored = receive(stream, files)
        conf = base / "config"
        shutil.copytree(Path(__file__).resolve().parent / "recoll", conf)
        searchable_text.configure(conf, (conf / "recoll.conf").read_bytes().replace(
            b"${ARCHIVE_SNAPSHOT_MOUNT}", bytes(files)))
        paths = set(map(str, restored.values()))
        latest_search.edit_index(conf, ["-i", "-f"], paths)
        require(latest_search.recoll_files(conf) == paths)

        def hits(term):
            return {p for p, in archive_index.search_paths(conf, term)}

        require(hits(searchable_text.COMPLETE) == paths)
        require(not hits("archiveabsent" + os.urandom(12).hex()))
        for path in restored.values():
            require(hashlib.sha256(path.read_bytes()).hexdigest() == path.stem)
            terms = re.findall(rb"(?<![\w])[a-zA-Z]{6,18}(?![\w])", path.read_bytes()[:65536])
            # Query terms travel only over the search child's stdin.
            words = list(dict.fromkeys(t.decode().lower() for t in terms))
            require(any(str(path) in hits(word) for word in words[:10]))
        return dict(daily=stamp, providers=sorted(restored), rehashed=len(paths), searchable=len(paths),
                    negative_control=True, bytes=sum(p.stat().st_size for p in restored.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--policy", type=Path, help="Controller only. Stream to a private isolated receiver.")
    mode.add_argument("--scratch", type=Path, help="Receiver only. Use unswapped memory storage.")
    parser.add_argument("--capture-time", help="Exact daily payload timestamp from the private Drive inventory.")
    args = parser.parse_args()
    try:
        if args.policy:
            send(args.policy, sys.stdout.buffer, args.capture_time)
        else:
            require(args.capture_time is None)
            print(json.dumps(verify(sys.stdin.buffer, args.scratch)))
    except Exception as exc:
        sys.exit("Drive sample not qualified (" + type(exc).__name__ + ")")
