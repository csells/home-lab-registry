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

## Remaining work

- [ ] Verify a real Debian lease on the retained pool host under release
  `b1babbda` (acquire, SSH, renew, release, guest removed) once its
  provisioned disk budget has room. The production check on 2026-12-13 could
  not, because other owners' leases had used all of it; its updated host
  helper was checked only through its inventory command.
- [ ] Move the hand-made test guests into pools; see
  [Migration of existing test guests](#migration-of-existing-test-guests).
- [ ] Label custom-image and console leases in the dashboard's Leases tab. A
  candidate passed staging on 2026-12-13 and awaits the owner's review; see
  [Leases tab labels](#leases-tab-labels).
- [ ] Move the replacement Linux pool, and the custom-image pool on the same
  host, to dedicated NVMe storage when it is installed. Recheck capacity
  admission, guest protection and the lease lifecycle there. Carried from
  [production platform verification](archive/0009-production-platform-verification.md).

## Leases tab labels

The allocator's lease review now returns each lease's recipe, a custom
image's requested name with the first 12 hex digits of its digest, and its
console state (`requested`, `granting`, `granted`, `revoking` or `revoked`).
It returns no template ID, name, UUID, full digest or requirements. The
review credential already sees every lease's task and owner. The image name
adds only what the owner chose to call its image. Each lease card shows an
**Image** row: `Debian lease image`, `macOS Xcode`, or `NAME · sha256:SHORT`
for a custom image. A requested console adds a badge beside the phase:
`Console` while granted, otherwise `Console STATE`.

Tests: an allocator review contract (labels, and no template identity in the
reply), frontend unit tests for both labels, and a browser test of current
and history cards at phone and desktop widths. On the Mac and on Linux, every
suite passed: registry, dashboard, allocator and backup, plus the frontend's
typecheck, tests and build. The browser tests passed on the Mac.

**Staging, 2026-12-13.** The candidate platform release was activated with
the bundled units and an authenticated health check on a disposable lease VM.
Its registry held copies of the production records under staging
credentials. Its allocator ran a staging Debian pool and a staging
custom-image pool with consoles on the replacement pool host, with their own
Proxmox users, tokens, roles and host helper account. The Debian lease image
was registered and uploaded as a custom image. A Debian lease and two
custom-image leases with consoles reached ready and answered SSH with pinned
host keys. One console lease was released.

In headless Chromium at 1280 and 390 pixels, the staged dashboard's Leases
tab showed:

- the Debian lease with `Image: Debian lease image` and no badge;
- the current console lease with `Image: debian-as-custom ·
  sha256:152b80c07362` and a `Console` badge;
- in History, the released lease with the same image and `Console revoked`.

The page logged no errors.

## Migration of existing test guests

Each owner moves its work to a lease, and then its hand-made guest is deleted.
Retired test guests keep no disk image; evidence files are saved first.

| Guests | Owner | Path |
| --- | --- | --- |
| Four Mac Mode desktop-integration guests on the replacement pool host | Mac Mode | Its own CachyOS custom image, leased with a console |
| One Mac Mode Plasma guest on the production host | Mac Mode | Same; the production host runs no test VMs |
| Three expired hand-made guests on the retained pool host (Instax staging, a UX prototype, a site-finishing candidate) | Their task threads | Debian lease, or delete if the work is finished |

## Out of scope

- Physical device passthrough, GPUs and multi-seat hardware.
- Windows guests.
