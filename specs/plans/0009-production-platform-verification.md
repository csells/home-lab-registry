# Production platform verification

Status: active, reconciled 2026-12-12 UTC. The production bundle
`4c6b4959` (source `5ab5856`) removed serialization of archive searches and
pinned reads. The Apple worker was rebuilt from the same revision. Three
concurrent searches and three concurrent pinned reads each returned verified
HTTP 200 responses without retries. The registry records the production
lifecycle check and rollback bundle `b048e0a4`.

The rollback bundle added failed-stop recovery to the release that served the
[session search handoff](0011-cumulative-agent-session-files.md#migrate-the-existing-recoll-index-without-rebuilding-it).
At its activation all three platform processes ran the staged bundle,
authenticated catalog and allocator reads passed, the allocator configuration
digest matched and a production lease was acquired, renewed and released.
A replacement Linux pool was added and verified with a real lease on
2026-12-12; its move to new storage is open. Two OpenBao checks remain
conditional below.

## Carried from archived plans

- [Dashboard health review production verification](archive/0006-dashboard-health-review.md#production-verification)
  requires exercising session recovery, live discrepancy updates and lease
  export-failure recovery with the approved build. The export-failure part
  was dropped on 2026-12-06 with checkpoints: leases are discarded on release,
  so no export can fail or hold a lease. Production authenticated
  refresh, the matching Reconcile now receipt, all configured collector
  streams and normal checkpoint recovery passed. *(Done 2026-12-07 on the
  production dashboard in an authenticated browser. Restarting the dashboard
  showed the reconnecting notice, and the reopened stream cleared it four
  seconds later. A disposable stopped guest on a pool host appeared as an
  unregistered guest seven seconds after creation and cleared a second after
  deletion. A benign registry change reached the open page about a second
  after the write, as tracked under
  [inventory change delivery](0005-inventory-coverage-and-change-delivery.md).)*
  Before that decision, a controlled production export failure held the lease,
  delivered an email the operator confirmed receiving, and returned the slot
  after verified checkpoint recovery.
- [React, TypeScript and Rust delivery rules](archive/0007-react-typescript-and-rust-port.md#delivery-rules)
  call for measuring idle work, stream behavior and recovery against the
  prior candidate. Keep the staged baseline and qualify a comparable
  full-platform measurement. Workload checkpoint timing was dropped with
  checkpoints on 2026-12-06. Plan 0005 owns publisher and event delivery coverage.
  *(2026-12-07: a ten-minute idle sample of the production release used
  0.06% of one core and 108 MiB resident for the registry, 0.10% and 41 MiB
  for the dashboard with its collector streams connected, and 0.02% and
  87 MiB for the allocator. The staged dashboard used 0.15% and 32.8 MiB over
  20 seconds and the staged allocator 8.7 MiB. The allocator's difference is
  about 196 idle client threads, one per pool slot; `0763299` shares one
  client per host and ships with the next platform release. The dashboard's
  stream reconnected in four seconds, above. After release `c7b19fbe` the
  allocator ran 8 threads at 27 MiB resident, the registry 49 MiB and the
  dashboard 36 MiB.)*
- [Rust and TypeScript migration](archive/0008-remove-python-and-javascript.md#production-rollout-and-remaining-qualification)
  verified the combined cutover and normal production workflows. The
  production dashboard, registry and allocator share the same release, and the encrypted backup restored matching catalog and
  allocator state. The owner closed the Windows check below.

## Carried from archived plan 0010

- [Shared installation acceptance](archive/0010-service-secret-management.md#reconciled-evidence-and-remaining-work)
  (C-007) requires verified recoverability. The 2026-11-29 off-host restore
  drill predates the service administrator enrollment and the 2026-11-30
  agent deletion and workload enrollment grants. Repeat the restore on a
  disposable guest and confirm the administrator login, both managed
  assignment groups and their policies survive. *(Met 2026-12-08: the
  05:55 snapshot `495c1b5e` restored on a disposable lease VM with the
  owner's seal key, unsealed with production's cluster ID, the platform
  administrator logged in, and both managed assignment groups, the workload
  enrollment group and their service manager policies matched production
  exactly. The VM, key copy and restored files were destroyed; the registry's
  `openbao` record holds the details.)*
- Owner and agent co-editing (C-003) is deferred until a concrete need: the
  owner and an agent each create, edit, delete and purge disposable records in
  both environments and exchange conditional edits.
- Per-service ownership mapping (C-002) beyond the two existing agent scopes
  (`home-lab/*`, `acquire-service/*`) is deferred until a service needs its own
  manager policy. Confirm owners, including shared provider references and
  rescue records, before installing grants.

## Carried from archived plan 0001

[Renewable test environments](archive/0001-renewable-test-environments.md#remaining-allocator-acceptance)
met its purpose: agents in bb Claude Code, Pi and Codex onboard through the
skill and launcher, then acquire, use, refresh and release production leases.
On 2026-12-12 UTC the owner dropped the remaining work on additional
runtimes, cross-provider acceptance, recipes, per-task vault handoff,
benchmarks, stale ledger rows, Windows guests and physical devices. The
linked plan preserves the requirements if a future use case warrants them.
The [restore limitation](../architecture/current.md#environment-allocator)
still applies to a stale ledger row.

## Production operations found 2026-12-06

- [x] `lab-lease-alert.service` failed on every run with "Alert recipient did
  not accept delivery". The worker was retired with the checkpoint machinery
  in release `1f3f85a8` (2026-12-06). Its sender mailbox kept its mail. Removing
  its sign-in left the webmail client retrying the old password until the mail
  server blocked the webmail VM's address, which stopped every webmail account
  syncing from 2026-12-07 until 2026-12-09. The mailbox now has a new
  read-only credential for the webmail client, and nothing sends from it.
  The webmail health check now catches this: since 2026-12-11 its `/healthz`
  reports `mail_sync` failing when an active account has three consecutive
  failed syncs, and the registry probes it through a listener that admits only
  the registry VM. A staged break-and-fix cycle turned the dashboard entry
  unhealthy and back before production; the registry's webmail record holds the
  evidence and rollback.
- [x] Releasing an overdue Bumble lease (2026-12-11) left it stuck: Proxmox
  failed the 20-second graceful shutdown ("VM quit/powerdown failed") although
  the guest stopped moments later, and the controller treated every failed
  stop task as final (`provider_task_failed`). Fixed in release `b048e0a4`
  (main `261b3d8`): a release's shutdown falls back to a forced stop, and a
  failed stop is judged by the guest's state. Staging on a disposable
  controller with its own Bumble pool reproduced the stuck state on the
  production binary and cleared it with the fix. After activation the stuck
  lease released itself and its guest and disk were deleted.
- [x] The Apple slot reported unverified: nothing listened on the local Tart
  worker tunnel, and the voice relay to the same Mac restarted continuously.
  Both still targeted the Mac's former LAN address. They now target its current
  address, the relay is stable, and capabilities report the Apple slot
  available (2026-12-06; the registry's allocator and voice records hold the
  change and backups).
- [x] Stopping `lab-platform.target` stopped the registry and dashboard but
  not the allocator or checkpoint worker, so activation kept stale binaries.
  Activation now stops every member and waits for each. A plain activation of
  `1f3f85a8` ran all three units from the new bundle (2026-12-06). The first
  attempt refused, before stopping anything, to verify the previous release,
  which ships the retired workers; verification now checks each release
  against its own manifest (`49bf1a3`).
- [x] Stopping one platform unit stopped the whole platform: the target
  `Requires=` its units, and stopping `lab-allocator` alone took the registry
  and dashboard down for three minutes on 2026-12-06. The target now `Wants=`
  them. The registry records the incident.
- [x] The registry backup's export still collected the retired workers'
  directories and would have failed the nightly backup after their removal.
  It no longer lists them, and a post-change backup holds the new release,
  ledger and witness (2026-12-06).
- [x] Prune superseded release directories and dated rollback material on the
  registry VM, keeping the previous release. With the owner's approval, six
  superseded releases, the collector rollback copy and
  `/var/lib/lab-platform-rollback` were deleted (2026-12-06); the registry VM
  keeps the current and previous releases, and the records that named the
  deleted paths mark them as history. Root-only archives of the retired
  workers stay as rollback material for the previous release.
- [x] Delete the empty former lease-checkpoint folder in Google Drive, which the
  backup grant cannot remove. Closed 2026-12-10: a full-scope Drive search,
  trash included, found no such folder, and the backup and allocator records
  mark it closed.
- Production configures no reservation credential (`reservation_tokens` is
  empty), so capacity reservations are unavailable there. Staging verified
  them by pool name. The owner decided (2026-12-06) to leave them off and
  issue an operator reservation credential only when a workflow needs one.

- [x] The dashboard reported current lease guests on Lynx as unregistered:
  its lease ownership map named only the first pool host's node, so leases on
  the two pool hosts added on 2026-12-06 were never matched. Both nodes were
  added (2026-12-07) and the two lease guests matched their leases. The
  dashboard also rejected an allocator inventory of more than eight guests, a
  limit from the fixed slots; the source fix ships with the next platform
  release.
- [x] Promote the platform release with `f2f4493` (allocator inventories
  over eight guests), `0107ca2` (no checkpoint count on new leases) and
  `0763299` (one Proxmox client per host). On the owner's instruction, release
  `2735f8c4` was built on a disposable lease and activated on 2026-12-07.
  Production then matched every lease guest on all three pool hosts, and a
  lease acquired, ran Docker, renewed and released.
- [x] A released lease kept its stopped guest until someone inspected it: the
  background sweep skipped the stopping phase and every lease without expiry
  reclamation. A build lease held a Lynx pool slot for eight hours this way.
  `6b3d654` finishes provider work for every lease, and release `c7b19fbe`
  destroyed an unpolled released guest seven seconds after release
  (2026-12-07). The Tart worker was rebuilt from the same commit. Older
  releases `1f3f85a8` and `83d2ef2a` and the retired workers' archives were
  removed from the registry VM.
- [x] Retire the pool on the production host and its fixed primary slot.
  After the last lease was released, the pool, template, fixed guest,
  snapshot and dedicated credentials were removed. The allocator now offers
  one Linux pool and the Apple slot. A lease on the retained pool passed
  acquisition, renewal and release. The registry records both retirements
  on 2026-12-12 UTC.
- [x] Add the replacement Linux pool. The owner chose a host unaffected by the
  production host's L1TF exposure. On the first check (2026-12-12 UTC) its only
  lease-capable thin pool had more guest disk provisioned than its size, and
  the allocator counts provisioned size, so admission would have refused every
  lease. The owner then reviewed that host's guests the same day: six unused
  test and staging guests were deleted, with no retirement images kept per
  the backup policy, and one
  production guest's disk was shrunk offline with its service reverified.
  The pool was then built on the existing thin pool, mirroring the retained
  pool: a free 64-ID guest range, a template installed by
  `lab-allocator --install-images` from the pinned lease image, provisioning
  and audit tokens whose effective permissions grant nothing on existing
  guests, a forced-command inventory helper, and every existing guest
  protected. Its reserves are larger than the retained pool's because the host
  runs production: a 50 GiB storage floor and a 16 GiB memory floor plus 32 GiB
  held for model-serving growth. After one allocator restart all three platform
  processes were active and capabilities listed the pool. A 512 MiB lease was
  acquired on the new pool, ready in about a minute, reached over SSH,
  renewed and released; its guest and disk were removed and the template was
  intact.
  - [ ] Move the pool's storage to the new NVMe once it is installed.

## Deferred verification

The owner dropped independent Drive reauthorization, signed-in Access
revocation and a Windows client installation on 2026-12-11. The existing
controller restored its snapshot through its enrolled connection. Native
Windows CI built the client bundles and tested transport and credential ACLs.
These checks leave the dropped scenarios unverified.
