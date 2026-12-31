# Inventory coverage and change delivery

Status: active, reconciled 2026-12-28. Its delivered design (catalog
change feed, event-assisted guest delivery, hardware observations, native
deployment sync and runtime publishers) is recorded in the
[registry and dashboard architecture](../architecture/registry-dashboard.md#native-inventory-and-deployment-evidence).
The owner chose the user-service publisher as this plan's closing check; once
it is enrolled, archive the plan. It extends archived
[plan 0003](archive/0003-inventory-reconciliation.md#remaining-follow-up).

## Open work

- [ ] Enroll the user-service publisher. Production publishers read system
  units only, so a service that runs as a per-user systemd unit has no native
  observation. A candidate on branch `feature/user-systemd-publisher`
  (`0ad4f41`) reads a named user's own service manager and passed staging on
  2026-12-12: running, removed, lingering off, unknown and invalid user. That
  staging has ended and its staging enrollment was removed. The candidate
  ships in a platform release after its own review; the team that operates
  the per-user service then binds its production record and confirms a fresh
  `present` observation when it next deploys. The December 28 source check
  found the candidate outside `main`. Rebuild and test it against the current
  platform before enrollment.

## Continuing rule

Other services and deployment tools enroll when they are next deployed or
changed; that is ongoing practice under the
[operating contract](../../docs/inventory-reconciliation.md), not open work for
this plan.
