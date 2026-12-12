# Home-lab plans

This index covers the public platform plans. Active plans track implementation
and verification work. The archive records verified deliveries. Private
operations planning, including the security hardening plan, stays outside
the public repository and this index.

## Active

| Plan | Current state |
| --- | --- |
| [0013 Local agent archive](0013-local-agent-archive.md) | Staging verified all catalogued versions, read-only file access and incremental updates to the reused index. Fleet collection, authenticated browser checks and independent encrypted recovery remain open. |
| [0004 Platform source consolidation](0004-platform-source-consolidation.md) | The backup collector and allocator run in production. Reusable Mac tooling packaging and additional component provenance remain open. |
| [0005 Inventory coverage and change delivery](0005-inventory-coverage-and-change-delivery.md) | Production verified a connected catalog feed, six guest collectors and fresh hardware from five publishers. A benign registry change reached the reconnected production dashboard. All five installed collectors deliver guest changes event-assisted within about a second. Docker deployment sync shipped, and production publishers verify thirteen native deployments; the remaining services' presence and deployment-tool coverage stay open. |
| [0009 Production platform verification](0009-production-platform-verification.md) | Dashboard reconnection, live discrepancies and an idle performance sample passed in production. Release `b048e0a4` recovers releases whose guest shutdown fails, with `c60363bc` retained for rollback. An off-host OpenBao restore drill passed on 2026-12-08, and the former checkpoint Drive folder is gone. Tracks the Badger pool removal, deferred drills and plan 0001's on-need remainder. |
| [0011 Cumulative agent session files](0011-cumulative-agent-session-files.md) | Recoll/Xapian is the sole supported archive index. Production search passed after the former reader was released. A fresh VM restored the encrypted baseline without rebuilding. The interrupted update never published and the drill was stopped. Production added 331 historical files while preserving every prior search entry. Production verified single-request Drive reads and their latency. Unattended updates, recurring checkpoints, recovery after interruption and source coverage remain open. |

## Archived

| Plan | Delivery |
| --- | --- |
| [0001 Renewable test environments](archive/0001-renewable-test-environments.md) | Shipped host pools sized from live headroom, one Docker-ready lease image, release without capture, launcher credentials for bb Claude Code, Pi and Codex agents, and verified older-backup and lost-witness recovery. Plan 0009 carries the on-need remainder. |
| [0003 Inventory reconciliation](archive/0003-inventory-reconciliation.md) | Shipped authenticated guest streams, exact deployment matching, discrepancy reporting and the manual comparison. |
| [0006 Dashboard health review](archive/0006-dashboard-health-review.md) | Eight dashboard corrections verified in staging. Plan 0009 carries remaining production checks. |
| [0007 React, TypeScript and Rust port](archive/0007-react-typescript-and-rust-port.md) | Core port verified in disposable staging. Plan 0008 records production delivery and plan 0009 tracks follow-up. |
| [0008 Finish the Rust and TypeScript migration](archive/0008-remove-python-and-javascript.md) | Shipped the combined registry, dashboard and allocator release and the Rust fleet backup hook. Plan 0009 carries remaining verification. |
| [0010 Service secret management in OpenBao](archive/0010-service-secret-management.md) | Agents delete and purge their secrets in production, workload sign-ins enroll and retire without root, and the skill client is installed. Plan 0009 carries owner co-editing, ownership mapping and launcher work. |
