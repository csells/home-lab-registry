# Production platform verification

Status: active, reconciled 2026-11-24; plan 0010 remainder added 2026-11-30. The combined registry release runs in
production and its dedicated staging environment has been retired. The live
registry records the exact release, rollback and encrypted restore evidence.

## Carried from archived plans

- [Dashboard health review production verification](archive/0006-dashboard-health-review.md#production-verification)
  requires exercising session recovery, live discrepancy updates and lease
  export-failure recovery with the approved build. Production authenticated
  refresh, the matching Reconcile now receipt, all configured collector
  streams and normal checkpoint recovery passed. Verify authenticated session
  reconnection and live discrepancy appearance and recovery on the production
  dashboard. Exercise a benign registry change after reconnecting, as tracked
  under [inventory change delivery](0005-inventory-coverage-and-change-delivery.md).
  A controlled production export failure held the lease, delivered an email
  the operator confirmed receiving, and returned the slot after verified
  checkpoint recovery. Verify that the dashboard shows the hold and clears
  it after recovery.
- [React, TypeScript and Rust delivery rules](archive/0007-react-typescript-and-rust-port.md#delivery-rules)
  call for measuring idle work, stream behavior and recovery against the
  prior candidate. Keep the staged baseline and qualify a comparable
  full-platform measurement. Plan 0001 owns workload checkpoint and
  replacement timing. Plan 0005 owns publisher and event delivery coverage.
- [Rust and TypeScript migration](archive/0008-remove-python-and-javascript.md#production-rollout-and-remaining-qualification)
  verified the combined cutover and normal production workflows. The
  production dashboard, registry, allocator and local lease workers share
  the same release, and the encrypted backup restored matching catalog and
  allocator state. Retain the Windows validation below.

## Carried from archived plan 0010

- [Shared installation acceptance](archive/0010-service-secret-management.md#reconciled-evidence-and-remaining-work)
  (C-007) requires verified recoverability. The 2026-11-29 off-host restore
  drill predates the service administrator enrollment and the 2026-11-30
  agent deletion and workload enrollment grants. Repeat the restore on a
  disposable guest and confirm the administrator login, both managed
  assignment groups and their policies survive.
- Owner and agent co-editing (C-003) is deferred until a concrete need: the
  owner and an agent each create, edit, delete and purge disposable records in
  both environments and exchange conditional edits.
- Per-service ownership mapping (C-002) beyond the two existing agent scopes
  (`home-lab/*`, `acquire-service/*`) is deferred until a service needs its own
  manager policy. Confirm owners, including shared provider references and
  rescue records, before installing grants.

## Production operations found 2026-12-06

- `lab-lease-alert.service` fails on every run with "Alert recipient did not
  accept delivery". Find the cause, or retire the worker with the checkpoint
  machinery (plan 0001).
- [x] The Apple slot reported unverified: nothing listened on the local Tart
  worker tunnel, and the voice relay to the same Mac restarted continuously.
  Both still targeted the Mac's former LAN address. They now target its current
  address, the relay is stable, and capabilities report the Apple slot
  available (2026-12-06; the registry's allocator and voice records hold the
  change and backups).
- Stopping `lab-platform.target` stops the registry and dashboard but not the
  allocator or checkpoint worker, so activation keeps stale binaries unless
  those units are stopped first. Make the target stop every platform unit and
  verify a plain activation.
- Prune superseded release directories and dated rollback material on the
  registry VM and pool hosts once their releases are verified, keeping the
  previous release.

## Deferred verification

- The operator deferred the independent Google Drive reauthorization drill.
  Verify recovery with a fresh read-only grant on a clean backup controller
  when the drill resumes. The existing controller restored the production
  snapshot through its enrolled connection.
- The operator deferred signed-in Cloudflare Access revocation. Exercise the
  effect on an approved signed-in identity and measure the revocation delay
  when the drill resumes. Routine dashboard session recovery is tracked above.
- A real Windows host still needs to install the packaged task and registry
  clients and exercise TLS and credential ACLs against lab interfaces. Native
  CI passed the transport and ACL tests and generated the client bundles.
  Windows guest provisioning remains separately deferred in
  [plan 0001](0001-renewable-test-environments.md#remaining-allocator-acceptance).
