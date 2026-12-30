"""Restricted SSH command and socket worker for a private search review."""
import json
import os
from pathlib import Path
import resource
import sys


def main():
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "session-query":
        raise ValueError("Read-only session query required")
    # A large library opens several Xapian tables per retained segment.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 4096:
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(4096, hard), hard))
    root = Path(__file__).resolve().parents[1]
    if sys.argv[1:] not in ([], ["--unified"], ["--independent"], ["--hourly"]):
        raise ValueError("Invalid worker mode")
    worker = len(sys.argv) > 1
    target = sys.argv[1][2:] if worker else (root / "review-target").read_text().strip()
    fleet_config = None
    if target == "hourly" and worker:
        settings = json.loads(Path("/etc/agent-conversation-archive/query.json").read_bytes())
        fleet_config = settings["fleet_config"]
        work, library = Path(settings["work"]), Path(settings["library"])
    elif target == "sample":
        work, library = root / "sample2", root / "sample2/library"
    elif target in ("unified", "independent"):
        if not worker:
            # Only the socket worker can read the live index. Never change the
            # permissions (and cached ctime) of individual verified objects.
            socket = "session-review" if target == "unified" else "session-independent"
            os.execv("/usr/bin/socat", ["socat", "-t", "180", "STDIO",
                                        f"UNIX-CONNECT:/run/{socket}.sock"])
        archive = root / ("unified" if target == "unified" else "standalone/archive")
        work, library = archive / "work", archive / "library"
    elif target == "replacement":
        work, library = root / "replacement", root / "seed"
    else:
        raise ValueError("Review unavailable")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from archive_query import query
    from local_archive import serve

    data = sys.stdin.buffer.readline(16385)
    if len(data) > 16384:
        raise ValueError("Request too large")
    request = json.loads(data)
    if request["op"] in ("collection-read", "collection-preview"):
        serve(library, request, sys.stdout.buffer)
    else:
        result = query(work, request, fleet_config=fleet_config)
        if worker and request["op"] == "collection-status":
            result["review_target"] = target
        print(json.dumps(result))


if __name__ == "__main__":
    os.umask(0o077)
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 2)
    try:
        main()
    except Exception:
        sys.exit(1)
