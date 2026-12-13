# Pool images for every test VM

Status: active. Planned 2026-12-12 and reworked 2026-12-13. Platform release
`b1babbda` went to production on 2026-12-13. What it built (Debian and custom
images, custom-image pools, per-owner quotas, the image contract and the
own-VM console) is described in the
[environment allocator architecture](../architecture/current.md#environment-allocator).
This plan keeps only the work that remains.

## Decision

Every test VM lives in an allocator pool. The owner decided on 2026-12-12
that hand-made test guests outside the pools must move into them, including
desktop-integration guests that need an operating system other than Debian.
On 2026-12-13 the owner decided that the platform offers exactly two kinds of
image: the Debian lease image it maintains, and custom images their owners
supply.

## Delivered

Production verified a Debian lease, a CachyOS custom-image lease with a
console and its refusals, image retirement and collection, the dashboard
views and the rebuilt Apple worker. The allocator's registry record holds the
release, backups, rollback steps and evidence. The retained pool host was
not leased in that check: three other owners' leases had used its whole
provisioned disk budget.

## Remaining work

- [ ] Move the hand-made test guests into pools; see
  [Migration of existing test guests](#migration-of-existing-test-guests).
- [ ] Label custom-image and console leases in the dashboard's Leases tab. It
  shows task, owner, phase and deadline, but not a lease's image or console.
- [ ] Move the replacement Linux pool, and the custom-image pool on the same
  host, to dedicated NVMe storage when it is installed. Recheck capacity
  admission, guest protection and the lease lifecycle there. Carried from
  [production platform verification](archive/0009-production-platform-verification.md).

## Migration of existing test guests

Each owner moves its work to a lease, and then its hand-made guest is deleted.
Retired test guests keep no disk image; evidence files are saved first.

| Guests | Owner | Path |
| --- | --- | --- |
| Three Mac Mode desktop-integration guests on the replacement pool host | Mac Mode | Its own CachyOS custom image, leased with a console |
| One Mac Mode Plasma guest on the production host | Mac Mode | Same; the production host runs no test VMs |
| Three expired hand-made guests on the retained pool host (Instax staging, a UX prototype, a site-finishing candidate) | Their task threads | Debian lease, or delete if the work is finished |

## Out of scope

- Physical device passthrough, GPUs and multi-seat hardware.
- Windows guests.
