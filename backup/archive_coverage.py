"""Compare the published manifest with the searchable set without invoking the selector."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys


def audit(library, indexed):
    counts = defaultdict(Counter)
    # A path can be observed in several receipts. The publisher orders newest first.
    seen = set()
    versions = set()
    with (library / "current/manifest.jsonl").open() as src:
        for line in src:
            row = json.loads(line)
            path = row["path"]
            parts = path.split("/")
            if len(parts) < 5:
                continue
            provider = parts[2]
            data = counts[provider]
            version = path, row["hash"]
            if version not in versions:
                versions.add(version)
                data["distinct_versions"] += 1
            if path in seen:
                continue
            seen.add(path)
            data["paths"] += 1
            if path in indexed:
                data["indexed"] += 1
            if len(parts) > 5 and parts[5] in {"versions", "bb-checkpoints"}:
                data["historical_paths"] += 1
            if len(parts) < 7 or parts[5] != "current" or not row["bytes"]:
                continue
            # These exact layouts must be discoverable independently. No assumptions
            # about other providers' aliases, renderings or fallback priority.
            leaf = "/".join(parts[6:])
            if not ((parts[6] == "streams" and leaf.endswith(".jsonl")
                     and provider in {"codex", "claude-code", "pi"})
                    or (provider == "spork" and leaf == "session.json")
                    or (provider == "vscode-chat" and leaf in {"session.json", "session.jsonl"})
                    or (provider in {"pi-worker", "copilot"} and leaf == "events.jsonl")):
                continue
            data["required"] += 1
            if indexed.get(path) != row["hash"]:
                data["missing_or_stale"] += 1
    return dict(counts)


def coverage(work, library):
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        return audit(library, dict(db.execute("SELECT path,hash FROM search_files")))


if __name__ == "__main__":
    config = json.loads(Path(sys.argv[1]).read_bytes())
    report = coverage(Path(config["work"]), Path(config["library"]))
    print(json.dumps(report, sort_keys=True))
    sys.exit(any(c["missing_or_stale"] for c in report.values()))
