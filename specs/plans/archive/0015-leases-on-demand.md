# Leases on demand

Status: finished with a remainder, reconciled 2026-12-24. Planned 2026-12-13, in
production since 2026-12-24 as release `68790f1c`. The design is in the
[environment allocator architecture](../../architecture/current.md#environment-allocator).
The open items moved to
[plan 0014](../0014-pool-recipes-for-every-test-vm.md#carried-from-archived-plans).

## Decision

The home lab exists so that agents doing the owner's work get resources on
demand. Any barrier between an agent and a lease it needs is a bug to fix.
Internal access stays as locked down as the work allows; external access stays
limited to the owner. Nothing here opens a new external route.

## Barriers found 2026-12-13

- Admission counts every guest disk at its full provisioned size, so pool
  hosts refused leases with most of their thin storage physically free: one
  pool host offered 0 GiB with about 260 GiB free, and another offered 78 GiB
  with about 340 GiB free.
- Task credentials expire, after which the lease client cannot renew or
  release until the agent relaunches through the launcher. A staging agent lost
  the ability to renew its own controller lease this way.
- A renewal adds at most 24 hours, so a lease that waits on the owner's review
  expires and is reclaimed; one staged candidate was lost and had to be redone.
- Capacity held by expired leases, hand-made test guests outside the pools and
  oversized leases is invisible until admission refuses a request.

## Owner decisions

- Only actual physical insufficiency, or protecting someone else's work,
  justifies refusing an agent. No floors, quotas or set-asides (2026-12-19 and
  2026-12-24).
- The Mac keeps one lease at a time (2026-12-24).

## Delivered (2026-12-24, release `68790f1c`, commit `bf67ce7`)

- [x] Admission by physical capacity for new leases, disk growth, image writes and
  reservations, with no memory floors, vCPU share or image quotas.
- [x] Task access of 30 days by default and up to a year. The client still renews
  an expired session itself.
- [x] Release accepted before a guest is ready or while its disk grows; growth of
  held and overdue leases; sizes rounded up to a whole GiB; public keys accepted
  with their comment; unknown requirements answered with the valid names.
- [x] A `running` review hold keeps a lease past its deadline.
- [x] **Held capacity** in the dashboard.
- [x] A pool fullness notification at 85, 90 and 95 percent.
- [x] The Apple worker runs the same-commit build. A real Mac lease was acquired,
  reached over SSH, renewed and released. Its running-guest limit no longer
  lets unrelated Linux guests block the slot; no such guest was running during
  that check.

Evidence. In 45 days of agent sessions the most common client failure was an
expired task credential (about 130 sessions), followed by capacity refusals.
Before the change both pool hosts offered 0 MiB of disk with about 256 and
138 GiB physically free, and refused a 10 GiB lease. In staging against the
real hosts, the release admitted that request and 40 GiB leases on each host,
refused 300 GiB with the physical numbers, and admitted exactly one of two
competing acquires, growths, and an acquire against a growth. Rollback to
`f45e2683` and forward again kept the ledger and witness matched. All suites
passed on macOS and Linux.

Production took a ledger, witness and configuration backup, restored and
checked it on another machine, replaced both host helper pairs, and activated
the release with about seven seconds of allocator downtime. Existing leases
kept their address, deadline and hold. Under the new release a 10 GiB lease and
a 40 GiB lease on each pool host were acquired, reached over SSH, renewed and
released, with guests and volumes gone; 300 GiB was refused with physical
numbers. The staging environment was removed.

## Open at archive, carried to plan 0014

- [ ] Qualify sized Mac leases (capacity protocol version 2), still one at a time.
- [ ] Skip an image template with an incomplete clone grant instead of failing the
  pool's whole image listing, and say so when a controller stop interrupted an
  import.
- [ ] Pin the compiler in the repository so that a commit always builds the same
  release. `68790f1c` was built with Rust 1.100.1; CI uses 1.98.0.
- [ ] The controller starts even when the image store's filesystem is missing, and
  would then write images to its system disk. A guard is on a separate review
  branch. Production currently stores no custom image.
