#!/usr/bin/env python3
"""Serve the dashboard's existing browse API with a remote index and a separate backup reader."""
import json
import re
import subprocess
import sys
from pathlib import Path


def forward(command, request):
    reply = subprocess.run(
        command, input=json.dumps(request).encode() + b"\n", stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=105, check=True,
    )
    return json.loads(reply.stdout)


def read_session(request, routes, dest):
    pin = request.get("pin")
    if not isinstance(pin, str) or not re.fullmatch("[0-9a-f]{64}", pin):
        raise ValueError("An exact transcript digest is required")
    lookup = {key: request[key] for key in ("path", "pin", "collection")}
    if "local_archive" in routes:
        subprocess.run(routes["local_archive"], input=json.dumps(dict(lookup, op="collection-read")).encode(),
                       stdout=dest, stderr=subprocess.DEVNULL, check=True, timeout=105)
        return
    result = forward(routes["index"], dict(lookup, op="collection-preview"))
    location = result.get("resolve", {})
    if location.get("op") != "preview" or location.get("repo") != "agent-conversation-archive":
        raise ValueError("Expected an archive member from the index")
    member = {key: location[key] for key in ("repo", "snapshot", "path")}
    if "prompt" in location:
        member["prompt"] = location["prompt"]
    subprocess.run(routes["files"], input=json.dumps(dict(member, op="read-session-member")).encode() + b"\n",
                   stdout=dest, stderr=subprocess.DEVNULL, check=True, timeout=105)


def browse(request, routes):
    op = request["op"]
    if op in {"read-session-member", "collection-read"}:
        raise ValueError("Internal operation")
    if op not in {"collection-list", "collection-search", "collection-preview"}:
        return forward(routes["files"], request)
    if op == "collection-preview" and "local_archive" in routes:
        return forward(routes["local_archive"], request)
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
        request = json.loads(raw)
        if request.get("op") == "collection-read":
            read_session(request, routes, sys.stdout.buffer)
            sys.exit(0)
        response = browse(request, routes)
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        if isinstance(locals().get("request"), dict) and request.get("op") == "collection-read":
            sys.exit(1)
        response = {"error": "The backup reader is unavailable."}
    print(json.dumps(response, separators=(",", ":")))
