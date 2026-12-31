# This repo's beads

We keep tasks, plans, research, decisions and lessons in the shared lab beads store.

- Scope: `urn:uuid:cc68ba25-b7b1-4922-9f32-edc8209c4456`
- Prefix: `repos/csells/home-lab-registry`

Run `lab-beads start` from the checkout. Use `lab-beads me --repo` for ready work
and recent memories, `lab-beads list --repo` for open records and `lab-beads search WORDS`
to search. Follow the `lab-beads` skill to claim a task and record its outcome.

## Find a record

```sh
lab-beads show repos/csells/home-lab-registry/memories/architecture
lab-beads show repos/csells/home-lab-registry/tasks/0020
```

Replace the final key with one from the table. Epics and individual tasks both use
the `tasks` path. The original plan numbers remain their keys.

| Area | Memory keys | Task keys |
| --- | --- | --- |
| Platform direction and ownership | `home-lab`, `architecture`, `source-imports`, `source-provenance`, `usage-audit` | |
| Registry and dashboard | `registry-dashboard`, `inventory-evidence`, `graph-layout` | `0005` |
| Environments and recovery | `allocator`, `allocator-acceptance`, `ledger-recovery`, `pool-images` | `0014` |
| Deployment and access | `platform-release`, `platform-verification`, `vault-access` | |
| Daily archive and Mac coverage | `archive-architecture`, `archive-search`, `mac-rollout` | `0013`, `0016` |
| Session lineage and removal | `guided-removal`, `older-backups` | `0018`, `0019` |
| Hourly session exports | `session-archive`, `session-exports`, `hourly-collection` | `0020` |

The [archive](archived/README.md) preserves the original documents. Update the
beads as work progresses. Keep operational runbooks in their existing locations.
