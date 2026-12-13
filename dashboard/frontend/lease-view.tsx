import { Fragment, useSyncExternalStore } from 'react';
import { age, consoleLabel, gib, imageLabel } from './leases.ts';
import type { HeldReport, Lease, LeaseList } from './leases.ts';

const date = (value: number) => new Date(value * 1000).toLocaleString();

function LeaseCard({ lease }: { lease: Lease }) {
  const image = imageLabel(lease);
  const consoleBadge = consoleLabel(lease);
  const fields = [
    ['Owner', lease.owner],
    image && ['Image', image],
    lease.released_at ? ['Released', date(lease.released_at)] : ['Renew by', date(lease.deadline)],
    lease.hold_mode && ['Review hold', lease.hold_mode + ' · ' + lease.hold_reason],
    lease.reviewer && ['Reviewer', lease.reviewer],
    lease.reviewer_hold && ['Reviewer hold', lease.reviewer_hold + ' · ' + lease.reviewer_reason],
    lease.export_error && ['Export failure', lease.export_error],
    // Only leases from releases before checkpoints were removed have any.
    lease.checkpoint_count > 0 && ['Recovery points', String(lease.checkpoint_count)],
    lease.last_verified_at && ['Last verified', date(lease.last_verified_at)],
    lease.pinned ? ['Latest checkpoint', 'Pinned'] : lease.retained_through && ['Retained until', date(lease.retained_through)],
  ];
  return <article className="lease">
    <header><h3>{lease.task}</h3><span className="lease-state">
      <strong>{lease.phase.replaceAll('-', ' ')}</strong>
      {consoleBadge && <span className="badge">{consoleBadge}</span>}
    </span></header>
    <dl>{fields.map(field => field && <Fragment key={field[0]}><dt>{field[0]}</dt><dd>{field[1]}</dd></Fragment>)}</dl>
  </article>;
}

type Field = false | null | undefined | '' | [string, string];

function Card({ title, state, fields }: { title: string; state: string; fields: Field[] }) {
  return <article className="lease">
    <header><h3>{title}</h3><span className="lease-state"><strong>{state}</strong></span></header>
    <dl>{fields.map(field => field && <Fragment key={field[0]}><dt>{field[0]}</dt><dd>{field[1]}</dd></Fragment>)}</dl>
  </article>;
}

const size = (item: { vcpus: number | null; memory_mib: number | null; disk_mib: number | null }) =>
  [item.vcpus !== null && item.vcpus + ' vCPU', item.memory_mib !== null && gib(item.memory_mib) + ' memory',
    item.disk_mib !== null && gib(item.disk_mib) + ' disk'].filter(Boolean).join(' · ');

/** Capacity held on the pool hosts that an owner could free. Observation only. */
function HeldView({ report }: { report: HeldReport }) {
  const { totals } = report;
  return <div id="held">
    <p className="held-note">Observation only. Each item stays until its owner releases or removes it.</p>
    <section aria-labelledby="held-hosts"><h3 id="held-hosts">Pool hosts</h3><div className="held-list">
      {report.hosts.map(host => <Card key={host.node} title={host.node} state={host.pools.join(', ')} fields={host.error
        ? [['Unavailable', host.error]]
        : [['Thin storage free', gib(host.storage_free_mib) + ' of ' + gib(host.storage_total_mib)],
           ['Kept free', gib(host.storage_floor_mib)]]} />)}
    </div></section>
    <section aria-labelledby="held-overdue"><h3 id="held-overdue">Overdue leases <span className="count">{report.overdue.length}</span></h3>
      {report.overdue.length > 0 && <p>{size(totals.overdue)} held</p>}
      <div className="held-list">{report.overdue.map(lease => <Card key={lease.lease} title={lease.task}
        state={lease.hold ? 'held ' + lease.hold : 'overdue'} fields={[
          ['Owner', lease.owner], ['Pool', lease.pool + ' on ' + lease.node], ['Overdue for', age(lease.overdue_seconds)],
          lease.hold && ['Hold', lease.hold + (lease.hold_reason ? ' · ' + lease.hold_reason : '')], ['Holds', size(lease)]]} />)}
        {!report.overdue.length && <p>No overdue leases.</p>}</div></section>
    <section aria-labelledby="held-outside"><h3 id="held-outside">Guests outside the pools <span className="count">{report.outside.length}</span></h3>
      {report.outside.length > 0 && <p>{size(totals.outside)} held</p>}
      <div className="held-list">{report.outside.map(guest => <Card key={guest.node + '/' + guest.id}
        title={(guest.name ?? 'Guest') + ' (' + guest.id + ')'} state={guest.status} fields={[
          ['Owner', guest.owner ?? 'Not recorded in the registry'],
          // Guest IDs are reused, so name the record the owner came from.
          guest.record && ['Registry record', guest.record], ['Host', guest.node], ['Age', age(guest.age_seconds)],
          ['Holds', size(guest)]]} />)}
        {!report.outside.length && <p>No guests outside the pools.</p>}</div></section>
    <section aria-labelledby="held-oversized"><h3 id="held-oversized">Leases larger than their use <span className="count">{report.oversized.length}</span></h3>
      {report.oversized.length > 0 && <p>{gib(totals.oversized.unused_memory_mib)} of memory unused</p>}
      <div className="held-list">{report.oversized.map(lease => <Card key={lease.lease} title={lease.task} state="oversized" fields={[
          ['Owner', lease.owner], ['Pool', lease.pool + ' on ' + lease.node], ['Memory in use', gib(lease.used_memory_mib) + ' of ' + gib(lease.memory_mib)],
          ['Age', age(lease.age_seconds)], ['Holds', size(lease)]]} />)}
        {!report.oversized.length && <p>No lease uses a quarter or less of its memory.</p>}</div></section>
  </div>;
}

export function LeaseView({ leases, hidden }: { leases: LeaseList; hidden: boolean }) {
  const state = useSyncExternalStore(leases.subscribe, leases.read);
  const loading = { current: 'Loading current leases…', released: 'Loading lease history…', held: 'Reading the pool hosts…' };
  const status = state.asOf ? 'Updated ' + date(state.asOf) : state.loading ? loading[state.scope] : '';
  return <section id="lease-panel" aria-labelledby="lease-title" hidden={hidden}>
    <div className="inventory-tools"><div className="inventory-title">
      <h2 id="lease-title">Environment leases</h2><p id="lease-as-of" role="status">{status}</p>
    </div></div>
    <div role="group" aria-label="Lease views" id="lease-views" className="filter-row">
      <button type="button" className="stat" data-scope="current" aria-pressed={state.scope === 'current'} onClick={() => void leases.select('current')}>
        Current <span className="count" id="current-lease-count">{state.counts?.current ?? '—'}</span>
      </button>
      <button type="button" className="stat" data-scope="released" aria-pressed={state.scope === 'released'} onClick={() => void leases.select('released')}>
        History <span className="count" id="released-lease-count">{state.counts?.released ?? '—'}</span>
      </button>
      <button type="button" className="stat" data-scope="held" aria-pressed={state.scope === 'held'} onClick={() => void leases.select('held')}>
        Held capacity
      </button>
    </div>
    <p id="lease-error" role="alert" hidden={!state.error}>{state.error}</p>
    {state.held && <HeldView report={state.held} />}
    <div id="leases" hidden={state.scope === 'held'}>
      {state.rows.map(lease => <LeaseCard key={lease.id} lease={lease} />)}
      {!state.rows.length && !state.loading && state.asOf > 0 &&
        <p>{state.scope === 'current' ? 'No current leases.' : 'No released leases.'}</p>}
    </div>
    <button type="button" className="button secondary" id="older" hidden={state.cursor === null || state.scope === 'held'} disabled={state.loading}
      onClick={() => void leases.loadMore()}>Show more leases</button>
  </section>;
}
