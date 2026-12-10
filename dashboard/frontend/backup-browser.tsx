import { useEffect, useState } from 'react';

type Location = { pin?: string; history?: string; collection?: string; query?: string; repo?: string; plan?: string; snapshot?: string; path?: string; member?: string; file?: string; chunk?: string };
type Row = { pin?: string; name: string; kind: string; repo?: string; plan?: string; id?: string; time?: string; tags?: string[]; root?: string; path?: string; bytes?: number };
type Result = { entries?: Row[]; total?: number; kind?: string; text?: string; more?: boolean; bytes?: number; data?: string; mime?: string; message?: string; error?: string };

const archive = 'agent-conversation-archive';
const collectionRoot = { collection: '1', path: '/' };
const snapshotHistory = { repo: archive, plan: archive, history: '1' };

function isSessionArchive(row: Location | Row) {
  return row.repo === archive && row.plan === archive;
}

function readLocation(): Location {
  const query = new URLSearchParams(location.hash.split('?')[1]);
  const state: Location = {};
  for (const key of ['pin','history','collection','query','repo','plan','snapshot','path','member','file','chunk'] as const) {
    const value = query.get(key);
    if (value !== null) state[key] = value;
  }
  if (isSessionArchive(state) && !state.snapshot && !state.history) return collectionRoot;
  return state;
}

function href(state: Location) {
  const query = new URLSearchParams(state).toString();
  return '#backups' + (query ? '?' + query : '');
}

function size(bytes?: number) {
  if (bytes == null) return '';
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 ** 2) return (bytes / 1024).toFixed(1) + ' KiB';
  return (bytes / 1024 ** 2).toFixed(1) + ' MiB';
}

function parts(path: string | undefined) {
  return (path || '').split('/').filter(Boolean);
}

function crumbTrail(at: Location): [string, Location][] {
  const crumbs: [string, Location][] = [['All backups', {}]];
  if (at.collection) {
    let path = '';
    crumbs.push(['agent-sessions', { ...collectionRoot, collection: at.collection }]);
    for (const part of parts(at.path)) {
      path += '/' + part;
      crumbs.push([part, { collection: at.collection, path }]);
    }
    if (at.query) crumbs.push(['Search results', at]);
    return crumbs;
  }
  if (!at.repo) return crumbs;
  const plan = isSessionArchive(at) ? snapshotHistory : { repo: at.repo, plan: at.plan ?? '' };
  if (isSessionArchive(at)) crumbs.push(['agent-sessions', collectionRoot]);
  crumbs.push([isSessionArchive(at) ? 'Snapshot history' : at.plan || at.repo + ' · other', plan]);
  if (!at.snapshot) return crumbs;
  const snapshot = { ...plan, snapshot: at.snapshot };
  crumbs.push([at.snapshot.slice(0, 8), { ...snapshot, path: '/' }]);
  let path = '';
  for (const part of parts(at.path)) {
    path += '/' + part;
    crumbs.push([part, { ...snapshot, path, ...(at.member !== undefined && path === at.path ? { member: '/' } : {}) }]);
  }
  let member = '';
  for (const part of parts(at.member)) {
    member += '/' + part;
    crumbs.push([part, { ...snapshot, path: at.path, member }]);
  }
  return crumbs;
}

function destination(at: Location, row: Row): Location {
  if (isSessionArchive(row)) return collectionRoot;
  if (row.repo) return { repo: row.repo, plan: row.plan ?? '' };
  if (row.id) return { repo: at.repo!, plan: at.plan ?? '', snapshot: row.id, path: row.root || '/' };
  const target: Location = at.member !== undefined ? { ...at, member: row.path! } : { ...at, path: row.path! };
  delete target.query;
  if (row.kind === 'archive') target.member = '/';
  if (row.kind === 'file') { target.file = '1'; if (row.pin) target.pin = row.pin; }
  return target;
}

function Picture({ result, name }: { result: Result; name: string }) {
  const [url, setUrl] = useState('');
  useEffect(() => {
    const bytes = Uint8Array.from(atob(result.data!), c => c.charCodeAt(0));
    const src = URL.createObjectURL(new Blob([bytes], { type: result.mime }));
    setUrl(src);
    return () => URL.revokeObjectURL(src);
  }, [result]);
  return url ? <img src={url} alt={name} className="snapshot-image"/> : null;
}

export function BackupBrowser() {
  const [at, setAt] = useState(readLocation);
  const [query, setQuery] = useState(at.query || '');
  const [filter, setFilter] = useState('');
  const [offset, setOffset] = useState(0);
  const [retry, setRetry] = useState(0);
  const [response, setResponse] = useState<{ key: string; value: Result }>();
  useEffect(() => {
    const restore = () => { const next = readLocation(); setAt(next); setQuery(next.query || ''); setOffset(0); setFilter(''); };
    window.addEventListener('hashchange', restore);
    return () => window.removeEventListener('hashchange', restore);
  }, []);
  const op = at.collection ? (at.file ? 'collection-preview' : at.query ? 'collection-search' : 'collection-list') : !at.repo ? 'roots' : !at.snapshot ? 'versions' : at.file ? 'preview' : 'list';
  const rootList = op === 'roots';
  const serverFilter = rootList ? '' : filter;
  const request = JSON.stringify({ op, ...at, chunk: Number(at.chunk || 0), filter: serverFilter, offset: rootList ? 0 : offset });
  const key = request + ':' + retry;
  useEffect(() => {
    const controller = new AbortController();
    const task = window.setTimeout(async () => {
      try {
        async function fetchPage(body: string): Promise<Result> {
          const res = await fetch('api/backups/browse', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            cache: 'no-store', body, signal: controller.signal });
          if (!res.ok) throw new Error(res.status === 404 ? 'The backup browser is not configured on this dashboard.' :
            res.status === 429 ? 'Other backup reads are in progress. Try again shortly.' : 'The backup service could not complete this request.');
          return res.json();
        }
        const value = await fetchPage(request);
        if (rootList && value.entries) {
          while (value.entries.length < (value.total ?? 0)) {
            const more = await fetchPage(JSON.stringify({ ...JSON.parse(request), offset: value.entries.length }));
            if (!more.entries?.length) throw new Error(more.error || 'Backup folder list changed. Try again.');
            value.entries.push(...more.entries);
          }
        }
        if (!controller.signal.aborted) setResponse({ key, value });
      } catch (e) {
        if (!controller.signal.aborted) setResponse({ key, value: { error: e instanceof Error ? e.message : 'Backup read failed.' } });
      }
    }, serverFilter ? 300 : 0);
    return () => { clearTimeout(task); controller.abort(); };
  }, [key, request, rootList, serverFilter]);
  let result = response?.key === key ? response.value : undefined;
  if (rootList && result?.entries) {
    const term = filter.toLowerCase();
    const entries = result.entries.map(row => isSessionArchive(row) ? { ...row, name: 'agent-sessions' } : row)
      .filter(row => row.name.toLowerCase().includes(term) || (isSessionArchive(row) && archive.includes(term)))
      .sort((a, b) => a.name.localeCompare(b.name));
    result = { ...result, entries: entries.slice(offset, offset + 200), total: entries.length };
  }
  const crumbs = crumbTrail(at);
  const chunk = Number(at.chunk || 0);
  const name = crumbs[crumbs.length - 1][0];
  return <section className="snapshot-browser" aria-label="Backup file browser">
    <div className="snapshot-heading"><div><h2>Backup files</h2>
      {!at.collection && <p>{op === 'roots' ? 'Choose a backup folder to browse.' : op === 'versions' ? 'Choose a snapshot to inspect its captured files.' :
        'Viewing files from the selected snapshot.'}</p>}</div>
      {!at.file && (at.collection ? <form role="search" onSubmit={e => {
        e.preventDefault();
        const term = query.trim();
        if (!term || term.length >= 2) location.hash = href({ collection: at.collection, path: at.path, ...(term && { query: term }) });
      }}><input type="search" aria-label="Search conversations in this folder" placeholder="Search conversations…"
        enterKeyHint="search" minLength={2} maxLength={256} value={query} onChange={e => setQuery(e.target.value)} /></form> :
        <input type="search" aria-label="Filter backup entries" placeholder={op === 'versions' ? 'Filter dates, tags or IDs…' : 'Filter names…'}
          value={filter} onChange={e => { setFilter(e.target.value); setOffset(0); }} />)}</div>
    <div className="snapshot-panel">
      <div className="snapshot-crumbs" aria-label="Backup path">{crumbs.map(([label, target], i) =>
        <span key={i}>{i > 0 && <span aria-hidden="true"> / </span>}{i + 1 === crumbs.length ? <strong>{label}</strong> : <a href={href(target)}>{label}</a>}</span>)}</div>
      <div role="status" aria-live="polite">{!result && <p className="snapshot-note">Reading backup…</p>}
        {result?.error && <p className="snapshot-note">{result.error} <button className="text-button" onClick={() => setRetry(v => v + 1)}>Retry</button></p>}</div>
      {result?.entries && <><p className="snapshot-count">{result.total} {op === 'roots' ? 'backup folders' : op === 'versions' ? 'snapshots' : 'entries'}</p>
        {result.entries.length === 0 && <p className="snapshot-note">{filter || at.query ? 'No matches in this folder.' : 'This folder is empty.'}</p>}
        <ul className="snapshot-list">{result.entries.map(row => {
          const isFile = row.kind === 'file';
          const main = row.time ? new Date(row.time).toLocaleString() : row.name;
          const subtitle = row.pin ? 'File version ' + row.pin.slice(0, 12) : row.id ? [row.id.slice(0, 8), ...(row.tags || [])].join(' · ') : row.repo ? 'Repository · ' + row.repo : '';
          const linked = ['plan', 'manual', 'dir', 'archive', 'file', 'snapshot'].includes(row.kind);
          const body = <><span className={'snapshot-symbol ' + (isFile ? 'document' : 'folder')} aria-hidden="true">{isFile ? '≡' : ''}</span>
            <span className="snapshot-name"><b>{main}</b>{subtitle && <small>{subtitle}</small>}</span>
            <span className="snapshot-detail">{row.kind === 'dir' ? 'Folder' : row.kind === 'archive' ? 'Archive' : size(row.bytes) || (linked ? '' : row.kind)}</span>
            {linked && <span aria-hidden="true">›</span>}</>;
          return <li key={row.pin ? row.path + row.pin : row.id || row.path || row.name}>{linked ? <a href={href(destination(at, row))}>{body}</a> : <span>{body}</span>}</li>;
        })}</ul>
        {(offset > 0 || offset + result.entries.length < (result.total || 0)) && <div className="snapshot-page">
          <button disabled={!offset} className="button secondary" onClick={() => setOffset(Math.max(0,offset-200))}>Previous</button>
          <span>{offset + 1}–{offset + result.entries.length} of {result.total}</span>
          <button disabled={offset + result.entries.length >= (result.total || 0)} className="button secondary" onClick={() => setOffset(offset + 200)}>Next</button></div>}</>}
      {result?.kind && <div className="snapshot-preview"><p>{size(result.bytes)}{result.kind === 'text' && (chunk > 0 || result.more) && ' · Page ' + (chunk + 1) + ' of ' + Math.ceil((result.bytes || 0) / 524288)}</p>
        {result.kind === 'image' ? <Picture result={result} name={name}/> : result.kind === 'text' ? <pre>{result.text || '(empty file)'}</pre> : <p>{result.message}</p>}
        {result.kind === 'text' && (chunk > 0 || result.more) && <nav className="snapshot-page" aria-label="Text pages">
          {chunk > 0 && <a href={href({ ...at, chunk: String(chunk - 1) })}>Previous text page</a>}
          {result.more && <a href={href({ ...at, chunk: String(chunk + 1) })}>Next text page</a>}</nav>}</div>}
    </div></section>;
}
