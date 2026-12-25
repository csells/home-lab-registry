# Pool images for every test VM

Status: active, reconciled 2026-12-24. Planned 2026-12-12 and reworked
2026-12-13. Platform release
`b1babbda` went to production on 2026-12-13. What it built (Debian and custom
images, custom-image pools, the image contract and the
own-VM console) is described in the
[environment allocator architecture](../architecture/current.md#environment-allocator).
Release `f45e2683` added the Leases tab's image and console labels, described
with the [lease review](../architecture/registry-dashboard.md#environment-operations-today).
This plan keeps only the work that remains, including what archived
[plan 0015](archive/0015-leases-on-demand.md) left open.

## Decision

Every test VM lives in an allocator pool. The owner decided on 2026-12-12
that hand-made test guests outside the pools must move into them, including
desktop-integration guests that need an operating system other than Debian.
On 2026-12-13 the owner decided that the platform offers exactly two kinds of
image: the Debian lease image it maintains, and custom images their owners
supply.

## Remaining work

- [ ] Move the hand-made test guests into pools; see
  [Migration of existing test guests](#migration-of-existing-test-guests).
- [ ] Move the replacement Linux pool, and the custom-image pool on the same
  host, to dedicated NVMe storage once the owner installs it. Recheck capacity
  admission, guest protection and the lease lifecycle there. Carried from
  [production platform verification](archive/0009-production-platform-verification.md).
  On 2026-12-24 that host still had one NVMe drive, shared by the pools and
  its persistent guests, with its thin pool 83 percent full.

### Carried from archived plans

From [plan 0015, leases on demand](archive/0015-leases-on-demand.md):

- [ ] Qualify sized Mac leases (capacity protocol version 2), still one at a time.
  The code ships in `68790f1c`; production keeps the fixed-shape contract.
- [ ] Skip an image template with an incomplete clone grant instead of failing the
  pool's whole image listing, and say so when a controller stop interrupted an
  import.
- [ ] Pin the compiler in the repository so that a commit always builds the same
  release. `68790f1c` was built with Rust 1.100.1; CI uses 1.98.0.
- [ ] The controller starts even when the image store's filesystem is missing, and
  would then write images to its system disk. A guard is on a separate review
  branch. Production currently stores no custom image.
- [ ] Observe two behaviors that shipped in `68790f1c` but were not seen live: disk
  growth of an overdue lease, and a Mac lease admitted while an unrelated Linux
  guest runs on that Mac.

## Migration of existing test guests

Each owner moves its work to a lease, and then its hand-made guest is deleted.
Retired test guests keep no disk image; evidence files are saved first. The
hypervisors' guest lists on 2026-12-24 showed that none of the guests first
listed has moved, and that more Mac Mode guests have been added. The
dashboard's **Held capacity** view lists the current ones on the pool hosts.

| Guests | Owner | Path |
| --- | --- | --- |
| Four Mac Mode desktop-integration guests on the replacement pool host | Mac Mode | Its own CachyOS custom image, leased with a console |
| Seven Mac Mode distribution guests on the retained pool host, five of them stopped | Mac Mode | Same |
| Three Mac Mode guests on the production host, two of them stopped | Mac Mode | Same; the production host runs no test VMs |
| Three expired hand-made guests on the retained pool host (Instax staging, a UX prototype, a site-finishing candidate) | Their task threads | Debian lease, or delete if the work is finished |

## Out of scope

- Physical device passthrough, GPUs and multi-seat hardware.
- Windows guests.
