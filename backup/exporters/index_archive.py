#!/usr/bin/env python3
"""Build a CASS search index from verified agent session captures."""

import argparse
from contextlib import closing, redirect_stdout
from datetime import datetime
import fcntl
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import bb_history
import session_files
from collect_plan import VERIFIED_CAPTURE_TAG, VERIFIED_FILENAME, verification_tag

CODEX_SOURCE_LIMIT = 1024 ** 3
INDEX_FORMAT_VERSION = 3


def mirror_key(path: str) -> str:
    # Matches CASS's remotes/<source>/mirror directory convention.
    name = '_'.join(item for item in Path(path).parts if item not in {'~', '/', '.', '..'})
    value = 0xcbf29ce484222325
    for byte in path.encode('utf-8'):
        value = ((value ^ byte) * 0x100000001b3) & ((1 << 64) - 1)
    name = name.replace(" ", "_").replace("\\", "_") or "root"
    return f"{name}_{value:08x}"


def index_copy(source: Path, destination: Path, mutable: bool) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.index-copy-') as directory:
        item = Path(directory) / 'payload'
        if not mutable and source.stat().st_dev == destination.parent.stat().st_dev:
            os.link(source, item)
        else:
            shutil.copyfile(source, item)
        item.replace(destination)


def index_codex_rollout(source: Path, destination: Path) -> None:
    # CASS ignores top-level compaction snapshots when reading a Codex rollout.
    # Keep every other record and every original byte in the retained archive.
    destination.parent.mkdir(parents=True, exist_ok=True)
    omitted = 0
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.index-copy-') as directory:
        projection = Path(directory) / 'rollout.jsonl'
        with source.open('rb') as raw, projection.open('wb') as output:
            for line in raw:
                record = json.loads(line) if line.strip() else None
                if isinstance(record, dict) and record.get('type') == 'compacted':
                    omitted += 1
                else:
                    output.write(line)
        if projection.stat().st_size > CODEX_SOURCE_LIMIT:
            raise RuntimeError('Codex rollout still exceeds the CASS limit after projection')
        projection.replace(destination)
    print(f'Prepared an oversized Codex rollout for search by omitting {omitted} compaction snapshots', flush=True)


def mirror_target(mirror: Path, file: str, roots: list[Path]) -> Path:
    path = session_files.relative_path(file)
    for root in roots:
        if path.is_relative_to(root):
            return mirror / mirror_key(f"~/{root.as_posix()}") / path.relative_to(root)
    return mirror / mirror_key("~") / path


def conversation_index_file(file: str) -> str:
    # The Goose connector recognizes a sessions directory by its direct JSONL children.
    path = Path(file)
    return (path.parent.parent / path.name).as_posix()


def import_native(origin: Path, mirror: Path, roots: list[Path], *, scratch: Path) -> None:
    session_files.verify(origin, scratch=scratch)
    manifest = json.loads((origin / 'manifest.json').read_bytes())
    databases = set(manifest['sqlite_databases'])
    mutable = databases | {f'{db}{suffix}' for db in databases for suffix in ('-wal', '-journal')}
    for item in manifest['files']:
        file = item['path']
        index_file = (conversation_index_file(file)
                      if file in manifest.get('conversation_folders', {}) else file)
        destination = mirror_target(mirror, index_file, roots)
        if (file.startswith(('.codex/sessions/', '.codex/archived_sessions/'))
                and file.endswith('.jsonl') and item['bytes'] > CODEX_SOURCE_LIMIT):
            index_codex_rollout(origin / file, destination)
        else:
            index_copy(origin / file, destination, file in mutable)
        if file.startswith('.bb/pi-bridge-sessions/'):
            relative = Path(file).relative_to('.bb/pi-bridge-sessions')
            pi_path = (Path('.pi/agent/sessions/bb-bridge') / relative).as_posix()
            index_copy(origin / file, mirror_target(mirror, pi_path, roots), False)
    included = {item['path'] for item in manifest['files']}
    for sidecar in mutable - (included | databases):
        mirror_target(mirror, sidecar, roots).unlink(missing_ok=True)
    for db in databases:
        mirror_target(mirror, f'{db}-shm', roots).unlink(missing_ok=True)
        # Give CASS a self-contained input. Only the private index copy is modified.
        with closing(sqlite3.connect(mirror_target(mirror, db, roots))) as connection:
            result = connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            if result[0] != 0:
                raise RuntimeError('Could not fold the SQLite journal into the index copy')


def record_locations(locations: dict, kind: str, origin: Path, archived: Path,
                     snapshot: str, mirror: Path, roots: list[Path]) -> None:
    manifest = json.loads((origin / 'manifest.json').read_bytes())
    entries = {item['path']: item for item in manifest['files']}
    if kind == 'bb':
        threads = {}
        for file, item in entries.items():
            thread, relative = file.split('/', 1)
            threads.setdefault(thread, []).append(dict(item, path=relative))
        for thread, files in threads.items():
            key = str(origin / thread / 'transcript.md')
            locations[key] = {'snapshot': snapshot, 'root': str(archived / thread), 'files': files}
        return
    folders = manifest.get('conversation_folders', {})
    grouped = {folder: [] for folder in folders.values()}
    for file, item in entries.items():
        for parent in Path(file).parents:
            if parent.as_posix() in grouped:
                grouped[parent.as_posix()].append(dict(item, path=Path(file).relative_to(parent).as_posix()))
                break
    for file, item in entries.items():
        if file in folders:
            folder = folders[file]
            locations[str(mirror_target(mirror, conversation_index_file(file), roots))] = {
                'snapshot': snapshot, 'root': str(archived / folder), 'files': grouped[folder],
            }
            continue
        journals = [entries[file + suffix] for suffix in ('-wal', '-journal') if file + suffix in entries]
        record = {'snapshot': snapshot, 'root': str(archived), 'files': [item, *journals]}
        locations[str(mirror_target(mirror, file, roots))] = record
        if file.startswith('.bb/pi-bridge-sessions/'):
            relative = Path(file).relative_to('.bb/pi-bridge-sessions')
            pi_path = (Path('.pi/agent/sessions/bb-bridge') / relative).as_posix()
            locations[str(mirror_target(mirror, pi_path, roots))] = record


def restore_hit(config: dict, index: Path, result_path: Path, target: Path,
                asset: Path | None = None) -> None:
    locations = json.loads((index / 'payload-locations.json').read_bytes())
    record = next((locations[str(path)] for path in (result_path, *result_path.parents)
                   if str(path) in locations), None)
    if record is None:
        raise ValueError('This search result has no mapping to a retained snapshot')
    snapshot = record['snapshot']
    root = Path(record['root'])
    if not re.fullmatch(r'[0-9a-f]{64}', snapshot) or not root.is_absolute() or '..' in root.parts:
        raise ValueError('Invalid archived result location')
    files = record['files']
    if asset is not None:
        files = [entry for entry in files if entry['path'] == asset.as_posix()]
        if not files:
            raise ValueError('That asset is absent from the archived result')
    cached = index.parent / 'captures' / snapshot / root.relative_to('/')
    target.mkdir(mode=0o700)
    try:
        for item in files:
            path = session_files.relative_path(item['path'])
            destination = target / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open('xb') as out:
                stored = cached / path
                if stored.is_file() and stored.resolve() == stored.absolute():
                    with stored.open('rb') as file:
                        shutil.copyfileobj(file, out)
                else:
                    subprocess.run([*config['restic_command'], 'dump', snapshot, str(root / path)],
                                   stdout=out, check=True, timeout=600)
            with destination.open('rb') as file:
                if (destination.stat().st_size != item['bytes']
                        or hashlib.file_digest(file, 'sha256').hexdigest() != item['sha256']):
                    raise RuntimeError('Retrieved search result differs from the source manifest')
    except BaseException:
        shutil.rmtree(target)
        raise
    print(f"Opened {len(files)} verified files from archive snapshot {snapshot[:12]}")


def restore_index(config: dict, snapshot: str, work: Path) -> None:
    if not re.fullmatch(r'[0-9a-f]{64}', snapshot):
        raise ValueError('Expected a full restic snapshot ID')
    plan = config['index_plan']
    archived = Path(plan['root'])
    if not archived.is_absolute() or '..' in archived.parts or len(archived.parts) < 2:
        raise ValueError('Expected the absolute search work path from the backup plan')
    restic = config['restic_command']
    summary = json.loads(subprocess.check_output([*restic, 'cat', 'snapshot', snapshot], timeout=600))
    expected_paths = {str(archived / 'index'), str(archived / 'indexed-snapshots.json')}
    if plan['tag'] not in (summary.get('tags') or []) or set(summary['paths']) != expected_paths:
        raise ValueError('Snapshot is outside the configured search index plan')

    work.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(dir=work) as directory:
            restored = Path(directory)
            subprocess.run([*restic, 'restore', snapshot, '--verify', '--target', restored],
                           check=True, timeout=21600, stdout=sys.stderr)
            archive = restored / archived.relative_to('/')
            index = archive / 'index'
            if not (index / 'agent_search.db').is_file() or (index / 'remotes').exists():
                raise ValueError('Expected a restored CASS index without source mirrors')
            for name in ('.lexical-rebuild-state.json', '.lexical-published-state.json'):
                path = index / 'index/v9-quill' / name
                state = json.loads(path.read_bytes())
                if (state['version'] != 3 or not state['completed']
                        or state['db']['db_path'] != str(archived / 'index/agent_search.db')):
                    raise ValueError('Restored CASS checkpoint is incomplete or has an incompatible format')
                state['db']['db_path'] = str(work / 'index/agent_search.db')
                # The original device/inode cannot identify a verified restore.
                # Let CASS validate its canonical content fingerprint on first search.
                state['resume_binding'] = None
                path.write_text(json.dumps(state) + '\n')
            index.rename(work / 'index')
            (archive / 'indexed-snapshots.json').rename(work / 'indexed-snapshots.json')
    except BaseException:
        shutil.rmtree(work)
        raise
    print(work / 'index')


def build(config: dict, work: Path, captures: list[Path], replay: bool) -> None:
    cass = Path(config['cass']).resolve(strict=True)
    importer = Path(config['cass_native_backup']).resolve(strict=True)
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    if work.stat().st_mode & 0o077:
        raise ValueError('Use a private search workspace')
    sources = config['sources']
    data = work / 'index'
    config_home = work / 'config'
    private = config_home / 'cass'
    private.mkdir(parents=True, exist_ok=True)
    home = work / 'home'
    home.mkdir(exist_ok=True)
    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(config_home),
               XDG_DATA_HOME=str(work / 'data'), CASS_RAW_MIRROR='0', CASS_AUTO_REFRESH='0',
               CASS_CODEX_MAX_SOURCE_BYTES=str(CODEX_SOURCE_LIMIT))
    with (work / 'index.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        indexed = work / 'indexed-snapshots.json'
        if indexed.exists() and not (data / 'agent_search.db').is_file():
            raise RuntimeError('Archive index database is missing. Replay into a fresh workspace.')
        seen = set(json.loads(indexed.read_bytes())) if indexed.exists() else set()
        restored = restore_captures(config, work, seen) if replay else iter(())
        inputs = chain(((None, capture) for capture in captures), restored)
        first = next(inputs, None)
        catalog = data / 'payload-locations.json'
        locations = json.loads(catalog.read_bytes()) if catalog.exists() else {}
        if first is None:
            if not indexed.exists():
                raise RuntimeError('No retained capture snapshots are available to index')
            print('Search index already contains every retained snapshot', flush=True)
            return
        sections = {}
        aliases_path = data / 'source-aliases.json'
        aliases = json.loads(aliases_path.read_bytes()) if aliases_path.exists() else {}

        def add_remote(name: str, settings: dict) -> None:
            paths = ['~', *(f'~/{path}' for path in settings.get('index_roots', []))]
            sections[name] = '\n'.join([
                '[[sources]]', f'name = {json.dumps(name)}', 'type = "ssh"',
                f'host = {json.dumps(settings["host"])}', f'paths = {json.dumps(paths)}',
                f'platform = {json.dumps(settings["platform"])}',
            ])

        for name, settings in sources.items():
            if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
                raise ValueError('Invalid source ID')
            if settings['kind'] == 'native':
                if (data / 'remotes' / name / 'mirror').is_dir():
                    add_remote(name, settings)
                for alias in aliases.get(name, []):
                    add_remote(alias, settings)
            elif settings['kind'] != 'bb':
                raise ValueError('Invalid search source kind')
        for snapshot, capture in chain((first,), inputs):
            for name, settings in sources.items():
                origin = capture / name
                if not origin.is_dir():
                    continue
                print(f'Index input {capture.name}/{name}', flush=True)
                mirror_source = name
                if (snapshot is not None and settings['kind'] == 'native'
                        and settings.get('preserve_revisions')):
                    mirror_source = f'{name}--{snapshot}'
                    if mirror_source in sources:
                        raise ValueError('Archive revision source collides with a configured source')
                mirror = data / 'remotes' / mirror_source / 'mirror'
                roots = [session_files.relative_path(path) for path in settings.get('index_roots', [])]
                if settings['kind'] == 'bb':
                    subprocess.run([importer, '--data-dir', data, 'import-bb', '--source-id', name,
                                    '--source-host', settings['host'], origin], check=True, env=env)
                else:
                    import_native(origin, mirror, roots, scratch=work)
                    if mirror.is_dir():
                        if mirror_source != name:
                            aliases.setdefault(name, []).append(mirror_source)
                        add_remote(mirror_source, settings)
                if snapshot is not None:
                    archived = Path('/') / origin.relative_to(work / 'captures' / snapshot)
                    record_locations(locations, settings['kind'], origin, archived, snapshot, mirror, roots)
            if snapshot is not None:
                seen.add(snapshot)
                if not config.get('cache_readback', True):
                    shutil.rmtree(work / 'captures' / snapshot)
        (private / 'sources.toml').write_text('\n\n'.join(sections.values()) + '\n')
        subprocess.run([cass, 'index', '--data-dir', data, '--full', '--json'], check=True, env=env)
        if replay:
            temporary_catalog = catalog.with_suffix('.pending')
            temporary_catalog.write_text(json.dumps(locations) + '\n')
            temporary_catalog.replace(catalog)
            pending_aliases = aliases_path.with_suffix('.pending')
            pending_aliases.write_text(json.dumps(aliases) + '\n')
            pending_aliases.replace(aliases_path)
            pending = indexed.with_suffix('.pending')
            pending.write_text(json.dumps(sorted(seen)) + '\n')
            pending.replace(indexed)



def archive_snapshots(config: dict) -> dict[str, tuple[datetime, Path]]:
    restic = config['restic_command']
    plans = config['capture_plans']
    matches = {}
    for plan in plans:
        root = Path(plan['root'])
        if not root.is_absolute() or '..' in root.parts or len(root.parts) < 2:
            raise ValueError('Expected an absolute capture path from the backup plan')
        pinned = plan.get('snapshot')
        if pinned is not None:
            if not re.fullmatch(r'[0-9a-f]{64}', pinned) or 'tag' in plan:
                raise ValueError('Use one full snapshot ID or one tag for an archive source')
            selector = [pinned]
        else:
            selector = ['--tag', plan['tag']]
        archive = plan.get('verification_archive')
        qualified = None
        if archive is not None:
            if pinned is not None:
                raise ValueError('Configure verification receipts on a scheduled capture tag')
            qualified = qualified_snapshots(restic, archive)
        result = subprocess.run([*restic, 'snapshots', '--json', *selector],
                                check=True, stdout=subprocess.PIPE, timeout=600)
        snapshots = json.loads(result.stdout)
        if pinned is not None and [entry['id'] for entry in snapshots] != [pinned]:
            raise ValueError('Pinned archive snapshot is missing or does not match')
        for snapshot in snapshots:
            identity = snapshot['id']
            if not re.fullmatch(r'[0-9a-f]{64}', identity) or identity in matches:
                raise ValueError('Invalid or ambiguous archive snapshot ID')
            if not all(Path(path).is_relative_to(root) for path in snapshot['paths']):
                raise ValueError('Retained snapshot paths differ from the configured capture plan')
            if qualified is None or identity in qualified:
                matches[identity] = (datetime.fromisoformat(snapshot['time']), root)
            else:
                print(f'Excluding capture {identity[:12]} without a verification receipt',
                      file=sys.stderr, flush=True)
    return matches


def qualified_snapshots(restic: list[str], archive: str) -> set[str]:
    records = json.loads(subprocess.check_output(
        [*restic, 'snapshots', '--json', '--tag', verification_tag(archive)], timeout=600,
    ))
    qualified = set()
    for record in records:
        references = [tag.removeprefix(VERIFIED_CAPTURE_TAG) for tag in record.get('tags', [])
                      if tag.startswith(VERIFIED_CAPTURE_TAG)]
        if (record['paths'] != [f'/{VERIFIED_FILENAME}'] or len(references) != 1
                or not re.fullmatch(r'[0-9a-f]{64}', references[0])):
            raise ValueError('Invalid archive verification snapshot')
        qualified.add(references[0])
    return qualified


def restore_captures(config: dict, work: Path, seen: set[str]):
    restic = config['restic_command']
    matches = {key: value for key, value in archive_snapshots(config).items() if key not in seen}
    destinations = work / 'captures'
    destinations.mkdir(exist_ok=True)
    for snapshot, (_, root) in sorted(matches.items(), key=lambda item: (item[1][0], item[0])):
        path = destinations / snapshot
        if not path.exists():
            print(f'Restoring retained capture {snapshot[:12]} for CASS', flush=True)
            with tempfile.TemporaryDirectory(dir=destinations) as directory:
                incoming = Path(directory)
                subprocess.run([*restic, 'restore', snapshot, '--target', incoming, '--verify'],
                               check=True, timeout=21600)
                incoming.rename(path)
        capture = path / root.relative_to('/')
        names = {name for name in config['sources'] if (capture / name / 'manifest.json').is_file()}
        if not names:
            raise RuntimeError('Retained snapshot has no configured source manifests')
        receipt = capture / 'capture.json'
        if receipt.is_file():
            contents = json.loads(receipt.read_bytes())
            if contents['schema'] != 1 or contents['sources'].keys() != names:
                raise RuntimeError('Retained capture differs from its declared source set')
            for name in names:
                digest = hashlib.sha256((capture / name / 'manifest.json').read_bytes()).hexdigest()
                if digest != contents['sources'][name]['sha256']:
                    raise RuntimeError('Retained source manifest differs from its capture receipt')
        yield snapshot, capture


def published_generation(root: Path) -> tuple[Path, str]:
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError('Use a private workspace for published indexes')
    pointer = json.loads((root / 'current-generation.json').read_bytes())
    if not re.fullmatch(r'generation-[a-zA-Z0-9_]+', pointer['name']):
        raise ValueError('Invalid archive generation name')
    generation = root / pointer['name']
    if generation.is_symlink() or not (generation / 'indexed-snapshots.json').is_file():
        raise ValueError('Published archive generation is missing')
    return generation, pointer['config_digest']


def retire_generations(root: Path, current: Path, keep: int) -> None:
    previous = json.loads((root / 'current-generation.json').read_bytes()).get('previous')
    completed = []
    for path in root.glob('generation-*'):
        marker = path / '.archive-generation'
        if (path.is_dir() and not path.is_symlink() and path != current
                and re.fullmatch(r'generation-[a-zA-Z0-9_]+', path.name)
                and marker.is_file() and not marker.is_symlink()
                and marker.read_bytes() == b'archive-generation-v1\n'):
            completed.append((marker.stat().st_mtime_ns, path))
    completed.sort(key=lambda item: (item[1].name == previous, *item), reverse=True)
    for _, path in completed[keep - 1:]:
        shutil.rmtree(path)
        print(f'Retired derived archive index {path.name}', flush=True)


def publish_generation(config: dict, root: Path, keep: int | None = None,
                       min_free_bytes: int | None = None) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError('Use a private workspace for published indexes')
    digest = hashlib.sha256(json.dumps([INDEX_FORMAT_VERSION, config], sort_keys=True).encode()).hexdigest()
    pointer = root / 'current-generation.json'
    with (root / 'publish.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snapshots = set(archive_snapshots(config))
        previous = None
        indexed = set()
        if pointer.exists():
            previous, previous_digest = published_generation(root)
            indexed = set(json.loads((previous / 'indexed-snapshots.json').read_bytes()))
            if not indexed <= snapshots:
                raise ValueError('Previously indexed snapshots are missing from the replay configuration')
            if (indexed == snapshots and previous_digest == digest
                    and (previous / 'index' / 'agent_search.db').is_file()):
                if keep is not None:
                    with (root / 'generation-read.lock').open('a') as readers:
                        fcntl.flock(readers, fcntl.LOCK_EX)
                        retire_generations(root, previous, keep)
                print('Published archive index already contains every retained snapshot', flush=True)
                return
        if min_free_bytes is not None:
            free = shutil.disk_usage(root).free
            if free < min_free_bytes:
                raise ValueError(f'Archive index needs {min_free_bytes} bytes of free space to rebuild; '
                                 f'{free} bytes available in {root}')
        generation = Path(tempfile.mkdtemp(prefix='generation-', dir=root))
        try:
            if config.get('cache_readback', True) and previous is not None and (previous / 'captures').is_dir():
                shutil.copytree(previous / 'captures', generation / 'captures', copy_function=os.link)
            build(config, generation, [], True)
            replayed = set(json.loads((generation / 'indexed-snapshots.json').read_bytes()))
            if not indexed <= replayed:
                raise ValueError('Previously indexed snapshots disappeared during replay')
            (generation / '.archive-generation').write_bytes(b'archive-generation-v1\n')
            pending = pointer.with_suffix('.pending')
            with pending.open('w') as stream:
                stream.write(json.dumps({'name': generation.name, 'config_digest': digest,
                                         'previous': previous.name if previous is not None else None}) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            shutil.rmtree(generation)
            raise
        pending.replace(pointer)
        fd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if keep is not None:
            with (root / 'generation-read.lock').open('a') as readers:
                fcntl.flock(readers, fcntl.LOCK_EX)
                retire_generations(root, generation, keep)
        print(f'Published archive index {generation.name}', flush=True)


def search_index(config: dict, work: Path, args: argparse.Namespace) -> int:
    index = work / 'index'
    if not (index / 'agent_search.db').is_file():
        raise ValueError('The archive search index is missing')
    command = [config['cass'], 'search', '--data-dir', index, '--robot', '--mode', 'lexical']
    aliases_path = index / 'source-aliases.json'
    aliases = json.loads(aliases_path.read_bytes()) if aliases_path.exists() else {}
    sources = list(dict.fromkeys(
        name for source in args.source for name in (source, *aliases.get(source, []))
    ))
    session_paths = None
    if len(sources) == 1:
        command.append(f'--source={sources[0]}')
    elif sources:
        placeholders = ','.join('?' for _ in sources)
        database = index / 'agent_search.db'
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
            paths = [row[0] for row in db.execute(
                f'SELECT DISTINCT source_path FROM conversations WHERE source_id IN ({placeholders})', sources,
            )]
        if not paths:
            print(json.dumps({'hits': []}))
            return 0
        if any('\n' in path or '\r' in path for path in paths):
            raise ValueError('Archive source filter cannot represent a multiline session path')
        session_paths = ('\n'.join(paths) + '\n').encode()
        command.extend(('--sessions-from', '-'))
    for name in ('agent', 'workspace'):
        for value in getattr(args, name):
            command.append(f'--{name}={value}')
    for name in ('days', 'since', 'until'):
        value = getattr(args, name)
        if value is not None:
            command.append(f'--{name}={value}')
    input_args = {'stdin': subprocess.DEVNULL} if session_paths is None else {'input': session_paths}
    return subprocess.run([*command, '--', args.search], **input_args,
                          env=dict(os.environ, CASS_AUTO_REFRESH='0', CASS_RAW_MIRROR='0')).returncode


def open_hit(config: dict, work: Path, result: Path, asset: str | None, *, output: Path | None = None) -> None:
    if work.is_symlink() or work.stat().st_mode & 0o077:
        raise ValueError('Use a private archive search workspace')
    relative = session_files.relative_path(asset) if asset is not None else None
    folder = Path(tempfile.mkdtemp(prefix='result-', dir=output or work))
    target = folder / 'files'
    try:
        with redirect_stdout(sys.stderr):
            restore_hit(config, work / 'index', result, target, relative)
        chosen = target / relative if relative is not None else target / 'transcript.md'
    except BaseException:
        shutil.rmtree(folder)
        raise
    print(chosen if chosen.is_file() else target)



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--work', required=True, type=Path)
    parser.add_argument('--from-restic', action='store_true', help='replay the configured retained snapshots')
    parser.add_argument('--published', action='store_true', help='publish or query a fresh archive index generation')
    parser.add_argument('--keep-generations', type=int, help='retain this many managed published indexes (minimum two)')
    parser.add_argument('--min-free-bytes', type=int, help='free space required before building a published generation')
    parser.add_argument('capture', nargs='*', type=Path, help='restored capture directories, oldest first')
    parser.add_argument('--restore-index', metavar='SNAPSHOT', help='restore a verified searchable CASS index')
    parser.add_argument('--restore-hit', type=Path, help='CASS search result source_path')
    parser.add_argument('--target', type=Path, help='new private directory for a restored search result')
    parser.add_argument('--search', metavar='QUERY', help='search the local archive index')
    parser.add_argument('--source', action='append', default=[], help='filter search by source ID')
    parser.add_argument('--agent', action='append', default=[], help='filter search by agent')
    parser.add_argument('--workspace', action='append', default=[], help='filter search by recorded project workspace path')
    parser.add_argument('--days', type=int, help='search within the last N days')
    parser.add_argument('--since', help='inclusive lower date filter passed to CASS')
    parser.add_argument('--until', help='upper date filter passed to CASS')
    parser.add_argument('--open', type=Path, metavar='SOURCE_PATH', help='open an archived search result in WORK')
    parser.add_argument('--asset', metavar='PATH', help='select an attachment or output relative to the result')
    args = parser.parse_args()
    if sum((args.from_restic, bool(args.capture), bool(args.restore_hit), bool(args.restore_index),
            args.search is not None, bool(args.open))) != 1:
        parser.error('choose one archive operation or supply retained capture directories')
    if bool(args.restore_hit) != bool(args.target):
        parser.error('--restore-hit requires --target')
    if args.search is None and (args.source or args.agent or args.workspace
                                or any(value is not None for value in (args.days, args.since, args.until))):
        parser.error('search filters require --search')
    if args.days is not None and not 0 <= args.days <= 2**32 - 1:
        parser.error('--days must be a nonnegative 32-bit integer')
    if args.asset is not None and not args.open:
        parser.error('--asset requires --open')
    if args.keep_generations is not None and (not args.published or not args.from_restic or args.keep_generations < 2):
        parser.error('--keep-generations requires --published --from-restic and a limit of at least two')
    if args.min_free_bytes is not None and (not args.published or not args.from_restic or args.min_free_bytes < 1):
        parser.error('--min-free-bytes requires --published --from-restic and a positive byte count')
    os.umask(0o077)
    config = json.loads(args.config.read_bytes())
    if args.published:
        root = args.work.absolute()
        if args.from_restic:
            publish_generation(config, root, args.keep_generations, args.min_free_bytes)
            return 0
        if args.search is None and not args.open:
            parser.error('--published requires --from-restic, --search or --open')
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise ValueError('Use a private workspace for published indexes')
        with (root / 'generation-read.lock').open('a') as readers:
            fcntl.flock(readers, fcntl.LOCK_SH)
            work, _ = published_generation(root)
            if args.search is not None:
                return search_index(config, work, args)
            absolute = args.open.absolute()
            if absolute != root and absolute.is_relative_to(root):
                past = root / absolute.relative_to(root).parts[0]
                if re.fullmatch(r'generation-[a-zA-Z0-9_]+', past.name):
                    if past.is_symlink() or not (past / 'indexed-snapshots.json').is_file():
                        raise ValueError('Search result generation was retired; search the current index again')
                    work = past
            open_hit(config, work, args.open, args.asset, output=root)
            return 0
    if args.search is not None:
        return search_index(config, args.work, args)
    if args.open:
        open_hit(config, args.work.absolute(), args.open, args.asset)
    elif args.restore_hit:
        restore_hit(config, args.work / 'index', args.restore_hit, args.target)
    elif args.restore_index:
        restore_index(config, args.restore_index, args.work.absolute())
    else:
        build(config, args.work.absolute(), [path.resolve(strict=True) for path in args.capture], args.from_restic)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f'Archive indexing failed: {error}', file=sys.stderr)
        raise SystemExit(1) from None
