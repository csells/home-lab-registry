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


def route(suffix=".json"):
    file = Path(__file__).with_suffix(suffix)
    if file.is_symlink() or file.stat().st_uid != os.getuid() or file.stat().st_mode & 0o077:
        raise ValueError("Use a private, operator-owned route file")
    cfg = json.loads(file.read_bytes())
    return cfg.get("query_user", "archive-writer"), ["ssh", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
            "-oServerAliveInterval=15", "-oConnectTimeout=10", "-oUserKnownHostsFile=" + cfg["known_hosts"],
            "-i", cfg["identity"], "--", cfg["destination"]]


def source_purge(cfg, thread, scope, apply):
    """Look at, or erase from, the provider files on this machine."""
    call = [sys.executable, "-B", cfg["program"], thread, "--rules", cfg["rules"]]
    if apply:
        call += ["--apply", apply]
    return json.loads(subprocess.check_output(call, input=json.dumps(scope).encode()))


def ledger(result, sources, cfg):
    """Name every store that held the thread. Anything not proven erased counts as left."""
    here = cfg.get("sources", {}).get("machine")
    library = "erased" if result["state"] in ("purged", "already_purged") else result["state"]
    history = {"purged": "erased", "retained": "present"}.get(result["encrypted_history"], result["encrypted_history"])
    stores = [dict(store="session library and search index", state=library),
              dict(store="encrypted backups", state=history, **({"blocked": result["blocked"]} if result.get("blocked") else {})),
              dict(store="pinned source catalog", state="blocked" if result["catalog_names_thread"] else "absent")]
    for machine in sorted({here, *result["scope"]["machines"]} - {None}):
        if machine != here or not sources:
            stores.append(dict(store=machine + " provider files", state="unchecked"))
            continue
        stores.append(dict(store=machine + " provider files", state=sources["state"], digest=sources["digest"],
                           erase=sources["erase"], blocked=sources["blocked"]))
        stores.append(dict(store="BB thread", state={"deleted": "erased"}.get(sources["bb_thread"], sources["bb_thread"])))
    stores += [dict(store=row["store"], state="unchecked", reason=row["reason"]) for row in cfg.get("other_copies", [])]
    return dict(complete=all(row["state"] in ("erased", "absent") for row in stores), stores=stores)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest="op", required=True)
    search = ops.add_parser("search")
    search.add_argument("query")
    search.add_argument("--path", default="/")
    search.add_argument("--provider")
    listing = ops.add_parser("list")
    listing.add_argument("path", nargs="?", default="/")
    for cmd in (search, listing):
        cmd.add_argument("--offset", type=int, default=0)
    ops.add_parser("status")
    purge = ops.add_parser("purge", help="Preview or apply a thread purge with a separate writer identity")
    purge.add_argument("thread")
    purge.add_argument("--apply")
    purge.add_argument("--backups", action="store_true")
    purge.add_argument("--sources", metavar="DIGEST", help="also erase the reviewed provider files on this machine")
    for name in ("read", "preview"):
        cmd = ops.add_parser(name)
        cmd.add_argument("path")
        cmd.add_argument("pin")
        if name == "preview":
            cmd.add_argument("--chunk", type=int, default=0)
    ops.add_parser("exec").add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    query_user, ssh = route(".purge.json" if args.op == "purge" else ".json")
    if args.op == "purge":
        cfg = json.loads(Path(__file__).with_suffix(".purge.json").read_bytes())
        if args.sources and not args.apply:
            parser.error("Erase the library first, with --apply")
        request = json.dumps(dict(thread=args.thread, apply=args.apply, scope=True)).encode()
        result = json.loads(subprocess.check_output([*ssh, "purge"], input=request))
        if args.backups and args.apply:
            _, controller = route(".history.json")
            history = subprocess.check_output([*controller, "purge-history"], input=request)
            result.update(json.loads(history))
        sources = "sources" in cfg and source_purge(cfg["sources"], args.thread, result["scope"], args.sources)
        result.update(ledger(result, sources, cfg))
        del result["scope"], result["catalog_names_thread"]
        result.pop("blocked", None)
        print(json.dumps(result))
        return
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
