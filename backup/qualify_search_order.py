"""Compare real archive pages with Recoll in an enrolled review, read-only."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import unquote, urlsplit

from archive_index import indexed
from browse import PAGE


def qualify(work, queries):
    from recoll import recoll

    database = work / "locations.db"
    config = work / "config"
    engine = recoll.connect(confdir=str(config))
    paths = defaultdict(list)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        for local, path, pin in db.execute("SELECT local,path,hash FROM search_files ORDER BY path"):
            paths[local].append((path, pin))

    def page(op, folder, query="", offset=0):
        req = dict(op=op, path=folder, query=query, offset=offset)
        return indexed(req, database, None, config)

    roots = page("collection-list", "/")["entries"]
    if not roots or roots != sorted(roots, key=lambda r: (r["kind"], r["name"].lower(), r["name"])):
        raise ValueError("Folder order changed")
    checked_multiple = False
    checked_rank = False
    for term in queries:
        query = engine.query()
        if query.execute(term) < 0:
            raise ValueError("Recoll query failed")
        locations = dict.fromkeys(unquote(urlsplit(doc.url).path) for doc in query)
        expected = [pair for local in locations for pair in paths[local]]
        if not expected:
            raise ValueError("Supply terms matching the published corpus")
        checked_rank |= expected != sorted(expected)
        checked_multiple |= len(expected) > PAGE
        folder = "/".join(expected[0][0].split("/")[:3])
        for scope in ("/", folder):
            matches = [pair for pair in expected if pair[0].startswith(scope.rstrip("/") + "/")]
            for offset in range(0, len(matches) + 1, PAGE):
                result = page("collection-search", scope, term, offset)
                actual = [(entry["path"], entry["pin"]) for entry in result["entries"]]
                if result["total"] != len(matches) or actual != matches[offset:offset + PAGE]:
                    raise ValueError(f"Relevance or coverage mismatch at offset {offset}")
            if page("collection-search", scope, term, len(matches))["entries"]:
                raise ValueError("Unexpected results past the last page")
        print("Verified hits, first-page providers:", len(expected),
              dict(Counter(path.split("/")[2] for path, _ in expected[:PAGE])), flush=True)
    if not checked_multiple or not checked_rank:
        raise ValueError("Need a multi-page sample and a non-alphabetical result")


if __name__ == "__main__":
    cfg = json.loads(Path(sys.argv[1]).read_bytes())
    qualify(Path(cfg["work"]), sys.argv[2:])
