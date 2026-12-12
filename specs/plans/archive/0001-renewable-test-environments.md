# Renewable test environments as a home-lab service

Status: finished with a remainder, reconciled 2026-12-08 against main and the
deployed release `c7b19fbe`. Host pools on three Proxmox nodes admit leases
sized from live headroom from one versioned Debian image with Docker and root;
release and expiry delete the guest without a capture; agents get task
credentials from an installed launcher. bb Claude Code, Pi and Codex onboarded,
refreshed and released production leases, and the older-backup and lost-witness
recovery drill passed. The remainder (further runtimes, cross-provider
compatibility, recipe qualification, vault handoff, benchmarks) moved to
[plan 0009](../0009-production-platform-verification.md#carried-from-archived-plan-0001).
The owner dropped that remainder, including Windows and physical-device
qualification, on 2026-12-12 UTC.

Context: [vision](../../vision/home-lab.md), [current architecture](../../architecture/current.md).

## Outcome and agreed requirements

An agent derives resource needs from the user's task and acquires an environment
through one discoverable service endpoint. The user need not specify OS, RAM, GPU
or duration. The service handles safe allocation, access, registration, renewal,
recovery and cleanup. Environments support interactive work and independent jobs;
they do not require the coding agent itself to run inside them.

Any authorized agent should be able to start from the home-lab skill, discover
an available service in the registry and use its documented interface. The
allocator's HTTPS API, standalone client and task credential contract apply
across runtimes. Set up lab access once through the documented credential
path, then give each authorized agent the same skill and scoped credentials.
Shared services retain their own documented authentication and grants.

An environment belongs to an ongoing task and is reused across tests. The agent
chooses an initial lease and can renew it autonomously: 45 minutes can become 45
days. There is no arbitrary maximum lifetime for actively maintained work. Capacity,
ownership and permission limits remain enforced. Resize can be in-place where
qualified or a replacement operation; it must preserve saved work and report impact.

If an agent misses renewal, it can reconnect to a retained environment or create a
matching replacement. Evidence is accessible whether the environment is running,
stopped, expired or deleted, subject to a separate published retention policy.
Export evidence and checkpoints during work, not only during teardown.

## Scope and boundaries

Keep the registry as the sole discovery and inventory authority. Add typed task,
environment, lease and operation data rather than growing machine runbook blobs.
The service's durable operational state has one authoritative store; catalog views
are projections with explicit freshness, not a competing inventory. Decide exact
database placement before implementation and document its failure/restore semantics.

Use a small deterministic controller and qualified hypervisor adapters. Reuse
existing identity, backup and access infrastructure. Evaluate maintained components
before writing lifecycle machinery. No new cluster orchestrator is assumed.

Begin with one Linux template and a bounded test pool on a qualified worker. Fixed
slots are an implementation option, not a permanent limit on resource shapes or
environment lifetime. Later adapters cover flexible placement, GPU, Windows and
Apple-hosted testing separately. Production services are outside disposable deletion
scope. Existing authorized shared-service interfaces remain usable by test guests.

## Placement and component choice

The current recommendation is one allocation/lifecycle authority over existing
Proxmox APIs and a first-class Apple worker. Native Proxmox clustering is a separate
management/migration decision, not a prerequisite for acquiring environments.
Evaluate maintained components before writing lifecycle machinery. Cloudpods should
replace custom work if its actual OSS deployment satisfies the same contract more simply.
See the [usage audit and architecture comparison](../../research/2026-11-20-bb-home-lab-usage-audit.md).

Requests describe OS/architecture, isolation, versioned toolchain, CPU/guaranteed
memory/disk, qualified hardware access mode, dependencies, ownership and lifetime.
A request may span complementary Linux and Apple environments. Return actual
capabilities, ready access, dependency bindings, artifact location and lease status.
Prefer qualified Linux workers for ordinary Linux work to preserve Apple capacity.

Keep reusable controller/provider source here, with deployment policy and credentials
supplied privately. Registry catalog writes do not authorize provider mutations.
Workload frameworks consume this authority or a bounded delegated pool, rather than
maintaining competing physical-capacity ledgers. Account for out-of-band guests and
stopped disks; stale or unavailable observations do not establish free capacity.

## Durable records

| Record | Required meaning |
| --- | --- |
| Task | Stable ID, owner/principal, originating work reference, lifecycle and retention policy |
| Recipe | Versioned image/template identity, architecture, capabilities, setup, source revision, input references and secret references only |
| Environment | Immutable allocation identity, task/recipe references, actual host/guest, resource bounds, readiness and lineage |
| Lease | Owner, generation, renewal deadline, grace policy, delegated job/review ownership and last renewal evidence |
| Operation | Idempotency key, requester, intended action, durable phase, upstream task IDs, result/error and reconciliation state |
| Evidence/checkpoint | Task/environment IDs, timestamps, checksums, completeness, export acknowledgement, retrieval and retention references |

Preserve uncommitted changes and declared working data through checkpoints, not
only Git commits. *(Dropped 2026-12-06 by Chris: leases are disposable staging
VMs and get no checkpoints; see [Decisions](#decisions-and-delivery-2026-12-06).)* Recipe matching means recorded setup and capability constraints,
not identical IP, host or VM ID. No promise of restoring unsaved memory, arbitrary
process state, deleted external dependencies or bitwise GPU reproducibility.

## Proposed agent contract

Names below describe semantics; they are not existing routes or commands.

| Operation | Behavior |
| --- | --- |
| Discover | Return qualified capabilities, constraints, templates, capacity freshness and API schema |
| Acquire | Accept task, requirements, initial duration and idempotency key; return an admitted operation or reject with a reason |
| Inspect | Return readiness, actual allocation, deadline, export freshness, constraints and pending operations |
| Renew | Extend owned work without routine human approval; preserve the environment and return the new deadline |
| Resize | Plan and perform an authorized capacity change or matching replacement; report interruption requirements |
| Checkpoint / evidence | Export and acknowledge durable data; retrieve it independently of guest availability |
| Resume | Reconnect safely or reconstruct from recipe and latest acknowledged checkpoint, reporting gaps |
| Release | Export, revoke access and reclaim exactly owned resources; return verified completion or a concrete blocker *(export dropped 2026-12-06: release removes the guest without a capture)* |

Return structured error codes, retryability, operation IDs and safe next actions.
Retries with the same idempotency key must not create duplicate allocations. Auth
identifies the task principal, not a shared generic writer. A replacement gets a
new environment identity and credentials. Ownership transfer is explicit. A user-approved cleanup override must expose affected
consumers and data disposition. Existing workloads do not retroactively acquire a
destructive expiry policy.

## Renewal, interruption and expiry

Lease renewal asserts continued ownership, not continuous CPU activity. Idle review
environments can be legitimate. The agent can delegate renewal to a registered job
runner or orchestration integration so an independent build or paused conversation
does not require inference to stay alive. Delegation is task-scoped and bounded by
its declared work/review policy; a VM heartbeat alone cannot renew forever.

Normal lifecycle: requested -> provisioning -> ready -> releasing ->
released. Renewal keeps a ready environment ready. A missed deadline enters grace
and ownership reconciliation, not immediate deletion. Then retain or suspend safely,
or reclaim according to the admission-time policy. Suspension is capability-specific;
do not assume all GPU jobs can be snapshotted or interrupted without loss.

Renewal during grace cancels eligible pending reclamation atomically. Once a
destructive operation is dispatched, renewal cannot pretend that destruction was
cancelled: finish reconciliation and offer a replacement. Active work is not
preempted to satisfy another request. Reject when capacity is exhausted and give the reason.

Expiry policy must expose grace, notification, maximum abandoned-data retention,
and what happens if export fails. Freeze/quarantine uncertain allocations, retain
bounded recoverable state where possible, and surface a blocker. Never claim export
success or silently delete the sole evidence. There must be an explicit disposition
for persistent export failure; indefinite hidden resource retention is not a policy.

## Evidence and recovery

Logs, commands, test results, failures and artifact references are associated with
the task and individual environment generation. Capture incrementally with a
bounded local spool and a declared export interval/maximum expected loss window.
Show last successful export, missing ranges, truncation, quotas and failed collection.
Test checkpoints for consistency; a tar of changing files is not necessarily resumable.

Integrate durable retention with the existing central encrypted Google Drive
destination. A service-managed working index/cache may serve retrieval, but must be
rebuildable and must not become a second retained backup destination. Qualify upload
latency and retrieval while the guest is absent; choose batching from measurements.
Keep secrets out of captured command lines, logs and public manifests. Apply scoped
artifact access and explicit redaction; never copy host credentials into a guest.

Resume verifies the recipe and artifact checksums, provisions matching capabilities,
restores the latest complete checkpoint, reacquires scoped secrets, and reports the
last captured point and unavailable dependencies. Retain predecessor evidence and
link the replacement. Evidence retention is independent of lease expiry; finite
retention and deletion dates must be visible, not implied to last forever.

## Safety and uncertain outcomes

- Admit resources atomically against protected household headroom and existing
  leases; use live hypervisor verification, not just a green health indicator.
- Route routine mutations through an executor scoped to a designated test pool.
  Ordinary task sessions receive guest access, not host-root credentials. Human
  recovery remains separate. Demonstrate denied access to protected guests.
- Prefer DHCP. Verify any required LAN reservation with the router before assigning
  a static address. Distinguish private isolated guest networks from household LAN.
- Persist intent before remote mutation. A timeout may mean success: reconcile by
  immutable ownership tags and upstream operation ID before retry or release.
- Validate generation/ownership at the mutation boundary. Generation checks cannot
  cancel already dispatched hypervisor tasks. Never reuse an allocation or slot
  while an earlier mutation is running or its result is unknown.
- Serialize renewal/release/reset transitions. On controller restart, reconcile
  operations and real guests before admitting reuse. Preserve leases, fencing state
  and operation identity through restore; stale database recovery requires fleet
  reconciliation before mutations resume.
- Controller/registry outages freeze unsafe new mutations; they do not shut down
  household services or interpret every guest as abandoned.
- Release capacity only after verifying removal/reset of owned disks, credentials,
  routes and reservations. Preserve shared templates and unrelated dependencies.

## Worked failure and recovery trace

1. Acquire records task T, request K, environment E and generation G; capacity is held.
2. A guest create succeeds but its response is lost. E is outcome-unknown, not free.
3. Controller restart finds E by immutable ownership and reconciles its upstream task.
4. The agent runs many tests in E and renews repeatedly for weeks. Evidence exports
   continue during work and remain readable independently of E.
5. The agent disappears; grace and ownership checks run without inference. Policy
   eventually releases E after acknowledged export and verified cleanup.
6. The agent returns: resume T creates matching E2 from the saved recipe/checkpoint,
   reports the capture gap, and exposes E's logs and results.
7. A delayed delete for E/G is rejected and cannot target E2. An in-flight old task
   must already have reached a verified terminal state before any slot reuse.

## Mac worker delivery

Use an authenticated host-side executor for authoritative inventory and qualified clone/start/stop/delete/console operations. Begin with existing verified Tart images and concurrency constraints; increase concurrency only after measured real simultaneous workloads. Orchard or another maintained backend may supply worker functions; its resource accounting must have a clear authority boundary. Qualify Lume separately if strict OSS is required.

Offer Apple build/test guests, GUI-test guests, and explicitly exclusive native/device sessions. A macOS VM does not imply real audio, camera, USB or physical-device support. Keep Linux builds and ordinary test infrastructure on qualified Linux workers and bind authorized shared voice/model services.

Use the Mac's existing Xcode Simulator for ordinary iPhone and iPad testing
when the host and workload are authorized. Boot a dedicated simulator on demand
and shut it down after the task. Use a macOS guest when the task requires a clean
OS or toolchain, an isolated automation identity or a guest lifecycle test.
Qualify native admission and concurrency before offering it through the allocator.

Maintain versioned Xcode/simulator/Metal recipes and stable signed automation identities. Where an existing stable signing identity and scoped service helper are installed,
verify and reuse that boundary; new deployments must establish their own identities. Validate actual console capture/input and the requested app test on fresh clones; permission flags alone do not prove operation. Prefer a qualified virtual-console path where appropriate to avoid per-agent screen-capture permissions on the physical host.

Target routine acquisition without fresh infrastructure-consent dialogs after deliberate worker/image setup. Preserve explicit consent testing as a separate app-test case. Evaluate MDM only for supported policy/app/OS combinations; macOS 27 AppKit permission defaults still require consent and do not silently grant every CLI or screen-capture permission. Host GUI login, physical-device access and cold recovery remain separately qualified capabilities.

## Inventory integration carried from October

Reuse authenticated collector guest identity/state with observation times and expiry. Bind services/environments to exact host and guest identities; preserve legacy structured IDs during transition. Distinguish health, inventory, readiness and admitted capacity.

Report unregistered/missing guests, stale collectors, expired leases, missing bindings and duplicate identities without inferring deletion or purpose from process names. Multiple services may legitimately share a guest. Keep historical snapshots as evidence rather than a competing current view.

Use cached initial reports, change events and freshness heartbeats through the existing stream/SSE work. Avoid recurring central fleet polling or inference-based housekeeping. Local sampling versus OS-native event sources and registry metadata-change feeds must be described honestly. Manual reconciliation refreshes intent/observations without silently retiring workloads.

Production guest streaming and reconciliation shipped under
[plan 0003](0003-inventory-reconciliation.md). General inventory coverage
and registry change delivery continue in [plan 0005](../0005-inventory-coverage-and-change-delivery.md).
The production dashboard joins dynamic clones to the controller projection under
this plan, while the controller remains the authority for lease mutations.

## Apple and cross-provider acceptance

The bounded Linux lifecycle is the first delivery, not the whole project charter.
Follow it with one Apple recipe through the same task/operation/lease contract.
Two tasks contending for the Mac must receive owned execution and an immediate
capacity rejection without disturbing an unrelated VM. Review holds survive nominal expiry;
controller restarts preserve ownership and pending operations.

A fresh clone must complete a real Apple build and actual GUI interaction without
repeating infrastructure consent setup. Report unqualified physical audio/device
access separately. Preserve shared services and existing host sessions. Qualify
concurrency using simultaneous real workloads, not nominal host capacity alone.

Return approved shared voice/model/build bindings rather than duplicating runtimes.
Exercise uncommitted-work recovery and evidence retrieval after guest deletion.
Native clustering or hypervisor replacement needs a separate guest-data preservation
and authorized cutover plan. The evidence below covers managed GPU access. Windows and physical-device qualification are deferred.

### Staged milestone: one unattended Apple lease

Keep the qualified Proxmox path available and use the same allocator API and
durable ledger for one prepared Tart macOS/Xcode recipe in disposable staging.
The allocator owns admission, renewal, holds, checkpoint receipts and release.
The registry publishes capabilities and observations. The Tart adapter owns
guest operations, verifies exact provider identity and reports uncertain outcomes
without making the capacity available. Use one Apple slot initially and return an
immediate, actionable rejection if a second request cannot fit.

Use the previously qualified Tart image and give each lease its own task access
and workspace. Reuse the existing verification and encrypted storage path for
checkpoint readback, retention and exact release. Place a provider-specific
operation behind the adapter as the second backend needs it. Preserve the Linux
workflow and its safety checks through the change.

The agent starts with the home-lab skill and its private task credential. It
discovers the allocator through the registry, derives capabilities from the
work, and acquires and renews the environment itself. The operator supplies no
host name, VM ID, guest credential or cleanup instruction.

- [x] A fresh agent handles an ordinary request to run the iOS simulator tests
  for a change. It discovers and acquires the recipe, accesses the guest,
  runs a real test and verifies a checkpoint.
- [x] Interrupt the task or restart the controller. Verify reconnect or matching
  replacement from the last acknowledged checkpoint and check that a replay
  keeps the original operation identity.
- [x] Verify immediate contention rejection, exact release of the owned clone
  and workspace, and independent evidence retrieval after release.
- [x] Record every manual setup, access, recovery and cleanup intervention.
  The normal path requires zero operator interventions and preserves existing
  household workloads. Compare the result and elapsed time with the runbook.

Staging has exercised the same allocator API on Linux and one Tart Xcode
recipe. The Apple lease renewed during cloning, refused a competing request,
and retained its identity after a controller restart. The project ran a real
iPhone Simulator UI test. Verified export preceded exact clone and workspace
deletion. The ordinary task client then restored the acknowledged workspace
into a fresh Tart clone, verified its unfinished work, replayed the replacement
request, and recovered the workspace again after deleting that clone.

Separate control and capture credentials refused cross-role access. The
launcher supplied a scoped access manifest. A fresh BB task chose the Apple
recipe, passed one real iPhone Simulator UI test and recovered 14 working
files after release. Independent verification checked the input evidence,
workspace content and exact cleanup. The task recorded zero operator
interventions.

In one run, timestamps showed about 172 seconds from accepted lease to the
test screenshot and 291 seconds to verified release. The prior direct
Tart harness took about 191 seconds from its pre-clone marker to its screenshot
record. These runs used different timing boundaries and provide a reference
for a future repeatable latency benchmark.

### Staged delivery and follow-up

1. **Shared access from the home-lab skill.** Verify that fresh authorized
   agents in different runtimes can start with the same installed skill and
   private credentials, discover a service, and use its registered interface.
   For the allocator, verify scoped access, owner continuity across restarts
   and credential refresh, no allocation before a request, and immediate
   rejection when capacity is exhausted.
2. **Measure recovery after interruption.** A standalone Codex session resumed
   the same task and recovered a failed workload into a matching Debian lease.
   A separate controller on another physical host adopted a live Proxmox
   lease after provider fencing. A separate Pi runtime resumed its conversation
   through the native launcher and recovered an interrupted Linux task. The
   same principal used a refreshed credential after the original returned 401.
   In that staged run, checkpoint capture and acknowledgment took 37 seconds,
   final export took 145 seconds, and replacement restore took 31 seconds.
   One file written after the selected checkpoint was absent from that
   recovery point and present in the final export. The controller consumed
   0.72 CPU seconds during the test and peaked at about 13.7 MiB over its
   service lifetime. Export workers run in separate units.
3. **Managed CUDA acceptance.** Discover a suitable registered worker,
   verify available GPU capacity and run a real CUDA workload through the same
   lease API. Verify immediate rejection of a competing request, durable
   checkpoint recovery and return of the GPU after release. Exercise a second
   lease to prove the resource is available again. Record the GPU access mode
   and driver/image requirements separately from the generic Linux recipe.
   The managed CUDA lifecycle, denial of a competing task, exact export and
   successful GPU reacquisition were verified in staging.

Use the [Mayfly review](../../research/2026-11-21-mayfly-allocator-review.md) to
improve worker maintenance alongside these milestones. Version each recipe by
its image identity and bootstrap revision. Check storage compatibility and
network configuration before cloning, then verify the real task access path
before declaring readiness. Add a read-only maintenance plan that shows whether
a worker change requires a reboot or replacement, affected owners and required
overlap capacity. Refuse a replacement when its generations cannot safely
overlap and name the missing capacity. Keep leases and reclamation under the
same allocator authority. Evaluate ephemerd separately if a GitHub Actions
workload needs a bounded lab pool.

Additional Apple recipes can follow the same acceptance checks. Windows and
physical-device qualification are deferred.

### Current qualification evidence

- A standalone runner discovered the real allocator from the registry,
  refreshed a scoped task credential, preserved its SSH identity and queried
  only its own leases. Revocation rejected its former credential. A distinct
  task credential could neither inspect nor release an occupied Apple lease
  and received an immediate capacity rejection. The earlier simulator run
  through the shared client remains the verified Apple result.
- The independent Proxmox drill checkpointed a Debian workspace, interrupted its
  test client and let the original lease expire. The controller exported and
  removed the guest and its disks. The same task recovered the acknowledged
  archive and restored the unchanged file in a matching clone in 35 seconds.
  Both leases released, and the isolated drill restored the normal grace
  policy. Later Codex and Pi trials exercised actual runtime restarts.
- A separate Linux workload acquired through curl and recovered through the
  standalone Python client. After requester termination, a matching clone
  restored the failing test, its log and uncommitted data byte for byte in
  42.17 seconds. The restored test reproduced the failure and both guests
  were reclaimed. This qualifies the HTTP interface and recovery across
  clients. The integrated Rust follow-up exercised an actual standalone Codex
  process interruption. Pi subsequently passed the same scoped recovery check.
- Staging renewed a 45-minute lease to 45 days through the live API, then
  exercised six additional renewals with a controlled clock. The export worker
  verified failure notification, retry and recovery across restart. The scoped
  expiry test removed an eligible stored checkpoint and confirmed recovery
  access ended. The production service issuer and scoped provider credentials
  are enrolled. Routine agent onboarding remains open.
- Staging paused the controller during a real Proxmox clone. The recovered
  encrypted Drive journal matched its independent witness and SHA-256. The
  controller resumed the same lease to readiness and reclaimed the exact guest
  after verified export. The drill used the original controller identity.
- The actual Proxmox template and datastore passed a fresh DHCP and storage
  check. New code can pin recipe versions and estimate maintenance impact without
  provider writes. Independent image provenance and qualification of a new
  enrolled version remain open.
- The CUDA LXC probe was followed by a managed CUDA lease. A competing task
  was refused, and a replacement reacquired the GPU and restored verified work.

## Production delivery

The allocator runs in the same versioned release as the registry, dashboard
and local lease workers. The signed handoff preserved the current ledger
and rotated the provider credentials. The production service issuer issued
and revoked task grants. The production run verified acquisition, renewal,
checkpoint readback, matching replacement and release on Proxmox and Tart.
All four enrolled slots reported capacity after the staging controller
was deleted. The live registry records production credentials, rollback
evidence and the encrypted restore of the catalog and matched ledger and
witness. See the [migration record](0008-remove-python-and-javascript.md#production-rollout-and-remaining-qualification).
The scheduled alert worker submits export failures from a dedicated lab mailbox
to the operator's external address. A controlled production failure generated
one acknowledged alert, and the operator confirmed receipt. Retrying the
restored exporter verified the encrypted checkpoint and released the lease.
The email describes the failure and disk hold, recommends a recovery action,
and links to the Leases dashboard and recovery instructions. It includes a
retry command for the affected lease. The installed template rendered the
recorded failure, and the encrypted backup restored the updated worker
configuration.

The Linux capture spool was expanded online and the three enrolled disk-capture
budgets now cover their full admitted disks. An export that exceeded the old
temporary disk budget then reached the separate compressed workspace archive
limit. That disk remains held. The live registry records the spool capacity and
verified restore of the updated capture configurations.

## Decisions and delivery, 2026-12-06

Lease requests were refused while hosts sat idle, and agents could not obtain
a credential, so they cloned VMs by hand. The owner's rule for the fix: "the
allocator's job is to find the resources that agents need and provide them,
not to limit them."

- **Host pools sized from live headroom.** A pool expands into one slot per
  reserved guest ID on a node; two pools use LVM thin storage and one ZFS. No shape maximum applies. Admission counts every
  pool guest at the larger of its ledger commitment and what the host reports,
  counts thin storage by provisioned size from guest configurations, and refuses
  with the host's free and requested numbers. Commits `36e8f95`–`145c1e2`,
  `3e93e07`, `a39832a`; releases `bd17a637`, `34347336`.
- **Memory rule.** VMs count at their maximum memory and running containers at
  their use, minus each host's reserve (`343d251`). Recorded on the allocator's
  registry record with its reasons.
- **Release without capture (Chris).** Leases are disposable staging VMs: release
  and expiry stop and delete the guest, or roll a fixed slot back, with no
  checkpoint (`6843fda`). This drops the checkpoint, export-before-release and
  retention requirements marked above. Staging VM backups were removed from
  Google Drive the same day.
- **One lease image.** `debian13-lease-2` (template plus `guest-tools.sh`: Docker
  with buildx, passwordless sudo for the task user) is built once and installed
  on every pool host by `lab-allocator --install-images`; each pool pins its
  version and SHA-256 (`5ec1451`, `98f13bc`, `abd59ad`; release `83d2ef2a`).
- **Agent credentials.** The agent host has a launcher with its own task issuer;
  `lab-prepare-task … --reuse` creates or refreshes a session in a
  shared, sandbox-writable directory, and the task client routes LAN
  traffic through an agent sandbox's proxy (`f85b1a6`). The home-lab skill
  documents the commands.
- **Legacy slot retired.** `on-demand-grow` was removed after its last lease
  released.
- **Review fixes and worker removal.** Release `1f3f85a8` (main `49bf1a3`)
  carries the review fixes below, removes the checkpoint, export, alert and
  capture workers, and installs leases from `debian13-lease-3`, built from the
  upstream Debian cloud image. It was staged on a production lease against a
  dedicated Lynx scope, then activated in production; Linux and Apple leases
  were acquired, used and released, and the staging scope was retired.

Evidence: a sandboxed bb agent obtained a session, saw every pool, acquired
8 vCPU/12 GiB/60 GiB and 4 vCPU/8 GiB/40 GiB on two different pool hosts, built a Docker image
(registry.cloudflare.com reachable) and released in 9–14 s; another thread
leased 8/16/60 from the pool within minutes of the first release. The live
registry records each release, its backups and rollback.

## Remaining allocator acceptance

- Verify that fresh authorized agents can onboard and refresh production
  credentials through the shared skill and client across supported runtimes.
  Verify that a refreshed credential retains access to the same task's
  existing lease. Production has an enrolled issuer and verified scoped
  grant issuance. *(2026-12-06: met for a sandboxed bb Claude Code agent on the
  agent host through the launcher, including refresh with `--reuse`. 2026-12-07:
  a fresh Pi agent onboarded through the skill and launcher, acquired a
  production lease, ran Docker in it and released it. Codex is blocked by its
  usage limit until 2026-12-10; a retry on 2026-12-08 was refused for the
  same reason. Later that day a fresh bb Codex thread, routed through bb's
  account pool, onboarded through the skill and launcher, acquired a 2 vCPU,
  2 GiB, 16 GiB lease under its own issued principal, ran Docker, refreshed its
  credential with `--reuse`, inspected the same lease with the new token and
  released it; the ledger and host confirmed the release. Other runtimes and
  hosts moved to plan 0009. 2026-12-08: the bb agent's
  task credential expired during the backup drill, and `--reuse` refreshed it
  and released the same lease.)*
- Finish cross-provider schema, quota and API compatibility acceptance.
  Exercise the production voice and model grants with authorized workloads
  and verify isolation from other tasks. Apply the same checks to any
  enrolled production build binding. NativeLink execution was verified
  through a private staging route. *(2026-12-07: the production model grant
  answered for the lease that requested `models` and refused with 403 a lease
  without it, each task using the other's lease, binding reads by another
  task, and the lease once release began; no credential got 401. The voice
  binding passed the same checks, and from inside the lease the voice service
  answered its health check and refused an unauthenticated transcription.
  The owner decided (2026-12-07) to skip an authenticated voice call: it
  would displace the live voice client, and the voice service's own login is
  outside the allocator. Schema, quota and API compatibility remain.)*
- [x] Qualify admission and release together at the largest supported disk shape.
  Check temporary capture capacity before admitting work or expanding recipes.
  When a required resource is constrained, choose another eligible slot when
  possible and report the missing resource immediately otherwise.
  *(2026-12-06: admission now chooses another host's pool and refuses with each
  host's numbers; a 100 GiB lease was admitted, grown and released. Capture
  capacity no longer applies because release does not capture. 2026-12-07:
  the largest disk that fit, 267264 MiB on a Lynx pool slot, was admitted with
  a matching guest disk and root filesystem and released in 9 seconds with no
  volume left; 268288 MiB was refused with each host's numbers.)*
- Checkpoint size limits, periodic checkpoints and their loss bound were
  dropped on 2026-12-06 with checkpoints; the routes were removed in release
  `1f3f85a8`.
- [x] Interrupt an actual asynchronous reset and verify admission waits for
  verified completion. *(2026-12-07: the allocator restarted one second into a
  release's guest shutdown. An acquire during the teardown took the next pool
  ID, the destroy finished after the restart, the lease was then marked
  released, and a later acquire reused the freed ID.)*
- [x] Test recovery from an older catalog and ledger backup. Define supported
  reconciliation when every independent witness is lost. *(2026-12-08: the
  production registry snapshot from 2026-12-07 07:55 restored through Backrest
  with an intact catalog and a ledger whose witness revision matched. Against
  the live ledger it was 20 leases behind. It still held two leases as ready
  that had since been released, one on an ID reused three times. It did not
  know the two live leases. Release `c7b19fbe`'s allocator then ran on a
  disposable lease VM against a dedicated Lynx pool. A matched backup was
  taken while lease L1 held the pool's first guest ID. L1 was released, and
  leases L3 and L2 took the first and second IDs. The older pair was then restored. The allocator
  started and tried to reclaim the expired L1. It stopped with
  `slot_identity_changed`, and inspect, renew and release of L1 were refused
  the same way. L2 and L3 were `unknown_lease`, but their guests still
  counted: a new request was refused with 78 MiB of headroom. Every guest kept
  its name, hardware UUID and VM generation. The old ledger with the current
  witness and with no witness were both refused, and so was enrollment over
  an existing ledger. A fresh enrollment with guests present started with no
  leases. After the owner removed L2's guest by exact name, a new lease
  skipped L3's ID, took L2's and released normally. The scope, controller VM,
  temporary credentials and restored production files were removed. The
  supported procedure is in the
  [architecture](../../architecture/current.md#environment-allocator).)*
- [x] Exercise bounded delegated renewal with a real job. Verify that the
  maintenance plan reports affected leases and measured overlap capacity, and
  that admission refuses a replacement when both worker generations cannot
  safely run at once. *(2026-12-07: a job holding only a renewal delegation
  renewed a production lease every minute in 120-second steps. The deadline
  stopped at the delegation's end and later renewals were refused with
  `delegation_unavailable`; the same credential was refused for inspect,
  release, renew, resize and listing. The lease then waited out the reclaim
  grace until released. The maintenance plan for the Apple slot reported a
  replacement with 2180 MiB of memory missing and the blocker
  `overlap_capacity_unavailable`; unit tests cover overlap, in-place growth and
  unmeasured spare capacity.)*
- Version and qualify a newly enrolled recipe. Additional Apple recipes,
  native host admission and concurrency, GUI login and cold host recovery
  have their own acceptance requirements.
- The operator deferred Windows guest qualification and physical-device access.
  The owner subsequently dropped the Windows client check as recorded in
  [plan 0009](../0009-production-platform-verification.md#deferred-verification).

### Review findings carried from 2026-12-06

From the allocator review of `1345b1b..145c1e2` (full reports kept outside
the repository with the session evidence):

- [x] A host-wide helper or SSH failure was treated as a per-ID problem, so one
  acquire retried every ID in the pool under the controller lock. It now
  refuses once with `dynamic_inventory_unavailable`; staging saw one SSH
  attempt for the whole pool.
- [x] Admission arithmetic was unchecked. Requests are bounded (`MAX_MIB`,
  `MAX_VCPUS` in `request.rs`) and an oversized request is refused with the limit.
- [x] Clone task history named the template, not the new guest. Recovery now
  matches the clone task log's first line to the guest (`guest_clone_tasks`);
  staging recovered an unrecorded clone.
- [x] One unusual guest yielded a bare `capacity_unverified`, and a disk-grow
  refusal could cite CPU. Unverified refusals name their cause, a grow is
  checked only against disk, and a reservation alone is checked against the host.
- [x] Reservations needed `NAME-ID` slot ids and a fully leased pool vanished
  from capabilities. Reservations accept the pool name, and a full pool is
  listed with `admission: full`.
- [x] Stopping `lab-platform.target` did not stop `lab-allocator` or
  `lab-checkpoint-worker`. Activation now stops the target and every member
  and waits for each; the target `Wants=` its units, so stopping one unit no
  longer stops the platform. Release `1f3f85a8` activated in production with no
  manual pre-stops.
- [x] The lease image derived from the earlier template lineage. It is rebuilt
  from the upstream Debian cloud image and the recipe (`2194ffa`) as
  `debian13-lease-3`, installed on every pool host and used by production leases.
- [x] Remove the retired `on-demand-grow` remnants on its former host (its
  templates, directory storage, Proxmox pool, users and host account). Removed
  and the registry records retired on 2026-12-06.
- [x] Remove the checkpoint machinery the no-checkpoint decision left behind
  (`9869240`, `8bda496`; release `1f3f85a8`). Production no longer runs the
  checkpoint, export or alert units. Their accounts, credentials, host
  capture accounts, storage roles and repository files are removed, with
  root-only archives kept as rollback material for the previous release.
  An empty folder of the former repository remains on Drive because the
  backup grant cannot remove a child it did not create; the owner deletes it.
- [x] Verify the helper's permission restore during a real image reinstall.
  The `debian13-lease-3` install restored the pool grants on all three hosts
  (before and after ACL listings in the session evidence), and the helper now
  refuses to replace a template while an old volume is held (`5d35f7d`).
- [x] `cargo fmt --check` failed in CI for `lab-cold-capture.rs`, `lab-lease.rs`
  and `main.rs`. Formatted in `4bdf336`; Tests passed on `7d0be57`.
- [x] Badger admitted no memory because other tasks' staging VMs held about
  8.5 GiB. Their owners removed one and recorded dated retention for the others
  in the host's registry record (2026-12-06).

## Carried from archived plan 0010

- The opted-in OpenBao launcher handoff in `lab-prepare-task` (`issue_openbao`,
  `--refresh-openbao`) passed staging with real allocator principals and ships
  in the production release since 2026-12-06 (`83d2ef2a`). Repeat the
  assign-and-withdraw lifecycle on the shared vault. [Evidence](0010-service-secret-management.md#authenticated-task-launcher-handoff)
  *(2026-12-07: the production launcher is not configured for vault
  handoff: the agent host has no Bao client, launcher identity, issuance
  program or `openbao_issuer` setting. Installing a launcher identity that
  can mint vault sessions waits for a task that needs per-task vault access,
  consistent with the deferral below.)*
- Qualifying per-agent vault identities through launchers other than the
  allocator (C-001/C-004) is deferred until a concrete need. The registry names
  BB and t3code, which have no verified per-agent binding, and
  `clawteam-swarm-candidate` and `swarm-lab-trial`, which must first be shown
  to launch managing agents. [Original acceptance](0010-service-secret-management.md#decisions-and-acceptance-claims)

## Implementation sequence and acceptance

- [ ] **Contract and recovery policy.** Select maintained components/adapters;
  define typed schemas, authentication, durable state ownership, expiry/retention
  defaults, capture scope, quotas and API compatibility. Proxmox, scoped TLS
  credentials, a SQLite ledger and the Linux expiry and capture policy below
  have staging and bounded production evidence. Cross-provider schemas, quotas
  and compatibility qualification remain open.
- [x] **One isolated lifecycle.** In a disposable development VM, implement acquire,
  inspect, renew and release against a bounded Linux test pool. Reuse one environment
  for multiple tests. Prove idempotency, protected capacity, scoped access, router
  compliance and automatic cleanup. Development execution stays off stable.
  [Controller and safety tests](https://github.com/csells/home-lab-registry/blob/e86592f9c6af06db2f84d08397aee4bdf8f85618/allocator/test_lease_safety.py) and the
  enrolled staging controller record cover two independent hosts, DHCP,
  idempotent acquisition and scoped reclamation.
- [ ] **Durable evidence and resume.** *(Dropped 2026-12-06 by Chris with
  checkpoints; kept for its history.)* Exercise periodic export, uncommitted-work
  checkpointing and retrieval after guest deletion. Recreate a matching replacement
  from a real failed task and independently verify its saved result/work.
  The staged [checkpoint and recovery implementation](https://github.com/csells/home-lab-registry/blob/e86592f9c6af06db2f84d08397aee4bdf8f85618/allocator/README.md#matching-replacement-and-workspace-restore)
  verified multiple acknowledged versions, encrypted Drive readback after
  actual guest deletion, and matching replacement with byte-equal workspace
  recovery. The failed-workload drill restored the failing test, its log and
  unfinished work. The Pi drill measured 37 seconds to acknowledgment and 145 seconds to final
  export. The restored checkpoint excluded a later write. A periodic export
  policy and its loss bound under sustained load remain open.
- [ ] **Failure qualification.** Concurrent requests exceed capacity without
  oversubscription; controller/requester crashes, lost success responses, export
  failure and delayed cleanup cannot duplicate or destroy another allocation.
  Interrupt an actual asynchronous reset and prove reuse waits for completion.
  Use a controlled clock to exercise weeks of renewal without weeks of waiting,
  plus a real restart/integration run. Controller restore reconciles stale state.
  Staging recovered real Proxmox task replies, rejected stale journal and guest
  generations, and held disks on export failure. The latest backup restored
  a consistent SQLite journal and matched retained receipts. Long-duration
  renewal has staged evidence. The encrypted journal restore continued a
  real in-flight operation on the same controller. The cross-host drill
  fenced the former provider token before adopting a live lease. The
  2026-12-08 drill qualified recovery from an older matched backup and from
  loss of every witness (see the remaining acceptance list above).
  A staging drill using an isolated copy of the actual ledger rejected both
  a missing witness and an older witness. Restoring the exact current witness
  from a separate machine restored access to an existing reconciliation
  receipt without advancing the ledger revision.
- [ ] **Agent and dashboard integration.** A fresh agent completes a user-level task
  without manual provisioning instructions; reconnects after interruption; sees
  rejection reasons, renewal and evidence freshness. Human UI shows ownership and
  review retention, works on mobile and rejects unauthorized access. No recurring
  inference is used to keep leases alive.
  A fresh BB task discovered the pilot, ran on Debian, and retrieved its workspace
  after release. The staged browser verified active managed clones and their
  removal across all six configured collectors. Pi qualified a second runtime
  with scoped credential refresh and recovery into a matching Linux lease.
  A newly issued production grant exercised the standalone client and was
  revoked after release. Repeat routine onboarding and credential refresh
  across supported agent runtimes. The production operator email route passed.
  The shared workflow uses the skill, the registry and the standalone client.
  The later runtime-specific BB integration was retired.
  On 2026-12-07 the production Leases tab, emulated on a 412-pixel phone,
  showed each current lease's owner and renewal deadline without horizontal
  scrolling, and it hides the checkpoint count for leases that never had one
  (`0107ca2`, released in `2735f8c4`). Retention review fields appear only with a hold.
- [x] **Controller overhead.** Measure the controller's time and resource use
  during real acquisition, export and restore. The Pi staged lifecycle logged
  0.72 controller CPU seconds and a service-lifetime peak of about 13.7 MiB.
  Replacement restore took 31 seconds. Separate export workers have their
  own resource accounting.
- [ ] **Documentation completion.** Update current architecture with implemented
  boundaries and validation, update the home-lab skill to use the service, and
  archive this plan only when required work is complete. Track later platform
  adapters separately rather than implying they were qualified by the Linux slice.
  The [architecture](../../architecture/current.md#environment-allocator) records
  the production and staging evidence, and the home-lab skill documents scoped discovery,
  renewal and recovery. The plan remains active through the open requirements.

## Agreed Linux operating policy

- Reject immediately with a specific reason when no eligible capacity is available.
- Allow a two-hour grace period after missed renewal. Reclaim enrolled resources
  only after verified export, unless an authorized hold applies.
  *(Export dropped 2026-12-06: after grace the guest is removed without a capture.)*
- Keep verified checkpoints for 30 days after reclamation. Owners can pin work
  longer and see the retained-through date. *(Dropped 2026-12-06: no checkpoints.)*
- Stop safely on export failure where possible, retain the disk, alert the owner
  and retry. After 24 hours of continued failure, require a recorded repair,
  retain or discard decision. *(Dropped 2026-12-06: releases no longer export.)*
- Let the task owner or designated reviewer record a hold and reason. A running
  hold explicitly reserves live capacity. Legacy guests require separate enrollment.

## Success measures

Measure intervention-free task completion and separate elapsed time waiting
for admission, waiting for guest readiness, waiting for a durable checkpoint,
and waiting for the slot to return to service. Keep the failure reason with
each phase so capacity, provider latency and retry delays can be measured
independently. Track renewable environment reuse, export lag and data-loss
window, reconstruction time, orphan disk/resource count and controller overhead.
Require zero protected-service mutations, zero cross-owner cleanup and zero
unreserved static LAN assignments in qualification. *(2026-12-08: no orphans.
Every guest and volume in the three production pool ranges belonged to a live
lease or a pool template.)* A matching-environment claim requires a real restored workload,
not just a successful clone command.


## Integrated Rust qualification

The [migration candidate](0008-remove-python-and-javascript.md#regression-qualification)
matched the frozen legacy ledger and verified a real on-demand Proxmox clone,
SSH access, verified checkpoint recovery after release, and removal of the
guest, disk and test task credentials. The integrated candidate includes the
timestamp fixes for the Rust workspace writer and stopped Linux disk capture.
A real Debian replacement restored the exact permissions and timestamp and
retained both on final export.

The same-controller encrypted journal drill resumed a real in-flight Proxmox
clone. The failed-workload drill recovered the failing test, log and uncommitted
files. A standalone Codex process was interrupted after a verified incremental
checkpoint. The same session resumed under the same task scope, restored the
failing test and its work into a matching Debian guest, verified the expected
failure and released the replacement. This qualifies one actual agent runtime.
The `a7805b8` cross-host drill exercised a live Proxmox lease on a second
physical host. The operator rotated the original provider token, verified its
revocation and signed the current witness revision and both controller VM
generations. The replacement refused an older database and forged or replayed
authorization. It adopted the exact live lease, read its unfinished file,
renewed it, and completed shutdown, independently verified encrypted export
and rollback. The former credential could no longer restart the slot. See the
[handoff procedure](../../../allocator/README.md#fenced-replacement-controller).
An enrollment trial against a copy of the real review ledger kept its held
lease and historical provider bindings. It accepted the same key twice and
rejected replacing the enrolled key.
The Pi runtime and recovery measurements are recorded above. A dedicated
staging inbox exercised alert retry, durable delivery and deduplication
across a restart. A separate test routed an actual stopped-disk export
failure to the exact issuing task principal's controlled inbox. Its other
inbox remained empty. The controller acknowledged the alert once, and
the guest returned after a verified export. The production operator route
is recorded under [Production delivery](#production-delivery).

## First implementation slice

Use the existing Proxmox API and a dedicated pool-scoped service identity for
Linux guest lifecycle. Qualify the template and clone, start, stop, task-status
and delete permissions against an isolated staging pool. Keep the controller's
durable operation journal separate from guest storage, and publish registry
records after each verified transition. The central encrypted backup system is
the existing destination to qualify for checkpoint export and restore.

The pilot started with explicit release and overdue owner review. The agreed
Linux policy now governs staged automatic reclamation. Staging verified
reclamation after expiry and verified export, plus a disk hold on export failure.
Routine production agent onboarding and delegated renewal remain open.

## Staging evidence and provider work

At `e86592f`, one ledger governed a fixed slot and an on-demand pool on
independent Proxmox hosts. A fresh dynamically sized Debian clone grew its
root filesystem, survived controller restart and acquisition replay, and
exported its workspace before verified deletion of the exact guest and disks.
The same pool restored a matching replacement. The dashboard recognized
the live clone as a managed lease and cleared its row on release. The
registry's staging deployment record holds the qualification receipts.
[Provider source](https://github.com/csells/home-lab-registry/blob/e86592f9c6af06db2f84d08397aee4bdf8f85618/allocator/pve_dynamic.py) · [Passing CI](https://github.com/csells/home-lab-registry/actions/runs/45037022105)

Independent Tart checks exercised a fresh Swift build, iPhone simulator input,
Metal and encrypted workspace retrieval after clone deletion. The allocator
subsequently qualified the prepared Tart Xcode recipe with an explicit Metal
requirement. A managed
clone compiled and ran the compute fixture, then released and recovered the
verified result from encrypted storage. A dedicated Proxmox recipe with
an NVIDIA RTX 1000 Ada uses PCI passthrough and the Debian NVIDIA 550
driver. A non-admin task copied and verified device memory through the normal
lease API. The controller rejected a competing owner, verified the stopped
disk export in encrypted storage, then restored the same output into a
matching replacement. The replacement ran the GPU workload again and
returned the slot after a verified export. A November 23 operator decision
deferred Windows and physical-device adapter qualification. Four eligible
Proxmox nodes had no prepared Windows media or template. One has measured
headroom for a Windows recipe. No dedicated physical test device is enrolled.
Additional host recipes can qualify through the same admission checks.

Three independent Proxmox nodes ran a fixed Debian lease, a dynamic Debian
lease and a dedicated CUDA lease concurrently. The allocation API denied
access from the fourth task to the other leases and refused its acquisition
when the pool was full. Each release verified an encrypted checkpoint and
returned its slot to admission.

A leased non-admin task used the [model gateway](../../../allocator/README.md#shared-dependency-bindings)
to reach the actual Ollama server. A different owner, an unselected dependency,
a revoked credential and a lease that had begun release all failed authorization.
A separately authorized private route verified NativeLink's real gRPC capability
response. The same deployed executable also ran with one worker and separate
staging stores. An admitted Linux task wrote and read content-addressed bytes,
ran a remote action, and read the verified action result from cache. The wrong
owner and revoked credential were refused. Releasing the lease closed the grant
and preserved the result in an encrypted checkpoint. This exercise used explicit
REAPI calls. The shared worker still serves its enrolled clients.
The voice binding continues to use the service's own authorization.

A managed Debian SCSI/ext4 guest grew its active disk from 8 to 9 GiB.
The guest retained its boot ID, SSH identity and workspace. The controller
recovered the resize intent after restart and accepted both acquisition and
resize replays. The encrypted checkpoint recovered into a matching 9 GiB
replacement. Both guests completed verified export and release.

### Initialize the managed Linux workspace before declaring readiness

The dashboard health qualification found that the fixed Linux recipe can reach
ready without the directory used for final capture. An untouched lease then
holds its disk for export review even though no task files exist. The Debian
recipe starts the guest agent only after creating the canonical workspace for
the task account. Cold capture continues to reject missing or redirected paths.
The same live fixed-slot test first reproduced a missing directory at readiness,
then passed with the updated recipe. It checked ownership and an empty workspace,
renewed the lease, released it, and downloaded a verified empty checkpoint.
The controller restored the clean snapshot and the task credential was revoked.
