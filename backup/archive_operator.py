#!/usr/bin/env python3
"""Install as review beside a private review.json on the operator host."""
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


def route():
    file = Path(__file__).with_name("review.json")
    if file.is_symlink() or file.stat().st_uid != os.getuid() or file.stat().st_mode & 0o077:
        raise ValueError("Use a private, operator-owned route file")
    cfg = json.loads(file.read_bytes())
    return ["ssh", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
            "-oServerAliveInterval=15", "-oConnectTimeout=10", "-oUserKnownHostsFile=" + cfg["known_hosts"],
            "-i", cfg["identity"], "--", cfg["destination"]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest="op", required=True)
    search = ops.add_parser("search")
    search.add_argument("query")
    search.add_argument("--path", default="/")
    listing = ops.add_parser("list")
    listing.add_argument("path", nargs="?", default="/")
    for cmd in (search, listing):
        cmd.add_argument("--offset", type=int, default=0)
    ops.add_parser("status")
    for name in ("read", "preview"):
        cmd = ops.add_parser(name)
        cmd.add_argument("path")
        cmd.add_argument("pin")
        if name == "preview":
            cmd.add_argument("--chunk", type=int, default=0)
    ops.add_parser("exec").add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    ssh = route()
    if args.op == "status":
        return subprocess.call(ssh + ["cd candidate && python3 -B archive_status.py local.json"])
    if args.op == "exec":
        if not args.command:
            parser.error("Provide a command")
        run = """set -eu
umask 077
cd /srv/agent-archive/library/current
scratch=$(mktemp -d)
export HOME="$scratch" TMPDIR="$scratch"
trap 'rm -rf -- "$scratch"' EXIT
"$@"
"""
        return subprocess.call(ssh + [shlex.join(["sudo", "-n", "-u", "archive-reader", "--",
                                                  "sh", "-c", run, "review", *args.command])])
    req = dict(vars(args), op="collection-" + args.op, collection="1")
    with tempfile.TemporaryFile() as out:
        subprocess.run(ssh + ["cd candidate && python3 -B remote_search_reader.py"],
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
            if args.op == "search" and result.get("entries"):
                result = json.loads(subprocess.check_output(
                    ssh + ["cd candidate && python3 -B archive_status.py local.json search"],
                    input=json.dumps(result).encode()))
            print(json.dumps(result))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Archive operator: {exc}")
