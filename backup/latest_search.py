"""Keep Recoll postings for the newest retained transcript members."""
import hashlib
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from archive_index import HEX, search_paths
from prompt_history import VIRTUAL

TEXT_SUFFIXES = {".json", ".jsonl", ".ndjson", ".md", ".txt", ".log", ".yaml", ".yml"}


def supplemental_member(agent, identity, physical):
    """Return the named adjunct to a native transcript, independent of its layout."""
    parts = Path(physical).parts
    if agent == "codex" and len(parts) >= 3 and parts[-3:-1] == ("codex-projection", identity):
        if parts[-1] in {"projection.jsonl", "transcript.md"}:
            return parts[-1]
    if agent == "claude-code" and identity in parts:
        start = parts.index(identity) + 1
        if parts[start:start + 1] in (("tool-results",), ("workflows",), ("subagents",)):
            return "/".join(parts[start:])
    return None


def select_latest(rows):
    """Identify a session independently of its start-date folder or singleton layout."""
    heads = {}
    layouts = {}
    bb_exports = {}
    local_folders = set()
    for row in rows:
        path, physical, stamp, snapshot = (row[k] for k in ("path", "member", "stamp", "snapshot"))
        prompt_projection = physical.startswith(VIRTUAL)
        parts = path.lstrip("/").split("/")
        if len(parts) < 4:
            session, leaf, single = (path,), path, True
        else:
            machine, agent, _, name, *tail = parts
            single = not tail
            identity = Path(name).stem if single else name
            session = (machine, agent, identity)
            if not single and "local_capture" in row.keys() and row["local_capture"]:
                local_folders.add(session)
            if tail[:1] == ["bb-checkpoints"]:
                continue
            if tail[:1] == ["versions"]:
                # A cumulative snapshot carries its old files alongside current/.
                # A raw receipt can instead be the only observation of this member:
                # its display path was classified using a newer reference catalog.
                if "agent-sessions" in Path(physical).parts or len(tail) < 3:
                    continue
                tail = ["current", *tail[2:]]
            leaf = "/".join(tail[1:] if tail[:1] == ["current"] else tail)
            if HEX.fullmatch(Path(leaf).stem) and Path(leaf).suffix == ".jsonl":
                continue  # retention hook's content-addressed prior stream
            if single or prompt_projection or (agent in {"pi", "codex", "claude-code"} and (
                    leaf in {"latest.jsonl", "session.jsonl", "rollout.jsonl"}
                    or leaf.startswith("streams/") and leaf.endswith(".jsonl"))):
                leaf = "@primary"
        physical_parts = Path(physical).parts
        supplement = supplemental_member(session[1], session[2], physical) if len(session) == 3 else None
        if supplement:
            leaf = supplement
        source_rank = 0 if prompt_projection else 1
        if len(session) == 3 and session[1] == "bb" and session[2] in physical_parts:
            slot = physical_parts.index(session[2])
            source = physical_parts[slot-1]
            if source.startswith("bb-upgrade-") or source == "bb-separate-history":
                source_rank = 0
        revision = (source_rank, stamp, snapshot)
        # Folder promotion replaces an earlier flat representation of the same ID.
        layout = (revision, not single)
        if not supplement:
            layouts[session] = max(layout, layouts.get(session, layout))
        if len(session) == 3 and session[1] == "bb" and not single:
            # A BB thread export is complete. Drop outputs omitted by a later export.
            bb_exports[session] = max(revision, bb_exports.get(session, revision))
        key = (session, leaf)
        rank = (revision, not single, physical, path)
        if key not in heads or rank > heads[key][0]:
            heads[key] = rank, single, supplement, row
    for (session, _), (rank, single, supplement, row) in heads.items():
        newest_uses_folder = layouts.get(session, (None, not single))[1]
        if not supplement and newest_uses_folder != (not single):
            # A local incremental export may have added only a sibling
            # to an imported singleton. A newer primary wins via heads.
            if session not in local_folders or session[1] == "bb":
                continue
        if rank[0] < bb_exports.get(session, rank[0]):
            continue
        if row["bytes"] and Path(row["path"]).suffix.lower() in TEXT_SUFFIXES:
            yield row


def search_members(rows):
    """Index native session streams. Retain every member in the file catalog."""
    primary = set()
    fallback = {}
    for row in select_latest(rows):
        parts = row["path"].lstrip("/").split("/")
        if len(parts) < 4:
            yield row
            continue
        machine, provider, _, name, *tail = parts
        if provider.endswith("-view"):
            continue  # Standalone renderings of other providers.
        identity = name if tail else Path(name).stem
        session = machine, provider, identity
        if tail[:1] == ["current"]:
            tail = tail[1:]
        elif tail[:1] == ["versions"]:
            tail = tail[2:]
        leaf = "/".join(tail)
        if leaf in ("transcript.md", "projection.jsonl", "prompt-history.jsonl"):
            # A partial capture can be the only surviving record of a session.
            priority = {"projection.jsonl": 3, "transcript.md": 2, "prompt-history.jsonl": 1}
            if session not in fallback or priority[leaf] > fallback[session][0]:
                fallback[session] = priority[leaf], row
            continue
        if tail:
            if provider == "goose":
                main = leaf == identity + ".jsonl"
            elif provider in {"claude-code", "codex", "pi"}:
                # Native child-agent transcripts are conversations too.
                main = leaf.endswith(".jsonl") and (
                    len(tail) == 1 or tail[0] in ("streams", "subagents")
                ) and leaf != "hooks.jsonl"
            else:
                main = leaf == {
                    "bb": "events.json",
                    "gas-city": "raw.json",
                    "t3-code": "messages.jsonl",
                    "worker-recorder": "records.jsonl",
                }.get(provider, "messages.jsonl")
            if not main:
                continue
        primary.add(session)
        yield row
    for session, (_, row) in fallback.items():
        if session not in primary:
            yield row


def path_list(paths):
    return "".join(path + "\n" for path in sorted(set(paths))).encode()


def recoll_files(confdir):
    if not (confdir / "xapiandb").exists():
        return set()
    return {path for path, in search_paths(confdir, "mime:*")}


def edit_index(confdir, flags, paths):
    if paths:
        subprocess.run(["recollindex", "-c", str(confdir), *flags], input=path_list(paths),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)


def observations(db):
    return db.execute("""SELECT f.*,p.stamp, EXISTS(
        SELECT 1 FROM attestations a WHERE a.snapshot=f.snapshot AND a.proof='local'
        ) AS local_capture FROM files f JOIN publications p USING(snapshot)""")


def publish_latest(database, confdir, mount):
    """Stage missing postings, switch the visible heads together, then prune obsolete postings.

    Each retry inventories Recoll itself, including abandoned work from a previous process.
    The receipt importer serializes writers with its file lock.
    """
    with closing(sqlite3.connect(database, timeout=60)) as db:
        db.row_factory = sqlite3.Row
        rows = list(observations(db))
        existing = recoll_files(confdir)
        by_hash = {}
        for row in rows:
            if row["local"] in existing:
                by_hash[row["hash"]] = row["local"]
        selected, added = [], set()
        for row in search_members(rows):
            checksum = row["hash"]
            if checksum not in by_hash:
                source = mount / row["snapshot"] / row["member"].lstrip("/")
                if source.resolve(strict=True) != source or not source.is_file():
                    raise ValueError("Latest immutable archive member unavailable")
                with source.open("rb") as inp:
                    if hashlib.file_digest(inp, "sha256").hexdigest() != checksum:
                        raise ValueError("Latest archive file differs from its receipt")
                by_hash[checksum] = str(source)
                added.add(str(source))
            selected.append((row["path"], checksum, row["bytes"], by_hash[checksum]))
        if not selected and existing:
            raise ValueError("Refusing to empty a populated session index")
        wanted = {r[3] for r in selected}
        edit_index(confdir, ["-i", "-f"], added)
        actual = recoll_files(confdir)
        if wanted - actual:
            raise ValueError("Recoll skipped a latest text member")
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS search_files(path TEXT PRIMARY KEY,hash TEXT NOT NULL,bytes INTEGER NOT NULL,local TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS search_by_location ON search_files(local)")
            db.execute("DELETE FROM search_files")
            db.executemany("INSERT INTO search_files VALUES(?,?,?,?)", selected)
            db.executemany("UPDATE files SET local=? WHERE hash=? AND local<>?",
                           [(loc, h, loc) for h, loc in by_hash.items() if loc in added])
        edit_index(confdir, ["-e"], actual - wanted)
        if recoll_files(confdir) != wanted:
            raise ValueError("Physical Recoll inventory differs from the latest text members")
        return {"members": len(selected), "indexed_locations": len(wanted), "purged_locations": len(actual - wanted)}
