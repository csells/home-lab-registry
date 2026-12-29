#!/usr/bin/env python3
"""Install as review or operator beside its private, same-named JSON file."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile


def route(suffix=".json", ssh=True):
    file = Path(__file__).with_suffix(suffix)
    if file.is_symlink() or file.stat().st_uid != os.getuid() or file.stat().st_mode & 0o077:
        raise ValueError("Use a private, operator-owned route file")
    cfg = json.loads(file.read_bytes())
    if not ssh:
        return None
    return cfg.get("query_user", "archive-writer"), ["ssh", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
            "-oServerAliveInterval=15", "-oConnectTimeout=10", "-oUserKnownHostsFile=" + cfg["known_hosts"],
            "-i", cfg["identity"], "--", cfg["destination"]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest="op", required=True)
    search = ops.add_parser("search")
    search.add_argument("query")
    search.add_argument("--path", default="/")
    for option in ("machine", "model-provider", "model", "effort", "session-id", "parent-thread-id",
                    "child-thread-id", "project-id", "agent-role", "turn-id", "turn-model", "turn-effort"):
        search.add_argument("--" + option)
    search.add_argument("--history", action="store_true", help="Include retained Codex revisions by exact pin")
    search.add_argument("--provider")
    listing = ops.add_parser("list")
    listing.add_argument("path", nargs="?", default="/")
    for cmd in (search, listing):
        cmd.add_argument("--offset", type=int, default=0)
    ops.add_parser("status")
    purge = ops.add_parser("purge", help="pass one removal request from stdin to the archive writer")
    purge.add_argument("--backups", action="store_true", help="to the encrypted backups instead")
    ops.add_parser("removal", help="run the installed case tool").add_argument(
        "command", nargs=argparse.REMAINDER, help="new, show, search, judge, place, review, apply or abandon")
    for name in ("read", "preview"):
        cmd = ops.add_parser(name)
        cmd.add_argument("path")
        cmd.add_argument("pin")
        if name == "preview":
            cmd.add_argument("--chunk", type=int, default=0)
    ops.add_parser("exec").add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.op == "removal":
        # The private route file names the program, its selectors and the other machines.
        cfg = Path(__file__).with_suffix(".removal.json")
        route(".removal.json", ssh=False)
        return subprocess.call([sys.executable, "-B", json.loads(cfg.read_bytes())["program"], "--config", str(cfg),
                                "--operator", str(Path(__file__).resolve()), *args.command])
    if args.op == "purge":
        _, ssh = route(".history.json" if args.backups else ".purge.json")
        return subprocess.call([*ssh, "purge-history" if args.backups else "purge"])
    query_user, ssh = route()
    if args.op == "exec":
        if not args.command:
            parser.error("Provide a command")
        run = """set -eu
umask 077
exec 9</srv/agent-archive/library
flock -s 9
cd /srv/agent-archive/library/current
scratch=$(mktemp -d)
export HOME="$scratch" TMPDIR="$scratch"
trap 'rm -rf -- "$scratch"' EXIT
"$@"
"""
        return subprocess.call(ssh + [shlex.join(["sudo", "-n", "-u", "archive-reader", "--",
                                                  "sh", "-c", run, "review", *args.command])])
    req = dict(vars(args), op="collection-" + args.op, collection="1")
    if args.op == "search":
        req["include_providers"] = True
    if args.op in ("read", "preview"):
        program = ["sudo", "-n", "-u", "archive-reader", "--", "/usr/bin/python3", "-B",
                   "/srv/agent-archive/candidate/local_archive.py", "/srv/agent-archive/library", "serve"]
    else:
        program = ["sudo", "-n", "-u", query_user, "--", "/usr/bin/python3", "-I", "-B",
                   "/opt/agent-conversation-archive/archive_query.py"]
    with tempfile.TemporaryFile() as out:
        subprocess.run(ssh + [shlex.join(program)],
                       input=json.dumps(req).encode(), stdout=out, check=True)
        out.seek(0)
        if args.op == "read":
            if hashlib.file_digest(out, "sha256").hexdigest() != args.pin:
                raise ValueError("Digest mismatch")
            out.seek(0)
            shutil.copyfileobj(out, sys.stdout.buffer)
        else:
            result = json.load(out)
            if "error" in result:
                raise ValueError(result["error"])
            print(json.dumps(result))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Archive operator: {exc}")
