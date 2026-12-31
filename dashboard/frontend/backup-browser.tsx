import { useEffect, useState } from 'react';

const sessionFilters = {
  started_from: 'Started from (UTC)', started_through: 'Started through (UTC)',
  machine: 'Machine', provider: 'Application source', application: 'BB provider', model_provider: 'Model provider',
  model: 'Session model', effort: 'Session effort', turn_model: 'Turn model', turn_effort: 'Turn effort',
  session_id: 'Session ID', turn_id: 'Turn ID', project_id: 'Project', working_dir: 'Working directory', agent_role: 'Agent role',
  parent_thread_id: 'Parent ID', child_thread_id: 'Child ID', source_thread_id: 'Fork source ID',
  fork_thread_id: 'Fork ID', lifecycle_owner_thread_id: 'Lifecycle owner ID', owned_thread_id: 'Owned session ID',
};
type SessionField = keyof typeof sessionFilters;
const fields = Object.keys(sessionFilters) as SessionField[];
type Location = Partial<Record<SessionField, string>> & { conversations?: string; revisions?: string; pin?: string; history?: string; collection?: string; query?: string; repo?: string; plan?: string; snapshot?: string; path?: string; member?: string; file?: string; chunk?: string };
type SessionMetadata = Partial<Record<SessionField | 'reasoning_effort' | 'created_at' | 'updated_at', string[]>>;
type Session = {
  machine: string; provider: string; id: string; current_fields: SessionMetadata;
  metadata_scope?: 'current' | 'revision'; revision_fields?: SessionMetadata;
  started_day?: string | null; observed_at?: string;
};
type Row = { locations?: Omit<Session, "current_fields">[]; matches?: number; session?: Session; turn_offset?: number; turn_model?: string; turn_effort?: string; pin?: string; name: string; kind: string; repo?: string; plan?: string; id?: string; time?: string; tags?: string[]; root?: string; path?: string; bytes?: number };
type Coverage = Record<string, { locations: number; with_turn_settings: number }>;
type Result = { limitations?: { unknown_start_files?: number; turn_streams?: number; non_text?: number; turn_coverage?: Coverage }; entries?: Row[]; total?: number; kind?: string; text?: string; more?: boolean; bytes?: number; data?: string; mime?: string; message?: string; error?: string };

const archive = 'agent-conversation-archive';
const collectionRoot = { collection: '1', path: '/' };
const snapshotHistory = { repo: archive, plan: archive, history: '1' };

function isSessionArchive(row: Location | Row) {
  return row.repo === archive && row.plan === archive;
}

function readLocation(): Location {
  const query = new URLSearchParams(location.hash.split('?')[1]);
  const state: Location = {};
  for (const key of [...fields,'conversations','revisions','pin','history','collection','query','repo','plan','snapshot','path','member','file','chunk'] as const) {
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
  delete target.conversations;
  delete target.revisions;
  for (const field of fields) delete target[field];
  if (row.turn_offset != null) target.chunk = String(Math.floor(row.turn_offset / 524288));
  if (row.kind === 'archive') target.member = '/';
  if (row.kind === 'file') { target.file = '1'; if (row.pin) target.pin = row.pin; }
  return target;
}

const relationships = {
  parent_thread_id: 'Parent', child_thread_id: 'Child', source_thread_id: 'Forked from',
  fork_thread_id: 'Fork', lifecycle_owner_thread_id: 'Lifecycle owner', owned_thread_id: 'Owned session',
} as const;

function SessionLinks({ session, collection, locations }: { session: Session; collection: string; locations?: Row["locations"] }) {
  const { machine, provider, id } = session;
  const historical = session.metadata_scope === 'revision';
  const values = historical ? session.revision_fields ?? {} : session.current_fields;
  const metadata = { ...values, effort: values.reasoning_effort ?? values.effort };
  const link = (session_id: string) => href({ collection, path: '/', query: 'mime:*', machine, provider, session_id });
  const related = (Object.keys(relationships) as (keyof typeof relationships)[]).flatMap(field =>
    (metadata[field] ?? []).map(target =>
      <a key={field + ':' + target} href={link(target)} data-relation={field}>{relationships[field]} · {target}</a>));
  return <details className="session-links">
    <summary>{historical ? 'Earlier revision' : 'Session details'}{related.length > 0 && ` · ${related.length} related`}</summary>
    {(locations ?? [session]).map(origin => <a key={JSON.stringify([origin.machine, origin.provider, origin.id])} href={href({
      collection, path: '/', query: 'mime:*', machine: origin.machine, provider: origin.provider, session_id: origin.id,
    })}>{origin.machine} · {origin.provider} · {origin.id}</a>)}
    {locations && locations.length > 1 && <small>{provider === 'goose'
      ? 'Same Goose session ID, current records and retained file versions on each machine.'
      : 'Linked by the provider session ID recorded in BB events.'}</small>}
    <dl>
      {session.started_day !== undefined && <div><dt>Started</dt><dd>{session.started_day ?? 'Unknown'}</dd></div>}
      {session.observed_at && <div><dt>Last observed</dt><dd>{session.observed_at}</dd></div>}
      {fields.filter(field => !(field in relationships) && metadata[field]?.length).map(field =>
      <div key={field}><dt>{historical ? 'Recorded' : 'Current'} {sessionFilters[field].toLowerCase()}</dt><dd>{metadata[field]!.join(', ')}</dd></div>)}</dl>
    {historical && !metadata.model?.length && <small>No model recorded for this revision.</small>}
    {related.length > 0 && <nav aria-label="Related sessions">{related}</nav>}
  </details>;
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
  const [query, setQuery] = useState(at.query === 'mime:*' ? '' : at.query || '');
  const [filter, setFilter] = useState('');
  const [filterError, setFilterError] = useState('');
  const [offset, setOffset] = useState(0);
  const [retry, setRetry] = useState(0);
  const [response, setResponse] = useState<{ key: string; value: Result }>();
  useEffect(() => {
    const restore = () => { const next = readLocation(); setAt(next); setQuery(next.query === 'mime:*' ? '' : next.query || ''); setOffset(0); setFilter(''); setFilterError(''); };
    window.addEventListener('hashchange', restore);
    return () => window.removeEventListener('hashchange', restore);
  }, []);
  const op = at.collection ? (at.file ? 'collection-preview' : at.query ? 'collection-search' : 'collection-list') : !at.repo ? 'roots' : !at.snapshot ? 'versions' : at.file ? 'preview' : 'list';
  const rootList = op === 'roots';
  const serverFilter = rootList ? '' : filter;
  const { revisions, conversations, ...locationFields } = at;
  const request = JSON.stringify({ op, ...locationFields, ...(op === 'collection-search' && {include_sessions: true, conversations: conversations === '1'}),
    ...(op === 'collection-search' && revisions === '1' && {history: true}), chunk: Number(at.chunk || 0), filter: serverFilter, offset: rootList ? 0 : offset });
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
        const data = new FormData(e.currentTarget);
        const next: Location = { collection: at.collection, path: at.path };
        for (const field of fields) {
          const value = String(data.get(field) || '').trim();
          if (value) next[field] = value;
        }
        if (data.has('revisions') && (next.turn_id || next.turn_effort || next.turn_model)) {
          setFilterError('Clear the turn filters or uncheck earlier revisions.');
          return;
        }
        setFilterError('');
        if (data.has('conversations')) next.conversations = '1';
        if (data.has('revisions')) next.revisions = '1';
        const term = query.trim() || (fields.some(field => next[field]) || next.conversations || next.revisions ? 'mime:*' : '');
        if (term) next.query = term;
        setOffset(0);
        location.hash = href(next);
      }}><input type="search" aria-label="Search conversations in this folder" placeholder="Search conversations…"
        enterKeyHint="search" minLength={2} maxLength={256} value={query} onChange={e => setQuery(e.target.value)} />
        <button className="button secondary" type="submit">Search</button>
        <details className="session-filters" key={href(at)} open={fields.some(field => at[field]) || !!at.revisions || !!at.conversations}>
          <summary>Session filters</summary>
          <div>{fields.map(field => <label key={field}>{sessionFilters[field]}
            <input name={field} type={field.startsWith('started_') ? 'date' : 'text'} maxLength={256} defaultValue={at[field]} autoComplete="off" /></label>)}</div>
          <label><input type="checkbox" name="conversations" defaultChecked={at.conversations === '1'} /> One result per conversation</label>
          <label><input type="checkbox" name="revisions" defaultChecked={at.revisions === '1'} /> Include earlier revisions</label>
          {filterError ? <p role="alert">{filterError}</p> : <p>Turn filters search the current revision.</p>}
          <a href={href({collection: at.collection, path: at.path})}>Clear filters</a>
        </details></form> :
        <input type="search" aria-label="Filter backup entries" placeholder={op === 'versions' ? 'Filter dates, tags or IDs…' : 'Filter names…'}
          value={filter} onChange={e => { setFilter(e.target.value); setOffset(0); }} />)}</div>
    <div className="snapshot-panel">
      <div className="snapshot-crumbs" aria-label="Backup path">{crumbs.map(([label, target], i) =>
        <span key={i}>{i > 0 && <span aria-hidden="true"> / </span>}{i + 1 === crumbs.length ? <strong>{label}</strong> : <a href={href(target)}>{label}</a>}</span>)}</div>
      <div role="status" aria-live="polite">{!result && <p className="snapshot-note">Reading backup…</p>}
        {result?.error && <p className="snapshot-note">{result.error} <button className="text-button" onClick={() => setRetry(v => v + 1)}>Retry</button></p>}</div>
      {result?.limitations && (!!result.limitations.unknown_start_files || !!result.limitations.turn_streams || !!result.limitations.non_text || result.limitations.turn_coverage) &&
        <details className="session-limitations"><summary>Archive search coverage</summary>
          {!!result.limitations.unknown_start_files && <p>{result.limitations.unknown_start_files} indexed file revisions
            have no known session start date. Date filters omit them.</p>}
          {result.limitations.turn_coverage && <>
            <p>Current session locations with at least one searchable turn that records a model or effort.
              Each machine and application counts separately. Other turns may lack settings.</p>
            <ul>{Object.entries(result.limitations.turn_coverage).map(([provider, counts]) =>
              <li key={provider} data-coverage={provider}>{provider} · {counts.with_turn_settings} of {counts.locations}</li>)}</ul>
          </>}
          {!!result.limitations.turn_streams && <p>{result.limitations.turn_streams} streams could not be parsed for turn settings.
            Use text search without turn filters to include them.</p>}
          {!!result.limitations.non_text && <p>{result.limitations.non_text} non-text objects are available by browsing.
            Their contents are outside text search.</p>}
        </details>}
      {result?.entries && <><p className="snapshot-count">{result.total} {op === 'roots' ? 'backup folders' : op === 'versions' ? 'snapshots' : 'entries'}</p>
        {result.entries.length === 0 && <p className="snapshot-note">{filter || at.query ? 'No matches in this folder.' : 'This folder is empty.'}</p>}
        <ul className="snapshot-list">{result.entries.map(row => {
          const isFile = row.kind === 'file';
          const main = row.time ? new Date(row.time).toLocaleString() : row.name;
          const subtitle = row.pin ? 'File version ' + row.pin.slice(0, 12) : row.id ? [row.id.slice(0, 8), ...(row.tags || [])].join(' · ') : row.repo ? 'Repository · ' + row.repo : '';
          const linked = ['plan', 'manual', 'dir', 'archive', 'file', 'snapshot'].includes(row.kind);
          const body = <><span className={'snapshot-symbol ' + (isFile ? 'document' : 'folder')} aria-hidden="true">{isFile ? '≡' : ''}</span>
            <span className="snapshot-name"><b>{main}</b>{subtitle && <small>{subtitle}</small>}
              {row.matches != null && <small>{row.matches} matching entries · {row.locations?.length} session locations</small>}
              {row.turn_offset != null && <small>{[row.turn_model, row.turn_effort, 'Byte ' + row.turn_offset].filter(Boolean).join(' · ')}</small>}</span>
            <span className="snapshot-detail">{row.kind === 'dir' ? 'Folder' : row.kind === 'archive' ? 'Archive' : size(row.bytes) || (linked ? '' : row.kind)}</span>
            {linked && <span aria-hidden="true">›</span>}</>;
          return <li key={row.pin ? row.path + row.pin + (row.turn_offset ?? '') : row.id || row.path || row.name}>
            {linked ? <a href={href(destination(at, row))}>{body}</a> : <span>{body}</span>}
            {row.session && at.collection && <SessionLinks session={row.session} locations={row.locations} collection={at.collection}/>}
          </li>;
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
