"""Keep Recoll postings for the newest retained transcript members."""
import hashlib
import itertools
import json
import os
import re
import resource
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

from archive_index import FOLDED, HEX, extra_indexes, index_lock, search_paths, segments, session_key, published_locations
from prompt_history import VIRTUAL, location
import searchable_text
import turn_index
from exporters.session_tree import primary_stream

TEXT_SUFFIXES = {".json", ".jsonl", ".ndjson", ".md", ".txt", ".log", ".yaml", ".yml"}
# Folders where agents save full output or received files beside the session.
COMPANIONS = {"outputs", "tool-results", "attachments"}


def searchable(row):
    """Companions often have no extension. The text filter skips binary content."""
    suffix = Path(row["path"]).suffix.lower()
    return row["bytes"] and (suffix in TEXT_SUFFIXES or not suffix and companion(row)
                             or "plain_text" in row.keys() and row["plain_text"])


def classify_extras(db, rows, objects):
    """Check unfamiliar export formats once per immutable pin, including extensionless sidecars."""
    db.execute("CREATE TABLE IF NOT EXISTS session_media(hash TEXT PRIMARY KEY, plain_text INTEGER NOT NULL)")
    db.execute("""CREATE TRIGGER IF NOT EXISTS retire_media AFTER DELETE ON files BEGIN
        DELETE FROM session_media WHERE hash=OLD.hash AND NOT EXISTS(SELECT 1 FROM files WHERE hash=OLD.hash);
        END""")
    known = dict(db.execute("SELECT hash,plain_text FROM session_media"))
    for i, row in enumerate(rows):
        if not exported(row) or searchable(row) or not row["bytes"]:
            continue
        pin = row["hash"]
        if pin not in known:
            file = objects / pin
            if not HEX.fullmatch(pin) or file.resolve(strict=True) != file or not file.is_file():
                raise ValueError("Unexpected session object")
            import codecs
            decoder = codecs.getincrementaldecoder("utf8")()
            plain = True
            try:
                with file.open("rb") as stream:
                    while chunk := stream.read(65536):
                        if b"\0" in chunk or chunk.startswith(b"%PDF-"):
                            plain = False
                            break
                        decoder.decode(chunk)
                    decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                plain = False
            known[pin] = plain
            db.execute("INSERT INTO session_media VALUES(?,?)", (pin, plain))
        if known[pin]:
            rows[i] = dict(row, plain_text=True)


def companion(row):
    return not COMPANIONS.isdisjoint(Path(row["path"]).parts[5:-1])


def supplemental_member(agent, identity, physical):
    """Return the named adjunct to a native transcript, independent of its layout."""
    parts = Path(physical).parts
    if agent == "codex" and len(parts) >= 3 and parts[-3:-1] == ("codex-projection", identity):
        if parts[-1] in {"projection.jsonl", "transcript.md", "metadata.json", "prompts.jsonl", "session-index.jsonl"}:
            return parts[-1]
    if agent == "claude-code" and HEX.fullmatch(identity.partition(".")[0]) and "." in identity:
        identity = identity.partition(".")[2]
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
            # Preserve the exporter's provenance key for independently recorded
            # streams. Only alternate names for the same main file compete.
            if prompt_projection:
                leaf = "@prompt"
            elif single or (agent in {"pi", "codex", "claude-code"} and
                    leaf in {"latest.jsonl", "session.jsonl", "rollout.jsonl"}):
                leaf = "@primary"
        physical_parts = Path(physical).parts
        supplement = supplemental_member(session[1], session[2], physical) if len(session) == 3 else None
        # Imported Claude subagents retain a flat logical filename. Their
        # original directory is absent from the seed's internal member name.
        # Give both layouts the same session slot before ranking revisions.
        if (len(session) == 3 and session[1] == "claude-code" and not single
                and re.fullmatch(r"agent-[\w-]+\.jsonl", leaf)):
            supplement = "subagents/" + leaf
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
        if (len(session) == 3 and session[1] == "bb" and not single
                and not ("sparse_bb" in row.keys() and row["sparse_bb"])):
            # A BB thread export is complete. Drop outputs omitted by a later export.
            bb_exports[session] = max(revision, bb_exports.get(session, revision))
        key = (session, leaf)
        rank = (revision, not single, physical, path)
        if key not in heads or rank > heads[key][0]:
            heads[key] = rank, single, supplement, row
    streams = {session for (session, leaf), (_, _, _, row) in heads.items()
               if (leaf == "@primary" or leaf.startswith("streams/")) and row["bytes"]
               and Path(row["path"]).suffix.lower() in TEXT_SUFFIXES}
    for (session, leaf), (rank, single, supplement, row) in heads.items():
        if session in streams and leaf == "@prompt":
            continue
        newest_uses_folder = layouts.get(session, (None, not single))[1]
        if not supplement and leaf != "@prompt" and not leaf.startswith("streams/") and newest_uses_folder != (not single):
            # A local incremental export may have added only a sibling
            # to an imported singleton. A newer primary wins via heads.
            if session not in local_folders or session[1] == "bb":
                continue
        if rank[0] < bb_exports.get(session, rank[0]):
            continue
        if searchable(row) or ("/codex-projection/" in row["member"] and turn_index.RANGE.fullmatch(row["path"])):
            yield row


def exported(row):
    return "session_export" in row.keys() and row["session_export"]


def search_members(rows):
    """Index native session streams and the full output saved beside them."""
    primary = set()
    fallback = {}
    # Each changed range replaces the previous suffix starting at its
    # offset. Walk receipts newest first, retaining the verified prefix.
    spans = {}
    for row in select_latest(rows):
        if "/codex-projection/" in row["member"] and (match := turn_index.RANGE.fullmatch(row["path"])):
            key, start, end = match.groups()
            spans.setdefault(key, []).append((row["stamp"], row["snapshot"], int(start, 16), int(end, 16), row))
            continue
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
        if exported(row) and (provider, leaf) in {
                ("goose", "session.json"), ("bb", "thread.json"), ("claude-code", "precompact.json")}:
            yield row
            continue
        if exported(row) and leaf.startswith(("tool-results/", "outputs/", "attachments/", "workflows/", "subagents/")):
            yield row
            continue
        if provider == "codex" and (leaf in {"metadata.json", "prompts.jsonl", "session-index.jsonl"}
                                     or leaf == "projection.jsonl" and "codex-projection/" in row["member"]):
            if leaf == "projection.jsonl":
                primary.add(session)
            # A title or prompt alone cannot replace a transcript.
            yield row
            continue
        if leaf in ("transcript.md", "projection.jsonl", "prompt-history.jsonl"):
            # A partial capture can be the only surviving record of a session.
            priority = {"projection.jsonl": 3, "transcript.md": 2, "prompt-history.jsonl": 1}
            if session not in fallback or priority[leaf] > fallback[session][0]:
                fallback[session] = priority[leaf], row
            continue
        if tail and not primary_stream(provider, identity, leaf):
            if companion(row):
                yield row
            continue
        primary.add(session)
        yield row
    for ranges in spans.values():
        limit = None
        retained = []
        for _, _, start, end, row in sorted(ranges, key=lambda item: item[:4], reverse=True):
            if limit is None or end <= limit:
                if end - start != row["bytes"]:
                    raise ValueError("Rollout range size differs from its pin")
                if end > start:
                    retained.append(row)
                limit = start
        yield from reversed(retained)
    for session, (_, row) in fallback.items():
        if session not in primary:
            yield row


def path_list(paths):
    return "".join(path + "\n" for path in sorted(set(paths))).encode()


def recoll_files(confdir, keys=()):
    if not (confdir / "xapiandb").exists():
        return set()
    return {path for path, in search_paths(confdir, "mime:*", keys)}


def physical_locations(confdir, keys=()):
    """Verify the session indexes without ranking every document and loading its terms.

    Only use this for a publisher's local file inventory. Unsupported record
    layouts fall back to Recoll. Real I/O and database failures propagate.
    """
    try:
        import xapian
    except ImportError:
        return recoll_files(confdir, keys)
    base = confdir / "xapiandb"
    if not base.exists() or (base / FOLDED).exists():
        return recoll_files(confdir, keys)
    keys = tuple(keys)
    directories = [str(base), *extra_indexes(confdir, keys)]
    locations = set()
    try:
        for directory in directories:
            with closing(xapian.Database(directory)) as index:
                count = 0
                for posting in index.postlist(b""):
                    data = index.get_document(posting.docid).get_data()
                    url, = (line[4:] for line in data.split(b"\n") if line.startswith(b"url="))
                    parsed = urlsplit(url.decode("utf-8"))
                    if (parsed.scheme != "file" or parsed.netloc or not parsed.path.startswith("/")
                            or parsed.query or parsed.fragment):
                        raise ValueError("Unsupported document URL")
                    locations.add(unquote(parsed.path, errors="strict"))
                    count += 1
                if count != index.get_doccount():
                    raise RuntimeError("Incomplete physical search inventory")
    except ValueError:
        return recoll_files(confdir, keys)
    return locations


def edit_index(confdir, flags, paths):
    if not paths:
        return {"seconds": 0, "output_blocks": 0}
    return measured(["recollindex", "-c", str(confdir), *flags], path_list(paths))


def measured(command, data=b""):
    start = time.monotonic()
    blocks = resource.getrusage(resource.RUSAGE_CHILDREN).ru_oublock
    subprocess.run(command, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    return {"seconds": round(time.monotonic() - start, 3),
            "output_blocks": resource.getrusage(resource.RUSAGE_CHILDREN).ru_oublock - blocks}


def observations(db):
    return db.execute("""SELECT f.*,p.stamp, EXISTS(
        SELECT 1 FROM attestations a WHERE a.snapshot=f.snapshot AND a.proof='local'
        ) AS local_capture, EXISTS(
        SELECT 1 FROM attestations a WHERE a.snapshot=f.snapshot AND substr(a.proof,1,9) IN ('sessions:', 'bb-delta:')
        AND substr(f.member,1,length(a.proof)-9)=substr(a.proof,10)
        ) AS session_export, EXISTS(
        SELECT 1 FROM attestations a WHERE a.snapshot=f.snapshot AND substr(a.proof,1,9)='bb-delta:'
        AND substr(f.member,1,length(a.proof)-9)=substr(a.proof,10)
        ) AS sparse_bb FROM files f JOIN publications p USING(snapshot)""")


def index_input(mount, row, objects, *, fresh=None):
    source = mount / row["snapshot"] / row["member"].lstrip("/")
    pin = row["hash"]
    # A restore retains prompt objects and their raw aggregates, but not
    # generated projection scratch. Missing local originals must still fail.
    suffix = Path(row["path"]).suffix.lower()
    if "plain_text" in row.keys() and row["plain_text"]:
        suffix = ".txt"
    if objects is not None and (fresh or not suffix or not source.exists() and (
            not row["local_capture"] or exported(row) or location(row["member"]))):
        if not HEX.fullmatch(pin):
            raise ValueError("Invalid object pin")
        folder = mount / (fresh or "index-inputs")
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.resolve(strict=True) != folder:
            raise ValueError("Unexpected index input directory")
        obj = objects / pin
        if obj.resolve(strict=True) != obj or not obj.is_file():
            raise ValueError("Missing immutable archive object")
        source = folder / (pin + (suffix or ".txt"))
        if not source.exists():
            os.link(obj, source)
        if not source.samefile(obj):
            raise ValueError("Index input differs from its archive object")
    if source.resolve(strict=True) != source or not source.is_file():
        raise ValueError("Latest immutable archive member unavailable")
    with source.open("rb") as inp:
        if hashlib.file_digest(inp, "sha256").hexdigest() != pin:
            raise ValueError("Latest archive file differs from its receipt")
    return str(source)


def build_segment(confdir, paths, flush_mb):
    """Build only in private scratch. Never edit the base through a copied dbdir."""
    root = confdir / "segments"
    root.mkdir(exist_ok=True)
    if root.resolve(strict=True) != root or not paths:
        raise ValueError("Invalid segment destination")
    settings = (confdir / "recoll.conf").read_bytes()
    if re.search(rb"(?im)^\s*(?:\[|(?:dbdir|cachedir)\s*=)", settings):
        raise ValueError("Segment builds require a flat Recoll configuration with relative defaults")
    if flush_mb is not None:
        if type(flush_mb) is not int or flush_mb <= 0:
            raise ValueError("Invalid segment flush size")
        settings = re.sub(rb"(?im)^\s*idxflushmb\s*=.*$", b"", settings)
        settings += f"\nidxflushmb = {flush_mb}\n".encode()
    key = hashlib.sha256(path_list(paths)).hexdigest()
    with tempfile.TemporaryDirectory(dir=root, prefix=".building-") as directory:
        scratch = Path(directory)
        for name in ("backends", "mimemap", "mimeview", "ptrans"):
            if (confdir / name).is_file():
                shutil.copyfile(confdir / name, scratch / name)
        searchable_text.configure(scratch, settings)
        stats = edit_index(scratch, ["-i", "-f"], paths)
        if recoll_files(scratch) != paths:
            raise ValueError("Incomplete change index")
        if {path for path, in search_paths(scratch, searchable_text.COMPLETE)} != paths:
            raise ValueError("Recoll indexed a file without its text")
        # Incremental writes leave most blocks half empty. This index never
        # changes again, so publish the packed copy.
        packed = scratch / "packed"
        cost = measured(["xapian-compact", scratch / "xapiandb", packed])
        stats = {field: round(stats[field] + cost[field], 3) for field in stats}
        stats["index_bytes"] = sum(p.stat().st_size for p in packed.glob("*.glass"))
        target = root / key
        target.mkdir()
        packed.rename(target / "xapiandb")
    return key, stats


def retire_segments(confdir, active):
    root = confdir / "segments"
    if not root.exists():
        return
    if root.resolve(strict=True) != root:
        raise ValueError("Unexpected segment directory")
    obsolete = [p for p in root.iterdir() if p.name not in active and (
        HEX.fullmatch(p.name) or re.fullmatch(r"\.building-[a-z0-9_]{8}", p.name))]
    if not obsolete:
        return
    # The caller serializes writers. No reader can start using a retired
    # segment after the SQLite commit, but an older reader can still hold it.
    with index_lock(confdir, exclusive=True):
        for child in obsolete:
            shutil.rmtree(child)


def finish_fold(db, confdir):
    """Under the writer and exclusive reader locks, finish a switched base."""
    marker = confdir / "xapiandb" / FOLDED
    if marker.exists():
        if segments(db):
            with db:
                db.execute("DELETE FROM search_segments")
        marker.unlink()
        sync_directory(marker.parent)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def partition_segments(previous, wanted):
    active, survivors = {}, set()
    for key, locations in previous.items():
        if locations <= wanted:
            active[key] = locations
        else:
            survivors.update(locations & wanted)
    return active, survivors


def index_batches(paths, batch_bytes):
    """Keep large first receipts from repeatedly rewriting a single giant segment."""
    if not paths:
        return
    if batch_bytes is None:
        yield paths
        return
    if type(batch_bytes) is not int or batch_bytes <= 0:
        raise ValueError("Invalid index batch size")
    members = sorted((Path(path).stat().st_size, path) for path in paths)
    # Limit the number of extra databases a reader needs to open per receipt.
    limit = max(batch_bytes, (sum(size for size, _ in members) + 31) // 32)
    batch, total = set(), 0
    for size, path in members:
        batch.add(path)
        total += size
        if total >= limit:
            yield batch
            batch, total = set(), 0
    if batch:
        yield batch


def prepare_segments(confdir, base, active, wanted, added, survivors, flush_mb, batch_bytes=None,
                     *, inventory=recoll_files):
    stats = dict(seconds=0, output_blocks=0, index_bytes=0)
    # Keep survivors separate. Otherwise the same cold files would be
    # copied every time a growing session is replaced.
    for group in (added, survivors):
        for paths in index_batches(group, batch_bytes):
            key, cost = build_segment(confdir, paths, flush_mb)
            active[key] = paths
            for field in stats:
                stats[field] += cost[field]
    if base.union(*active.values()) != inventory(confdir, active):
        raise ValueError("Recoll could not open the complete set of indexes")
    if wanted - base != set().union(*active.values()):
        raise ValueError("Incorrect change index coverage")
    return stats



def publish_native_fields(db, row, by_hash, agent, identity):
    path = row["path"]
    if db.execute("SELECT 1 FROM session_fields WHERE source=? LIMIT 1", (path,)).fetchone():
        return
    owner = session_key(path)
    data = json.loads(Path(by_hash[row["hash"]]).read_bytes())
    if agent == "bb":
        record = data["thread"]
        prefix = ""
        fields = {"providerId": "application", "modelOverride": "model",
                  "reasoningLevelOverride": "reasoning_effort", "projectId": "project_id"}
        links = {"parentThreadId": ("parent_thread_id", "child_thread_id"),
                 "lifecycleOwnerThreadId": ("lifecycle_owner_thread_id", "owned_thread_id"),
                 "sourceThreadId": ("source_thread_id", "fork_thread_id")}
    else:
        record = data["session"]
        # Early Goose exports kept the model name inside a JSON column.
        # Index only the same settings exposed by the current exporter.
        if isinstance(record.get("model_config_json"), str) and record["model_config_json"]:
            config = json.loads(record["model_config_json"])
            if isinstance(config, dict):
                for field in ("model_name", "reasoning_effort"):
                    if isinstance(config.get(field), str):
                        record.setdefault(field, config[field])
        prefix = identity[:-len(identity.split(".")[-1])]
        fields = {"provider_name": "model_provider", "model_name": "model",
                  "reasoning_effort": "reasoning_effort", "project_id": "project_id",
                  "working_dir": "working_dir"}
        links = {"parent_session_id": ("parent_thread_id", "child_thread_id")}
    if prefix + record["id"] != identity:
        raise ValueError("Session metadata owner mismatch")
    values = [(path, owner, target, record[key]) for key, target in fields.items()
              if isinstance(record.get(key), str) and record[key]]
    for key, (forward, inverse) in links.items():
        parent = record.get(key)
        if parent is None:
            continue
        if not isinstance(parent, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", parent):
            raise ValueError("Invalid related session ID")
        parent = prefix + parent
        values.extend([(path, owner, forward, parent),
                       (path, owner.rsplit("/", 1)[0] + "/" + parent, inverse, identity)])
    db.executemany("INSERT OR IGNORE INTO session_fields VALUES(?,?,?,?)", values)


def publish_fields(db, heads, by_hash):
    """Update metadata and inverse edges in the same transaction as the visible files."""
    db.execute("""CREATE TABLE IF NOT EXISTS session_fields(
        source TEXT, owner TEXT, field TEXT, value TEXT,
        PRIMARY KEY(source,owner,field,value)) WITHOUT ROWID""")
    db.execute("CREATE INDEX IF NOT EXISTS by_field ON session_fields(field,value,owner)")
    db.execute("CREATE INDEX IF NOT EXISTS fields_by_owner ON session_fields(owner,field,value)")
    db.execute("""CREATE TRIGGER IF NOT EXISTS remove_fields AFTER DELETE ON search_files
                  BEGIN DELETE FROM session_fields WHERE source=OLD.path; END""")
    db.execute("""CREATE TABLE IF NOT EXISTS turn_settings(
        source TEXT, offset INTEGER, turn_id TEXT, model TEXT, effort TEXT,
        PRIMARY KEY(source,offset)) WITHOUT ROWID""")
    db.execute("CREATE INDEX IF NOT EXISTS by_turn ON turn_settings(turn_id,model,effort)")
    db.execute("""CREATE TRIGGER IF NOT EXISTS remove_turns AFTER DELETE ON search_files
                  BEGIN DELETE FROM turn_settings WHERE source=OLD.path; END""")
    turn_index.publish(db, heads, by_hash)
    for row in heads:
        path = row["path"]
        parts = path.strip("/").split("/")
        if len(parts) != 6 or parts[4] != "current":
            continue
        if exported(row) and (parts[1], parts[5]) in {("bb", "thread.json"), ("goose", "session.json")}:
            publish_native_fields(db, row, by_hash, parts[1], parts[3])
            continue
        if parts[1] != "codex" or parts[5] != "metadata.json":
            continue
        if db.execute("SELECT 1 FROM session_fields WHERE source=? LIMIT 1", (path,)).fetchone():
            continue
        data = json.loads(Path(by_hash[row["hash"]]).read_bytes())
        owner = session_key(path)
        thread = data.get("thread", {})
        if thread and thread["id"] != parts[3]:
            raise ValueError("Session metadata has a different owner")
        fields = [(path, owner, key, str(thread[key])) for key in
                  ("model_provider", "model", "reasoning_effort", "project_id", "agent_role")
                  if thread.get(key) is not None]
        for edge in data.get("parents", []):
            if edge["child_thread_id"] != parts[3]:
                raise ValueError("Session edge has a different child")
            parent = edge["parent_thread_id"]
            fields.extend([(path, owner, "parent_thread_id", parent),
                           (path, owner.rsplit("/", 1)[0] + "/" + parent, "child_thread_id", parts[3])])
        db.executemany("INSERT OR IGNORE INTO session_fields VALUES(?,?,?,?)", fields)


def reconcile_catalog(db, table, rows):
    """Keep unchanged mappings in place. Retire changed heads through the usual triggers."""
    columns, key = {
        "search_files": (("path", "hash", "bytes", "local"), ("path",)),
        "search_versions": (("path", "hash", "bytes", "local"), ("path", "hash")),
        "search_segments": (("segment", "local"), ("local",)),
    }[table]
    if not db.in_transaction:
        raise ValueError("Catalog reconciliation needs a publication transaction")
    pending = set(rows)
    if len(pending) != len(rows):
        raise ValueError("Duplicate catalog mapping")
    retire = []
    names = ",".join(columns)
    positions = tuple(columns.index(k) for k in key)
    for current in db.execute(f"SELECT {names} FROM {table}"):
        current = tuple(current)
        if current in pending:
            pending.remove(current)
        else:
            retire.append(tuple(current[i] for i in positions))
    if retire:
        where = " AND ".join(f"{k}=?" for k in key)
        db.executemany(f"DELETE FROM {table} WHERE {where}", retire)
    if pending:
        slots = ",".join("?" for _ in columns)
        db.executemany(f"INSERT INTO {table}({names}) VALUES({slots})", sorted(pending))
    return len(retire) + len(pending)


def publish_latest(database, confdir, mount, *, objects=None, segmented=None, flush_mb=None, rebuild=False,
                   batch_bytes=None, pruning=False):
    """Stage missing postings, switch the visible heads together, then prune obsolete postings.

    Each retry inventories Recoll itself, including abandoned work from a previous process.
    The receipt importer serializes writers with its file lock.

    A rebuild indexes every visible file again as one new segment. Readers keep
    the old view until it commits. Consolidation then drops the unused base.
    """
    if rebuild and (objects is None or not segmented):
        raise ValueError("A rebuild requires the object library and segmented updates")
    if segmented is not None and type(segmented) is not bool:
        raise ValueError("index_segments must be a boolean")
    with closing(sqlite3.connect(database, timeout=60)) as db:
        db.row_factory = sqlite3.Row
        rows = list(observations(db))
        session_seed = objects is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='seed'").fetchone()
        if session_seed:
            with db:
                classify_extras(db, rows, objects)
        if (confdir / "xapiandb" / FOLDED).exists():
            expected = published_locations(db)
            if not expected or recoll_files(confdir) != expected:
                raise ValueError("Interrupted consolidation differs from published locations")
            with index_lock(confdir, exclusive=True):
                finish_fold(db, confdir)
            retire_segments(confdir, {})
            if segmented is None:
                segmented = True
        previous = segments(db)
        # A missing setting after recovery must not silently trigger a costly
        # consolidation. Existing single-index installations stay unchanged.
        if segmented is None:
            segmented = bool(previous)
        if previous or segmented:
            retire_segments(confdir, previous)
        # Only the purge transaction independently verifies the complete
        # Recoll view again after cleanup and before issuing a receipt.
        inventory = physical_locations if pruning and session_seed and segmented else recoll_files
        # Seeded segments are immutable. Enumerate their base directly,
        # then query the complete combination through Recoll below before
        # committing the new heads. A base-only ranked query is redundant.
        base = physical_locations(confdir) if session_seed and segmented else inventory(confdir)
        existing = base.union(*previous.values()) if segmented else base
        fresh = None
        if rebuild:
            # Queries must split words by the same rules as the new index.
            replacement = confdir / "recoll.conf.new"
            replacement.write_bytes(searchable_text.settings((confdir / "recoll.conf").read_bytes()))
            replacement.replace(confdir / "recoll.conf")
            # New locations keep the replacement distinct from every current posting.
            fresh = next(name for n in itertools.count(1) if (name := f"index-inputs-{n}")
                         and not any(p.startswith(f"{mount / name}/") for p in existing))
            existing, previous = set(), {}
        by_hash = {}
        for row in rows:
            if row["local"] in existing:
                by_hash[row["hash"]] = row["local"]
        heads, added = list(search_members(rows)), set()
        # A revised title or transcript can remove terms from the current
        # view. Keep each retained revision addressable by its original pin.
        current = {(row["path"], row["hash"]) for row in heads}
        historical = {}
        seeded = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='origins'").fetchone()
        for row in rows:
            key = row["path"], row["hash"]
            if (key not in current and searchable(row) and (exported(row) or "/codex-projection/" in row["member"])
                    and (seeded or not row["member"].endswith("/transcript.md"))):
                historical[key] = row
        indexed = [*heads, *historical.values()]
        for row in indexed:
            checksum = row["hash"]
            if checksum not in by_hash:
                by_hash[checksum] = index_input(mount, row, objects, fresh=fresh)
                added.add(by_hash[checksum])
        if not heads and (existing or base):
            raise ValueError("Refusing to empty a populated session index")
        active, repacked = {}, set()
        if segmented:
            active, survivors = partition_segments(previous, {by_hash[row["hash"]] for row in indexed})
            # A restore can move the archive. Resolve every survivor through its
            # receipt again instead of opening an old absolute URL from Recoll.
            for row in indexed:
                pin = row["hash"]
                if by_hash[pin] in survivors:
                    survivors.remove(by_hash[pin])
                    by_hash[pin] = index_input(mount, row, objects)
                    repacked.add(by_hash[pin])
        selected = [(r["path"], r["hash"], r["bytes"], by_hash[r["hash"]]) for r in heads]
        revisions = [(r["path"], r["hash"], r["bytes"], by_hash[r["hash"]]) for r in historical.values()]
        wanted = {r[3] for r in selected + revisions}
        added_bytes = sum(Path(path).stat().st_size for path in added)
        if segmented:
            if not base:
                raise ValueError("Segmented updates require a populated base")
            addition = prepare_segments(confdir, base, active, wanted, added, repacked, flush_mb, batch_bytes,
                                        inventory=inventory)
        else:
            addition = edit_index(confdir, ["-i", "-f"], added)
            actual = recoll_files(confdir)
            if wanted - actual:
                raise ValueError("Recoll skipped a latest text member")
        unchanged = (segmented and db.execute("SELECT 1 FROM sqlite_master WHERE name='session_fields'").fetchone()
                     and db.execute("SELECT 1 FROM sqlite_master WHERE name='search_versions'").fetchone()
                     and db.execute("SELECT 1 FROM sqlite_master WHERE name='turn_settings'").fetchone()
                     and db.execute("SELECT 1 FROM sqlite_master WHERE name='session_objects'").fetchone()
                     and db.execute("SELECT count(*) FROM session_objects").fetchone()[0] == len(rows)
                     and set(revisions) == set(map(tuple, db.execute("SELECT * FROM search_versions")))
                     and previous == active and not added and not repacked
                     and set(selected) == {tuple(row) for row in db.execute(
                         "SELECT path,hash,bytes,local FROM search_files")})
        mapping_changes = dict(heads=0, versions=0, segments=0)
        if not unchanged:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS search_files(path TEXT PRIMARY KEY,hash TEXT NOT NULL,bytes INTEGER NOT NULL,local TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS search_by_location ON search_files(local)")
            if segmented or previous:
                db.execute("CREATE TABLE IF NOT EXISTS search_segments(segment TEXT,local TEXT PRIMARY KEY)")
                mapping_changes["segments"] = reconcile_catalog(db, "search_segments", [
                    (key, path) for key, paths in active.items() for path in paths])
            mapping_changes["heads"] = reconcile_catalog(db, "search_files", selected)
            db.execute("""CREATE TABLE IF NOT EXISTS search_versions(
                path TEXT, hash TEXT, bytes INTEGER, local TEXT, PRIMARY KEY(path,hash))""")
            db.execute("CREATE INDEX IF NOT EXISTS version_location ON search_versions(local)")
            mapping_changes["versions"] = reconcile_catalog(db, "search_versions", revisions)
            from thread_purge import index_owners
            index_owners(db, rows, by_hash)
            publish_fields(db, heads, by_hash)
            if seeded:
                import session_context
                session_context.publish(db, by_hash)
            db.executemany("UPDATE files SET local=? WHERE hash=? AND local<>?",
                           [(loc, h, loc) for h, loc in by_hash.items() if loc in added or loc in repacked])
            if session_seed and segmented and (published_locations(db) != wanted or segments(db) != active):
                raise ValueError("Stored search mappings differ from the verified segment inventory")
            db.commit()
        if previous or segmented:
            retire_segments(confdir, active)
        purge = set() if segmented else actual - wanted
        pruning = edit_index(confdir, ["-e"], purge)
        if not segmented and recoll_files(confdir) != wanted:
            raise ValueError("Physical Recoll inventory differs from the latest text members")
        return {"members": len(selected), "revisions": len(revisions), "indexed_locations": len(wanted),
                "mapping_changes": mapping_changes,
                "added_locations": len(added), "added_bytes": added_bytes,
                "purged_locations": len(purge), "segments": len(active),
                "hidden_base_locations": len(base - wanted) if segmented else 0,
                "repacked_locations": len(repacked),
                "repacked_bytes": sum(Path(path).stat().st_size for path in repacked),
                "addition": addition, "pruning": pruning}
