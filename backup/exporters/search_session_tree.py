#!/usr/bin/env python3
"""Search a published CASS collection and return paths to the retained source bytes."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from index_session_tree import active_catalog
from session_tree import catalog_files


def source_scope(index, paths):
    """Use CASS's engine-level source filter when the selected paths share a source."""
    with closing(sqlite3.connect((index / "agent_search.db").as_uri() + "?mode=ro", uri=True)) as db:
        matches = db.execute("""
            SELECT source_id, count(*) FROM conversations
             WHERE source_path IN (SELECT value FROM json_each(?)) GROUP BY source_id LIMIT 2
        """, (json.dumps(list(paths)),)).fetchall()
        if len(matches) != 1:
            return None, False
        source, count = matches[0]
        total, = db.execute("SELECT count(*) FROM conversations WHERE source_id = ?", (source,)).fetchone()
    return source, count == total


def scoped_literal_hits(index, paths, query, limit):
    """Find literal messages inside a scope that contains no globally ranked hits."""
    with closing(sqlite3.connect((index / "agent_search.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT c.source_path, c.title, m.idx AS message_index,
                   substr(m.content, max(1, instr(lower(m.content), lower(?)) - 60), 180) AS snippet
              FROM conversations AS c JOIN messages AS m ON m.conversation_id = c.id
             WHERE c.source_path IN (SELECT value FROM json_each(?))
               AND instr(lower(m.content), lower(?)) > 0
             ORDER BY c.id, m.idx LIMIT ?
        """, (query, json.dumps(list(paths)), query, limit))
        return [dict(row) for row in rows]


def search(generation, cass, query, limit, machine, agent, literal=False):
    generation = generation.resolve(strict=True)
    pinned = generation / "collection"
    catalog = json.loads((pinned / "session-catalog.json").read_bytes())
    locations = json.loads((generation / "native-locations.json").read_bytes())
    keys = {key for key in catalog if (not machine or key.split("/")[0] == machine)
            and (not agent or key.split("/")[1] == agent)}
    current = active_catalog(generation)
    layout = catalog if current == pinned else json.loads((current / "session-catalog.json").read_bytes())
    paths = {}
    for key in keys:
        original = catalog_files({key: catalog[key]}, pinned / "agent-sessions")
        if current == pinned:
            paths.update({str(path): str(path) for path in original})
        elif catalog[key].get("single") != layout[key].get("single"):
            # Layout-only admission permits a relocation only for a sole unmodified member.
            (old_path,) = original
            (new_path,) = catalog_files({key: layout[key]}, current / "agent-sessions")
            paths[str(old_path)] = str(new_path)
        else:
            machine_name, agent_name, _ = key.split("/")
            old_day = pinned / "agent-sessions" / machine_name / agent_name / catalog[key]["date"]
            new_day = current / "agent-sessions" / machine_name / agent_name / layout[key]["date"]
            paths.update({str(path): str(new_day / path.relative_to(old_day)) for path in original})
    paths.update({mirror: paths[item["path"]] for mirror, item in locations.items() if item["session"] in keys})
    if not paths:
        return {"hits": []}
    if literal:
        hits = scoped_literal_hits(generation / "index", paths, query, limit)
        for hit in hits:
            hit["archive_path"] = paths[hit["source_path"]]
        return {"query": query, "limit": limit, "count": len(hits), "match_type": "literal", "hits": hits}
    command = [cass, "search", "--data-dir", generation / "index", "--robot", "--mode", "lexical",
               "--limit", str(limit)]
    session_paths = None
    if machine or agent:
        source, whole_source = source_scope(generation / "index", paths)
        if source is not None:
            command.append("--source=" + source)
        if not whole_source:
            if any("\n" in p or "\r" in p for p in paths):
                raise ValueError("CASS cannot scope search to a multiline path")
            command.extend(("--sessions-from", "-"))
            session_paths = ("\n".join(paths) + "\n").encode()
    result = subprocess.run([*command, "--", query], input=session_paths, stdout=subprocess.PIPE,
                            check=True, env={**os.environ, "CASS_AUTO_REFRESH": "0"})
    report = json.loads(result.stdout)
    if not report["hits"] and (machine or agent) and query.strip():
        literal = scoped_literal_hits(generation / "index", paths, query, limit)
        if literal:
            report = {"query": query, "limit": limit, "count": len(literal),
                      "match_type": "scoped_literal", "hits": literal}
    for hit in report["hits"]:
        hit["archive_path"] = paths[hit["source_path"]]
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--published", required=True, type=Path)
    parser.add_argument("--cass", required=True, type=Path)
    parser.add_argument("--machine")
    parser.add_argument("--agent")
    parser.add_argument("--literal", action="store_true", help="Find the exact text in canonical CASS messages")
    parser.add_argument("--limit", default=10, type=int)
    parser.add_argument("query")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    print(json.dumps(search(args.published / "current", args.cass, args.query, args.limit,
                            args.machine, args.agent, args.literal), ensure_ascii=False))
