"""Independent qualification oracle for a quiescent, private Codex source."""
import base64
from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys


def store(home, stem):
    candidates = list((home / ".codex").glob(stem + "_[0-9]*.sqlite"))
    if len(candidates) != 1 or candidates[0].resolve() != candidates[0]:
        raise ValueError("Need one pinned store per role")
    db = sqlite3.connect(candidates[0].as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("BEGIN")
    return closing(db)


def value(v):
    return {"base64": base64.b64encode(v).decode()} if isinstance(v, bytes) else v


def source_metadata(home):
    expected = defaultdict(dict)
    with store(home, "state") as db:
        for row in db.execute("SELECT * FROM threads"):
            expected[row["id"]]["thread"] = {k: row[k] for k in (
                "id", "title", "name", "cwd", "project_id", "created_at", "updated_at", "archived",
                "archived_at", "model_provider", "model", "reasoning_effort", "agent_role",
                "attached_thread_parent_id")}
        for row in db.execute("SELECT * FROM thread_spawn_edges ORDER BY parent_thread_id"):
            expected[row["child_thread_id"]].setdefault("parents", []).append(
                {k: row[k] for k in ("child_thread_id", "parent_thread_id", "status")})
        for row in db.execute("SELECT * FROM thread_attachments ORDER BY id"):
            expected[row["thread_id"]].setdefault("attachments", []).append(
                {k: value(row[k]) for k in ("thread_id", "id", "attachment_type", "identity_key", "created_at", "payload")})
    with store(home, "goals") as db:
        for row in db.execute("SELECT * FROM thread_goals ORDER BY goal_id"):
            expected[row["thread_id"]].setdefault("goals", []).append(
                {k: row[k] for k in ("thread_id", "goal_id", "objective", "status", "created_at_ms", "updated_at_ms")})
    return expected


def compare(home, paths):
    """Read native stores independently of the production selectors and manifest."""
    from exporters.session_links import links
    home = home.resolve(strict=True)
    expected = set()
    edges = set()
    actual = set()

    def member(identity, leaf):
        key = f"codex-projection/{identity}/{leaf}"
        expected.add(key)
        return paths[key]

    records = source_metadata(home)
    for identity, record in records.items():
        path = member(identity, "metadata.json")
        if json.loads(path.read_bytes()) != record:
            raise ValueError("Source metadata mismatch")
        edges.update((identity, row["parent_thread_id"]) for row in record.get("parents", ()))
        actual.update((r["child"].split(":")[1], r["parent"].split(":")[1]) for r in links(path))
    if actual != edges:
        raise ValueError("Source lineage mismatch")

    for filename, field, leaf in (("session_index.jsonl", "id", "session-index.jsonl"),
                                  ("history.jsonl", "session_id", "prompts.jsonl")):
        source = home / ".codex" / filename
        if source.exists():
            groups = defaultdict(hashlib.sha256)
            with source.open("rb") as stream:
                for line in stream:
                    groups[json.loads(line)[field]].update(line)
            for identity, digest in groups.items():
                with member(identity, leaf).open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").digest() != digest.digest():
                        raise ValueError("Source history mismatch")

    spans = set()
    for directory in ("sessions", "archived_sessions"):
        for source in (home / ".codex" / directory).rglob("rollout-*.jsonl"):
            name = source.relative_to(home).as_posix()
            token = hashlib.sha256(name.encode()).hexdigest()
            identity = source.stem[-36:]
            prefix = f"codex-projection/{identity}/streams/{token}-"
            members = sorted(k for k in paths if k.startswith(prefix))
            if not members:
                raise ValueError("Missing native rollout")
            with source.open("rb") as native:
                for key in members:
                    spans.add(key)
                    start = native.tell()
                    with paths[key].open("rb") as captured:
                        while block := captured.read(1024 * 1024):
                            if block != native.read(len(block)):
                                raise ValueError("Native rollout content mismatch")
                    if key != f"{prefix}{start:016x}-{native.tell():016x}.jsonl":
                        raise ValueError("Native rollout span mismatch")
                if native.read(1):
                    raise ValueError("Incomplete native rollout")
    if spans != {k for k in paths if "/streams/" in k}:
        raise ValueError("Extra native rollout")
    tables = {"thread_history_projection_state": "thread_id", "thread_turns": "rollout_ordinal,turn_id",
              "thread_items": "rollout_ordinal,turn_id,item_id", "thread_realtime_items": "rollout_ordinal,item_id"}
    with store(home, "thread_history") as db:
        identities = {r[0] for table in tables for r in db.execute(f"SELECT DISTINCT thread_id FROM {table}")}
        for identity in identities:
            member(identity, "transcript.md")
            with member(identity, "projection.jsonl").open("rb") as stream:
                for table, order in tables.items():
                    for row in db.execute(f"SELECT * FROM {table} WHERE thread_id=? ORDER BY {order}", (identity,)):
                        if json.loads(stream.readline()) != {"table": table, "row": {k: value(row[k]) for k in row.keys()}}:
                            raise ValueError("Source projection mismatch")
                if stream.read(1):
                    raise ValueError("Unassigned history rows")
    if expected != {k for k in paths if k.startswith("codex-projection/") and "/streams/" not in k}:
        raise ValueError("Source inventory mismatch")
    return dict(threads=len(records), histories=len(identities), edges=len(edges), spans=len(spans))


def page(work, request):
    # Exercise the same one-request lifetime as the deployed reader.
    # Recoll can keep Xapian descriptors open even after closing a query.
    program = Path(__file__).with_name("qualify_search_order.py")
    return json.loads(subprocess.check_output([sys.executable, "-B", program, "--page", work],
                                              input=json.dumps(request).encode(), stderr=subprocess.DEVNULL))


def verify_index(home, work, machine, *, examples=10):
    """Compare field and relationship postings with native rows, then use the public query path."""
    import re
    from archive_index import session_key

    records = source_metadata(home.resolve(strict=True))
    prefix = machine + "/codex/"
    expected = set()
    for key, record in records.items():
        for field in ("model", "model_provider", "reasoning_effort", "agent_role", "project_id"):
            v = record.get("thread", {}).get(field)
            if v is not None:
                expected.add((prefix + key, field, str(v)))
        for row in record.get("parents", ()):
            parent = row["parent_thread_id"]
            expected.add((prefix + key, "parent_thread_id", parent))
            expected.add((prefix + parent, "child_thread_id", key))
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        if set(db.execute("SELECT owner,field,value FROM session_fields")) != expected:
            raise ValueError("Search metadata or family graph differs from native records")
        samples = list(db.execute("""SELECT path,local FROM search_files
            WHERE path LIKE '%/current/projection.jsonl' AND bytes BETWEEN 10000 AND 100000
            ORDER BY path"""))

    def search(folder, text, **filters):
        req = dict(op="collection-search", path=folder, query=text, **filters)
        return {row["path"] for row in page(work, req)["entries"]}

    tested = 0
    for path, local in samples:
        owner = session_key(path)
        thread = records.get(owner.split("/")[-1], {}).get("thread", {})
        if not all(thread.get(field) for field in ("model_provider", "model", "reasoning_effort")):
            continue
        folder = path.rsplit("/", 1)[0]
        metadata = folder + "/metadata.json"
        transcript = Path(local).read_text()
        a = next((word for word in re.findall(r"\b[A-Za-z]{5,35}\b",
                  thread["model_provider"] + " " + thread["cwd"]) if word.lower() not in transcript.lower()), None)
        if not a:
            continue
        # Choose words from user or assistant text, never JSON field names.
        messages = []
        for event in map(json.loads, transcript.split("\n")[:-1]):
            row = event["row"]
            if event["table"] == "thread_items" and row["item_type"] in ("userMessage", "agentMessage"):
                item = json.loads(row["item_json"])
                if row["item_type"] == "agentMessage":
                    messages.append(item["text"])
                else:
                    messages.extend(p["text"] for p in item["content"] if p.get("type") == "text")
        terms = re.findall(r"\b[A-Za-z]{5,35}\b", " ".join(messages))
        b = next((w for w in terms if w.lower() not in json.dumps(records[thread["id"]]).lower()), None)
        if not b:
            continue
        left, right = search(folder, a), search(folder, b)
        if metadata not in left or path not in right or left & right:
            continue
        for text in (a + " " + b, a + " AND " + b):
            if not {path, metadata} <= search(folder, text):
                raise ValueError("Session conjunction failed")
        filters = dict(machine=machine, model=thread["model"], effort=thread["reasoning_effort"],
                       model_provider=thread["model_provider"], session_id=thread["id"])
        if path not in search(folder, b, **filters):
            raise ValueError("Session filter dropped a matching transcript")
        if any(search(folder, b, **{key: "!no-match!"}) for key in filters):
            raise ValueError("Session filter silently ignored")
        tested += 1
        if tested == examples:
            break
    if tested < examples:
        raise ValueError("Insufficient independently verifiable split-file matches")
    return dict(fields=len(expected), conjunctions=tested)
