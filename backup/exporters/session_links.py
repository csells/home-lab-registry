#!/usr/bin/env python3
"""Read which agent session started, copied or resumed which from captured files.

Only fields that a provider, BB or the launch recorder wrote count. A session ID
quoted in a conversation is never a link.
"""
import argparse
import itertools
import json
import os
from pathlib import Path
import re
import sys

if __package__:
    from . import session_tree
else:
    import session_tree

# Relations that make one session part of another. A copy stands on its own.
OWNED = {"started-by", "ran-in"}
BB_FIELDS = (("parentThreadId", "started-by", "bb-parent"),
             ("lifecycleOwnerThreadId", "started-by", "bb-lifecycle-owner"),
             ("sourceThreadId", "copied-from", "bb-source"))
IDENTITY = re.compile(r"[A-Za-z0-9_-]{1,180}")
HEADER_RECORDS = 200


def link(child, relation, parent, evidence):
    if len(child) != 2:
        return []
    for _, identity in (child, parent):
        if not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
            return []
    if child == parent:
        return []
    return [dict(child=":".join(child), relation=relation, parent=":".join(parent), evidence=evidence)]


def records(path, limit=None):
    with path.open("rb") as stream:
        for line in itertools.islice(stream, limit):
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if isinstance(row, dict):
                yield row


def journal_links(path):
    """Each launch or resume, from the identifiers the new process inherited."""
    for row in records(path):
        launch = row.get("launch")
        if not isinstance(launch, dict):
            continue
        source = row["hook"].get("source")
        if source == "compact":
            continue
        # Clearing starts a new session in the same process.
        first = source in ("startup", "clear")
        child = tuple(str(launch.get("session")).split(":", 1))
        for origin in launch.get("inherited", ()):
            agent, _, identity = str(origin).partition(":")
            relation = "resumed-by" if not first else "ran-in" if agent == "bb" else "started-by"
            yield from link(child, relation, (agent, identity), "launch-environment")


def native_links(path):
    for row in records(path, HEADER_RECORDS):
        child = session_tree.stream_identity(row)
        if child is None:
            continue
        agent = child[0]
        if agent == "codex" and row["type"] == "session_meta":
            yield from link(child, "started-by", (agent, row["payload"].get("parent_thread_id")), "codex-header")
            yield from link(child, "copied-from", (agent, row["payload"].get("forked_from_id")), "codex-header")
        elif agent == "claude-code" and isinstance(row.get("forkedFrom"), dict):
            yield from link(child, "copied-from", (agent, row["forkedFrom"].get("sessionId")), "claude-header")
        elif agent == "pi" and isinstance(row.get("parentSession"), str):
            found = re.findall(session_tree.UUID, Path(row["parentSession"]).name)
            yield from link(child, "copied-from", (agent, found[-1] if found else None), "pi-header")
        return


def document_links(path, name):
    try:
        data = json.loads(path.read_bytes())
    except (ValueError, UnicodeError, RecursionError):
        return
    if not isinstance(data, dict):
        return
    if name == "metadata.json":
        # Only provider-recorded spawn edges confer ownership. A mention,
        # attached parent or copied thread does not authorize a cascade.
        thread = data.get("thread", {})
        if not isinstance(thread, dict) or not isinstance(data.get("parents"), list):
            return
        for edge in data["parents"]:
            if isinstance(edge, dict) and edge.get("child_thread_id") == thread.get("id"):
                yield from link(("codex", thread.get("id")), "started-by",
                                ("codex", edge.get("parent_thread_id")), "codex-spawn-edge")
    elif name == "thread.json":
        thread = data.get("thread", data)
        if isinstance(thread, dict):
            for field, relation, evidence in BB_FIELDS:
                yield from link(("bb", thread.get("id")), relation, ("bb", thread.get(field)), evidence)
    elif isinstance(session := data.get("session"), dict):
        yield from link(("goose", session.get("id")), "started-by",
                        ("goose", session.get("parent_session_id")), "goose-session")


def links(path, name=None):
    """NAME is the captured name of a file that is stored under another one."""
    name = Path(name or path).name
    if name == "hooks.jsonl":
        return list(journal_links(path))
    if name in ("thread.json", "session.json", "metadata.json"):
        return list(document_links(path, name))
    return list(native_links(path)) if name.endswith(".jsonl") else []


def scan(roots):
    found, unreadable, files = set(), [], 0

    def failed(error):
        unreadable.append(str(error.filename))

    for root in roots:
        for folder, _, names in os.walk(root, onerror=failed):
            for name in names:
                path = Path(folder, name)
                if path.suffix not in (".json", ".jsonl"):
                    continue
                files += 1
                try:
                    if name == "metadata.json" and (path.parent.parent.name != "codex-projection"
                                                    or not re.fullmatch(session_tree.UUID, path.parent.name)):
                        continue
                    found.update(tuple(sorted(row.items())) for row in links(path)
                                 if name != "metadata.json" or row["child"] == "codex:" + path.parent.name)
                except OSError:
                    unreadable.append(str(path))
    rows = sorted((dict(row) for row in found), key=lambda row: sorted(row.items()))
    return dict(files=files, unreadable=sorted(unreadable), links=rows, nearest=nearest(rows))


def parents(rows):
    above = {}
    for row in rows:
        if row["relation"] in OWNED:
            above.setdefault(row["child"], set()).add(row["parent"])
    return above


def reachable(edges, start):
    seen, waiting = set(), [start]
    while waiting:
        for other in edges.get(waiting.pop(), ()):
            if other not in seen:
                seen.add(other)
                waiting.append(other)
    return seen


def nearest(rows):
    """A new process inherits every ancestor's ID. Drop those a closer one explains."""
    above = parents(rows)
    ancestors = {session: reachable(above, session) for session in set().union(*above.values())} if above else {}
    return {child: sorted(p for p in found if not any(p in ancestors[q] for q in found if q != p))
            for child, found in sorted(above.items())}


def below(rows, *sessions, stop=()):
    """Every session that SESSIONS started, at any depth, not looking past STOP."""
    children = {}
    for child, found in parents(rows).items():
        for parent in found - set(stop):
            children.setdefault(parent, set()).add(child)
    return set().union(*(reachable(children, session) for session in sessions)) - set(sessions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="+", help="captured or archived session folders")
    parser.add_argument("--under", metavar="AGENT:ID", help="list only the sessions this one started, at any depth")
    args = parser.parse_args()
    for root in args.root:
        if not root.is_dir():
            parser.error(f"{root} is not a folder")
    report = scan(args.root)
    if args.under:
        # An unreadable file could hide a child, so it stays in the answer.
        report = dict(files=report["files"], unreadable=report["unreadable"],
                      sessions=sorted(below(report["links"], args.under)))
    json.dump(report, sys.stdout, indent=1)
    print()
    return bool(report["unreadable"])


if __name__ == "__main__":
    raise SystemExit(main())
