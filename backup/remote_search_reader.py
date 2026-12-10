#!/usr/bin/env python3
"""Serve the dashboard's existing browse API with a remote index and a separate backup reader."""
import json
import subprocess
import sys
from pathlib import Path


def forward(command, request):
    reply = subprocess.run(
        command, input=json.dumps(request).encode() + b"\n", stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=105, check=True,
    )
    return json.loads(reply.stdout)


def browse(request, routes):
    op = request["op"]
    if op not in {"collection-list", "collection-search", "collection-preview"}:
        return forward(routes["files"], request)
    result = forward(routes["index"], request)
    if "resolve" in result:
        location = result["resolve"]
        if (op != "collection-preview" or location.get("op") != "preview"
                or location.get("repo") != "agent-conversation-archive"):
            raise ValueError("Unexpected index lookup")
        return forward(routes["files"], location)
    return result


if __name__ == "__main__":
    try:
        raw = sys.stdin.buffer.readline(16385)
        if len(raw) > 16384:
            raise ValueError("Request too large")
        routes = json.loads(Path(__file__).with_name("routes.json").read_bytes())
        response = browse(json.loads(raw), routes)
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        response = {"error": "The backup reader is unavailable."}
    print(json.dumps(response, separators=(",", ":")))
