#!/usr/bin/env python3
"""Search and inspect native archive files from an enrolled operator host."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlencode, urlsplit


def registry_reader():
    if os.environ.get("HOME_LAB_REGISTRY_CLIENT"):
        return Path(os.environ["HOME_LAB_REGISTRY_CLIENT"]).expanduser()
    for base in (".bb", ".agents", ".claude"):
        path = Path.home() / base / "skills/home-lab/scripts/registry.py"
        if path.is_file():
            return path
    raise ValueError("Set HOME_LAB_REGISTRY_CLIENT to the home-lab skill's scripts/registry.py.")


def service(client, name):
    result = subprocess.check_output([sys.executable, client, "get", name])
    return json.loads(result)["spec"]


def dashboard():
    client = registry_reader()
    index = service(client, "agent-session-search")["resources"]["dashboard_search"]
    if (index["environment"], index["index_environment"], index["index_service"]) != (
        "production", "production", "agent-session-search"
    ):
        raise ValueError("The registered route does not identify the production session index.")
    url = urlsplit(index["url"])
    dashboard = service(client, "registry-dashboard")
    origin = f"{url.scheme}://{url.netloc}"
    if url.scheme != "https" or origin != dashboard["endpoints"]["web"].rstrip("/"):
        raise ValueError("The index route and registered dashboard origin disagree.")
    view, _, query = url.fragment.partition("?")
    collections = parse_qs(query).get("collection", [])
    if view != "backups" or len(collections) != 1:
        raise ValueError("The registered archive URL is missing its collection.")
    return url, collections[0], dashboard


def route():
    url, collection, info = dashboard()
    access = info["resources"]["vm_access"]
    identity = Path(access["ssh_key_ref"].split()[0]).expanduser()
    hosts = Path(access["known_hosts_ref"]).expanduser()
    if not (identity.is_file() and hosts.is_file()):
        raise ValueError("Run on the enrolled home-lab operator host with its SSH identity and host pins.")
    ssh = ["ssh", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
           "-oConnectTimeout=10", f"-oUserKnownHostsFile={hosts}", "-i", str(identity), "--",
           f"{access['ssh_user'].split()[0]}@{access['address']}"]
    return url, collection, ssh


def operator(review=None):
    # A production installation is a fixed local path. Registry data may
    # attest its digest, never choose an executable on the operator's Mac.
    if review is not None and not review.strip():
        raise ValueError("Supply the staging record ID.")
    service_spec = service(registry_reader(), "agent-session-search")
    resources = service_spec["resources"]
    if "local_archive" in resources and not review:
        route = resources["local_archive"]
        if (service_spec["lifecycle"] != "active" or route["protocol"] != 1
                or route["dashboard_local"] is not True):
            raise ValueError("The production archive installation is incomplete.")
        command = Path.home() / ".config/home-lab/agent-archive/operator"
        if (command.resolve(strict=True) != command or not command.is_file()
                or command.stat().st_uid != os.getuid() or command.stat().st_mode & 0o022
                or hashlib.sha256(command.read_bytes()).hexdigest() != route["operator_sha256"]):
            raise ValueError("Untrusted production archive operator.")
        return command, None
    data = subprocess.check_output([sys.executable, registry_reader(), "list",
                                    "--capability", "agent-session-archive-staging"])
    active = [row["spec"]["resources"] for row in json.loads(data)["services"]
              if (not review or row["id"] == review) and row["spec"]["lifecycle"] == "active"
              and row["spec"]["resources"].get("review_protocol") == 1
              and datetime.fromisoformat(row["spec"]["resources"]["lease_expiry"]) > datetime.now(timezone.utc)]
    if len(active) != 1:
        raise ValueError("Expected one live local archive review. Check the staging lease and registry.")
    config = active[0]
    command = Path(config["review_command"]).resolve(strict=True)
    if (not command.is_relative_to(Path.home() / ".bb/thread-storage") or command.name != "review"
            or command.stat().st_uid != os.getuid() or command.stat().st_mode & 0o022
            or hashlib.sha256(command.read_bytes()).hexdigest() != config["review_command_sha256"]):
        raise ValueError("Untrusted local review command. Check the registered operator installation.")
    return command, config["lease_expiry"]


def linked(result, offset, url=None, collection=None):
    if "error" in result or not isinstance(result.get("entries"), list):
        raise ValueError("The archive reader did not return search results.")
    hits = []
    for entry in result["entries"]:
        path, pin = entry["path"], entry["pin"]
        if not re.fullmatch("[a-f0-9]{64}", pin):
            raise ValueError("Search returned an unpinned result.")
        link = None
        if url and entry.get("dashboard", True):
            query = urlencode(dict(collection=collection, path=path, pin=pin, file="1"))
            link = url._replace(fragment="backups?" + query).geturl()
        hit = {"file": entry["file"]} if "file" in entry else {}
        hit.update(path=path, pin=pin, bytes=entry.get("bytes"), url=link)
        for field in ("turn_id", "turn_offset", "turn_model", "turn_effort", "session", "matches", "locations", "mirror_evidence"):
            if field in entry:
                hit[field] = entry[field]
        hits.append(hit)
    reply = dict(total=result["total"], offset=offset)
    if "providers" in result:
        reply["providers"] = result["providers"]
    if "provider" in result:
        reply["provider"] = result["provider"]
    for key in ("limitations", "conversations"):
        if key in result:
            reply[key] = result[key]
    return dict(reply, entries=hits)


def search_page(result, args):
    # Trim one server page without changing query totals or provider counts.
    result["entries"] = result["entries"][:args.limit]
    end = args.offset + len(result["entries"])
    result["next_offset"] = end if result["entries"] and end < result["total"] else None
    dates = result.get("limitations", {}).get("before_date_filter")
    if not result["total"] and dates and dates["matching_revisions"]:
        missing = dates["undated_revisions"]
        outside = dates["matching_revisions"] - missing
        result["hint"] = (f"Of {dates['matching_revisions']} matching file revisions, "
                          f"{missing} lack a start date and {outside} fall outside the requested dates. "
                          "Remove the start-date filters to inspect them.")
    elif args.provider and not result["total"]:
        result["hint"] = "No matches for that exact provider. Check providers and inventory --summary."
    elif not result["total"] and '"' in args.query:
        result["hint"] = ("JSON escapes can change word boundaries. Try a shorter fragment, "
                          "then check the literal in native files with exec rg -ilF.")
    return result


SESSION_FILTERS = ("machine", "started-from", "started-through", "model-provider", "model", "effort", "session-id", "parent-thread-id",
                    "child-thread-id", "project-id", "working-dir", "agent-role", "turn-id", "turn-model", "turn-effort",
                   "application", "lifecycle-owner-thread-id", "owned-thread-id", "source-thread-id", "fork-thread-id")


def local(args):
    command, expiry = operator(getattr(args, "review", None))
    if args.op == "removal":
        if bool(args.review) != bool(expiry):
            raise ValueError("Name the registered review service explicitly to use a staging archive.")
        # The installed case tool holds the rules. This client only finds it.
        return subprocess.call([str(command), "removal", *args.command])
    call = [str(command), *sys.argv[1:]]
    if getattr(args, "review", None):
        call = [str(command), args.op]
        if args.op == "list":
            call.extend([args.path, "--offset", str(args.offset)])
        if args.op in ("preview", "read"):
            call.extend([args.path, args.pin])
            if args.op == "preview":
                call.extend(["--chunk", str(args.chunk)])
    if args.op == "search":
        call = [str(command), "search", "--path", args.path, "--offset", str(args.offset)]
        if args.provider is not None:
            call.extend(["--provider", args.provider])
        if args.conversations:
            call.append("--conversations")
        if args.history:
            call.append("--history")
        for option in SESSION_FILTERS:
            value = getattr(args, option.replace("-", "_"))
            if value is not None:
                call.append("--" + option + "=" + value)
        call.extend(["--", args.query])
    if args.op == "inventory":
        script = Path(__file__).with_name("inventory.py").read_text()
        os.execv(command, [str(command), "exec", "python3", "-I", "-c", script, json.dumps(vars(args))])
    if args.op in ("read", "exec", "list", "preview"):
        # Preserve stdin for scripts, binary stdout, and tool exit codes (including rg 1).
        os.execv(command, call)
    payload = None
    if args.op == "cite":
        resolver = Path(__file__).with_name("citations.py").read_text()
        call = [str(command), "exec", "python3", "-I", "-c", resolver]
        if not args.stdin:
            payload = json.dumps(dict(path=args.path, pin=args.pin)).encode()
    reply = subprocess.run(call, input=payload, stdout=subprocess.PIPE)
    if reply.returncode:
        sys.exit(f"Local archive {args.op} failed (exit {reply.returncode}). No fallback was attempted.")
    result = json.loads(reply.stdout)
    if args.op == "search" and args.provider is not None:
        if (result.get("provider") != args.provider or "providers" not in result
                or result["providers"].get(args.provider, 0) != result["total"]):
            raise ValueError("The local reader did not confirm the provider filter.")
    if args.op == "status" and expiry is None:
        observed = result["last_observed"]
        if "review_only" in observed:
            observed["local"] = observed.pop("review_only")
    if args.op in ("search", "cite"):
        if expiry is None:
            # The dashboard now serves this same library, including local-only pins.
            for hit in result["entries"]:
                hit["dashboard"] = True
        try:
            url, collection, _ = dashboard() if expiry is None else (None, None, None)
        except (ValueError, KeyError, OSError, subprocess.SubprocessError):
            print("Dashboard citation metadata unavailable. Use the path and pin.", file=sys.stderr)
            url = collection = None
        result = linked(result, getattr(args, "offset", 0), url, collection)
        if args.op == "search":
            result = search_page(result, args)
    print(json.dumps(dict(result, archive="local-review" if expiry else "local-production",
                          lease_expiry=expiry)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--production", action="store_true",
                        help="Use the authenticated dashboard for search or read")
    ops = parser.add_subparsers(dest="op", required=True)
    search = ops.add_parser("search", help="Search all retained machines and agents by default")
    search.add_argument("query")
    search.add_argument("--path", default="/")
    for option in SESSION_FILTERS:
        search.add_argument("--" + option)
    search.add_argument("--conversations", action="store_true", help="Return one hit per conversation with its verified mirrors")
    search.add_argument("--history", action="store_true", help="Include retained session revisions by exact pin")
    search.add_argument("--provider", help="Restrict local matches to one provider across machines")
    search.add_argument("--offset", type=int, default=0)
    search.add_argument("--limit", type=int, help="Show at most this many hits from one page")
    read = ops.add_parser("read", help="Write the complete verified session to stdout")
    read.add_argument("path")
    read.add_argument("pin")
    status = ops.add_parser("status", help="Local archive size, latest observation times and review expiry")
    removal = ops.add_parser("removal", help="Investigate and permanently remove one session with everything it left")
    removal.add_argument("--review", metavar="RECORD", help="Use the named staging service in the registry")
    removal.add_argument("command", nargs=argparse.REMAINDER, help="new, show, search, judge, place, review, apply or abandon")
    inventory = ops.add_parser("inventory", help="Emit all paths, provisional identities and version pins")
    inventory.add_argument("--summary", action="store_true")
    inventory.add_argument("--provider", help="Restrict inventory to one provider folder")
    listing = ops.add_parser("list", help="Browse a local archive folder")
    listing.add_argument("path", nargs="?", default="/")
    listing.add_argument("--offset", type=int, default=0)
    preview = ops.add_parser("preview")
    preview.add_argument("path")
    preview.add_argument("pin")
    preview.add_argument("--chunk", type=int, default=0)
    cite = ops.add_parser("cite", help="Resolve one path and pin, or JSON lines with --stdin")
    cite.add_argument("--stdin", action="store_true")
    cite.add_argument("path", nargs="?")
    cite.add_argument("pin", nargs="?")
    shell = ops.add_parser("exec", help="Run a command as the archive reader in the current generation")
    shell.add_argument("command", nargs=argparse.REMAINDER)
    for cmd in (search, status, listing, preview, read):
        cmd.add_argument("--review", metavar="RECORD", help="Query the named disposable review archive")
    args = parser.parse_args()
    if args.production and getattr(args, "review", None):
        parser.error("Choose one archive environment.")
    if args.op == "search" and args.limit is not None and args.limit < 1:
        parser.error("Use a positive search limit.")
    if args.op == "cite":
        if args.stdin and (args.path or args.pin):
            parser.error("Use --stdin alone for a citation batch.")
        if not args.stdin and not (args.path and args.pin):
            parser.error("Expected both path and pin, or --stdin.")
    if not args.production:
        return local(args)
    if args.op == "search" and (args.history or args.conversations or any(getattr(args, k.replace("-", "_")) is not None for k in SESSION_FILTERS)):
        parser.error("Use the local archive for session filters.")
    if args.op == "search" and args.provider is not None:
        parser.error("Use --path through the dashboard or omit --production for --provider.")
    if args.op not in ("search", "read"):
        parser.error("Production supports search and read only.")
    if not args.path.startswith("/"):
        parser.error("Archive paths must begin with /.")
    if args.op == "search":
        if not args.query.strip() or args.offset < 0:
            parser.error("Provide a nonempty query and a nonnegative offset.")
        fields = dict(op="collection-search", path=args.path, query=args.query, offset=args.offset)
    else:
        if not re.fullmatch("[a-f0-9]{64}", args.pin):
            parser.error("Use the exact SHA-256 pin from the search result.")
        fields = dict(path=args.path, pin=args.pin)
    url, collection, ssh = route()
    fields["collection"] = collection
    # The credential stays on the dashboard host. Only the fixed client program travels over SSH.
    helper = Path(__file__).with_name("dashboard_request.py").read_text()
    command = shlex.join(["python3", "-I", "-c", helper, args.op, f"{url.scheme}://{url.netloc}"])
    with tempfile.TemporaryFile() as reply:
        subprocess.run([*ssh, command], input=json.dumps(fields).encode(), stdout=reply,
                       timeout=180, check=True)
        reply.seek(0)
        if args.op == "read":
            digest = hashlib.sha256()
            for block in iter(lambda: reply.read(1024 * 1024), b""):
                digest.update(block)
            if digest.hexdigest() != args.pin:
                raise ValueError("The returned session failed SHA-256 verification.")
            reply.seek(0)
            shutil.copyfileobj(reply, sys.stdout.buffer)
            return
        result = json.load(reply)
    print(json.dumps(search_page(linked(result, args.offset, url, collection), args)))


if __name__ == "__main__":
    try:
        main()
    except subprocess.SubprocessError:
        sys.exit("Archive request failed. Check registry access, the enrolled SSH route and reader availability. No fallback was attempted.")
    except (ValueError, KeyError, OSError) as error:
        sys.exit(f"Archive client: {error}")
