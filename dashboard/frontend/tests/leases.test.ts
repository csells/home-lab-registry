import { test } from 'node:test';
import assert from 'node:assert/strict';
import { LeaseList } from '../leases.ts';
import type { LeasePage } from '../leases.ts';

const page = (tasks: string[], asOf: number, cursor: number | null = null): LeasePage => ({
  counts: { current: 1, released: 2 },
  as_of: asOf,
  leases: tasks.map(task => ({
    id: task, task, owner: 'test', phase: 'ready', deadline: 200,
    checkpoint_count: 0,
  })),
  next_before: cursor,
});

test('opening Leases shows current work and history paginates separately', async () => {
  const calls: string[] = [];
  const leases = new LeaseList(async (scope, cursor) => {
    calls.push(scope + ':' + cursor);
    if (scope === 'current') return page(['active task'], 10);
    return cursor ? page(['old task'], 30) : page(['newer task'], 20, 2);
  });
  await leases.select('current');
  assert.deepEqual(leases.read().rows.map(row => row.task), ['active task']);
  await leases.select('released');
  await leases.loadMore();
  assert.deepEqual(leases.read().rows.map(row => row.task), ['newer task', 'old task']);
  assert.equal(leases.read().cursor, null);
  assert.deepEqual(calls, ['current:null', 'released:null', 'released:2']);
});

test('a delayed current response cannot replace History or its newer counts', async () => {
  let finishCurrent!: (value: LeasePage) => void;
  const current = new Promise<LeasePage>(resolve => { finishCurrent = resolve; });
  const leases = new LeaseList(async scope => scope === 'current' ? current : page(['history'], 20));
  const earlier = leases.select('current');
  await leases.select('released');
  finishCurrent({ ...page(['old response'], 10), counts: { current: 9, released: 11 } });
  await earlier;
  leases.updateCounts({ as_of: 15, counts: { current: 3, released: 5 } });
  assert.deepEqual(leases.read().rows.map(row => row.task), ['history']);
  assert.deepEqual(leases.read().counts, { current: 1, released: 2 });
});

test('lease cards name the Debian image, a custom image by name and short digest, and a console', async () => {
  const { imageLabel, consoleLabel } = await import('../leases.ts');
  const lease = { id: 'a', task: 't', owner: 'o', phase: 'ready', deadline: 1, checkpoint_count: 0 };
  assert.equal(imageLabel({ ...lease, recipe: 'debian13-amd64', image: null }), 'Debian lease image');
  assert.equal(imageLabel({ ...lease, recipe: 'macos-xcode-arm64', image: null }), 'macOS Xcode');
  assert.equal(imageLabel({ ...lease, recipe: 'custom-image', image: { name: 'cachyos-desktop', digest: 'sha256:e693668b6568' } }),
    'cachyos-desktop · sha256:e693668b6568');
  assert.equal(imageLabel({ ...lease, recipe: 'custom-image', image: { name: null, digest: 'sha256:e693668b6568' } }),
    'Custom image · sha256:e693668b6568');
  assert.equal(imageLabel(lease), null);
  assert.equal(consoleLabel({ ...lease, console: 'granted' }), 'Console');
  assert.equal(consoleLabel({ ...lease, console: 'requested' }), 'Console requested');
  assert.equal(consoleLabel({ ...lease, console: 'revoked' }), 'Console revoked');
  assert.equal(consoleLabel({ ...lease, console: null }), null);
});

test('Held capacity loads the held report and formats sizes and ages', async () => {
  const { age, gib } = await import('../leases.ts');
  const report = {
    as_of: 50,
    hosts: [{ node: 'node-a', pools: ['debian'], storage_total_mib: 398336, storage_free_mib: 187392, storage_floor_mib: 39833 }],
    overdue: [], outside: [], oversized: [],
    totals: { overdue: { vcpus: 0, memory_mib: 0, disk_mib: 0 }, outside: { vcpus: 0, memory_mib: 0, disk_mib: 0 },
      oversized: { unused_memory_mib: 0 } },
  };
  const calls: string[] = [];
  const leases = new LeaseList(async scope => { calls.push(scope); return page(['x'], 10); },
    async () => { calls.push('held'); return report; });
  await leases.select('held');
  assert.equal(leases.read().held?.hosts[0].node, 'node-a');
  assert.deepEqual(leases.read().rows, []);
  assert.equal(leases.read().asOf, 50);
  await leases.select('current');
  assert.equal(leases.read().held, null);
  assert.deepEqual(calls, ['held', 'current']);
  assert.equal(gib(16384), '16 GiB');
  assert.equal(gib(38916), '38 GiB');
  assert.equal(gib(512), '0.5 GiB');
  assert.equal(age(59), 'under a minute');
  assert.equal(age(45 * 60), '45 min');
  assert.equal(age(5 * 3600 + 10), '5 h');
  assert.equal(age(3 * 86400 + 100), '3 d');
  assert.equal(age(null), 'unknown');
});
