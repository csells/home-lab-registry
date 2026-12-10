#!/usr/bin/env python3
"""Compare BB provider thread identifiers with a retained session catalog at explicit cutoffs."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile


def compare(db, catalog, machine, providers):
    # Only take identities recorded on events. Message text is unnecessary for this join.
    rows = db.execute("""SELECT DISTINCT t.id, t.provider_id, e.provider_thread_id
        FROM threads t LEFT JOIN events e ON e.thread_id = t.id AND e.provider_thread_id <> ''
        WHERE t.provider_id IN (""" + ",".join("?" for _ in providers) +
        ") ORDER BY t.id, e.provider_thread_id", providers)
    links = []
    counts = Counter()
    for thread, provider, native in rows:
        bb = catalog.get(f"{machine}/bb/{thread}", {})
        match = catalog.get(f"{machine}/{provider}/{native}") if native and "/" not in native else None
        if not native:
            state = "no-provider-id"
        elif not match:
            state = "no-native-catalog-entry"
        elif set(match["members"]) == {"prompt-history.jsonl"} and not match["revisions"]:
            state = "prompt-only-native-entry"
        else:
            state = "native-catalog-entry"
        links.append({"thread": thread, "provider": provider, "provider_thread": native,
                      "native_status": state, "bb_events_sha256": bb.get("members", {}).get("events.json")})
        counts[provider, state] += 1
    return {"machine": machine, "links": links, "threads": len({r["thread"] for r in links}),
            "counts": [{"provider": p, "native_status": s, "links": n}
                       for (p, s), n in sorted(counts.items())]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bb-db", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--machine", required=True)
    parser.add_argument("--provider", required=True, action="append", help="same native agent name in BB and the catalog")
    parser.add_argument("--output", type=Path, required=True, help="private metadata report")
    args = parser.parse_args()
    raw = args.catalog.read_bytes()
    with sqlite3.connect(args.bb_db.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        report = compare(db, json.loads(raw), args.machine, args.provider)
    report["catalog_sha256"] = hashlib.sha256(raw).hexdigest()
    with tempfile.NamedTemporaryFile(mode="w", dir=args.output.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(report, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            tmp.replace(args.output)
        finally:
            tmp.unlink(missing_ok=True)
    print(json.dumps({"threads": report["threads"], "counts": report["counts"]}))


if __name__ == "__main__":
    main()
