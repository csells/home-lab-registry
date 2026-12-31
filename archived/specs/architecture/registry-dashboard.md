# Registry and dashboard architecture

Publisher coverage checked 2026-12-12 UTC against the live registry. The dashboard
uses React and TypeScript with a Rust backend. The registry serves its existing
TLS API and SQLite catalog through Rust. Backrest uses the Rust export hook
for enrolled fleet plans. Artifact digests, exact deployed scope and rollback
evidence are in the registry. Lease allocation runs in the combined production release.

This is the implementation detail for the [whole-lab architecture](current.md).

## Components and data flow

```mermaid
flowchart LR
  Operator[Human browser] --> Proxy[Authenticated HTTPS proxy]
  Proxy --> Dashboard[Dashboard]
  Dashboard --> Registry[Registry HTTPS API / SQLite]
  Agent[Agent CLI] --> Registry
  Agent -->|Scoped task credential| Allocator[Allocator / separate lease ledger]
  Dashboard -->|Read-only lease review| Allocator
  Collector[Machine collector] -->|Address announcements| Registry
  Dashboard -->|mTLS metrics while viewed| Collector
  Dashboard -->|Persistent mTLS guest inventory subscription| Collector
  Dashboard -->|Session launch| Terminal[Guacamole / pinned SSH]
  Operator2[Operator machine] -->|On-demand read-only audit| Infra[Router / hypervisors / appliances]
  Backup[Central backup controller] -->|Resolve sources| Registry
  Backup -->|Constrained SSH export| Sources[Service configuration sources]
  Backup --> Drive[Encrypted Google Drive backups]
```

### Catalog and discovery

[`registry/rust/src/service.rs`](../../registry/rust/src/service.rs) serves a Rust
HTTPS API backed by SQLite. Service and machine documents share `/v1/services`;
capabilities and resource metadata distinguish types. Separate tables store revision
history, health observations and address presence. Writes require a writer token
and revision preconditions. A reader token permits discovery; enrolled machines
have separate scoped presence authentication. Catalog exports support recovery.

[`registry/rust/src/client.rs`](../../registry/rust/src/client.rs) supplies the CLI and authenticated
curl transport. It verifies TLS, rejects redirects, retries selected read failures,
and rejects incomplete responses. Ambiguous writes are not automatically replayed.
Private client configuration bootstraps discovery without consulting the dashboard.

The schema has a loosely structured `resources` object, whole-document updates,
a 65,536-byte request limit, and generic writer attribution in revision history.
Allocation transactions belong to the allocator and its own durable ledger.

### Address identity and presence

[`agent/registration.go`](../../agent/registration.go) runs independently of user
login and dashboard viewers. It checks the configured interface and announces an
address change or periodically refreshes presence. This reports addresses; it does
not allocate them or prove a router reservation exists.

[`registry/rust/src/enrollment.rs`](../../registry/rust/src/enrollment.rs) authenticates enrollments,
restricts allowed networks, supports collector-identity verification, and overlays
fresh or explicitly stale presence onto selected endpoints. Service bindings and
[`registry/rust/src/client.rs`](../../registry/rust/src/client.rs) let consumers resolve changing
addresses while preserving stable machine identity and pinned SSH host keys.

### Dashboard, access and observations

[`dashboard/rust/src/lib.rs`](../../dashboard/rust/src/lib.rs) serves the UI and authenticated
APIs behind a reverse proxy. The production dashboard loads the catalog at
startup, on **Refresh** and during **Reconcile now**. It subscribes to committed
metadata changes through the registry feed and delivers updates to browsers over
same-origin SSE. The production observation showed a connected catalog feed.
Staging verified live retirement, cursor reconnect and snapshot retry. React
renders the views. [Dashboard connection](../../dashboard/frontend/dashboard-connection.ts)
and [typed inventory state](../../dashboard/frontend/inventory.ts) handle ordering
and recovery.
[`dashboard/rust/src/inventory.rs`](../../dashboard/rust/src/inventory.rs) separates machines, services,
backup jobs and historical records. Catalog counts are not process counts.

The read-only Resources (`#map`) tab uses the same inventory and filters as the
Machines, Services and Backups tabs. Machine items retain `kind: machine` and add
`machine_type` (`machine`, `virtual-machine`, or `container`) and `machine_id`;
items also expose declared dependency IDs as `dependencies`. Physical machines have
a null parent. Guests use explicit `resources.machine_id`; hostname coincidence never
places a guest. No new registry schema, collector or discovery source is introduced.

[`resource-graph.ts`](../../dashboard/frontend/resource-graph.ts) builds a compound graph and
lays it out with ELK.js 0.12.1 Layered in a Web Worker, rendering
ELK's orthogonal edge sections. Stable input and a fixed seed make layout repeatable;
cached geometry avoids relayout on status-only refreshes. The graph renders at actual
size with no internal pan, zoom or click actions. Filters keep ancestors for context;
missing parents and cycles appear under Unplaced. Relationships are declarations,
not monitored traffic. The static-route allowlist adds only the named graph assets
and worker. The npm build supplies the worker from the pinned dependency. The [research decision](../research/graph-layout.md)
records alternatives, license and version pin.

Validation: `dashboard/frontend/tests/resource-graph.test.ts` covers hierarchy, ancestor/cyclic edges,
stable ordering, filtering and orthogonal routes; `dashboard/rust/tests/http_contract.rs` covers
placement metadata; `dashboard/frontend/tests/browser/resources.test.ts` renders the tab through the real
static routes/CSP at desktop and phone widths.

Protected credential-copy controls and Guacamole session launch use private
configuration outside source control. Host-console credentials are distinct from
KVM credentials. This is a trusted operator interface with privileged access, not
a multi-tenant or task-scoped provisioning boundary.

The Go collector in [`agent/`](../../agent/) samples resource usage into bounded
local memory, normally ten minutes of history. It continues sampling without
viewers. [`dashboard/rust/src/collector.rs`](../../dashboard/rust/src/collector.rs) shares one upstream
mTLS stream per watched machine and fans it out through browser SSE. Hidden tabs
unsubscribe. Collector restart loses its RAM history; gaps are not fabricated.
The stream is not a durable task-evidence archive. Collection overhead has specific
qualification evidence in [`deploy/metrics/`](../../deploy/metrics/), not a universal
zero-overhead guarantee.

Health observations expire independently of resource metrics. Each machine's
collector reads its own hypervisor inventory (Proxmox API with a read-only token,
or `tart list`) and serves it on the same mutually authenticated listener.
[`dashboard/rust/src/guests.rs`](../../dashboard/rust/src/guests.rs) subscribes
through `InventorySubscriptions` to one inventory stream per configured collector.
Each stream sends a cached first report, change events and freshness heartbeats.
Local hypervisor sampling continues. The candidate Go collector also has native
Proxmox and Tart change triggers with sampling fallback. The dashboard expires state with the report,
at most fifteen minutes after observation. Browser terminals use separate
credentials. Runtime, reachability, application function and available capacity
are different facts.

[`dashboard/rust/src/reconcile.rs`](../../dashboard/rust/src/reconcile.rs) joins fresh
reports and explicit host/guest bindings, including the legacy structured IDs.
It reports guest mismatches, records for review and incomplete coverage separately.
An unverified collector produces a coverage warning. Missing-guest findings
require a fresh complete report. **Reconcile now** reloads catalog metadata and
reconnects to each collector's current report. The accepted comparison ID ties the
browser result to that request on both the stream and the status endpoint.
The Discrepancies tab combines deployment discrepancies, current machine, service
and backup failures, published IP reservation audit violations, and current
lease problems. Warnings and expired or inconclusive checks have separate counts.
Catalog and collector freshness are independent. The dashboard labels disconnected
catalog feeds and any isolated preview catalog snapshot. In the registry change
stream, health-only events name affected records for a bounded health read.
Endpoint and deployment changes update the full catalog. Lease ownership is
rechecked on a guest change, a manual comparison or recovery from a failed join.
While a dashboard is viewed, one shared read of the allocator's issue summary
runs per dashboard instance at most once every twenty seconds during ordinary
viewing, and also when the next known lease becomes overdue or on explicit refresh.
The current summary reaches browsers through the dashboard stream.
Machine cards show observed hardware facts with their own freshness. The
candidate preview verified six configured collectors, one unconfigured host
and two devices explicitly outside guest inventory scope. Authenticated API consumers can retrieve the observed
inventory. [Plan 0005](../plans/0005-inventory-coverage-and-change-delivery.md)
tracks deployment coverage.

[`TestGuestStreamInitialChangeAndQuiet`](../../agent/guest_stream_test.go),
[`Inventory stream tests`](../../dashboard/rust/tests/http_contract.rs) and
[`Reconciliation tests`](../../dashboard/rust/src/reconcile.rs) cover stream
delivery, freshness and discrepancy semantics. The production rollout verified
all six configured streams, authenticated mobile rendering and manual comparison.
Production also verified metadata changes and native guest events. The
remaining publisher enrollment check is in [plan 0005](../plans/0005-inventory-coverage-and-change-delivery.md).
[Delivery record](../plans/archive/0003-inventory-reconciliation.md)

The IP audit is an on-demand, read-only operation run from an operator machine,
implemented in [`lab-network-audit`](../../dashboard/rust/src/network/mod.rs) and its
collectors. The Discrepancies tab uses the latest result published to the registry. The audit compares
router authority with host/guest/appliance configuration and distinguishes violations
from incomplete verification. It detects problems; it is not an admission controller.

### Configuration backup and recovery

[`backup/rust/src/bin/lab-backup-collect.rs`](../../backup/rust/src/bin/lab-backup-collect.rs) is the Rust export hook in use on enrolled
Backrest plans. It resolves sources through the registry, uses pinned SSH,
and checks exported archives in temporary staging. For supported guest sources,
[`backup/rust/src/lib.rs`](../../backup/rust/src/lib.rs) checks the binding against a fresh
observation before choosing the address. The forced read-only command in
[`backup/rust/src/bin/lab-backup-proxmox-observe.rs`](../../backup/rust/src/bin/lab-backup-proxmox-observe.rs) accepts only enrolled
guests. Portable archive validation preserves the native restore bytes.

Backrest, restic and rclone handle scheduling, versioning, encryption and Google
Drive storage. Deployment profiles and credentials are private.
[Capture tests](../../backup/rust/tests/capture.rs) cover identity and access
rejection, portable acceptance and corrupt archives. The production deployment record
holds source hashes and restore evidence. The combined release's encrypted
restore verified the catalog, lease ledger and matching witness. [Merged collector delivery](https://github.com/csells/home-lab-registry/pull/1)

Independent recovery requires both a catalog export and private bootstrap/access
configuration. The recovery bundle must be retrievable without the failed registry
host. This document specifies the dependency; it does not certify every backup.

## Environment operations today

Agents use the home-lab skill to discover the production allocator, then
acquire and renew leases through its scoped HTTPS API. Release and expiry
delete the guest without a capture on Proxmox and Tart; this replaced
checkpoint-gated reclamation on 2026-12-06.
See the [allocator architecture](current.md#environment-allocator).

The production dashboard uses a dedicated read-only review credential to read
lease summaries and an active clone projection from the
[Rust allocator review API](../../allocator/rust/src/review.rs). It joins that projection on
changed guest observations or manual comparison. Unchanged heartbeats use the
cached join. An unavailable allocator yields an unverified ownership entry.
The join needs `inventory_machines`, a map from each pool host's Proxmox node
to its registry machine; a lease guest on an unmapped node is reported as an
unregistered guest, so adding a pool host adds its node to the map. The join
accepts an inventory of any size; the earlier eight-guest limit, left from the
fixed slots, was removed in release `2735f8c4` (2026-12-07).
Provider mutation, task access and evidence retrieval stay under the controller's
separate authorization checks. The live staging browser verified the managed
lease link and row removal after release. Production verified lease issues
through the authenticated dashboard. [Dashboard join](../../dashboard/rust/src/reconcile.rs) · [Lease projection](../../allocator/rust/src/review.rs)

The Leases tab lists current leases and paged history from the same review
credential. Each review row carries the lease's task, owner, phase, deadline,
holds and reviewer, and since release `f45e2683` (2026-12-13) its recipe, a
custom image's requested name with a 12-hex-digit digest prefix, and its
console state. It never carries template identity, the full digest or the
lease's requirements. Each card shows an **Image** row (`Debian lease image`,
`macOS Xcode`, or `NAME · sha256:SHORT`) and, for a lease that asked for a
console, a badge beside the phase: `Console` while granted, otherwise
`Console` and its state, such as `Console revoked`. Production showed these
for a Debian lease, a released CachyOS console lease and macOS Xcode leases.
[Lease cards](../../dashboard/frontend/lease-view.tsx)

Its **Held capacity** view shows each pool host's free thin storage, overdue
leases, guests outside the pools and leases larger than their use. The
[dashboard](../../dashboard/rust/src/held.rs) adds each outside guest's owner
from the registry to the allocator's report. The view changes nothing.

Persistent services and disposable development have different lifecycles. Service
source changes require an isolated staging VM and explicit promotion approval;
promotion includes verified cleanup of dedicated staging resources. Existing
third-party installation/migration follows its authorized backup and cutover plan.

## Native inventory and deployment evidence

Proxmox and Tart collectors combine native event notification with periodic
observation. When an established watcher fails, the agent falls back to
polling. The dashboard preserves the delivery mode on a fresh
authenticated report. Live watcher-loss tests exercised both providers.
Proxmox collectors take guest states from each online node's own `qemu` and
`lxc` lists, because the cluster resource list's states lag about ten seconds
and can show a reused VMID's previous state; the resource list remains the
fallback ([reader](../../agent/guests.go), `TestProxmoxStatesComeFromLiveNodeLists`).
Temporary candidate collectors matched hardware readings on four eligible
Proxmox nodes and the Apple host. Five installed collectors supply fresh
hardware in production and, since 2026-12-08, deliver guest changes
event-assisted about a second after the provider records them.
The inventory plan tracks other publisher coverage.

The native deployment sync uses known local service identity and generation
for systemd units, launchd jobs and Docker containers
([`lab-register-deployment`](../../registry/rust/src/bin/lab-register-deployment.rs),
`observe_systemd`, `observe_launchd` and `observe_docker` in
[deployment.rs](../../registry/rust/src/deployment.rs)).
Real systemd and launchd jobs remained registered while stopped or idle. A
stopped Docker container stays registered. Docker's "No such container" retires
a record only while the daemon itself answers; an unreachable daemon leaves it
alone (`docker_observation_needs_the_exact_container_and_a_reachable_daemon`).
Retirement required verified removal and rejected stale generations.

A record with a native binding is verified by an enrolled runtime publisher:
`lab-publish-runtime` on the deployment host, with its own token, which the
registry accepts only while the record's binding equals the enrolled one
(`runtime_publishers` in the registry configuration). Runtime reports
distinguish fresh absence, unavailable observation and expired observation, and
the dashboard reports a native binding without a fresh observation as
unverified. The December 12 UTC registry check found nineteen enrolled deployments.
Publishers report every five minutes with a 15-minute expiry. Enrollment alone
cannot establish a fresh observation. The systemd probe reads system units;
a per-user unit needs a probe that reads that user's own service manager. An
appliance with no general-purpose host (such as a Home Assistant OS guest) has
nowhere to run a publisher, and services already verified through a guest
binding keep it, because moving them to a native binding would unmap the guest.
Deployment tools register and retire through the
[operating contract](../../docs/inventory-reconciliation.md); observations inform
discrepancy reports, and deletion still requires ownership verified by the
deployment's own authority. See
[inventory coverage](../plans/0005-inventory-coverage-and-change-delivery.md)
for open coverage.

## Change discipline

Keep the [vision](../vision/home-lab.md) stable around outcomes. Keep unimplemented
designs in numbered plans. When behavior is implemented and verified, record it
here as the design now stands with its validation, and archive the plan once
its work is done; an active plan keeps only open work.
Do not copy private inventory into these documents.
