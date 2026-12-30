"""Exercise real, screened native session excerpts and two successive BB exports in isolation."""
import argparse
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time

from archive_index import register
from codex_source_check import page
from exporters import session_members, session_tree
from index_archive_receipts import component, file_digest
from latest_search import publish_latest
from local_archive import publish
from receive_search_receipt import reconcile, register_sources
import searchable_text
import thread_purge

sys.path.insert(0, str(Path(__file__).resolve().parent / "exporters"))
from collect_plan import collect_one, verify_delta
import bb_history
import bb_legacy


def source_pins(source):
    """Compare the receiver inventory against source bytes independently of the exporter."""
    pins = {}
    histories = {}
    for path in source.rglob("*"):
        if not path.is_file():
            continue
        name = str(path.relative_to(source))
        if name == session_tree.CLAUDE_HISTORY:
            with path.open("rb") as stream:
                for line in stream:
                    key = json.loads(line)["sessionId"]
                    histories.setdefault(key, hashlib.sha256()).update(line)
        else:
            pins[name] = file_digest(path)
    for owner, digest in histories.items():
        pins[f"claude-prompts/{owner}/prompts.jsonl"] = digest.hexdigest()
    return pins


def check_native_receipt(root, name, expected, previous):
    """Audit one screened native file export against an independent source walk."""
    database = root / "work/locations.db"
    library = root / "library"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        sid, raw = db.execute("SELECT receipt,manifest FROM fleet_sources WHERE source=?", (name,)).fetchone()
        manifest = json.loads(raw)
        if manifest["revisions"] != expected or manifest["deferred"] or manifest["sqlite_databases"]:
            raise ValueError("Native source inventory differs")
        changed = {path: pin for path, pin in expected.items() if previous.get(path) != pin}
        files = manifest["files"]
        if len(files) != len(changed) or {f["path"]: f["sha256"] for f in files} != changed:
            raise ValueError("Native delta differs")
        prefix = "/sessions/" + component(name) + "/"
        actual = {}
        for member, path, pin, searchable, empty, plain in db.execute("""
                SELECT f.member,f.path,f.hash,s.hash,f.bytes=0,m.plain_text
                FROM files f JOIN session_objects o USING(snapshot,path,hash,member)
                LEFT JOIN session_media m USING(hash)
                LEFT JOIN search_files s ON f.path=s.path
                WHERE snapshot=?""", (sid,)):
            if not member.startswith(prefix) or member in actual:
                raise ValueError("Unexpected native observation")
            obj = library / "objects" / pin
            link = library / "current/agent-sessions" / path.lstrip("/")
            if (not empty and plain != 0 and searchable != pin
                    or not link.samefile(obj) or file_digest(obj) != pin):
                raise ValueError("Native content differs from search or browse")
            actual[member] = pin
        if actual != {prefix + path: pin for path, pin in changed.items()}:
            raise ValueError("Published native observations differ")
    return len(changed)


def verify_queries(work, source):
    counts = {}
    for (agent, identity, leaf), name in session_members.inventory({"revisions": source_pins(source)}).items():
        filters = {}
        query = "mime:*"
        if (agent, leaf) == ("goose", "session.json"):
            data = json.loads((source / name).read_bytes())["session"]
            filters = dict(model=data["model_name"], model_provider=data["provider_name"])
        elif agent in ("claude-code", "pi") and leaf == "session.jsonl":
            with (source / name).open("rb") as stream:
                for line in stream:
                    msg = json.loads(line).get("message", {})
                    if msg.get("role") != "assistant" or not msg.get("model"):
                        continue
                    text = msg["content"]
                    if isinstance(text, list):
                        text = " ".join(t["text"] for t in text if t["type"] == "text")
                    word = re.search(r"[a-zA-Z]{4,}", text)
                    if word:
                        query = '"' + word[0] + '"'
                        filters = dict(turn_model=msg["model"])
                        break
        if not filters:
            continue
        req = dict(op="collection-search", path="/", query=query, session_id=identity, **filters)
        if not page(work, req)["total"]:
            raise ValueError("Native settings missing from search")
        req[next(iter(filters))] += "-mismatch"
        if page(work, req)["total"]:
            raise ValueError("Incorrect native settings attribution")
        counts[agent] = counts.get(agent, 0) + 1
    if not {"goose", "pi", "claude-code"} <= counts.keys():
        raise ValueError("Missing native evidence")
    return counts


def verify_preview(db, library, history):
    # Read-only review. Never invoke apply, alter the exclusions or touch the source.
    owner = ("claude-code", json.loads(history.read_bytes().splitlines()[-1])["sessionId"])
    target = ":".join(owner)
    evidence = thread_purge.indexed_scope(db, {owner})
    if evidence is None:
        raise ValueError("Mixed library requires a full scan")
    rows, links = evidence
    expected = {row[0] for row in db.execute("SELECT hash FROM files WHERE path LIKE ?",
                                            (f"%/claude-code/%/{owner[1]}/current/prompts.jsonl",))}
    if len(expected) < 2 or not expected <= {r[3] for r in rows}:
        raise ValueError("Missing retained prompt revision")
    opened = set()
    def observe(event, args):
        if event == "open" and isinstance(args[0], str) and Path(args[0]).parent == library / "objects":
            opened.add(Path(args[0]).name)
    sys.addaudithook(observe)
    preview = thread_purge.plan(db, library, target, [target])
    if not expected <= set(preview["pins"]) or opened:
        raise ValueError("Incomplete preview or unexpected payload read")
    return dict(pins=len(preview["pins"]), payload_opens=len(opened),
                provider_claims=sum(link["relation"] == "provider-claim" for link in links))


def verify_bb_retry(work, export):
    """Interrupt a real transfer by withholding a metadata pin, then repair just that member."""
    prior = json.loads((export / "manifest.json").read_bytes())
    owner = next(iter(prior["member_pins"]))
    del prior["member_pins"][owner]["thread.json"]
    scratch = work / "bb-retry"
    shutil.copytree(export, scratch)
    manifest = json.loads((scratch / "manifest.json").read_bytes())
    files, pins, sparse = bb_legacy.compact_export(scratch, manifest["files"], prior, manifest["event_ledgers"])
    if [f["path"] for f in files] != [owner + "/thread.json"]:
        raise ValueError("Unexpected BB metadata repair")
    manifest.update(files=files, sparse=sparse, member_pins=pins, threads=1)
    (scratch / "manifest.json").write_text(json.dumps(manifest))
    bb_history.verify(scratch)
    verify_delta(manifest, json.dumps(prior), "bb")
    try:
        verify_delta(dict(manifest, files=[]), json.dumps(prior), "bb")
    except ValueError:
        return
    raise ValueError("Missing metadata payload was accepted")


def qualify(work, inputs, machine):
    work.mkdir(mode=0o700)
    (work / "locations.lock").touch(mode=0o600)
    verify_bb_retry(work, inputs / "bb")
    mount, conf, library = work / "mount", work / "config", work / "library"
    database = work / "locations.db"
    shutil.copytree(Path(__file__).parent / "recoll", conf)
    settings = (conf / "recoll.conf").read_bytes().replace(b"${ARCHIVE_SNAPSHOT_MOUNT}", bytes(mount))
    searchable_text.configure(conf, settings)
    source = work / "source"
    shutil.copytree(inputs / "source", source)
    config = work / "selectors.json"
    config.write_text(json.dumps(dict(session_members=True, files=[
        str(p.relative_to(source)) for p in source.rglob("*") if p.is_file()])))
    native = dict(id="native", kind="native", incremental=True, session_delta=True,
                  command=[sys.executable, "-B", str(Path(__file__).parent / "exporters/session_files.py"),
                           "--root", str(source), "--config", str(config), "--since", "-"])
    profiles = {k: dict(kind=k, machine=component(machine)) for k in ("native", "bb")}
    # Replay a real prefix followed by the next complete native record.
    history = source / session_tree.CLAUDE_HISTORY
    lines = history.read_bytes().splitlines(keepends=True)
    if len(lines) < 2 or json.loads(lines[-1])["sessionId"] not in {json.loads(v)["sessionId"] for v in lines[:-1]}:
        raise ValueError("Need an existing Claude session with an additional prompt")
    history.write_bytes(b"".join(lines[:-1]))
    # Let the freshly copied static excerpts age beyond the filesystem tick
    # guard. Test a newly changed file separately in the regression suite.
    time.sleep(2.1)
    previous = None
    for step in ("first", "append", "idle"):
        timing = {}
        if step == "append":
            with history.open("ab") as stream:
                stream.write(lines[-1])
            start = time.monotonic()
            timing["observed"] = datetime.now(UTC).isoformat()
        incoming = work / step
        incoming.mkdir()
        stats = collect_one(native, incoming, previous)
        previous = (incoming / "native/manifest.json").read_bytes()
        manifest = json.loads(previous)
        if source_pins(source) != manifest["revisions"]:
            raise ValueError("Native revision mismatch")
        if step != "first" and stats["files"] != int(step == "append"):
            raise ValueError("Unexpected unchanged payload")
        shutil.copytree(inputs / ("bb" if step == "first" else "bb-idle"), incoming / "bb")
        with redirect_stdout(io.StringIO()):
            bb_history.verify(incoming / "bb")
        stamp = datetime.now(UTC).isoformat()
        cap = dict(stamp=stamp, sources={k: dict(kind=k, sha256=file_digest(incoming / k / "manifest.json"))
                                       for k in profiles})
        sid = hashlib.sha256(json.dumps(cap, sort_keys=True).encode()).hexdigest()
        dest = mount / sid / "sessions"
        dest.parent.mkdir(parents=True)
        incoming.rename(dest)
        inventory = {}
        if not database.exists():
            register(database, sid, sid, stamp, [], dest.parent, proof="local")
        gaps = register_sources(work, dest, Path("/sessions"), cap, sid, sid, stamp, profiles, {},
                                proof="local", inventory=inventory)
        if any(gaps.values()) or len(inventory) < len(manifest["revisions"]):
            raise ValueError("Incomplete session mapping")
        if step == "append":
            for path in (p for p in dest.rglob("*") if p.is_file()):
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
            from latest_search import sync_directory
            for directory in sorted((p for p in dest.rglob("*") if p.is_dir()), reverse=True):
                sync_directory(directory)
            for directory in (dest, dest.parent, mount, work):
                sync_directory(directory)
            timing["received"] = datetime.now(UTC).isoformat()
        result = publish_latest(database, conf, mount)
        with redirect_stdout(io.StringIO()):
            publish(library, database, mount, reuse=True)
        reconcile(database, library, inventory)
        if step == "append":
            identity = json.loads(lines[-1])["sessionId"]
            pin = source_pins(source)[f"claude-prompts/{identity}/prompts.jsonl"]
            found = page(work, dict(op="collection-search", path="/", query="mime:*",
                                    session_id=identity, history=True))
            if not any(entry["pin"] == pin for entry in found["entries"]):
                raise ValueError("Appended prompt unavailable")
            timing.update(searchable_at=datetime.now(UTC).isoformat(), seconds=round(time.monotonic() - start, 3))
            if timing["seconds"] > 900:
                raise ValueError("Freshness goal missed")
        if step != "first" and result["added_locations"] != stats["files"]:
            raise ValueError("Unexpected index work")
        print(json.dumps(dict(step=step, native=stats, searchable=result["members"], **timing,
                              added=result["added_locations"], retained=result["revisions"])), flush=True)
    with closing(sqlite3.connect(database)) as db:
        for path in (inputs / "bb").glob("*/thread.json"):
            thread = json.loads(path.read_bytes())["thread"]
            req = dict(op="collection-search", path="/", query="mime:*", session_id=thread["id"],
                       application=thread["providerId"], project_id=thread["projectId"])
            if not page(work, req)["total"]:
                raise ValueError("Missing BB metadata")
        print(json.dumps(dict(verified=verify_queries(work, source), preview=verify_preview(db, library, history),
                              bb_threads=db.execute("SELECT count(*) FROM session_fields WHERE field='application'").fetchone()[0],
                              observations=db.execute("SELECT count(*) FROM session_objects").fetchone()[0])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--inputs", required=True, type=Path)
    parser.add_argument("--machine", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        qualify(args.work.resolve(), args.inputs.resolve(strict=True), args.machine)
    except Exception as exc:
        import traceback
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        sys.exit(1)
