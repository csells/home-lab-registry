#!/usr/bin/env python3
"""Export readable timelines from a retained BB upgrade database."""

import argparse
from collections import Counter
from contextlib import closing, redirect_stdout
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile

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


def captured_assets(db, thread: str, project: str, output: Path | None, attachments: list[Path], tables: set[str]):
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
            destination = Path('attachments') / bb_history.identifier(identity)
            for root in attachments:
                relative = Path(project) / stored_path
                found = session_files.states(root, set(), {relative})
                if relative in found and found[relative].size == size:
                    if output:
                        session_files.require_space(output, 1024**3, size)
                    digest = session_files.read_exact(
                        root / relative, found[relative], output / destination if output else None,
                    )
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


def revision(db, metadata: tuple, tables: set[str], ledger) -> str:
    thread = metadata[0]
    digest = hashlib.sha256()

    def add(row):
        payload = json.dumps(row, ensure_ascii=False, default=lambda blob: blob.hex()).encode('utf-8')
        digest.update(len(payload).to_bytes(8, 'big'))
        digest.update(payload)

    add(metadata)
    for row in db.execute(EVENTS, (thread,)):
        add(row)
        ledger.add(row[0], row[1], row[2], json.loads(row[3]))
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
           selected: set[str], baseline=None) -> None:
    output.mkdir(mode=0o700)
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
    with (session_files.sqlite_source_copy(database, output.parent, reserve=1024**3) as source,
          closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db):
        db.execute('BEGIN')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        # Part of the revision, so a thread archived without its links is sent again.
        columns = bb_history.link_columns(db)
        threads = db.execute(f'''
            SELECT t.id, t.project_id, t.provider_id, t.title, t.created_at, t.updated_at,
                   t.environment_id, e.path, t.archived_at, t.deleted_at, t.visibility
                   {''.join(', t.' + column for column in columns)}
            FROM threads t LEFT JOIN environments e ON e.id = t.environment_id
            ORDER BY t.created_at, t.id
        ''').fetchall()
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
            thread, project, provider, title, created, updated, environment, workspace, archived, deleted, visibility, *related = metadata
            project_key = bb_history.identifier(project)
            attachments_before, missing_before = captured_assets(db, thread, project_key, None, attachments, tables)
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
            current = hashlib.sha256(json.dumps(
                [revision(db, metadata, tables, ledger), attachments_before], ensure_ascii=False,
            ).encode('utf-8')).hexdigest()
            ledgers[thread] = ledger.receipt()
            if not ledger.continuous:
                gaps.add(f"{thread} after {ledger.previous['events']} {ledger.previous['sha256'][:12]}")
            if not missing_before and previous.get(thread) == current and thread in old_pins:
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
                           **{bb_history.LINKS[column]: value for column, value in zip(columns, related)}},
                'environment': {'path': workspace},
            })
            links, missing = captured_assets(db, thread, project_key, folder, attachments, tables)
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
                    identity, sequence, kind, raw, time, scope, turn, environment, provider_thread, item, item_kind, parent = row
                    data = json.loads(raw)
                    if event_number:
                        events.write(',\n')
                    event_scope = {'kind': scope} if turn is None else {'kind': scope, 'turnId': turn}
                    json.dump({
                        'id': identity, 'seq': sequence, 'type': kind, 'data': data, 'createdAt': time,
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
            write_json(folder / 'assets.json', links)
            if missing:
                write_json(folder / 'missing-attachments.json', missing)
            captured += 1
            if count % 25 == 0 or count == len(threads):
                print(f'[{count}/{len(threads)}] Historical BB threads captured', file=sys.stderr, flush=True)
    for owner in associations.keys() - ledgers.keys():
        unresolved.update(owner + "/" + asset for asset in associations[owner])
        omitted_assets += len(associations[owner])
    coverage = {"server_provider_threads": providers}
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
    write_json(output / "manifest.json", {
        "attachment_associations": associations, "association_count": sum(map(len, associations.values())),
        "event_pins": pins, "absent_ledgers": {k: v for k, v in prior_ledgers.items() if k not in ledgers},
        "schema": 1, "threads": captured, "observed_threads": len(threads),
        "event_ledgers": ledgers, "attachment_ledgers": attachment_ledgers,
        "coverage": coverage, "missing_attachments": omitted_assets,
        "revisions": revisions, "files": files,
    })
    bb_history.verify(output)
    print(f'{omitted_assets} historical attachment references lack source bytes')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--attachment-root', type=Path, action='append', default=[])
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument('--output', type=Path)
    output.add_argument('--tar', action='store_true')
    parser.add_argument('--since', type=Path, help='previous manifest, or - for stdin')
    parser.add_argument('--thread', action='append', default=[])
    args = parser.parse_args()
    os.umask(0o077)
    previous = {'schema': 1, 'revisions': {}}
    if args.since is not None:
        previous = json.load(sys.stdin) if args.since == Path('-') else json.loads(args.since.read_bytes())
        if previous.get('schema') != 1 or not isinstance(previous.get('revisions'), dict):
            raise ValueError('Expected a previous capture manifest with revision digests')
    database = args.database.resolve(strict=True)
    attachments = [root.resolve(strict=True) for root in args.attachment_root]
    if args.output:
        export(database, args.output.absolute(), attachments, previous['revisions'], set(args.thread), previous)
        return 0
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / 'bb'
        with redirect_stdout(sys.stderr):
            export(database, root, attachments, previous['revisions'], set(args.thread), previous)
        with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as archive:
            for path in sorted(root.rglob('*')):
                if path.is_file():
                    archive.add(path, arcname=path.relative_to(root), recursive=False)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error, tarfile.TarError) as error:
        print(f'Historical BB export failed: {type(error).__name__}', file=sys.stderr)
        raise SystemExit(1) from None
