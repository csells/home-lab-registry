# Working on Home Lab Registry

This public repository owns the reusable home-lab platform: registry/dashboard,
collectors and reconciliation, environment allocation/lifecycle, provider adapters,
and shared Apple-worker tooling. Preserve application source ownership and private
deployment configuration. Use the deployed contract identified by the live registry.

## Read by task

Read [BDP.md](BDP.md) for the repo's task and memory keys. Use the
`lab-beads` skill to find and claim work before making changes.

- For product, placement or platform decisions, read the `home-lab` memory.
- For leases, recovery or Mac workers, start with `allocator`, `ledger-recovery`
  and `allocator-acceptance`.
- For source imports, read `source-imports` and establish the actual deployed
  revision and source owner before copying.
- For alternatives and prior evidence, read `usage-audit` and `source-provenance`.
- For implemented boundaries, start with `architecture` and `registry-dashboard`.
  Verify the combined production release and enabled scopes in the live registry.
- For release verification and recovery drills, read [the deployment guide](deploy/README.md)
  and the `platform-release` and `platform-verification` memories.

For past agent work, start with the project-scoped [agent-home-lab-search skill](.bb/skills/agent-home-lab-search/SKILL.md), including when working inside BB. Search the whole archive unless the question narrows its scope. Check native evidence across relevant providers and count mirrored conversations once. Use the BB CLI for current thread state and BB operations. Explain any outside source needed to fill an archive gap.

## Execution and verification

Use the home-lab skill before choosing or operating a host/service. Discover current
endpoints, capabilities, constraints, ownership, dependencies and recovery from the
central registry; verify relevant live state. Keep records there and procedures in
the skill. Inventory observations and authoritative capacity reservations are distinct.
Catalog writes alone do not authorize provider mutations.

Develop service changes in a disposable VM against actual registry/host/service
interfaces, with dedicated least-privilege staging credentials. Preserve stable code,
configuration and user data. Copying an existing secret requires explicit authorization.
Exercise actual browser interactions for UI changes and real lifecycle/failure recovery
for controllers. Present working staging; merge/promote service changes only after
explicit approval of that candidate. Promotion includes production verification,
preserved evidence/rollback artifacts, and cleanup of exactly owned staging resources.
Stage and promote the registry, dashboard and allocator as one
[platform release](deploy/README.md), and rebuild the Apple host's Tart worker
from the same commit. Use the same bundle in both environments. Documentation-only commits do not deploy or promote services.

Third-party installation/migration follows its authorized backup, validation and
rollback plan; preserve already granted authority and explicit cutover requirements.
Respect task ownership, review holds and shared dependencies. Missing observations
do not authorize deletion. Verify backups, rollback and independent recovery before
changes that could disrupt access or data. Prefer DHCP and verified reservations.

## Publication and documentation

Keep credentials, real inventory, internal thread locators, private deployment exports,
personal data and recovery archives out of public Git and logs. Publish reviewed
source, redacted research, placeholders and secret references. Keep tasks, plans,
research, decisions and lessons in lab beads. Close tasks only after verifying
the required work. Update implemented architecture only with evidence.
Before committing docs, check links, publication
exposure, consistency and `git diff --check`; prose checks are not runtime validation.
