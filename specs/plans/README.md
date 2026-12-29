# Home-lab plans

This index covers the public platform plans. Active plans hold only work still to do.
When a plan's work is done, its design is recorded in
[`specs/architecture/`](../architecture/current.md) and the plan moves to the
archive, which keeps the delivery evidence and scope decisions. Private
operations planning, including the security hardening plan, stays outside
the public repository and this index.

## Active

| Plan | Current state |
| --- | --- |
| [0005 Inventory coverage and change delivery](0005-inventory-coverage-and-change-delivery.md) | One closing item: enroll the user-service publisher, whose candidate passed staging. |
| [0013 Local agent archive](0013-local-agent-archive.md) | Production serves ranked native files from compressed storage. Everything readable is indexed since December 25, in an index a quarter of the former size. Open: daily index cost in production, text in older revisions, alert and rollback checks, and producer coverage. |
| [0014 Pool images for every test VM](0014-pool-recipes-for-every-test-vm.md) | Open: moving hand-made test guests into pools, the NVMe move, and plan 0015's remainder: sized Mac leases, image-import edge cases and a pinned compiler. |
| [0016 Mac conversation coverage](0016-mac-conversation-coverage.md) | Production captures every agent store on the operator Mac since December 28. Open: the next daily receipts and release of the held predecessor. |
| [0017 Permanent thread purge](0017-thread-purge.md) | The first version failed an adversarial review in both directions and was not deployed. Plan 0018 replaced how it decides ownership. |
| [0018 Session lineage and guided removal](0018-session-lineage-and-guided-removal.md) | Records which thread or session started each agent session, and removes a session through an investigating agent, an approved list and fixed code. In production since December 28. The first production library removal succeeded. Encrypted history verification, BB deletion checks, hook enrollment and agents without hooks remain open. |
| [0019 Background archive removal](0019-background-archive-removal.md) | Deployed December 28 after a successful restore drill. The first scheduled index and full-scale queued pass remain to be verified. |

## Archived

| Plan | Delivery |
| --- | --- |
| [0001 Renewable test environments](archive/0001-renewable-test-environments.md) | Shipped host pools sized from live headroom, one Docker-ready lease image, release without capture, launcher credentials for bb Claude Code, Pi and Codex agents, and verified older-backup and lost-witness recovery. Archived plan 0009 records the owner's closure of the remainder. |
| [0003 Inventory reconciliation](archive/0003-inventory-reconciliation.md) | Shipped authenticated guest streams, exact deployment matching, discrepancy reporting and the manual comparison. |
| [0004 Platform source consolidation](archive/0004-platform-source-consolidation.md) | Shipped the collector, allocator, Tart worker, Mac service helper and Tart recipe qualification. The owner closed the broader campaign. Each future import still requires a source and parity review. |
| [0006 Dashboard health review](archive/0006-dashboard-health-review.md) | Eight dashboard corrections verified in staging. Archived plan 0009 holds their production checks. |
| [0007 React, TypeScript and Rust port](archive/0007-react-typescript-and-rust-port.md) | Core port verified in disposable staging. Plan 0008 records production delivery and plan 0009 its follow-up. |
| [0008 Finish the Rust and TypeScript migration](archive/0008-remove-python-and-javascript.md) | Shipped the combined registry, dashboard and allocator release and the Rust fleet backup hook. Plan 0009 holds the remaining verification. |
| [0009 Production platform verification](archive/0009-production-platform-verification.md) | Verified the combined releases through `4c6b4959` in production, retired the old pool and primary slot, and added the replacement pool. Its NVMe move went to plan 0014. |
| [0010 Service secret management in OpenBao](archive/0010-service-secret-management.md) | Agents delete and purge their secrets in production, workload sign-ins enroll and retire without root, and the skill client is installed. The owner dropped co-editing and per-service ownership mapping on 2026-12-12; the plan keeps their text. |
| [0011 Cumulative agent session files](archive/0011-cumulative-agent-session-files.md) | Shipped the production Recoll index, unattended daily receipts, pinned Drive reads and an encrypted baseline restore without rebuilding. Plan 0013 superseded its serving design and carries its open checks. |
| [0015 Leases on demand](archive/0015-leases-on-demand.md) | Production admits by physical capacity without floors or quotas, with task access of 30 days to a year, early release, growth of held leases, the held-capacity view and a pool fullness notification. Plan 0014 carries its remainder. |
