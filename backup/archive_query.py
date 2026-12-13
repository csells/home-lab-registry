"""Fixed read-only entry point for operator metadata and index queries.

Install with its imports in a root-owned directory. Run in isolated Python
mode with no arguments and a single JSON request on stdin.
"""
import json
import os
from pathlib import Path
import sys

if __name__ == "__main__":
    os.chdir("/")
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from archive_index import indexed
from archive_status import mark_dashboard, status


def query(work, request):
    op = request["op"]
    if op == "collection-status":
        return status(work)
    if op not in ("collection-list", "collection-search"):
        raise ValueError("Unsupported archive query")
    result = indexed(request, work / "locations.db", None, work / "config")
    if op == "collection-search" and request.get("include_providers"):
        mark_dashboard(work, result)
    return result


if __name__ == "__main__":
    os.umask(0o077)
    error = os.dup(2)
    try:
        # The native search library writes paths directly to descriptor 2.
        # Keep a separate channel for the operator's generic error message.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 2)
        raw = sys.stdin.buffer.readline(16385)
        if len(raw) > 16384 or len(sys.argv) != 1:
            raise ValueError("Invalid query")
        config = Path("/etc/agent-conversation-archive/query.json")
        work = Path(json.loads(config.read_bytes())["work"])
        print(json.dumps(query(work, json.loads(raw))))
    except Exception:
        # Do not disclose private paths, configuration or backend diagnostics.
        os.write(error, b"Archive query failed.\n")
        sys.exit(1)
