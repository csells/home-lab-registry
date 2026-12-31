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


def watch_status(summary):
    """Only return the clocks and opaque warning marks needed by the watcher."""
    return {"fleet": {k: summary[k] for k in ("state", "started", "finished", "reachable_fresh", "cohort",
                                               "hourly_evidence", "failed_sources", "collecting",
                                               "collecting_count") if k in summary}}


def query(work, request, *, fleet_config=None):
    op = request["op"]
    if op == "collection-status":
        result = status(work)
        if fleet_config:
            from archive_operator import fleet_status
            try:
                result["fleet"] = fleet_status(Path(fleet_config), work=work)
            except (ValueError, TypeError, KeyError, OSError):
                result["fleet"] = dict(state="unavailable", ready=False, reachable_fresh=False)
        return result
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
        config = Path("/etc/agent-conversation-archive/query.json")
        settings = json.loads(config.read_bytes())
        work = Path(settings["work"])
        if sys.argv[1:] == ["--watch"]:
            from archive_operator import fleet_status
            print(json.dumps(watch_status(fleet_status(Path(settings["fleet_config"]), work=work))))
        else:
            raw = sys.stdin.buffer.readline(16385)
            if len(raw) > 16384 or len(sys.argv) != 1:
                raise ValueError("Invalid query")
            print(json.dumps(query(work, json.loads(raw), fleet_config=settings.get("fleet_config"))))
    except Exception:
        # Do not disclose private paths, configuration or backend diagnostics.
        os.write(error, b"Archive query failed.\n")
        sys.exit(1)
