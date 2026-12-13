type Scope = 'current' | 'released' | 'held';
type Cursor = number | string | null;

export interface Lease {
  id: string;
  task: string;
  owner: string;
  phase: string;
  deadline: number;
  released_at?: number | null;
  hold_mode?: string | null;
  hold_reason?: string | null;
  reviewer?: string | null;
  reviewer_hold?: string | null;
  reviewer_reason?: string | null;
  export_error?: string | null;
  checkpoint_count: number;
  last_verified_at?: number | null;
  retained_through?: number | null;
  pinned?: boolean;
  recipe?: string | null;
  image?: { name: string | null; digest: string | null } | null;
  console?: string | null;
}

const recipes: Record<string, string> = {
  'debian13-amd64': 'Debian lease image',
  'macos-xcode-arm64': 'macOS Xcode',
};

/** What the lease's guest was built from: the platform image or the owner's custom image. */
export function imageLabel(lease: Lease): string | null {
  if (lease.image) {
    return [lease.image.name ?? 'Custom image', lease.image.digest].filter(Boolean).join(' · ');
  }
  if (!lease.recipe) return null;
  return recipes[lease.recipe] ?? lease.recipe;
}

/** A badge for a lease that asked for its own-VM console; a working grant reads plainly as Console. */
export function consoleLabel(lease: Lease): string | null {
  if (!lease.console) return null;
  return lease.console === 'granted' ? 'Console' : 'Console ' + lease.console;
}

interface Size { vcpus: number | null; memory_mib: number | null; disk_mib: number | null }

export interface HeldReport {
  as_of: number;
  hosts: { node: string; pools: string[]; storage_total_mib?: number; storage_free_mib?: number; storage_floor_mib?: number; error?: string }[];
  overdue: (Size & { lease: string; task: string; owner: string; pool: string; node: string; overdue_seconds: number;
    hold: string | null; hold_reason: string | null })[];
  outside: (Size & { node: string; id: string; name: string | null; type: string | null; status: string;
    age_seconds: number | null; owner?: string | null; record?: string | null })[];
  oversized: (Size & { lease: string; task: string; owner: string; pool: string; node: string; guest: string;
    age_seconds: number | null; used_memory_mib: number })[];
  totals: { overdue: Size; outside: Size; oversized: { unused_memory_mib: number } };
}

/** A size in GiB, whole when large and to one decimal when small. */
export function gib(mib: number | null | undefined): string {
  const value = (mib ?? 0) / 1024;
  return (value >= 10 ? String(Math.floor(value)) : String(Math.round(value * 10) / 10)) + ' GiB';
}

/** A coarse duration, such as how long a guest has existed or a lease is overdue. */
export function age(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return 'unknown';
  if (seconds < 60) return 'under a minute';
  if (seconds < 3600) return Math.floor(seconds / 60) + ' min';
  if (seconds < 86400) return Math.floor(seconds / 3600) + ' h';
  return Math.floor(seconds / 86400) + ' d';
}

interface LeaseCounts {
  as_of: number;
  counts: { current: number; released: number };
}

export interface LeasePage extends LeaseCounts {
  leases: Lease[];
  next_before: Cursor;
}

interface LeaseState {
  scope: Scope;
  rows: Lease[];
  held: HeldReport | null;
  cursor: Cursor;
  counts: LeaseCounts['counts'] | null;
  asOf: number;
  countsAsOf: number;
  loading: boolean;
  error: string | null;
}

type FetchPage = (scope: Scope, before: Cursor, signal: AbortSignal) => Promise<LeasePage>;
type FetchHeld = (signal: AbortSignal) => Promise<HeldReport>;

const fetchHeld: FetchHeld = async signal => {
  // The allocator reads every pool host for this report.
  const response = await fetch('/api/leases?scope=held', {
    cache: 'no-store',
    signal: AbortSignal.any([signal, AbortSignal.timeout(30000)]),
  });
  if (!response.ok) throw new Error('HTTP ' + response.status);
  const report = await response.json();
  if (!Array.isArray(report?.hosts) || !Array.isArray(report.overdue) || typeof report.as_of !== 'number') {
    throw new Error('Invalid held capacity report');
  }
  return report;
};

const fetchPage: FetchPage = async (scope, before, signal) => {
  const query = new URLSearchParams({ scope });
  if (before !== null) query.set('before', String(before));
  const response = await fetch('/api/leases?' + query, {
    cache: 'no-store',
    signal: AbortSignal.any([signal, AbortSignal.timeout(12000)]),
  });
  if (!response.ok) throw new Error('HTTP ' + response.status);
  const page = await response.json();
  if (!Array.isArray(page?.leases) || !page.counts || typeof page.as_of !== 'number') {
    throw new Error('Invalid lease page');
  }
  return page;
};

export class LeaseList {
  private fetchPage: FetchPage;
  private fetchHeld: FetchHeld;
  private request: AbortController | null = null;
  private listeners = new Set<() => void>();
  private state: LeaseState = {
    scope: 'current',
    rows: [],
    held: null,
    cursor: null,
    counts: null,
    asOf: 0,
    countsAsOf: 0,
    loading: false,
    error: null,
  };

  constructor(transport: FetchPage = fetchPage, held: FetchHeld = fetchHeld) {
    this.fetchPage = transport;
    this.fetchHeld = held;
  }

  read = () => this.state;

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  private publish(change: Partial<LeaseState>) {
    this.state = { ...this.state, ...change };
    for (const listener of this.listeners) listener();
  }

  updateCounts(result: LeaseCounts) {
    if (result.as_of < this.state.countsAsOf) return;
    this.publish({ counts: result.counts, countsAsOf: result.as_of });
  }

  select(scope: Scope) {
    this.publish({ scope, rows: [], held: null, cursor: null, asOf: 0 });
    return this.load();
  }

  refresh() {
    return this.load();
  }

  loadMore() {
    if (this.state.loading || this.state.cursor === null) return;
    return this.load(this.state.cursor);
  }

  hide() {
    this.request?.abort();
    this.request = null;
  }

  private async load(cursor: Cursor = null) {
    this.request?.abort();
    const controller = new AbortController();
    this.request = controller;
    this.publish({ loading: true, error: null });
    try {
      if (this.state.scope === 'held') {
        const held = await this.fetchHeld(controller.signal);
        if (controller.signal.aborted) return;
        this.publish({ held, rows: [], cursor: null, asOf: held.as_of });
        return;
      }
      const result = await this.fetchPage(this.state.scope, cursor, controller.signal);
      if (controller.signal.aborted) return;
      this.updateCounts(result);
      this.publish({
        rows: cursor === null ? result.leases : [...this.state.rows, ...result.leases],
        cursor: result.next_before,
        asOf: result.as_of,
      });
    } catch {
      if (!controller.signal.aborted) {
        this.publish({ asOf: 0, error: 'Leases could not be refreshed. Try again.' });
      }
    } finally {
      if (this.request === controller) {
        this.request = null;
        this.publish({ loading: false });
      }
    }
  }
}
