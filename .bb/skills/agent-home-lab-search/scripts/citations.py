"""Resolve a batch of path/pin pairs in one read-only archive generation."""
import json
import sys


def resolve():
    pairs = []
    for line in sys.stdin:
        if not line.strip():
            continue
        entry = json.loads(line)
        pairs.append((entry["path"], entry["pin"]))
    if not pairs:
        raise ValueError("Expected JSON lines with path and pin fields.")
    wanted = set(pairs)
    found = {}
    with open("manifest.jsonl") as manifest:
        for line in manifest:
            row = json.loads(line)
            key = row["path"], row["hash"]
            if key in wanted:
                hit = found.setdefault(key, dict(path=key[0], pin=key[1], bytes=row["bytes"], dashboard=False))
                if row["origin"] == "restic":
                    hit["dashboard"] = True
    if len(found) != len(wanted):
        missing = [str(n) for n, pair in enumerate(pairs, 1) if pair not in found]
        raise ValueError("Unknown path and pin at input positions " + ", ".join(missing))
    return dict(total=len(pairs), entries=[found[key] for key in pairs])


if __name__ == "__main__":
    try:
        print(json.dumps(resolve()))
    except (ValueError, TypeError, KeyError, OSError) as error:
        sys.exit(f"Archive citations: {error}")
