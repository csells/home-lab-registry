# Home-lab plans

This index covers the public platform plans. Active plans track implementation
and verification work. The archive records verified deliveries and scope decisions. Private
operations planning, including the security hardening plan, stays outside
the public repository and this index.

## Active

| Plan | Current state |
| --- | --- |
| [0005 Inventory coverage and change delivery](0005-inventory-coverage-and-change-delivery.md) | Production verified the catalog feed, six guest streams and event delivery on five collectors. Nineteen runtime publishers are enrolled. The user-service publisher, whose candidate passed staging, remains the closing check. |
| [0009 Production platform verification](0009-production-platform-verification.md) | Production release `4c6b4959` verified concurrent archive searches and pinned downloads. The former pool and primary slot are retired. A replacement Linux pool passed a real lease on 2026-12-12; moving it to new storage is open. Two conditional OpenBao checks remain. |
| [0011 Cumulative agent session files](0011-cumulative-agent-session-files.md) | The migrated production index applied a daily receipt unattended. Scoped searches and pinned Drive reads passed. Source coverage, recovery from missed or interrupted publication and recurring checkpoints remain open. |
| [0013 Local agent archive](0013-local-agent-archive.md) | Staging reused the index and verified all catalogued revisions, direct reads and an incremental update. Fleet collection, cross-provider evidence, browser checks and independent encrypted recovery remain open. |

## Archived

| Plan | Delivery |
| --- | --- |
| [0001 Renewable test environments](archive/0001-renewable-test-environments.md) | Shipped host pools sized from live headroom, one Docker-ready lease image, release without capture, launcher credentials for bb Claude Code, Pi and Codex agents, and verified older-backup and lost-witness recovery. Plan 0009 records the owner's closure of the remainder. |
| [0003 Inventory reconciliation](archive/0003-inventory-reconciliation.md) | Shipped authenticated guest streams, exact deployment matching, discrepancy reporting and the manual comparison. |
| [0004 Platform source consolidation](archive/0004-platform-source-consolidation.md) | Shipped the collector, allocator, Tart worker, Mac service helper and Tart recipe qualification. The owner closed the broader campaign. Each future import still requires a source and parity review. |
| [0006 Dashboard health review](archive/0006-dashboard-health-review.md) | Eight dashboard corrections verified in staging. Plan 0009 carries remaining production checks. |
| [0007 React, TypeScript and Rust port](archive/0007-react-typescript-and-rust-port.md) | Core port verified in disposable staging. Plan 0008 records production delivery and plan 0009 tracks follow-up. |
| [0008 Finish the Rust and TypeScript migration](archive/0008-remove-python-and-javascript.md) | Shipped the combined registry, dashboard and allocator release and the Rust fleet backup hook. Plan 0009 carries remaining verification. |
| [0010 Service secret management in OpenBao](archive/0010-service-secret-management.md) | Agents delete and purge their secrets in production, workload sign-ins enroll and retire without root, and the skill client is installed. Plan 0009 retains owner co-editing and per-service ownership mapping and records closure of the launcher work. |
