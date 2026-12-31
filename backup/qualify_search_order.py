"""Compare real archive pages with Recoll in an enrolled review, read-only."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from urllib.parse import unquote, urlsplit

from archive_coverage import audit
from archive_index import FOLDED, extra_indexes, indexed, segments
from browse import PAGE


def qualify(work, queries, library=None, *, history=False):
    from recoll import recoll

    database = work / "locations.db"
    config = work / "config"
    paths = defaultdict(list)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        keys = () if (config / "xapiandb" / FOLDED).exists() else segments(db)
        engine = recoll.connect(confdir=str(config), extra_dbs=extra_indexes(config, keys))
        heads = dict(db.execute("SELECT path,hash FROM search_files"))
        members = "SELECT local,path,hash FROM search_files"
        if history:
            members += " UNION ALL SELECT local,path,hash FROM search_versions"
        for local, path, pin in db.execute(members + " ORDER BY path,hash"):
            paths[local].append((path, pin))

    def page(op, folder, query="", offset=0, provider=None):
        req = dict(op=op, path=folder, query=query, offset=offset)
        if op == "collection-search":
            req.update(include_providers=True, provider=provider, history=history)
        # Match the one-request reader. On Recoll 1.43, consuming the last
        # hit can retain Xapian descriptors even after closing the query.
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", __file__, "--page", work], input=json.dumps(req).encode()))

    roots = page("collection-list", "/")["entries"]
    if not roots or roots != sorted(roots, key=lambda r: (r["kind"], r["name"].lower(), r["name"])):
        raise ValueError("Folder order changed")
    checked_multiple = False
    checked_rank = False
    for term in queries:
        query = engine.query()
        if query.execute(term) < 0:
            raise ValueError("Recoll query failed")
        urls = (urlsplit(doc.url) for doc in query)
        locations = dict.fromkeys(unquote(url.path) for url in urls if url.scheme == "file" and not url.netloc)
        expected = [pair for local in locations for pair in paths.get(local, ())]
        if term == "mime:*":
            # Inventory order is independent of Xapian segment layout. Require
            # a physical posting even for rows reachable via metadata filters.
            if not paths.keys() <= locations.keys():
                raise ValueError("Missing physical posting for a published revision")
            expected.sort()
        if library and term == "mime:*":
            report = audit(library, heads)
            if any(count["missing_or_stale"] for count in report.values()):
                raise ValueError("Manifest has missing or stale native streams")
            print("Verified native streams against Recoll:", sum(c["required"] for c in report.values()))
        if not expected:
            raise ValueError("Supply terms matching the published corpus")
        checked_rank |= expected != sorted(expected)
        checked_multiple |= len(expected) > PAGE
        folder = "/".join(expected[0][0].split("/")[:3])
        for scope in ("/", folder):
            matches = [pair for pair in expected if pair[0].startswith(scope.rstrip("/") + "/")]
            counts = Counter(path.split("/")[2] for path, _ in matches)
            for offset in range(0, len(matches) + 1, PAGE):
                result = page("collection-search", scope, term, offset)
                if result.get("providers") != counts:
                    raise ValueError("Provider counts must cover the entire search scope")
                actual = [(entry["path"], entry["pin"]) for entry in result["entries"]]
                if result["total"] != len(matches) or actual != matches[offset:offset + PAGE]:
                    raise ValueError(f"Relevance or coverage mismatch at offset {offset}")
            if page("collection-search", scope, term, len(matches))["entries"]:
                raise ValueError("Unexpected results past the last page")
            for provider in counts:
                subset = [pair for pair in matches if pair[0].split("/")[2] == provider]
                for offset in sorted({*range(0, len(subset), PAGE), PAGE, len(subset)}):
                    result = page("collection-search", scope, term, offset, provider)
                    actual = [(entry["path"], entry["pin"]) for entry in result["entries"]]
                    if (result.get("providers") != counts or result["total"] != len(subset)
                            or actual != subset[offset:offset + PAGE]):
                        raise ValueError("Provider filter changed ordering, totals or paging")
        print("Verified hits, first-page providers:", len(expected),
              dict(Counter(path.split("/")[2] for path, _ in expected[:PAGE])), flush=True)
    if not checked_multiple or not checked_rank:
        raise ValueError("Need a multi-page sample and a non-alphabetical result")


if __name__ == "__main__":
    if sys.argv[1] == "--page":
        work = Path(sys.argv[2])
        print(json.dumps(indexed(json.load(sys.stdin), work / "locations.db", None, work / "config")))
        sys.exit(0)
    cfg = json.loads(Path(sys.argv[1]).read_bytes())
    terms = sys.argv[2:]
    history = terms[:1] == ["--history"]
    qualify(Path(cfg["work"]), terms[1:] if history else terms,
            Path(cfg["library"]) if "library" in cfg else None, history=history)
