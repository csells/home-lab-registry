# Current home-lab architecture

The platform release record covers `68790f1c`. The [archive](#agent-conversation-archive)
has a separate release cycle.
Use the registry for current inventory, access and operational evidence.

The [vision](../vision/home-lab.md) describes intended outcomes. The
archived [environment leasing plan](../plans/archive/0001-renewable-test-environments.md)
holds the allocator's production and staging evidence.
Archived [plan 0009](../plans/archive/0009-production-platform-verification.md) holds the production verification evidence for the decisions recorded here.

## System boundaries

The lab combines persistent household services, agent orchestration and development
workloads, shared application capabilities, and the infrastructure needed to operate
and recover them. It is a heterogeneous collection of managed hosts and guests,
not one uniform scheduler-controlled compute cluster.

```mermaid
flowchart TB
  People[People: home use / remote administration / development]
  Agents[BB and coding agents]
  Registry[Registry: discovery and operational records]
  Dashboard[Dashboard and browser access]
  Allocator[Environment allocator]
  Compute[Proxmox guests / native macOS / platform-specific workers]
  Home[Home automation and media]
  Shared[Speech / models / mail / hosted applications]
  Tests[Project integration and disposable staging]
  Router[Router: household LAN allocation]
  Recovery[SSH / hypervisor console / KVM / supported power management]
  Backup[Central configuration backup]
  Drive[Encrypted Google Drive backups]
  People --> Home
  People --> Agents
  People --> Dashboard
  Dashboard --> Registry
  Agents --> Registry
  Agents -->|Scoped leases| Allocator
  Dashboard -->|Read-only lease status| Allocator
  Allocator -->|Enrolled guests and workers| Compute
  Agents --> Shared
  Compute --> Home
  Compute --> Shared
  Compute --> Tests
  Compute -->|Presence and observations| Registry
  Router -->|DHCP and reservations| Compute
  Dashboard --> Recovery
  Recovery --> Compute
  Backup -->|Discover sources| Registry
  Backup -->|Collect configuration| Compute
  Backup --> Drive
```

Arrows show relationships, not comprehensive network flows. The router also serves
household devices and management appliances. External service access and third-party
cloud dependencies have their own authentication and availability requirements.

## Compute and workload isolation

Proxmox hosts provide full VMs and Linux containers. Full VMs provide independent
operating systems and the boundary used for service-development staging. Containers
host suitable persistent Linux applications with lower guest overhead and explicit
host-kernel/device dependencies. Neither choice is universal: guest type follows
vendor support, hardware access and the workload's isolation requirements.

The Apple platform supplies native macOS applications and platform-specific testing.
Native service managers and Docker-based deployments coexist with Proxmox workloads;
the entire lab has not been converted to one runtime. Platform tools and registered
templates are the provisioning mechanisms, not evidence that every requested OS,
emulator or hardware-accelerated combination is qualified.

GPU and media acceleration are host-specific capabilities. Guest assignment,
drivers, sharing constraints and workload qualification must be read from current
records. A host GPU metric is not proof that a particular guest can use that GPU.
Personal Windows/gaming use and dual-boot availability are also allocation constraints,
not capacity that an agent may interrupt automatically.

There is no documented unified capacity scheduler or universal shared-storage/HA
layer in this architecture. Local guest disks and physical-host dependencies matter.
A stopped guest can still consume storage. Do not infer migration, failover or
cross-platform portability from the presence of multiple hypervisors.

## Persistent household services

Home Assistant runs as HAOS in a persistent Proxmox VM. Its automation path includes
Matter service integration and a separately powered ESPHome Bluetooth proxy for
supported devices. Those transports are dependencies of device behavior; they are
not interchangeable with the Home Assistant application or a Mac Bluetooth process.

Plex runs as a persistent Linux container service, with a separate scheduled rclone
media-sync function in the same guest. The sync selects the configured Google Drive
media folders for local Plex use. Library metadata, media availability and hardware
transcoding have distinct validation needs. Media synchronization is separate from
the configuration backup system, even though both use Google Drive-related tooling.

Unattended startup is part of these deployments. Routine application operation does
not require a human console login. Their persistent configuration and device/media
relationships must survive migration and maintenance. Protected placement and safe
changes are currently operating procedures, not guarantees of an automated allocator.

## Agent orchestration and project workloads

BB provides persistent coding-agent orchestration; related development/integration
instances are distinct workloads. Its current placement and dependencies belong in
the registry. The architectural intent to use suitable persistent compute is not
proof of a completed orchestration migration.

Agents discover resources through the home-lab skill and registry, then use recorded
SSH or hypervisor access and templates to operate guests. Project services include
persistent integrations, reviewable application deployments and disposable staging.
These are separate from the agent process that requested them. A test VM need not
run the coding agent.

Agents discover the production allocator through the registry and use one
lease contract across enrolled Linux and Tart workers. Operators use
registry runbooks and hypervisor administration for other placements.
Production advertises voice and model bindings. Staging verified scoped
Ollama use and NativeLink execution through a private route. Release and
credential revocation both gated task access in those trials.

## Shared application capabilities

The shared speech service exposes speech-related capabilities with Pocket TTS and
voice selection; a named voice is a supported option within the service, not a
separate infrastructure stack. Native platform supervision is part of its recorded
deployment. Model inference is a separate service role, with its own capacity and
hardware requirements; speech and model inference should not be conflated.

Agent email uses a persistent mail server with protocol endpoints and a separate
webmail interface. Hosted applications and shared integrations have their own
service records and deployment lifecycles. Registry dependencies describe how to
find these services; credentials and caller authorization remain separate.

Tests may call authorized shared services through supported interfaces. That does
not authorize replacing a stable implementation with candidate code. Work requiring
a modified dependency follows the disposable-development isolation rules.

## Networking, identity and access

The household eero router is the IPv4 allocation authority. DHCP is preferred;
static LAN assignments require matching router reservations for the interface's own
MAC. Isolated guest/NAT networks, container networks, VPNs and loopback are different
address scopes. Their existence does not authorize claiming another household lease.

Enrolled metrics agents also report address presence, independently of logged-in
users. Registry bindings update selected service, monitoring and access endpoints
while SSH keys and TLS identities remain tied to machine identity. This is explicit
enrollment and binding, not automatic discovery of every device or allocation of IPs.

Human access combines the authenticated public dashboard, browser SSH through
Guacamole, and supported hypervisor, KVM and AMT interfaces. Some appliance paths
require LAN/VPN reachability. Network KVMs are independent devices with their own
credentials, addresses and certificates; reaching one does not establish working
video, host login or host power control. Recovery capability is verified per machine.

Public access uses authenticated HTTPS proxy/tunnel routes where configured. Not
all service endpoints are public. Private client configuration and protected secret
stores supply bootstrap and credentials. The current operator dashboard has powerful
access; it is not the scoped authority boundary proposed for ordinary test agents.

### OpenBao service secrets

The shared vault provides native Google sign-in for the owner and machine sign-in for enrolled workloads. The owner has verified browser login. Service records identify credential paths and consumers. A consumer reference alone does not grant management rights.

In the staged launcher handoff, `lab-prepare-task` calls `issue_openbao` with the principal from the allocator's authenticated grant. The task receives a single-use wrapped login in its private session. A separate assignment operator binds the authenticated entity to a service policy through an internal OpenBao group. Withdrawal removes that service membership. Two tasks exercised the same service independently, and a refreshed session respected withdrawal. A trusted administrator created a new service policy after bootstrap retirement. A fresh login updated, rolled back and retired it after a disposable Raft restart. Native AppRole also passed expiry and service reassignment with peer isolation. [Persistent policy check](../../deploy/openbao/check-policy-maintenance.py). The shared installation has a dedicated machine administrator for service policies and memberships. After temporary root was revoked, a fresh login changed and rolled back a policy and withdrew an assignment. Both existing and fresh sessions of the withdrawn principal lost access. Five registered production consumers still fetched their credentials. Agent deletion uses the same mechanism. `service-manager-home-lab` and `service-manager-acquire-service` reach the existing `home-lab-kv` and `acquire-cwb7-migration` roles through managed assignment groups. They grant soft delete, undelete and purge within each role's write scope, except that the physical hosts' rescue records (`home-lab/machine-{badger,bumble,dragon,otter,thinkpad}/`) allow soft delete only. Workload sign-ins are AppRole roles named `workload-<registry-id>` with `default`-only tokens and a required SecretID. They get service access through the same assignment groups, and the administrator enrolls and retires them through `service-manager-workload-enrollment` with no restart or root. [Workload helper](../../deploy/openbao/workload-signin), [runbook](../../deploy/openbao/assignment.md#workload-sign-ins). The service administrator is the vault's full administrator by design: whoever writes access policies can grant any permission. Agents on the Mac mini operator route administer the vault through it, because the home lab exists so agents can manage it. Workloads only read their assigned secrets, and recovery material stays off the vault. Known limits: retired workloads leave inert identity entities. The handoff shipped in release `83d2ef2a`. The last [production check](../plans/archive/0001-renewable-test-environments.md#carried-from-archived-plan-0010) found it disabled. The shared-vault task lifecycle remains unverified. Agents on the Mac mini use the home-lab skill client, which supports create, read, update, delete, undelete and purge. [Launcher](../../allocator/rust/src/bin/lab-prepare-task.rs), [handoff check](../../deploy/openbao/check-handoff.py), [assignment check](../../deploy/openbao/check-assignments.py), [archived plan](../plans/archive/0010-service-secret-management.md).

## Discovery, observability and administration

The registry holds machine and service identities, relationships, capabilities,
runbooks, access references, backup coverage and dated observations. Skills carry
reusable procedures. Public source carries implementations and examples. The
registry is authoritative operational information, not proof that an observation
is still fresh or a desired configuration has been applied.

The dashboard adds a graphical machine/guest/service map alongside separate
machine, service and backup views, provides browser access,
and displays low-overhead CPU/RAM/GPU/disk history. Collectors retain bounded local
history and stream while viewed. Collectors also serve local guest inventory over
mutually authenticated TLS; the dashboard receives an initial cached report,
then changes and freshness heartbeats, and expires stale states. Collector-side
hypervisor sampling continues at its configured interval. **Reconcile now**
reloads the catalog and reconnects to the collector streams. The running
dashboard subscribes to registry metadata changes after loading current
records at startup. Background runtime collection uses mTLS and browser
terminals use pinned SSH. Health checks, guest inventory and address presence
remain separate from resource streaming; some run independently of viewers. Cached
metrics history is not a durable experiment archive.

An operator-triggered IP audit runs from an operator machine and compares router
authority with actual configuration. The dashboard displays the latest published
result and holds no audit credentials. The audit reports violations separately
from unverified coverage. It is read-only detection,
not preventive admission control. Routine monitoring is deterministic code, not
scheduled agent inference. Warnings and incomplete verification remain visible work.

The [registry/dashboard architecture](registry-dashboard.md) documents the HTTPS
API, SQLite state, collectors, authentication, update cadence and source modules.
[Plan 0005](../plans/0005-inventory-coverage-and-change-delivery.md) tracks the remaining
production enrollment of a per-user service publisher.

## Environment allocator

One durable SQLite ledger governs provider slots. Production offers two
Debian Proxmox host pools, a custom-image pool and a prepared Tart Xcode
slot. On December 12 the operator retired a pool and the fixed primary slot,
then verified a replacement pool on existing thin storage. The custom-image
pool shares that host since release `b1babbda` (2026-12-13). The allocator still
supports fixed slots. A host pool expands into one slot per reserved guest
ID and admits several leases at once, each sized to the request with
no shape maximum. Since release `68790f1c` (2026-12-24) admission refuses only
what the host physically cannot supply: a thin pool offers its measured free
space, less disks still being placed, pending growth and explicit reservations;
memory counts VMs at their maximum and running containers at their use; a
request may ask for up to the host's hardware threads. There are no storage or
memory floors, vCPU shares, or custom-image quotas. The older floor and quota
settings stay in the private configuration for rollback and are ignored. A refusal
names each host's free and requested amounts. Simultaneous requests for the
same space admit exactly one. Tests in
[`proxmox_dynamic.rs`](../../allocator/rust/src/proxmox_dynamic.rs) cover this,
including `thin_storage_admits_against_physical_use_not_provisioned_size` and
`no_legacy_floor_and_one_byte_short_is_refused`.

Pools are therefore overcommitted by design, and a full pool stalls the guests on
it. A scheduled read-only check outside the platform notifies the owner when a
pool's data or metadata reaches 85, 90 or 95 percent, or cannot be read.
The [held-capacity report](../../allocator/rust/src/held.rs) shows what could be
freed: overdue leases, guests outside the pools and leases using at most a
quarter of their memory. It only observes.

The Mac serves one lease at a time, an owner decision of 2026-12-24, in a fixed
shape. Known limits: one image template with an incomplete clone grant fails its
pool's whole image listing; the controller starts, and would write images to its
system disk, when the image store's filesystem is missing; and no compiler is
pinned, so a commit can build to different release IDs.
[Plan 0014](../plans/0014-pool-recipes-for-every-test-vm.md#carried-from-archived-plans)
tracks them.

Capacity reservations exist but production configures
no reservation credential: the owner decided on 2026-12-06 to issue one only
when a workflow needs it, and staging verified reservations by pool name. This replaced, on 2026-12-06, single-guest dynamic slots
capped by a configured maximum, which refused requests while hosts sat idle.

Pools whose `proxmox.node` matches share one capacity budget: admission counts
every lease, reservation and pool guest on that node, whichever pool holds it.
Such pools must carry identical `capacity` settings and disjoint guest ranges
and templates. Each lease's commitment uses its own pool's default shape or its
image's disk size. Pool names are lowercase letters and digits, starting with a
letter, at most 20 characters; the controller refuses to start with any other
name (`host_groups` in `allocator/rust/src/native_provider.rs`). Placement
chooses among the pools that fit by memory, then storage, then ID
(`allocator/rust/src/controller.rs`); a request cannot name a pool.

The platform offers exactly two kinds of image, an owner decision of
2026-12-13: the Debian lease image it maintains, and custom images their owners
supply. A host pool serves one or the other. A Debian pool pins one template.
A custom-image pool (`dynamic.custom_images {templates, max_disk_mib}`) has no
fixed template: the top `templates` IDs of its guest range hold image
templates and the rest are lease slots. A request names `recipe` (Debian or
Apple) or `image`, never both; any other recipe is `unsupported_recipe`. Every
test VM belongs in a pool, so hand-made test guests are migrating into leases.

The Debian pools clone one versioned lease image: the upstream Debian cloud image
plus the guest agent, the task account and its private workspace, SSH that
reads only the allocator-written task key, the disk-growth helper, Docker with
buildx and passwordless sudo for the task user. Host keys and machine identity
are generated on each lease's first boot. The image is built once from the
recipe (`build-image.sh` checks the upstream image's SHA-512), kept beside the
allocator and installed on each host's pool template by
`lab-allocator --install-images` through that host's pinned helper identity,
which checks its SHA-256 and keeps the template's ID, hardware UUID, bridge and
permissions. A pool refuses to clone from a template carrying another image.

**Custom images.** An owner registers an image (`POST /v1/images`, `lab-lease image register`)
with a name, the SHA-256 of its zstd-compressed raw disk, a readiness of `ssh`
or `console`, and optionally a display (`serial0`, `std`, `virtio`), an `https`
URL and up to 2 KiB of provenance. The allocator checks only the digest;
provenance is the owner's attestation, stored and shown with the image. The
file arrives by upload (`PUT /v1/images/{name}/content`, `lab-lease image
upload`) or by an allocator fetch that trusts the system roots and an optional
configured CA. It streams into the controller's image store while it is
hashed; a digest mismatch or a file larger than the store's free space keeps
nothing.

A background worker builds each stored digest's template in every
custom-image pool, one job at a time and outside the controller lock, recording
each step in the ledger. The pool's host helper rechecks the digest,
decompresses within the pool's physical free space, and builds
`lease-image-<first 12 hex>` in the lowest free template ID with a new hardware
UUID and a `sha256=` marker. The image is `ready` when every custom pool holds
its template; an existing template for the digest is reused. Every ten minutes
the worker removes a template the ledger never recorded unless an active image
or unreleased lease needs its digest. A lease (`acquire` with `image` as a name
or `sha256:<digest>`) records its template, and every provider step checks that
template's ID, name, UUID, volume, disk size and marker.

Only the registering principal may use an image; anyone else gets
`unknown_image`, the same answer as for a missing name. Owners who register the
same digest share its template and file. Stored files are bounded by the image
store's free space, and each pool's `templates` count bounds active digests
across owners (`register_image` in `allocator/rust/src/controller/image_registry.rs`). The
per-owner and store quotas were removed in release `68790f1c`. Templates occupy host storage that admission counts as used. Retiring an
image (`lab-lease image retire`) refuses new leases at once; running leases
keep their guests. Collection then removes the digest's templates and stored
file once no active name or unreleased lease needs it, and the helper will not
remove a template while a clone is in flight. A failed image keeps its error
and can be registered again.

An `ssh` image boots with SeaBIOS, runs cloud-init from the NoCloud seed on
`ide2` and the QEMU guest agent with file read and write, has the user
`lease-task` with sshd reading `/etc/ssh/lease_authorized_keys`, and admits
inbound SSH on port 22. The allocator writes that key file and reads
`/etc/ssh/ssh_host_ed25519_key.pub` through the agent to pin the host key; the
lease is ready when SSH works. Any other image registers as `console`, can be
leased only with a console, and is ready once its guest runs. The
[CachyOS desktop example](../../allocator/examples/cachyos-desktop-custom-image/README.md)
is a compliant image for its owner to maintain.

**Own-VM console.** A lease may ask for a console on its own guest (`"console": true`) from a pool
configured with `dynamic.console`. When the lease is ready the controller
records the grant, and the pool's host helper creates `leaseconsole-LEASE@pve`
with one ACL on `/vms/VMID` whose role has exactly `VM.Console`,
`VM.PowerMgmt` and `VM.Config.CDROM`. The helper refuses a guest outside its
pinned range or not named for the lease, and a role with any other privilege.
A pool may name an ISO-only storage; the grant then adds `Datastore.Audit` on
that storage alone, and its content is the allowed ISO set. A CD-ROM from it
is not a foreign volume in the pre-deletion identity check.

`POST /v1/leases/{id}/console` (`lab-lease console`) answers only the lease's
owner and replaces the user's `console` token, which expires at the lease
deadline plus the reclamation grace. The reply carries the token, API
endpoint, node, VM ID, cluster CA and ISO storage; the allocator keeps no
secret, so asking again rotates it. Release, expiry and any removal record the
revocation before stopping the guest and then delete the user with its tokens
and ACLs; a lease cannot reach `released` while its console user remains. The
role has no `VM.Monitor`, `VM.Audit` or rights elsewhere. Without
`VM.Config.Cloudinit`, Proxmox refuses any change to `ide2`, so a console cannot
disturb the cloud-init volume. A hard reset loses unflushed guest writes, and an
IDE CD-ROM attached while running takes effect at the next stop and start.

The helper does all template, clone-grant and console work through its pinned
forced command, so pool API tokens gain no privilege. It builds only in the
pinned template range and grants only the pinned clone tokens, whose role must
hold exactly `VM.Audit` and `VM.Clone`; templates stay outside the Proxmox
pool. The pins are named `templates=`, `max_disk=`, `bridge=`, `clone=`,
`console=` and `isos=` on the `lease-pool-ssh` command line, and existing
Debian pins keep their meaning. Production verified a CachyOS lease with SSH
and console, the console refusals, revocation and image collection on
2026-12-13
([plan 0014](../plans/0014-pool-recipes-for-every-test-vm.md)).

Leases are disposable staging VMs. Release and expiry after grace stop the
guest and delete it, or roll a fixed slot back to its clean snapshot, without
capturing anything; this replaced checkpoint-gated reclamation on 2026-12-06.
The checkpoint, export, alert and capture workers and their routes were
removed in release `1f3f85a8`; the ledger schema is unchanged, and rows left in
export phases are discarded. A background sweep (`Lifecycle::advance` in
`allocator/rust/src/lifecycle.rs`) carries every lease's in-flight provider
work, including a release's shutdown and delete, to completion without the
owner polling; only the expiry discard depends on the lease's reclamation
policy (`allocator/rust/tests/lifecycle_contract.rs`). A release requested
before the guest is ready, or while its disk grows, is recorded at once
(`release-scheduled`) and the sweep finishes it. Held and overdue leases can still
grow their disks. A `running` review hold keeps a guest past its deadline until
the hold ends (`a_lease_held_for_the_owners_review_outlives_its_deadline_until_the_hold_ends`
in the same tests). Task access lasts 30 days by default and up to a year, like a
lease, so credentials do not expire under running work. A release's shutdown
falls back to a forced stop, and a failed stop task is judged by the guest's
observed state (`LeasePhase::after_failed_stop`): a stopped guest is removed and
a running one is stopped again, so a slow shutdown no longer strands the lease
(since release `b048e0a4`, 2026-12-11). Slots that share a Proxmox endpoint
share one HTTPS client (`allocator/rust/src/proxmox.rs`).
The controller records intent before provider mutation. Exact guest and
storage identity, provider task history and an independent ledger witness
fence cleanup and replacement. The controller refuses to start on a ledger
whose witness is missing, belongs to another revision or names another
controller VM generation (`validate` and `read_seal` in
`allocator/rust/src/ledger.rs`, `allocator/rust/tests/ledger_contract.rs`).

An older backup restores as a matched pair: the ledger and witness from the
same snapshot. Started from such a pair, the controller does not know leases
created since, and some leases it holds may no longer match their guests. Both
cases fail safe. A pool guest without a ledger lease still counts against
admission, and its ID is skipped (`verify_absent` in
`allocator/rust/src/proxmox_dynamic.rs`). A lease whose guest now has another
name, hardware UUID or volume is refused with `slot_identity_changed` for
inspect, renew, release and expiry. Nothing is deleted, and the stale lease row
holds its ID until an operator edits the ledger. When no matching witness
survives, the supported recovery keeps the old database aside as evidence and
enrolls a fresh ledger (`lab-allocator --enroll-ledger`). That ledger treats
every existing pool guest as occupied. The dashboard reports those guests as
unregistered. Their owners re-acquire, and an operator deletes an abandoned
guest by its exact `lease-<id>` name once the owner confirms. Never copy an
old witness onto a newer ledger. A 2026-12-08 drill ran release `c7b19fbe`
against a dedicated Lynx pool and verified all of this
([plan 0001](../plans/archive/0001-renewable-test-environments.md#remaining-allocator-acceptance)).

Task credentials bind a principal to its leases and grant only the selected
service dependencies. On the agent host an installed launcher holds a dedicated
task issuer; `lab-prepare-task` creates or refreshes a task's session in
shared thread storage, and the task client reaches the lab through an agent
sandbox's egress proxy while checking the pinned lab CA. Sandboxed bb Claude
Code, Pi and Codex agents acquired, used, refreshed and released
Docker-capable leases this way.

Managed Tart completed simulator and Metal work. Native host admission, cold
recovery, Windows and physical devices remain outside verified coverage.

[Ledger](../../allocator/rust/src/ledger.rs) · [Admission](../../allocator/rust/src/capacity.rs) · [Proxmox placement](../../allocator/rust/src/proxmox_dynamic.rs) · [Lease images](../../allocator/rust/src/images.rs) · [Custom images](../../allocator/rust/src/custom_images.rs) · [Host helper](../../allocator/export_pool_disk.pl) · [Recipe](../../allocator/recipes/debian13-amd64/lease-base.sh) · [Lifecycle](../../allocator/rust/src/lifecycle.rs) · [Tart worker](../../allocator/rust/src/tart_worker.rs)

[Allocator acceptance](../plans/archive/0001-renewable-test-environments.md)

The [source ownership record](../plans/archive/0004-platform-source-consolidation.md)
separates the reusable collector, allocator and worker from private
deployment values and recovery inputs. Registry records identify deployed
revisions. New imports require component-specific source and parity review.

## Production runtime

The React dashboard and Rust dashboard and registry services run on the existing
production host. The rollout retained the catalog database, TLS credentials,
public sign-in route and collector identities. Authenticated reconciliation
completed for all six configured collectors and the live inventory stream
delivered events. Five eligible collectors report fresh hardware and
delivery mode. Since 2026-12-08 all five deliver guest changes
event-assisted, reading Proxmox states from each node's live lists
([registry-dashboard record](registry-dashboard.md#native-inventory-and-deployment-evidence)). Backrest uses the Rust collector for 18 fleet plans, with fresh
encrypted registry and host snapshots and registry archive verification.
The production allocator runs alongside the registry and dashboard with
production credentials for its pools, slots and launcher issuer. The signed
handoff preserved the lease history. The registry records each release's
artifact identity, backups, rollback and the staging environments retired
after promotion.

## Registry platform releases

The registry, dashboard and allocator share one checksummed release
directory. In staging and production, the units start under
`lab-platform.target` and resolve their executables and assets through the
same release pointer. The target `Wants=` each unit, so one unit can stop or
restart without stopping the others. Activation stops the target and every
member and waits for each before switching, so no old process survives. Each
release is verified against its own manifest, so an earlier release that
shipped since-retired artifacts stays a rollback target. The registry VM keeps
the current and previous releases; older releases and dated rollback material
are pruned with the owner's approval. A failed
authenticated check restores the previous unit definitions and release
pointer. The catalog database and independently
witnessed lease ledger keep their own state, recovery and authorization.

The [deployment procedure](../../deploy/README.md) uses the same release in
staging and production. The live registry records the release ID and where it
has been exercised.

## Agent conversation archive

On December 29, 2026 the [hourly controller](#hourly-collection-on-the-archive-vm)
in `abf673b` took over production collection on the indexed archive VM.
The [workstation login agent](../../backup/exporters/session_launch_agent.py)
from `8321c42` is disabled. The workstation still exports its sessions
and relays some census requests. Search receipts alone cannot establish
off-host recovery of new revisions.

The separate daily capture retains changed source files in restic on Drive.
The [cumulative collection](../plans/archive/0011-cumulative-agent-session-files.md)
keeps ordinary files and prior revisions outside the coding agents. The
[tree builder](../../backup/exporters/session_tree.py) uses the UTC transcript
start day, or `unknown-start` when the source lacks start evidence. An append
extends the retained file. A rewrite retains its earlier bytes. The dashboard
serves the verified tree through owner SSO. The production session index
uses [Recoll and Xapian](../../backup/recoll/recoll.conf) with stored document text
disabled. The [receipt adapter](../../backup/index_archive_receipts.py) verifies source
members against their manifest hashes. The [latest-version publisher](../../backup/latest_search.py)
selects the current members, updates the stock index and checks its membership
before publishing the lookup table. Earlier versions remain readable by pin.
The [delivery timer](../../backup/systemd/agent-session-search-delivery.timer) checks
every 15 minutes. The [sender](../../backup/search_receipt_feed.py) skips applied
receipts. The [receiver](../../backup/receive_search_receipt.py) requires an existing
populated index, records unclassified files and publishes the verified members.
The December 10 receipt added a net 204 indexed locations. A repeat transferred
zero files. On December 11 unattended delivery published 16,795 file entries
at 14,814 indexed locations. Off-host readback verified the encrypted pre-update index checkpoint.
A fresh VM opened that checkpoint without rebuilding and matched all 14,149
baseline locations and four scoped queries. The interrupted successor update
remained unacknowledged when the drill ended. The [checkpoint job](../../backup/search_checkpoint.py)
has verified a saved generation and reused it on repeat in staging.
On December 14 UTC the [production archive](../research/2026-12-14-archive-release.md)
replaced restore-on-read with a compressed local tree. The
[locator](../../backup/archive_index.py) maps hits to snapshots, members and
hashes. The [adapter](../../backup/remote_search_reader.py) sends searches
to the permanent index and previews and reads to the restricted
[local reader](../../backup/local_archive.py). Other backup folders and
snapshot history still use the controller. The project
[shell client](../../.bb/skills/agent-home-lab-search/scripts/archive.py)
defaults to the permanent operator, verified against the registry.
Its explicit `--production` option calls the authenticated dashboard API
over the operator SSH route. In the [production browser](../../dashboard/frontend/backup-browser.tsx),
the archive entry opens the cumulative tree with one folder-scoped search field.
The optional [browser session reader](../../.bb/skills/agent-home-lab-search/scripts/session-archive.js)
verifies the SHA-256 of the bytes it returns. The production dashboard advertises a single-request read in its search
response and verifies the pinned bytes before serving them. The browser reader uses
paged previews with dashboards that omit that capability.
The December 11 production release removed the single-client gates on
archive searches and pinned downloads in the [dashboard](../../dashboard/rust/src/backup_browser.rs).
The [Drive-backed receiver](../../backup/receive_search_receipt.py)
extends the existing controller delivery protocol. It verifies the receipt,
publishes immutable native files and a readable tree, updates search and
then acknowledges the receipt. The sender also requests maintenance on
quiet deliveries. A forced-command health check exposes the latest
applied snapshot and failure categories to the existing alert monitor.
The reader receives neither producer credentials nor repository access.
The [offline restore](../../backup/restore_drive.py) reuses a verified
index checkpoint and fetches each distinct original from encrypted
snapshots. The [December 13 recovery drill](../research/2026-12-13-drive-reconstruction.md)
needed an additional pinned mapping for older snapshots because the
original checkpoint predates a historical repair. A [new encrypted
checkpoint](../research/2026-12-13-drive-reconstruction.md#encrypted-checkpoint-from-the-permanent-service)
from the permanent service restored with the original snapshots alone.
The restored receiver adopts the latest applied receipt, preserving
the acknowledged cut during conversion to native search. The offline
audit matched all 65,783 observations and 6,565 searchable paths and
pins. The permanent writer checks both filesystem identities before
accepting delivery. The controller checks for delivery every 15 minutes,
checks freshness hourly and schedules a verified index checkpoint at
local midnight. The [three services](../research/2026-12-14-archive-release.md#recurring-jobs-and-rollback)
share one lock. Ordinary search and file access continue while it runs.

The direct collection experiment uses a separate writer. Its [capture job](../../backup/local_capture.py)
calls `collect` and `commit` to retain source bytes and receipts. It shares
`register_sources` with the Drive receiver. The [local publisher](../../backup/local_archive.py)
checks that all previous observations survive, builds a tree of hard links
to verified objects and atomically replaces the current generation. Its
`serve` function checks pinned content before streaming. File publication
precedes incremental index publication so readers can inspect a new file
while search still sees the prior selection. The [readback tests](../../backup/test_local_archive.py)
exercise the published archive under the reader account. The review first reused
the index, retained 16,795 entries and added one. Since December 12 the staging writer binds pending
receipts to the parent, profiles and reference. New local identities retain
member names even for a single changed file. Repeated publication can reuse
verified inode signatures. Scrubs and pinned reads still hash content.
The [operator](../../backup/archive_operator.py) invokes a fixed
[metadata query](../../backup/archive_query.py) for status, lists and searches.
The separate reader handles pinned files and in-place analysis without
access to the private writer directory. The [status reader](../../backup/archive_status.py)
exposes separate capture, index and verified restore state. Single and batch
citations read one generation's manifest. The [inventory](../../.bb/skills/agent-home-lab-search/scripts/inventory.py)
reports paths, pins and ties from the manifest. Agents inspect native files
and neighboring records directly. This replaced the normalized turn reader
on December 12 because role alone lost evidence of automated authorship.
The experimental direct writer can seed incremental collection from the latest
imported fleet receipt, checking the source scopes and manifest digests.
The scheduled writer resumes interrupted publication before requesting
fresh source changes in the same run. Native streams retain their
source-specific member names in search. The [health job](../../backup/archive_health.py)
compares [stream pins](../../backup/archive_coverage.py) with the locator
and reports source metrics, receipt age, space and protection separately.
The scheduled check requires explicit producer reporting policies and
flags a daily attempt left unfinished before receipt creation. The
[alert wrapper](../../backup/exporters/archive_alert.py) tracks simultaneous
incidents and groups newly active categories into one message. Controller checkpoint commands
check the local writer's registry service before exposing a generation.

### Confirmed removal

The [December 28 rollout](../research/2026-12-28-archive-qualification.md#lineage-and-guided-removal)
introduced guided removal in `4c9ab1c`. The [rejected design](../plans/archive/0017-thread-purge.md)
missed children and could erase a kept session's only full copy. A path
can be reused and identical bytes can have more than one owner.

[Recorded links](../../backup/exporters/session_links.py) distinguish children,
forks and continuations. The [launch recorder](../../backup/exporters/retain_native.py)
helps where installed. Inherited IDs can outlive a parent. The investigator
reviews those leads and records uncertainty. The [case tool](../../backup/removal_case.py)
checks the owner, review thread and exact list, rechecks the evidence before
starting and journals completed steps. The [source](../../backup/purge_sources.py)
and [library](../../backup/thread_purge.py) use reviewed identities. The
[library checks](../../backup/test_purge_ownership.py) cover shared objects,
aliases, forks and survival of unrelated files. The [case tests](../../backup/test_removal_case.py)
exercise stale scope, refused commands and resumption. A case stays open
while a location is unchecked or encrypted removal is unverified.

The synchronous scan held both writer locks for hours. Release `947cdd1`
moved [history work](../../backup/purge_history.py) to a queue after the
library step. Submission verifies the receiver's digest and installs
exclusions. Duplicate requests for the same approved scope return stored
state. One worker owns the pass. It checks the current capture first,
reuses verified scans and takes delivery then preparation locks to revalidate
before replacement. A changed baseline can require another pass. A stored
result can still describe the preceding pass while the worker is running.

The [rollover release](../research/2026-12-28-archive-qualification.md#controller-releases)
can replace an already delivered raw capture. An undelivered one waits.
The worker checks the filtered tree and encrypted readback, preserves
capture time and [delivery identity](../../backup/exporters/purge_receipt.py)
and switches the incremental checkpoint before retiring the original.
It checks that previously resolvable survivors remain recoverable, including
[older layouts](../../backup/older_backups.py). The [batch and rollover drills](../../backup/qualify_thread_purge.py)
exercise interruption and replay. Live large-snapshot cleanup remains
unverified. The deployed worker exhausted memory during discovery.

### Search and maintenance

The [index writer](../../backup/latest_search.py) now builds
separate Recoll indexes for changed inputs. One SQLite transaction switches
the active indexes and the visible pins. A single Recoll query ranks
hits across all indexes. The locator filters superseded paths before
paging. A changed segment's surviving members are verified and repacked.
The original database remains available throughout. Its hidden postings
can still affect term statistics. The [staging comparison](../research/2026-12-12-local-archive.md#segmented-index-updates)
measured write cost and tested consolidation and rollback in scratch.
The [replay test](../../backup/test_segmented_index.py) checks that
`publish_latest` preserves survivors of partial replacements and all
public pins through consolidation. A larger flush setting applies only
to new segments in the installed staging writer. The [longer replay](../research/2026-12-12-local-archive.md#successive-updates-and-consolidation)
measured repeated repacking and changes in top-ten order on subsets of
real local captures. On permanent storage the measured December 14–23 updates
wrote 60 to 348 GB of index for 3 to 9 GB of input, and the index volume
grew from 11.6 to 46.6 GiB used in eleven days
([observations](../research/2026-12-28-archive-qualification.md#production-observations-through-december-25)).
Ranking at full size remains unverified.

Since December 25 release `5863f6d` passes native files through a
[text filter](../../backup/searchable_text.py). It indexes every
distinct name and value once per file and leaves out only encoded images and
ciphertext. It also indexes saved output and text attachments, packs each
segment before publishing it and adds an operator `--rebuild`. One rebuild
took the index from 37.5 to 8.1 GB
([evidence](../research/2026-12-25-archive-index-growth.md#production)).

Release `f77cbe0` introduced Mac coverage checks across the exporters,
controller and search guest on December 28. The
[Mac scanner](../../backup/exporters/mac_conversations.py) finds agent profiles
and Goose stores in custom locations, beside the fixed selection used before.
A capture reports what it skipped, could not read, did not recognize or no
longer finds. Reviewed entries stay quiet, and each new gap sends its own
alert. The [BB event ledger](../../backup/exporters/bb_event_ledger.py) compares
only what BB never rewrites. The [receiver](../../backup/receive_search_receipt.py)
matches an earlier import by machine, session, file name and digest.
The [Mac rehearsal](../research/2026-12-28-archive-qualification.md#mac-coverage-rollout)
checked a custom Goose store. The entire folder transferred again on a
change. A source retirement also showed why both ends must agree on
expected sources. [Plan 0016](../plans/0016-mac-conversation-coverage.md) tracks the remaining gaps.

The Drive receiver and experimental direct writer publish the latest pins before
[automatic maintenance](../../backup/index_maintenance.py).
The initial policy triggers at eight segments or one hidden base location
per ten published locations. It merges the existing postings into private
scratch, removes superseded locations and repacks after deletion. It checks
Xapian integrity and exact location coverage before an atomic directory
exchange under the reader lock. With a separate index filesystem, only
the intermediate merge moves to the writer's data disk. The final packed
copy stays beside the live index. A marker in the new base suppresses duplicate
segments until the locator transaction commits. A subsequent writer finishes
an interrupted switch. Checkpoints reject a pending switch. The health
monitor distinguishes insufficient scratch space from a failed switch.
The [recurring timer drill](../research/2026-12-12-local-archive.md#recurring-maintenance-and-alerts)
verified automatic retry after deferral and failure. The [unrestricted
replay](../research/2026-12-12-local-archive.md#unrestricted-local-replay)
showed that a few large obsolete streams can change relevance well before
either trigger fires. Neither trigger currently considers input bytes.

The [complete recovery stream](../../backup/archive_payload.py) adds
original receipt inputs and library objects by digest. A [local restore](../../backup/restore_local_archive.py)
recreated a sampled archive and accepted a subsequent incremental update.
The [full local drill](../research/2026-12-12-local-archive.md#segmented-index-updates)
verified 22,042 payloads and reconstructed 66,122 observations using
same-volume links. The checkpoint includes the active change indexes. Earlier Drive-only inputs remain outside that recovery stream.
The dashboard and operator use the same native files and pins.
The client verifies the installed operator's digest before dispatch.
A separate [storage drill](../research/2026-12-12-local-archive.md#december-12-storage-measurements)
used Xapian compaction with stable document IDs and transparent Btrfs
compression. The [probe](../../backup/qualify_archive_space.py) checks
object hashes and models block reuse. The [client and storage drill](../research/2026-12-12-local-archive.md#compressed-client-and-block-sharing)
verified ranked results, pinned reads, native analysis, historical links
and reconstruction on a compressed copy. The [compressed update trials](../research/2026-12-12-local-archive.md#compressed-index-updates)
verified ordered search after pruning and reopening a compacted checkpoint.
Block sharing was measured offline. The [December 13 review](../research/2026-12-13-archive-reliability.md)
uses transparent Btrfs compression and the existing index.
The [Drive-only reconstruction](../research/2026-12-13-drive-reconstruction.md#consolidation-after-independent-recovery)
verified recovery of the local view, packing, maintenance under concurrent
reads and restart on separate compressed volumes. The existing controller
owns daily collection.

In production, [search_members](../../backup/latest_search.py) narrows the latest
files to primary session streams, with a fallback for prompt-only and
transcript-only sessions. Other members remain accessible by pin. The
[query adapter](../../backup/archive_index.py) records each Recoll location's
first position, filters the folder and orders hits by that position before
paging. Paths break ties for files sharing one location. Ordinary folder
listings remain alphabetical. Local search reports file counts by provider
across all matching paths before paging. A provider filter selects a
subsequence of that same ranking across machines. The
[order check](../../backup/qualify_search_order.py) compares the returned
paths, pins and counts with Recoll. The [client check](../../backup/qualify_archive_client.py)
reads verified files from providers beyond the first page. Each local hit
includes a relative `file` for direct inspection under `exec`. When the
tree has advanced past the indexed revision, the filename points into
`history/<pin>/`. Use the logical path and pin for an exact read across
publications. On a review with only imported data, the capture comparison
is null and the import timestamp gives the cutoff.

Native streams take precedence over redundant renderings in search.
Prompt-only hits retain the original aggregate and its hash alongside
the selected bytes. The former [controller reader](../../backup/browse.py)
remains available for rollback to the encrypted originals.
The dashboard runs archive searches and pinned downloads concurrently. Production verification on December 11 completed three overlapping searches and three overlapping downloads. All downloads matched their SHA-256 pins.
The [receipt tests](../../backup/test_receipt_index.py) cover member selection,
and the [reader tests](../../backup/test_browse.py) exercise prompt extraction in
the isolated controller process.
Existing snapshot-history URLs still open individual restic captures and receipts.
Other backup plans open their snapshot lists. Production captures on December 8 and 9 passed independent
Drive manifest and freshness checks.

The [daily collector](../../backup/exporters/collect_plan.py) can validate
source bindings against the [producer inventory](../../backup/exporters/fleet_inventory.py)
before running exporters. The Drive capture ran without those bindings.
Separately owned staging guests have inventory-only
coverage in the verification report. The [T3 exporter](../../backup/exporters/t3_sessions.py)
retains scoped projection rows and linked files. Drive readback verified the
historical backfill. The staging timer rejected its retired source binding on December 10, before capture. The
[BB event ledger](../../backup/exporters/bb_event_ledger.py) checks ordered
event content, including unchanged streams. The [worker journal reader](../../backup/exporters/worker_journal.py)
checks sequence and exit digests, and the [native retention hook](../../backup/exporters/retain_native.py)
keeps observed transcript versions across rewrites and deletion. The staged
catalog contains 5,285 source IDs after independent Drive readback of 44 recovered native transcripts. The [BB identity comparison](../../backup/exporters/bb_native_links.py) joins provider IDs recorded on events to native catalog entries. The [journal check](../../backup/exporters/native_watermarks.py) verifies that the last acknowledged bytes remain a prefix and records unfinished hooks and source disk headroom. Mirror identities and partial transcripts
prevent using that count as a fleet-wide conversation total. The
[producer coverage tests](../../backup/exporters/test_producer_coverage.py)
exercise these checks.

In the earlier CASS qualification on the permanent volume, both generations returned the historical search
result. After the writer detached, readback verified the pinned catalogs and
both versions of a changed transcript. The volume is offline. Production uses Recoll/Xapian for dashboard and agent searches. The qualification volume is independent of daily capture, search and recovery.

### Incremental session exports in staging

The owner chose a [searchable session archive](../vision/agentic-session-backup.md)
on December 28. The [first review](../research/2026-12-28-agentic-session-backup-review.md)
found that shared databases dominated one capture and a consistent manifest
could still omit a rename. The revised [Codex pilot](../research/2026-12-28-archive-qualification.md#session-archive-qualification-december-28)
checks [native evidence](../../backup/codex_source_check.py) independently.
The [qualifier](../../backup/qualify_codex_sessions.py) rejects mixed inputs.
The following results apply only to the isolated pilot.

- [Capture](../../backup/exporters/codex_sessions.py) reads the three enrolled
  databases separately and splits shared histories by session. A changed
  history can require scanning rows. Rollout appends reuse verified ranges.
  Rewrites resend from the first changed boundary. The [collector](../../backup/exporters/collect_plan.py)
  requires explicit fleet accounting for session exports. Optional [delta transport](../../backup/exporters/session_delta.py)
  verifies both the supplied base and reconstructed manifest. An idle run
  still sends a compressed checkpoint to the producer.
- [Publication](../../backup/latest_search.py) adds selected historical Codex
  revisions, session fields and inverse links to the locator. Recoll handles
  documents. [SQLite FTS5](../../backup/turn_index.py) indexes current rollout
  response items and carries turn context across contiguous ranges.
  [Turn queries](../../backup/archive_index.py) bind text and settings to one
  item and return an offset within its pinned range. A later context can
  fill missing settings only if unique for that stream and turn.
- The removal preview uses indexed ownership only with complete evidence.
  Mixed libraries can still require opening unrelated files. The candidate
  bounds [membership caching](../../backup/purge_scan.py) and drains matched
  streams to finish verification. It rechecks partial batches separately
  with capped retry delays. The [regressions](../../backup/test_session_exports.py)
  cover replay, cold rebuild and survivor checks on isolated inputs.
  Fleet coverage and full encrypted erasure remain open under
  [plan 0020](../plans/0020-incremental-conversation-exports.md).

The [mixed-provider review](../research/2026-12-28-archive-qualification.md#mixed-provider-review)
exercises a separate [qualifier](../../backup/qualify_session_members.py).
A source-specific attestation identifies session exports in each snapshot.
The receiver checks reused pins against earlier receipts. BB timelines,
thread metadata and assets have separate pins. A complete BB export sets
the boundary for retiring omitted members. A sparse export reuses the prior
members. Shared Claude prompts are partitioned by session. Goose emits
changed members under a store-scoped identity. Message-local model filters
on Pi and Claude Code use the recorded assistant message and its byte offset.
The ownership index records BB provider claims separately from parent
relationships. Ambiguous aliases still require full review.

The [replacement review](../research/2026-12-28-archive-qualification.md#private-replacement)
measured historical import against the published generation only. It
tested changes from seven providers separately.
An [importer](../../backup/session_seed.py) streams published session members
once per digest. A [builder](../../backup/prepare_session_archive.py) preserves
the original observation and pin, verifies complete text postings in batches
and applies the controller's exclusion set before adoption. The locator
retains the source member for ownership checks. Most updates leave the
original batches intact. The seeded index merges small batches separately
and prunes the affected postings on removal. The
[case tool](../../backup/removal_case.py) can bind multiple session library
previews to the same owner review and retain individual receipts across a
retry. Before resuming a completed archive step the operator checks the
approved receipt again. A seeded library checks its exclusions, ownership,
producer checkpoints and physical postings. An offline copy keeps the
case open. Encrypted history has a separate completion check per declared
encrypted replica.

The incremental [collector](../../backup/exporters/fleet_sender.py) reads live
registry dispositions and compares each enrolled host's profile membership
with its exports. Empty homes are rechecked. A stale observation, missing
producer or unverified receipt keeps fleet health incomplete. Each
[receiver](../../backup/session_fleet.py) binds a source to its machine,
format and selector scope before releasing a checkpoint. Publication and
erasure take the same writer lock. Pending publication resumes from its
private spool. Erasure scrubs the affected checkpoint and verifies the
remaining postings and exclusions before issuing a receipt.

The [merger](../../backup/merge_session_archive.py) builds a new namespace
from frozen inputs. It preserves the source proof and each observation,
maps live producers to registered machines and carries their checkpoints
forward. The [independent comparison](../../backup/qualify_session_cutover.py)
checks membership including multiplicity, exclusions, ownership, pinned
bytes and browse links. A space-sharing rehearsal explicitly blocks
erasure. Only independent copies can exercise the full removal path.
During [seeded removal](../research/2026-12-28-archive-qualification.md#full-size-family-removal)
the writer checks intermediate inventories using local Xapian records
where supported. It verifies each changed segment through Recoll and
compares the final Recoll inventory to the catalog before issuing a receipt.

Grouped search uses unambiguous BB provider claims and identical Goose
exports. Both clients retain the source locations and report unavailable
turn settings. These groupings have no authority over deletion. The staging
[query service](../../backup/session_review_units.py) separates the review
login from the archive writer through a private socket and read-only mounts.
The [upload sockets](../../backup/session_receiver_units.py) bind each
producer account to one ingest command.

During the [scheduled handoff](../research/2026-12-28-archive-qualification.md#scheduled-handoff-to-the-combined-archive)
the receiver reused pinned JSONL prefixes and reconstructed complete
changed files before indexing. The operator can include a local sender
summary in status. Only a fresh completed pass can report the reachable
cohort healthy. Disappeared native files with verified previous receipts
remain searchable and count separately from live inventory.
The [catalog service](../../backup/session_review_catalog.py) holds a
read-only SQLite connection between publications. This keeps its shared
memory and WAL files available to the sandboxed reader without an open
read transaction. The query worker waits for catalog readiness.

Staging checks the BB and Goose conversation tables against reviewed
columns before sparse export. The Goose adapter retains project and working
directory fields when available. Metadata-only filters read the published
catalog. Unfiltered inventory checks enumerate physical postings. Search
and status report [turn coverage](../research/2026-12-28-archive-qualification.md#interrupted-upload-and-turn-coverage)
per application, separately from parse errors. The count covers locations
with at least one explicit model or effort on a searchable turn.

The [context index](../../backup/session_context.py) links recorded working
directories to the current BB, Goose, Claude Code, Codex and Pi session
locations. For native streams it uses the opening records and checks the
session identity. Indexed Pi bridge aliases can establish the identity of
a native header. Claude Code and Pi fork links are searchable in both
directions. They do not confer deletion authority. Current source pins
track which metadata inputs were inspected. A retired source loses its
fields, inverse links and inspection marker in the same transaction.

The private [reader selector](../../backup/switch_session_reader.py)
switches between the combined catalog and an independent cold build.
It holds both catalog locks through the switch. The registered client
checks the same ordered inventory pages, pins, filters and coverage on
each reader. Unfiltered inventory pages sort by path and content hash
so the result survives changes in index segment order. Keyword search
keeps relevance ordering. The upload services have their own destination
and require the corresponding storage mount.

With uploads frozen, [handoff replay](../../backup/replay_session_handoff.py)
can bring the combined reader forward by one publication per source.
It verifies the common history and exclusions and preserves receipt times.
If an intermediate publication is missing, rebuild a separate rollback
copy from the active inventory. The [full-size rehearsal](../research/2026-12-28-archive-qualification.md#full-size-rollback-with-fresh-changes)
verified both reader selections after replay.

#### What the December 29 staging trials verified

- The [combined rehearsal](../research/2026-12-28-archive-qualification.md#combined-rehearsal)
  rejected a substitution with an unchanged member count. Removing a BB
  family with and without its native mirror preserved unrelated pins
  after a rebuild. An [interrupted removal](../research/2026-12-28-archive-qualification.md#removal-with-a-cold-verification-cache)
  resumed after browse withdrawal with a cold cache, rejected altered
  review evidence and read no unrelated conversation payload.
- The [independent copy](../research/2026-12-28-archive-qualification.md#independent-copy-after-live-changes)
  retained both checkpoints. The [full-size removal drill](../research/2026-12-28-archive-qualification.md#full-size-family-removal)
  verified surviving pins, links, exclusions and postings on a disposable
  snapshot. The independent audit rehashed 46,167 surviving objects.
  After pool exhaustion the original inventory and reader passed verification.
  A read-only scrub found no errors. The host had 49.22 GiB free after trim.
  Guest free space alone cannot establish physical headroom.
- The [cold rebuild](../research/2026-12-28-archive-qualification.md#independent-index-build)
  passed an independent audit. The [reader round trip](../research/2026-12-28-archive-qualification.md#private-reader-round-trip)
  preserved pins and metadata. [Browser and agent trials](../research/2026-12-28-archive-qualification.md#live-collection-on-independent-storage)
  checked historical and attachment
  text, settings changes, negative queries, non-text counts and missing
  settings. Cross-machine Goose copies grouped together while divergent
  sessions stayed separate. The checks also covered [working directories and both fork directions](../research/2026-12-28-archive-qualification.md#working-directories-and-native-forks)
  and [tool calls without text](../research/2026-12-28-archive-qualification.md#assistant-messages-containing-only-tool-calls).
- [Scheduled trials](../research/2026-12-28-archive-qualification.md#scheduled-handoff-to-the-combined-archive)
  measured latency across a receiver reboot and rejected changed receipt
  evidence. An [interrupted SSH transfer](../research/2026-12-28-archive-qualification.md#interrupted-upload-and-turn-coverage)
  recovered at the checkpoint. Losing an acknowledgement caused no duplicate
  payload or observations. The [corrected census](../research/2026-12-28-archive-qualification.md#reachable-fleet-after-the-census-correction)
  matched eight profile groups. Native retry skipped the completed BB export.
- The [live comparison](../research/2026-12-28-archive-qualification.md#shorter-bb-reads-and-renewed-replica-checks)
  matched 31 changes on both readers and verified 21 against native sources.
  Independent profile reads distinguished later appends and new files from
  captured bytes. The audit rejected omissions, swapped pins and changed
  earlier rows in the comparison stream. It cannot detect undiscovered
  profiles or database records omitted before export.

#### Hourly collection on the archive VM

The [persistent timer](../../backup/systemd/session-fleet.timer) starts
[one service](../../backup/systemd/session-fleet.service) on the indexed VM.
The controller locks the round, reads the registry, calls enrolled exporters
over restricted SSH routes and runs the receiver locally. One unreachable
source leaves the others eligible for collection. The [query helper](../../backup/archive_query.py)
checks that collection and search use the same library. The [health checks](../../backup/test_hourly_collection.py)
allow 15 minutes from observation to search and expire hourly evidence
75 minutes after observation. Only the scoped check permits explicitly
accepted gaps. The [operator procedure](../../backup/README.md#hourly-session-collection-on-the-indexed-archive-vm)
covers switching schedules and rollback.

The December 29 private VM review used direct read-only registry access.
The workstation still relayed other hosts' inventories. One live BB thread
and two native sessions joined a seed of 12 members with existing exclusions.
The initial round took 28 seconds. Interrupting the BB connection failed
scoped health while native export sent zero payload and search stayed
available. A timer retry restored scoped health in 32 seconds. The lock
excluded another writer. Seven further rounds passed scoped health with
zero native payload. The [search client](../../.bb/skills/agent-home-lab-search/SKILL.md)
returned 23 current results and 41 including history. The reader verified
pinned content. Three outstanding gaps kept whole-fleet health false.
Accelerated triggers exercised the service. Natural hourly intervals and
catch-up after downtime require separate observation.

Six guest checks passed, including [revision replay](../../backup/test_session_edits.py)
on ten adjacent BB revision pairs with two interior edits. Verified local
ranges and prefixes plus 1,599,860 payload bytes reconstructed 495,407,067
bytes. That figure excludes framing, source reads and indexing. The earlier
[edit measurements](../research/2026-12-28-archive-qualification.md#bb-edits-inside-an-event-history)
account for block inventory and test rejection of corrupt reuse.

Production release `abf673b` disabled the former login agent and both
upload sockets after the last sender finished. The first publication
failed because the migrated index still referenced its earlier mount.
The service inherited the old receiver's read-only alias in a private
drop-in. All 46,699 distinct indexed locations were readable in its mount
namespace. The receiver then finished the pending publication under lock.

Two operator-started production rounds took 325 and 235 seconds. They
matched the independent census for both sources, preserved all 58
exclusions and reported no missing files, deferrals or source issues.
Observation to search took 120 and 114 seconds for BB and 102 and 94
seconds for native sessions. The final index held 34,422 current entries.
The persistent hourly timer is enabled. Three unknown machines keep
whole-fleet status incomplete. The [remaining checks](../plans/0020-incremental-conversation-exports.md#hourly-collection-on-the-archive-vm)
include scheduled runs and recovery after downtime.

## Configuration backup and recovery

One central Backrest controller orchestrates configuration exports using registry
source resolution and constrained, pinned SSH access. Restic and rclone provide
versioned encrypted storage in Google Drive, the sole retained backup destination.
Temporary export staging and working caches are local working state. A
failed collection can leave staging that must be inspected before retry.
Private manifests and restore evidence determine actual coverage. The scoped
collector in [PR #1](https://github.com/csells/home-lab-registry/pull/1) shipped
with verified encrypted round trips for 17 remote collection paths. Source
details are in the [registry/dashboard architecture](registry-dashboard.md#configuration-backup-and-recovery).

Configuration backup, media synchronization, source control and task artifacts serve
different purposes. Git preserves public source; it does not replace private
configuration recovery. Media files are not implied to be in configuration archives.
Leases are staging VMs and are never backed up: since 2026-12-06 releases
capture nothing, and the lease checkpoint repository and other staging-VM
backups were removed from Drive. The registry configuration plan captures the
combined release and a consistent allocator ledger and witness. An encrypted
restore verified both SQLite databases and the matching witness revision.

Registry recovery requires exported catalog data and private bootstrap/access
material retrievable without the failed registry host. Recovering a service also
requires its runtime dependencies and a viable destination. Archive validation,
application restoration and whole-lab recovery are different levels of evidence.
There is no implied automatic host failover or zero-data-loss disaster recovery.

Since December 25 a [reporter](../../backup/backup_report.py) on the controller
publishes every enabled plan to the registry each ten minutes, and a
[mailer](../../backup/backup_alert.py) on the registry host sends one email per
problem and one on recovery. Before that a failed plan was visible only on the
dashboard. The conversation archive keeps its own email
([operation](../../backup/README.md#backup-failure-email)). The mailer runs
apart from the controller so that it also notices the controller's silence.
Nothing reports a failure of the registry host itself.

## Change, failure and verification boundaries

Service source development runs in an isolated disposable VM. Stable promotion
requires approval for the candidate, production verification and preservation of
recoverable rollback artifacts. Dedicated staging is then deleted and records retired.
Third-party installations and migrations follow their authorized backup/cutover
procedures rather than automatically acquiring a service-development staging gate.

Host failure can remove all guests and local state on that host. Registry or access
service failure can impair discovery and administration even while household services
continue. Router, public access and backup-provider failures affect different paths.
Independent console access and recovery material reduce those dependencies; they do
not remove the need to exercise recovery.

Current status, restore results and hardware readiness are in the live
registry.
Plans hold only work still to do. When a plan is implemented, its decisions are
recorded here as the design now stands, with their validation, and the plan is
archived as evidence; plans are not a record of the system's architecture.
