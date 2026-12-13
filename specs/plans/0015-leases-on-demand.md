# Leases on demand

Status: active, planned 2026-12-13. Extends
[plan 0014](0014-pool-recipes-for-every-test-vm.md).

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

## Work

- [ ] Admit leases against physical use. Count thin storage at what each guest
  actually occupies, refuse a lease when physical free space would fall below
  the host's floor, and raise the floor or stop admitting as the pool fills, so
  thin storage cannot run out. Keep memory and vCPU admission as they are.
  Stage it against the real pool hosts, show the refused-before and
  admitted-after numbers, and verify a lease on each pool host.
- [ ] Keep task credentials alive while their task is. The lease client
  refreshes an expired task credential itself through the installed launcher
  path, without the agent relaunching and without widening the credential's
  scope or lifetime beyond its task.
- [ ] Hold leases that wait on the owner. A lease awaiting the owner's review
  uses the allocator's review hold instead of a 24-hour renewal timer, so it is
  neither reclaimed mid-review nor kept after the review ends. Document the
  agent procedure in the home-lab skill.
- [ ] Show held capacity. The dashboard reports capacity held by overdue leases,
  hand-made test guests outside the pools and leases far larger than their use,
  with owner and age, so it can be freed. Observation only; deletion still
  requires the owner.
- [ ] Verify a real Debian lease on every pool host under the release that
  ships this plan (acquire, SSH, renew, release, guest removed). This replaces
  the retained-host check carried in plan 0014.

Each item is a service change: disposable staging against the real lab, the
owner's review, then promotion as one platform release.
