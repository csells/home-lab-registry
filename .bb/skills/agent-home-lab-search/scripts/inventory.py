"""Summarize paths and versions from the manifest without opening sessions."""
from collections import Counter, defaultdict
import json
from pathlib import PurePosixPath
import sys


def inventory():
    files = {}
    with open("manifest.jsonl") as src:
        for line in src:
            row = json.loads(line)
            path, pin = row["path"], row["hash"]
            if path not in files:
                # Manifest order is also the publication order for ties.
                files[path] = dict(current=pin, versions={})
            versions = files[path]["versions"]
            entry = versions.setdefault(pin, dict(bytes=row["bytes"], stamp=row["stamp"], origins=[]))
            if row["origin"] not in entry["origins"]:
                entry["origins"].append(row["origin"])
    for path, info in files.items():
        parts = path.lstrip("/").split("/")
        if len(parts) < 4:
            key = [None, None, path]
        else:
            machine, agent, _, name, *tail = parts
            key = [machine, agent, name if tail else PurePosixPath(name).stem]
        versions = info["versions"]
        stamp = max(v["stamp"] for v in versions.values())
        yield dict(path=path, identity=key, ambiguous=sum(v["stamp"] == stamp for v in versions.values()) > 1,
                   **info)


def main(args):
    providers = defaultdict(Counter)
    identities = set()
    found = False
    for item in inventory():
        provider = item["identity"][1] or "unknown"
        if args.get("provider") and args["provider"] != provider:
            continue
        found = True
        summary = providers[provider]
        summary["paths"] += 1
        summary["versions"] += len(item["versions"])
        summary["ambiguous"] += item["ambiguous"]
        key = tuple(item["identity"])
        if key not in identities:
            summary["identities"] += 1
            identities.add(key)
        if not args["summary"]:
            print(json.dumps(item))
    if not found:
        raise ValueError("No manifest match")
    if args["summary"]:
        print(json.dumps(providers, sort_keys=True))


if __name__ == "__main__":
    try:
        main(json.loads(sys.argv[1]))
    except (OSError, TypeError, ValueError, KeyError) as exc:
        sys.exit(f"Archive analysis failed: {exc}")
