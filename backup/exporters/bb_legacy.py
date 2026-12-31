#!/usr/bin/env python3
"""Export readable timelines from a retained BB upgrade database."""

import argparse
from collections import Counter
from contextlib import redirect_stdout, nullcontext
import hashlib
import json
import marshal
import os
import re
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
import time

import bb_event_ledger
import bb_history
import session_files


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False) + '\n', encoding='utf-8')


def message(kind: str, data: dict) -> tuple[str, str] | None:
    if kind == 'client/turn/requested':
        text = '\n'.join(item['text'] for item in data.get('input', [])
                         if isinstance(item, dict) and isinstance(item.get('text'), str))
        if text:
            return 'User', text
    if kind == 'item/completed':
        item = data.get('item', {})
        if isinstance(item, dict) and item.get('type') == 'agentMessage' and isinstance(item.get('text'), str):
            return 'Assistant', item['text']
    return None


def checked_asset(root, relative, state, destination, checkpoint, name):
    """Reuse only a settled attachment whose owner and accepted pin still match."""
    if checkpoint is None:
        return session_files.read_exact(root / relative, state, destination)
    from session_members import generation
    previous, generations, pins, metrics = checkpoint
    prior = pins.get(name)
    settled = state.changed_ns < time.time_ns() - 2_000_000_000
    if (destination is None and settled and prior and previous.get(name) == generation(state, prior)
            and session_files.states(root, {relative}, set())[relative] == state):
        metrics["reused_asset_bytes"] += state.size
        digest = prior
    else:
        digest = session_files.read_exact(root / relative, state, destination)
        metrics["read_asset_bytes"] += state.size
    if settled:
        generations[name] = generation(state, digest)
    return digest


def captured_assets(db, thread: str, project: str, output: Path | None, attachments: list[Path], tables: set[str],
                    *, session_export=False, checkpoint=None):
    links = []
    missing = []
    if {'project_attachments', 'project_attachment_threads'} <= tables:
        for identity, owner, stored, original, size in db.execute('''
            SELECT t.attachment_id, a.project_id, a.stored_path, a.original_name, a.size_bytes
            FROM project_attachment_threads t LEFT JOIN project_attachments a ON t.attachment_id = a.id
            WHERE t.thread_id = ? ORDER BY t.attachment_id
        ''', (thread,)):
            if owner != project:
                # Preserve the association, never read a different project's asset.
                missing.append({"id": identity, "reason": "missing-row" if owner is None else "project-mismatch"})
                continue
            stored_path = session_files.relative_path(stored)
            if session_export:
                from mac_conversations import secret
                parts = (*stored_path.parts, *Path(original).parts)
                if any(secret(part) or re.search(r"\.(?:db|sqlite\d*)(?:-wal|-shm|-journal)?$", part, re.I)
                       for part in parts):
                    missing.append({"id": identity, "reason": "protected"})
                    continue
            destination = Path('attachments') / bb_history.identifier(identity)
            for root in attachments:
                relative = Path(project) / stored_path
                found = session_files.states(root, set(), {relative})
                if relative in found and found[relative].size == size:
                    if output:
                        session_files.require_space(output, 1024**3, size)
                    digest = checked_asset(root, relative, found[relative], output / destination if output else None,
                                           checkpoint, destination.as_posix())
                    links.append({'path': destination.as_posix(), 'name': original, 'sha256': digest})
                    break
            else:
                missing.append({'id': identity, 'name': original, 'bytes': size})
    if output is not None and 'retained_event_outputs' in tables:
        for event, value in db.execute('''
            SELECT o.event_id, o.value FROM retained_event_outputs o
            JOIN events e ON e.id = o.event_id WHERE e.thread_id = ? ORDER BY o.event_id
        ''', (thread,)):
            relative = Path('outputs') / bb_history.identifier(event)
            path = output / relative
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(value.encode('utf-8') if isinstance(value, str) else value)
            links.append({'path': relative.as_posix(), 'name': f'Tool output {event}'})
    return links, missing


EVENTS = '''
    SELECT id, sequence, type, data, created_at, scope_kind, turn_id, environment_id,
           provider_thread_id, item_id, item_kind, parent_tool_call_id FROM events
    WHERE thread_id = ? ORDER BY sequence, id
'''

# Release WAL readers between conversations. A single conversation must
# remain in one snapshot through both the digest and the rendered export.
WINDOW_BYTES = 64 * 1024**2
WINDOW_THREADS = 64
WINDOW_SECONDS = 2


def output_owners(db, tables):
    """Avoid a second walk of every event when very few outputs are retained."""
    if "retained_event_outputs" not in tables:
        return set()
    if db.execute("SELECT 1 FROM retained_event_outputs LIMIT 1 OFFSET 4096").fetchone():
        return None
    return {row[0] for row in db.execute("""
        SELECT e.thread_id FROM retained_event_outputs o CROSS JOIN events e
        WHERE e.id=o.event_id""")}


def compact_export(output, files, baseline, observed):
    """Elide unchanged scratch members only after hashing the complete changed threads."""
    previous = baseline.get("member_pins", {})
    current = {}
    for entry in files:
        thread, leaf = entry["path"].split("/", 1)
        current.setdefault(thread, {})[leaf] = entry["sha256"]
    # A removed output requires a complete boundary so the old output stops
    # appearing among current results. Other receipts still retain its revision.
    # New threads have no previous members to retire. Their arrival must
    # not force a complete retransmission of every other changed thread.
    sparse = bool(previous) and all(not (previous.get(t, {}).keys() - pins.keys())
                                    for t, pins in current.items())
    if sparse:
        delta = []
        for entry in files:
            thread, leaf = entry["path"].split("/", 1)
            if previous.get(thread, {}).get(leaf) == entry["sha256"]:
                (output / entry["path"]).unlink()
            else:
                delta.append(entry)
        files = delta
    return files, {t: current.get(t) or previous[t] for t in observed}, sparse


def event_data(kind, raw, session_export):
    # Environment resolution may include live credential values.
    return None if session_export and kind == "provider.env-resolved" else json.loads(raw)


def check_event_count(db, thread, ledger):
    # Use the covering index, independently of EVENTS, while this thread's
    # WAL window is still open. A later fleet census can race a new append.
    expected = db.execute("SELECT count(*) FROM events WHERE thread_id=?", (thread,)).fetchone()[0]
    if type(ledger.get("events")) is not int or ledger["events"] != expected:
        raise ValueError("BB thread event count differs from the source")


def revision(db, metadata: tuple, tables: set[str], ledger, session_export=False, metrics=None) -> str:
    thread = metadata[0]
    digest = hashlib.sha256()

    def add(row):
        # Typed, length-delimited values detect equal-length edits without
        # decoding embedded payloads. Legacy receipts retain their old format.
        payload = (marshal.dumps(tuple(row), 2) if session_export else
                   json.dumps(row, ensure_ascii=False, default=lambda blob: blob.hex()).encode('utf-8'))
        digest.update(len(payload).to_bytes(8, 'big'))
        digest.update(payload)
        if metrics is not None:
            metrics["verified_rows"] += 1
            metrics["verified_row_bytes"] += len(payload)

    add(metadata)
    for row in db.execute(EVENTS, (thread,)):
        add(row)
        if ledger is not None:
            ledger.add(row[0], row[1], row[2], event_data(row[2], row[3], session_export))
    if {'project_attachments', 'project_attachment_threads'} <= tables:
        for row in db.execute('''
            SELECT a.id, a.stored_path, a.original_name, a.size_bytes, a.ready_at, a.deletion_claimed_at
            FROM project_attachments a JOIN project_attachment_threads t ON t.attachment_id = a.id
            WHERE t.thread_id = ? ORDER BY a.id
        ''', (thread,)):
            add(row)
    if 'retained_event_outputs' in tables:
        for row in db.execute('''
            SELECT o.event_id, o.value FROM retained_event_outputs o
            JOIN events e ON e.id = o.event_id WHERE e.thread_id = ? ORDER BY o.event_id
        ''', (thread,)):
            add(row)
    return digest.hexdigest()


def export(database: Path, output: Path, attachments: list[Path], previous: dict,
           selected: set[str], baseline=None, *, session_export=False) -> None:
    output.mkdir(mode=0o700)
    metrics = dict(verified_rows=0, verified_row_bytes=0, reused_threads=0,
                   read_asset_bytes=0, reused_asset_bytes=0)
    asset_generations = {}
    omitted_assets = 0
    captured = 0
    revisions = {}
    baseline = baseline or {}
    prior = baseline.get("coverage", {})
    known = set(baseline.get("event_ledgers", {})) | set(previous)
    # Older manifests include changed threads with missing assets only in files.
    known.update(f["path"].split("/")[0] for f in baseline.get("files", [])
                 if f["path"].endswith("/events.json"))
    known.update(prior.get("missing_threads", ()))
    gaps = set(prior.get("event_gaps", ()))
    unresolved = set(prior.get("missing_assets", ()))
    ledgers = {}
    attachment_ledgers = {}
    associations = {}
    pins = {}
    old_pins = baseline.get("event_pins", {})
    prior_ledgers = baseline.get("event_ledgers", {}) | baseline.get("absent_ledgers", {})
    generation = session_files.settled_store(database) if session_export else None
    tick = (prior.get("store_pass", -1) + 1) % 24
    unchanged = generation and tick and generation == prior.get("store_generation")
    snapshot = nullcontext(database) if session_export else session_files.sqlite_source_copy(
        database, output.parent, reserve=1024**3)
    with (snapshot as source,
          session_files.readonly_store(source) as db):
        db.execute('PRAGMA trusted_schema=OFF')
        if session_export:
            session_files.check_store_schema(db, "bb")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        # Part of the revision, so a thread archived without its links is sent again.
        columns = bb_history.link_columns(db)
        fields = dict(bb_history.LINKS)
        if session_export:
            extra = {"model_override": "modelOverride", "reasoning_level_override": "reasoningLevelOverride"}
            present = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            columns.extend(key for key in extra if key in present and key not in columns)
            fields.update(extra)
        thread_query = f'''
            SELECT t.id, t.project_id, t.provider_id, t.title, t.created_at, t.updated_at,
                   t.environment_id, e.path, t.archived_at, t.deleted_at, t.visibility
                   {''.join(', t.' + column for column in columns)}
            FROM threads t LEFT JOIN environments e ON e.id = t.environment_id
            {"WHERE t.deleted_at IS NULL" if session_export else ""}
        '''
        threads = db.execute(thread_query + ' ORDER BY t.created_at, t.id').fetchall()
        if session_export:
            expected_threads = db.execute("SELECT count(*) FROM threads WHERE deleted_at IS NULL").fetchone()[0]
            if len(threads) != expected_threads or len({row[0] for row in threads}) != expected_threads:
                raise ValueError("BB thread census differs from the source")
            # Never spend an unchanged generation after a racing write.
            unchanged = unchanged and generation == session_files.settled_store(database)
        rolling = session_export and not unchanged and db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        schema = db.execute("PRAGMA schema_version").fetchone()
        started = time.monotonic()
        window_start, window_bytes = 1, 0
        owners = output_owners(db, tables) if session_export else None
        metrics.update(read_windows=1, peak_window_bytes=0, peak_window_ms=0, output_lookups_skipped=0)

        def measure_window():
            size = metrics["verified_row_bytes"] - window_bytes
            elapsed = int((time.monotonic() - started) * 1000)
            metrics["peak_window_bytes"] = max(metrics["peak_window_bytes"], size)
            metrics["peak_window_ms"] = max(metrics["peak_window_ms"], elapsed)
            return size >= WINDOW_BYTES or elapsed >= WINDOW_SECONDS * 1000
        orphan_events = db.execute("SELECT count(*) FROM events e LEFT JOIN threads t ON e.thread_id=t.id "
                                   "WHERE t.id IS NULL").fetchone()[0]
        providers = dict(Counter(row[2] or "unknown" for row in threads))
        if selected:
            threads = [row for row in threads if row[0] in selected]
            if len(threads) != len(selected):
                raise ValueError('A requested BB thread is absent')
        # Enumerate the association table independently of both joins and
        # successful thread revisions, including links to missing threads.
        pair = {"project_attachments", "project_attachment_threads"}
        if tables & pair and not pair <= tables:
            raise ValueError("Incomplete BB attachment schema")
        if pair <= tables:
            for owner, attachment in db.execute(
                    "SELECT thread_id, attachment_id FROM project_attachment_threads ORDER BY 1,2"):
                if selected and owner not in selected:
                    continue
                ids = associations.setdefault(bb_history.identifier(owner), [])
                if ids and ids[-1] == attachment:
                    raise ValueError("Duplicate BB attachment association")
                ids.append(bb_history.identifier(attachment))
        for count, metadata in enumerate(threads, 1):
            if rolling and count > window_start and (measure_window() or count - window_start >= WINDOW_THREADS):
                db.execute("COMMIT")
                db.execute("BEGIN")
                started = time.monotonic()
                if db.execute("PRAGMA schema_version").fetchone() != schema:
                    raise session_files.Changed("BB schema changed during collection")
                owners = output_owners(db, tables)
                metrics["read_windows"] += 1
                window_start, window_bytes = count, metrics["verified_row_bytes"]
            if window_start > 1:
                # The initial inventory fixes membership only. Re-read all
                # metadata, including workspace and parent, with the events.
                fresh = db.execute(thread_query + " AND t.id=?", (metadata[0],)).fetchone()
                if not fresh or fresh[2] != metadata[2]:
                    raise session_files.Changed("BB thread disappeared or changed provider")
                metadata = fresh
            thread, project, provider, title, created, updated, environment, workspace, archived, deleted, visibility, *related = metadata
            local_tables = tables
            if owners is not None and thread not in owners:
                local_tables = tables - {"retained_event_outputs"}
                metrics["output_lookups_skipped"] += 1
            project_key = bb_history.identifier(project)
            members = baseline.get("member_pins", {}).get(thread, {})
            checkpoint = None
            if session_export and associations.get(thread):
                old = prior.get("asset_generations", {}).get(thread, {}) if tick else {}
                checkpoint = old, asset_generations.setdefault(thread, {}), members, metrics
            attachments_before, missing_before = captured_assets(
                db, thread, project_key, None, attachments, tables, session_export=session_export, checkpoint=checkpoint)
            attachment_ledgers[thread] = {a['path']: a['sha256'] for a in attachments_before}
            seen = {Path(asset["path"]).name for asset in attachments_before}
            absent = {asset["id"] for asset in missing_before}
            if seen & absent or (seen | absent) != set(associations.get(thread, ())):
                raise ValueError("Incomplete BB attachment enumeration")
            unresolved.update(thread + "/" + asset for asset in absent)
            for old_asset in baseline.get("attachment_ledgers", {}).get(thread, {}):
                unresolved.add(thread + "/" + Path(old_asset).name)
            for present in attachment_ledgers[thread]:
                unresolved.discard(thread + "/" + Path(present).name)
            ledger = bb_event_ledger.Ledger(prior_ledgers.get(thread))
            reusable = (not missing_before and thread in previous and thread in old_pins
                        and thread in prior_ledgers and bool(prior.get("session_export")) == session_export
                        and (not session_export or {"events.json", "thread.json", "transcript.md", "assets.json"}
                             <= members.keys() and members["events.json"] == old_pins[thread]))
            if unchanged and reusable and not associations.get(thread) and not members.keys() - {"thread.json", "events.json", "assets.json", "transcript.md"}:
                metrics["reused_threads"] += 1
                current = previous[thread]
            else:
                current = hashlib.sha256(json.dumps(
                    [revision(db, metadata, local_tables, None if session_export else ledger, session_export, metrics),
                     attachments_before], ensure_ascii=False).encode("utf-8")).hexdigest()
            if reusable and previous[thread] == current:
                if session_export:
                    check_event_count(db, thread, prior_ledgers[thread])
                ledgers[thread] = prior_ledgers[thread]
                pins[thread] = old_pins[thread]
                revisions[thread] = current
                continue
            session_files.require_space(output, 1024**3)
            folder = output / bb_history.identifier(thread)
            folder.mkdir()
            write_json(folder / 'thread.json', {
                'thread': {'id': thread, 'projectId': project, 'providerId': provider, 'title': title,
                           'createdAt': created, 'updatedAt': updated, 'environmentId': environment,
                           'archivedAt': archived, 'deletedAt': deleted, 'visibility': visibility,
                           **{fields[column]: value for column, value in zip(columns, related)}},
                'environment': {'path': workspace},
            })
            links, missing = captured_assets(db, thread, project_key, folder, attachments, local_tables,
                                             session_export=session_export, checkpoint=checkpoint)
            if [link for link in links if 'sha256' in link] != attachments_before or missing != missing_before:
                raise ValueError('BB attachments changed while collecting the thread')
            omitted_assets += len(missing)
            if not missing:
                revisions[thread] = current
            with (folder / 'events.json').open('w', encoding='utf-8') as events, \
                    (folder / 'transcript.md').open('w', encoding='utf-8') as transcript:
                transcript.write(f'# {title or "BB conversation"}\n')
                events.write('[')
                for event_number, row in enumerate(db.execute(EVENTS, (thread,))):
                    identity, sequence, kind, raw, created_at, scope, turn, environment, provider_thread, item, item_kind, parent = row
                    data = event_data(kind, raw, session_export)
                    if session_export:
                        ledger.add(identity, sequence, kind, data)
                    if event_number:
                        events.write(',\n')
                    event_scope = {'kind': scope} if turn is None else {'kind': scope, 'turnId': turn}
                    json.dump({
                        'id': identity, 'seq': sequence, 'type': kind, 'data': data, 'createdAt': created_at,
                        'threadId': thread, 'scope': event_scope, 'environmentId': environment,
                        'providerThreadId': provider_thread, 'itemId': item,
                        'itemKind': item_kind, 'parentToolCallId': parent,
                    }, events, ensure_ascii=False)
                    entry = message(kind, data) if isinstance(data, dict) else None
                    if entry:
                        role, text = entry
                        transcript.write(f'\n## {role}\n\n{text}\n')
                events.write(']\n')
                if links:
                    transcript.write('\n## Captured assets\n\n')
                    for asset in links:
                        transcript.write(f'- [{asset["path"]}]({asset["path"]})\n')
                if missing:
                    transcript.write(f'\n{len(missing)} recorded attachments could not be recovered.\n')
            ledgers[thread] = ledger.receipt()
            if session_export:
                check_event_count(db, thread, ledgers[thread])
            if not ledger.continuous:
                gaps.add(f"{thread} after {ledger.previous['events']} {ledger.previous['sha256'][:12]}")
            write_json(folder / 'assets.json', links)
            if missing:
                write_json(folder / 'missing-attachments.json', missing)
            captured += 1
            if count % 25 == 0 or count == len(threads):
                print(f'[{count}/{len(threads)}] Historical BB threads captured', file=sys.stderr, flush=True)
        measure_window()
    for owner in associations.keys() - ledgers.keys():
        unresolved.update(owner + "/" + asset for asset in associations[owner])
        omitted_assets += len(associations[owner])
    coverage = {"server_provider_threads": providers}
    if session_export:
        coverage["session_export"] = True
        coverage["verification"] = metrics
        coverage["asset_generations"] = asset_generations
        coverage["store_pass"] = tick
        if generation and generation == session_files.settled_store(database):
            coverage["store_generation"] = generation
    if not selected:
        for thread, assets in baseline.get("attachment_ledgers", {}).items():
            if thread not in ledgers:
                unresolved.update(thread + "/" + Path(asset).name for asset in assets)
        coverage.update(orphan_events=orphan_events, missing_threads=sorted(known - ledgers.keys()), event_gaps=sorted(gaps),
                        missing_assets=sorted(unresolved))
    session_files.require_space(output, 1024**3)
    files = bb_history.manifest_files(output)
    pins.update({entry["path"].split("/")[0]: entry["sha256"] for entry in files
                 if entry["path"].endswith("/events.json")})
    extra = {}
    if session_export:
        files, members, sparse = compact_export(output, files, baseline, ledgers)
        captured = len({entry["path"].split("/")[0] for entry in files})
        extra = dict(member_pins=members, sparse=sparse)
    write_json(output / "manifest.json", {
        **extra,
        "attachment_associations": associations, "association_count": sum(map(len, associations.values())),
        "event_pins": pins, "absent_ledgers": {k: v for k, v in prior_ledgers.items() if k not in ledgers},
        "schema": 1, "threads": captured, "observed_threads": len(threads),
        "event_ledgers": ledgers, "attachment_ledgers": attachment_ledgers,
        "coverage": coverage, "missing_attachments": omitted_assets,
        "revisions": revisions, "files": files,
    })
    bb_history.verify(output)
    print(f'{omitted_assets} historical attachment references lack source bytes')


def send_export(root, previous, witness_fd, output):
    if witness_fd is not None:
        import producer_witness
        producer_witness.offer(witness_fd, "bb", (root / "manifest.json").read_bytes())
    if "accept_prefix" in previous:
        bb_history.send_suffixes(root, previous)
    with tarfile.open(fileobj=output, mode="w|") as archive:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                archive.add(path, arcname=path.relative_to(root), recursive=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--attachment-root', type=Path, action='append', default=[])
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument('--output', type=Path)
    output.add_argument('--tar', action='store_true')
    parser.add_argument('--since', type=Path, help='previous manifest, or - for stdin')
    parser.add_argument('--thread', action='append', default=[])
    parser.add_argument("--session-export", action="store_true",
                        help="Read each conversation consistently and retain explicit thread settings")
    parser.add_argument("--witness-fd", type=int, help="Inherited private session custodian socket")
    args = parser.parse_args()
    if args.witness_fd is not None and not (args.session_export and args.tar and not args.thread):
        parser.error("Witnessing requires an unfiltered session export over tar")
    os.umask(0o077)
    previous = {'schema': 1, 'revisions': {}}
    if args.since is not None:
        previous = json.load(sys.stdin) if args.since == Path('-') else json.loads(args.since.read_bytes())
        if previous.get('schema') != 1 or not isinstance(previous.get('revisions'), dict):
            raise ValueError('Expected a previous capture manifest with revision digests')
    database = args.database.resolve(strict=True)
    attachments = [root.resolve(strict=True) for root in args.attachment_root]
    if args.output:
        export(database, args.output.absolute(), attachments, previous['revisions'], set(args.thread), previous, session_export=args.session_export)
        return 0
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / 'bb'
        with redirect_stdout(sys.stderr):
            export(database, root, attachments, previous['revisions'], set(args.thread), previous, session_export=args.session_export)
        send_export(root, previous if args.session_export else {}, args.witness_fd, sys.stdout.buffer)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error, tarfile.TarError) as error:
        print(f'Historical BB export failed: {type(error).__name__}', file=sys.stderr)
        raise SystemExit(session_files.export_exit(error)) from None
