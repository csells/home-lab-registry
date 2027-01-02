# Environment allocator

The allocator supports restricted Debian pools and one
qualified Tart macOS/Xcode recipe. A single journal holds admission and release
intents for all enrolled slots. The fixed Proxmox setup below remains supported.
See [Apple worker enrollment](#apple-worker-enrollment) for the second provider.

## Rust controller candidate

For staging and production, deploy the [registry platform release](../deploy/README.md).
For controller development or recovery, build the allocator from the repository root.

```sh
cargo build --locked --release --manifest-path allocator/rust/Cargo.toml
allocator/rust/target/release/lab-allocator /path/to/config.json
```

The service reads the existing private configuration, SQLite schema and
independent ledger witness. On the Mac, install lab-tart-worker under the
enrolled Tart account. The Native lease client bundles workflow builds Linux
x86-64, macOS arm64, and Windows x86-64 clients, then packages native registry
discovery beside each executable.
A Windows registry credential file must grant access only to its owner, SYSTEM,
and Administrators. Task commands require no Node or Python runtime.

Leases are disposable staging guests. Releasing or expiring one deletes the
guest and its disks; the allocator takes no checkpoint, capture or backup. The
allocator ignores configuration left from the retired checkpoint and export
design: `reclamation.verifier_token_file`, `reclamation.alert_token_file`,
`reclamation.purge_expired_checkpoints`, every `recovery.*` key and the
top-level `capture_capacity`. The Tart worker ignores `capture_token_file`.
The ledger keeps its checkpoint and export tables and columns so an earlier
release can still open it.

During a staged switch, first verify the provider's pinned identities and
capacity reads. Stop the old controller at an idle point.
Preserve a consistent copy of the database and witness with the old service
definition, then start the candidate as the sole controller. For a binary rollback, keep the current database and witness together
and start the old controller against them after stopping the candidate. Reconcile
offline if their revision or the provider generation differs.

### Fixed Proxmox slot

The original slot uses one pre-provisioned Proxmox VM. The operator prepares
a verified Debian 13 guest and a stopped,
clean disk snapshot. The controller receives a TLS-verified Proxmox token
scoped to that guest for status, guest-agent audit and file writes, power and
snapshot rollback. This credential is confined to its enrolled guest.
Before starting the fixed slot the controller checks live Proxmox memory, guest
commitments and storage. Protected guests keep their restart commitment
while stopped. Prepare a non-admin
guest account whose effective SSH configuration reads keys from
`/etc/ssh/lease_authorized_keys`, a root-owned file that starts empty in the
baseline snapshot. The controller only writes that fixed path. The provider's
file-write privilege itself is guest-wide, so keep its token within the
controller and scope it to the owned staging guest.

Install the Debian recipe's workspace configuration after creating the
`lease-task` user and before sealing the snapshot or clone template.

```sh
install -D -m 0644 allocator/recipes/debian13-amd64/lab-lease-workspace.conf \
  /etc/tmpfiles.d/lab-lease-workspace.conf
install -D -m 0644 allocator/recipes/debian13-amd64/10-lease-workspace.conf \
  /etc/systemd/system/qemu-guest-agent.service.d/10-lease-workspace.conf
systemctl daemon-reload
```

The guest agent creates the task-owned workspace before it answers the
allocator's readiness checks. A missing task account or invalid workspace
path prevents the guest agent from starting. Verify a fresh boot and
release an untouched lease before enrolling the recipe.

A fixed Debian CUDA slot must have one dedicated NVIDIA display-class PCI
device mapped directly to `hostpci0`. Qualify the driver in the actual
guest with `lab-cuda-smoke`. Add the recipe's `20-lease-cuda.conf` to the
guest agent's systemd drop-in directory before sealing the clean snapshot.
The scoped provisioning credential applies only to that VM. Give its
separate capacity credential read-only access to the node PCI inventory
and VM configurations so the controller can detect conflicting claims.

Set the slot's `proxmox.cuda` to an object with the full PCI
`pci_address` and the NVIDIA `device_id` as printed by the provider API.
Only explicit `gpu: "cuda"` requests use that slot. The controller verifies
the hardware and guest mapping before admission and start.

The API defaults to loopback. A non-loopback listener requires TLS 1.3 and a
certificate matching the registered endpoint. Each distinct staging bearer
token identifies one task principal. Lease IDs are checked against that principal on every read or
mutation. The request key is scoped to that principal. Run with
`lab-allocator CONFIG.json`. Keep the SQLite database on persistent
storage outside the leased guest. Keep secrets in private files. Set the
following configuration keys:

- `database`, `client_tokens` (principal to private token file), `guest_user`, and `guest_host_key` (host public key verified independently).
- For a LAN endpoint, `listen`, `port`, `tls.cert_file` and `tls.key_file`.
  Keep the private key on the controller. Give the authorized task the
  independently obtained CA and its own bearer credential file.
- `proxmox.url`, `proxmox.node`, `proxmox.guest_id`, `proxmox.guest_name`,
  `proxmox.snapshot`, `proxmox.token_file`, `proxmox.ca_file`, `proxmox.guest_uuid`,
  `proxmox.guest_volume` and `proxmox.initial_rollback`. Before first admission,
  verify the stopped disk is the dedicated clean snapshot and record its successful
  allocator-token rollback UPID. The VM must have a Proxmox VM generation ID.
  Later admissions use the exact successful rollback recorded in the journal.
  Each lease pins the generation returned by Proxmox. A conflicting generation,
  missing task history, or an older active lease without a generation requires
  operator reconciliation. Establish who owns the current disk and reconcile the
  journal from external evidence before allowing another mutation.
- `capacity.token_file` (separate read-only token), `capacity.storage`,
  and `capacity.protected_guest_ids`.

Before first startup set `controller_guest_id` to the controller VM on the provider node
and `ledger_witness` to a private file outside the database restore set. Run
`lab-allocator CONFIG.json --enroll-ledger` once after confirming the slot is idle.
Each ledger commit durably advances a separate revision witness. The controller
also checks its own Proxmox VM generation using the audit credential, so a
whole-VM rollback cannot revive an old witness. A mismatch or interrupted
commit holds the allocator for offline reconciliation. Preserve both records
and review later renewals, holds, operations and storage evidence before recovery.
Never overwrite the witness with an old copy to make a restored ledger start.
Reserve mutation of the slot to this controller. Enrollment requires all-owner
task history via the node's read-only `Sys.Audit` permission.

### Fenced replacement controller

When the controller VM and primary slot run on different hosts, set
`controller_vm` with `url`, `ca_file`, `node`, `guest_id` and `audit_token_file`
in place of `controller_guest_id`. Use a pinned HTTPS endpoint and an audit
credential scoped to reading the specified controller VM configuration. This
setting leaves the provider slot identity intact.

To enable offline handoff, give `--enroll-ledger` the
`ledger_handoff_public_key` configuration field. It contains the standard
base64 encoding of the authority's raw 32-byte Ed25519 public key. For an
existing ledger, stop the allocator on its current verified VM and run
`lab-allocator CONFIG.json --enroll-handoff-authority` with the same field.
The command preserves the enrolled slots and existing leases. Repeating it
with the same key is safe. Keep the private signing key and current sealed
witness under independent operator custody.

Before signing, isolate the former controller, attest the current ledger and
independent witness, and revoke its provider mutation authority for every bound
slot. Verify the revocation through the provider. Preserve operation attribution
when issuing the replacement credentials. For a Proxmox API token, rotate its
secret under the existing token ID and verify the old secret is rejected. Keep
the existing slot identities, unresolved lease ownership and recovery evidence.

The authority signs four UTF-8 lines, each ending in a newline:

```text
home-lab-allocator-ledger-handoff-v1
<witness revision>
<former controller generation>
<replacement controller generation>
```

Store the values in `revision`, `previous_controller_generation` and
`replacement_controller_generation` in the JSON authorization. Store the
standard base64 encoding of the Ed25519 signature in `signature`. With the
replacement allocator stopped, run
`lab-allocator CONFIG.json --handoff-ledger AUTHORIZATION.json` using the
current intact database and witness. A successful handoff advances both records
and binds the existing slots and leases to the observed replacement generation.
Start the allocator normally, verify existing ownership and a provider
operation, and retain the resulting witness independently. A mismatch or an
interrupted handoff holds the ledger for offline reconciliation.

The capacity reader needs audit access to the node, its VM/LXC inventory,
and the selected datastore. It has no provider mutation rights. The controller
checks the resources still needed to start the guest, pending operations
and explicit reservations against the live measurements below. Missing protected guests,
invalid telemetry, or a failed read cause an immediate rejection. A rejected
request leaves no lease or start task. The ledger serializes only this pool's
requests. Keep out-of-band work coordinated and configure other reservations
explicitly until shared reservation discovery is implemented.

| Request | Body or result |
| --- | --- |
| POST /v1/leases | Task name, request key, recipe `debian13-amd64`, duration in seconds, and `ssh_public_key` (OpenSSH Ed25519 with no comment). Immediate capacity rejection, or a recorded lease ID. |
| GET /v1/leases/{id} | Inspect the journal and advance observed provider tasks. Ready leases include the guest's reported SSH endpoint after its key is installed. |
| POST /v1/leases/{id}/renew | Duration in seconds. Extends an active lease from now without shortening its existing deadline. |
| POST /v1/leases/{id}/release | Stops the owned guest and discards it: a fixed slot rolls back to its clean snapshot, other guests are deleted. Nothing is captured. Poll inspect until released. |

An expired lease is overdue and keeps the slot reserved. Provider intent is
saved before issuing a mutation, together with recent task IDs of the same
kind. If the reply is lost, inspection can recover the exact task from
Proxmox history. A recovery match must be new and unique, and belong to the
dedicated token, node, guest and operation type. With no unique match the slot
stays held. The controller does not reissue the write. Reserve the provider
token exclusively for this controller.

Each lease installs only its caller's public key, and release must finish
restoring the clean snapshot before the slot accepts another lease. Verify the guest host key through the trusted provisioner before setting
`guest_host_key`. Use the returned `host_key_alias` with strict verification,
so a DHCP address change does not weaken the host identity check. Automated credential issuance, lifecycle registry projection and automatic discovery of
reservations outside this controller remain open. Lost
provider task recovery is qualified for the single dedicated slot. Use only disposable
qualification data in the slot.

## Task-side discovery and use

The operator registers the private HTTPS endpoint as `endpoints.lease_api` on
an active record with capability `lease-pilot`. Treat this as a staging-only
interface. Obtain the trust material and the task credential through the
authorized operator path before accessing the endpoint.

The allocator is usable from any agent platform with its standard HTTPS
interface or the native lease client. A trusted launcher can run
`lab-prepare-task CONFIG TASK_REF --reuse` against its private session root
to issue or refresh the same task's access. Give the agent only the resulting
task files. `lab-lease --session` renews an expired session itself: when the
manifest has expired, or will within a minute, it runs the `lab-prepare-task`
installed beside it with the launcher configuration
(`~/.config/home-lab/lab-lease/launcher.json`, or `--launcher PATH`) and the
session's task, then continues. It does so only when that configuration's
`task_sessions` is the session's own directory root, and the launcher issues
the credential with its usual scope and lifetime. A registry reader token only authorizes discovery. Each shared
service's registry record specifies its own access procedure.

```sh
lab-lease --record <record-id> --registry-client <lab-registry-client> \
  --ca <ca.pem> --token-file <task-token> acquire --task <task> \
  --request-key <unique-key> --seconds 900 --ssh-public-key <key.pub>
```

Use the same options with `inspect <id>`, `renew <id> --seconds 900`, or
`release <id>` to discard the guest and return the slot. The client
returns JSON, with structured rejection details on stderr and exit status 2.
Capacity rejections require a new caller decision. The client never retries
mutations automatically.

A task with a supplied manifest uses `lab-lease --session SESSION capabilities`
and `lab-lease --session SESSION leases` to find suitable recipes and its own
recent environments. The same input works for acquisition, renewal and
release.

Use `lab-lease --session SESSION contract` or the authenticated
`GET /v1/contract` to discover the core routes and versioned JSON schemas for
acquisition, renewal and release. Capability discovery reports the same API
version and the currently qualified recipes. Requests still need to fit the
live capacity and task's authorization.


## Reclamation

Leases are disposable staging guests: their work belongs in Git or the task's
own outputs, so the allocator never captures them. `release <id>` and expiry
after grace both stop the guest and remove it with no checkpoint: a dynamic or
Apple guest is deleted and a fixed slot rolls back to its clean snapshot. The
release route ignores the `preserve_checkpoint` and `discard_disposable_data`
fields that older clients send, and acquisition refuses their `resume_from`
and `checkpoint_id` fields. A lease that was waiting for an export under an
earlier release is removed the same way.

A lease can be released at any point. A release requested before the guest is
ready, or while its disk grows, returns `release-scheduled`; the guest is
removed as soon as that provider work finishes. Only a review hold blocks it.

Every new lease is reclaimed on expiry. The default `reclamation.grace_seconds`
is 7200, and a lease remains renewable during grace.

The owner can set `hold <id> --mode disk --reason <reason>` or explicitly
preserve the running guest with `--mode running`. A disk hold permits shutdown
and prevents removal. Use `hold <id> --mode clear` to remove the hold.

### Delegated renewal

The owner can issue a task runner a renewal-only credential with
`delegate-renewal <id> --duration-seconds <window> --extension-seconds <step>
--write-token <private-file>`. A timer or job uses that token with
`delegated-renew <id>`. An authorized owner can rotate or revoke it.
The runner has no access to task inspection, SSH, artifacts or release.
It cannot extend a lease past the declared delegation window. Owner renewals
remain independent and may keep a lease active beyond that window.


### Shared capacity reservations

Configure `reservation_tokens` with a separate credential for each
orchestration principal. Use `reserve-capacity` with a request key,
purpose, memory in MiB, and storage in MiB. Use `list-reservations` and
`release-reservation <id>` with the same principal. A reservation
persists until that principal releases it. Task credentials cannot
modify reservations.

Both lease admission and reservations check live host capacity and the
same SQLite ledger. Requests that exceed available capacity are rejected
immediately with a memory or storage reason. Multiple hosts and deployers
that act outside this allocator still need a shared admission authority.

### Preflight budgets and explicit reauthentication

Measure the lease deadline and task grant expiry separately. The usable budget is
`min(lease.deadline, session.expires_at) - current_time`; include workload,
cleanup and safety time. A preflight budget refusal is not a rejected renewal.
Before a long stage, proactively obtain sufficient grant budget:

```sh
lab-prepare-task CONFIG TASK_REF --reuse --minimum-remaining 3000
lab-lease --session SESSION leases
lab-lease --session SESSION renew LEASE_ID --seconds 3600
```

Re-read both deadlines after these commands and immediately before admission.
`--minimum-remaining` bypasses the usual five-minute reuse threshold and checks
the grant again after issuance. `--seconds` must exceed it with safety margin.
A server grant-lifetime refusal requires an allowed duration or bounded stages;
do not lower the workload's required budget to force admission.
`--refresh-credential` explicitly reauthenticates the same task even with an
unexpired stale local bearer. It preserves the SSH key and lease ownership.
Only the trusted issuer can do this; a revoked or unauthorized task request is
never automatically retried through the issuer. Revocation invalidates the
current bearer and delegation, while an authorized issuer can issue again.

Renewals extend from now with `max(old_deadline, now + seconds)` and can be
repeated on the same active lease. They do not shorten its deadline or replace
its disk. They can still fail after committing: renewal calls advancing inspect.
On a lost/nonzero reply, stop workload admission and use `leases` (a non-advancing
owner-scoped ledger view) to reconcile the exact ID, phase and latest deadline.
Do not blindly replay the mutation or treat an equal date as per-call proof.
Distinguish grant authentication errors, lease lifecycle/identity errors, and
insufficient workload budget in the caller's report. No background renewal is
installed; owner silence leaves the existing deadline, grace and cleanup policy
in force. Respect holds, coordinated handoffs and other owners throughout.

### Task credential issuance

Configure `task_issuer_tokens` with one secret file per trusted job launcher.
The launcher issues a scoped credential with `issue-task-credential
--task-ref <task-ref> --seconds <duration> --write-token <private-file>`.
Task access may last as long as a lease, up to one year; the operator can set a
lower `task_credential_max_seconds`. `lab-prepare-task` asks for 30 days unless
given `--seconds`.
Give the task only the issued credential, its own SSH key and the CA.
The launcher cannot acquire, inspect or operate task leases with its issuer
credential. Each launcher owns a separate task namespace.

Issue again for the same task reference to rotate access without changing
ownership or the existing lease. `revoke-task-credential --task-ref
<task-ref>` revokes controller access and delegated renewal for that task.
Guest SSH stays bound to the active lease until its separately verified
provider cleanup. Task credential expiry does not delete the guest.

### Operator lease review

Set the controller's optional `review_token_file` to a dedicated secret
readable by the controller and its authorized dashboard. Configure the
dashboard's private `lease-review.json` with the allocator HTTPS `endpoint`,
its `ca_file`, and a private `token_file`. The dashboard offers
the **Leases** tab at `/#leases` behind its usual operator login. Existing
`/leases` bookmarks open the same tab. Current shows leases until their guest is removed.
Released leases are available under History. The reader can view ownership,
renewal deadlines and review holds. Leases from earlier releases also show
their recorded export failures and checkpoint metadata. Requests are
paged and made when the operator opens, refreshes or expands the history.
The review credential cannot issue leases, retrieve artifacts or change holds.

Set the dashboard's optional `inventory_machines` in `lease-review.json` to a
map from enrolled Proxmox node names to their registry machine IDs. Include
the node of every host pool and dynamic slot: the dashboard skips a lease guest
on an unmapped node, and reports it as an unregistered guest. The existing
review credential can read `GET /v1/lease-review?scope=inventory`, which projects
only the active dynamic clone identities. The dashboard matches each tuple
against a fresh authenticated host observation and displays a link to leases.
It requests the projection on guest identity or power-state changes and manual
reconciliation. Unchanged heartbeats use the cached comparison. If the
projection is unavailable, the dashboard surfaces the ownership check as
unverified. The read-only join has no authority over placement or cleanup.

The same credential reads `GET /v1/lease-review?scope=held`, which reads every
host pool's node and reports the capacity an owner could free: ready leases
past their deadline (with any hold and its reason), guests on a pool host that
are neither in a pool nor protected nor templates, and running leases using at
most a quarter of at least 4 GiB of memory. Each item carries its size and
age (a VM's creation, or the moment a clone or restore got its own identity).
The dashboard adds the registry owner of each outside guest, matched through
`inventory_machines`, and shows the report as the Leases tab's **Held
capacity** view. It is an observation: nothing is stopped or deleted.

### Capability admission and reviewer holds

A task can call `capabilities` with its ordinary credential to inspect the
qualified recipe and the slot's currently observed vCPU, memory and disk size.
Pass `--requirements '{"os":"linux","architecture":"amd64","memory_mib":512}'`
to `acquire`. Numeric requirements are minimums. Unsupported capabilities
and insufficient headroom return an immediate, specific rejection. Replaying
a request key with different requirements is rejected. A capability report is
an observation and reserves no capacity. Pin `proxmox.guest_uuid` and
`proxmox.guest_volume` together to check hardware and disk identity before
provider changes.

The owner can designate another active task principal using
`assign-reviewer <lease> --reviewer <principal>`. The reviewer can call
`reviewer-hold` with a mode and reason. Owner and reviewer holds are
independent and persist across restarts. The reviewer receives no guest,
artifact or release authority. To override an unresolved reviewer hold, the
owner must confirm that exact reviewer and give a reason. The recorded
override preserves the affected principal, prior reason and data disposition.

### Restrict dashboard access during review

Set `LAB_DASHBOARD_ACCESS_TARGET` in the review dashboard service to the disposable
machine's registry ID. The dashboard continues to show the full inventory. It
offers logins only from that machine's `resources.staging_review.access`, which
contains a unique `terminal_id` and the normal `management_access` list. A missing
target or empty list exposes no login actions. Leave the variable unset for an
installation that uses the normal registry management paths.

Use a separate Guacamole signing key, terminal SSH key, and password mapping for
the review guest. Pin its host keys and verify the account cannot administer the
guest or read the controller configuration. Keep the review gateway behind the
owner sign-in. Proxy EventSource responses with buffering disabled and preserve
WebSocket upgrades for Guacamole. Verify terminal input and the clipboard login
through the review route, and check that another machine and a foreign origin are
refused. Retire the account, keys, gateway and review VM at teardown.


### Multi-host placement preflight

`lab-placement INPUT` matches a Linux recipe against fresh, trusted observations
from eligible workers. Each observation supplies a registry machine ID, timestamp,
qualified recipe resources and measured memory and disk headroom. It prefers the smallest available worker that fits and reports
why each other worker was rejected. A completely rejected request exits immediately
with status 2.

The operator qualification feeds it directly from live, pinned Proxmox observations
and uses the selected worker for a disposable clone. This command does not create a
lease or reserve capacity. The mutation path must re-read capacity and acquire its
own fenced, durable reservation before startup. The existing fixed-slot API
retains its ownership model.

### Shared dependency bindings

A staging operator can configure a `dependency_bindings` map in the private
controller configuration. Each name binds an approved dependency to its
registry service ID and HTTPS endpoint. For example:

```json
{
  "dependency_bindings": {
    "voice": {
      "service_id": "voice-service",
      "endpoint": "https://voice.example.invalid"
    }
  }
}
```

`capabilities` advertises the dependency names. Request only the dependencies
the task needs, for example `--requirements '{"dependencies":["voice"]}'`.
An unavailable name fails admission before the controller starts the guest.
The owner can read the binding while the lease is active. If an operator
withdraws a configured binding, inspection reports it as unavailable and
new leases require a newly qualified binding. The endpoint is
a reference to the existing service. The service retains its normal access
controls and issues its own credentials as needed.

For a shared service behind an authorization gateway, check
`GET /v1/leases/{id}/dependencies/{name}` with the task's credential
on each new request. A grant requires the requesting owner, an unexpired
ready lease and explicit admission for the current binding. Missing or
withdrawn grants return HTTP 403. The gateway forwards requests only to
its configured service and discards the task credential before contacting
that service.

The [Ollama nginx example](dependency-access/ollama.nginx.conf.example)
requires the `auth_request` module and serves model requests over TLS.
A task supplies `Authorization: Bearer …` and `X-Lab-Lease-Id` to the
gateway. Keep the service's own listener protected separately. The
gateway checks new requests and does not interrupt an upstream request
already underway when the lease expires or its credential is revoked.
See the [nginx authorization module](https://nginx.org/en/docs/http/ngx_http_auth_request_module.html).

The [NativeLink nginx example](dependency-access/bazel-capabilities.nginx.conf.example)
checks a `build` lease grant before forwarding the read-only REAPI
`GetCapabilities` method across an authorized private transport. The route
reports the actual server's build capabilities. The
[execution example](dependency-access/bazel-execution.nginx.conf.example)
and its [request configuration](dependency-access/bazel-request.nginx.conf.example)
extend the scoped gateway to the allowed execution and cache methods.
Point the execution gateway at a separately enrolled upstream whose worker
limit and storage policy fit the job. Staging verified remote execution and
cache readback using the live NativeLink executable, one worker, and isolated
stores. The gateway strips the task credential before forwarding.
See the [nginx gRPC module](https://nginx.org/en/docs/http/ngx_http_grpc_module.html).

### Multiple Proxmox slots

The original slot remains `primary`. To add another, give it a unique
`additional_slots` key and its own `proxmox`, `capacity`, `guest_user` and
`guest_host_key` configuration. Use one prequalified slot per independent
Proxmox node and local storage pool. Give its mutation credential power and
guest-agent access to that single guest. Use a separate audit credential for
capacity, task history and the local storage pool.

Enroll each additional slot stopped, after the configured token has rolled it
back to its pinned clean snapshot. Keep the binding configured while a lease
or reservation is active. A slot name stays
bound to the enrolled hardware UUID, storage, credential principal and SSH
identity, including across controller restarts.

The same ledger owns leases and host capacity reservations for all slots.
Agents acquire by capability. The controller checks live capacity, selects a
matching free slot and persists its identity before starting it. Requests with
no eligible slot receive an immediate reason. Slot selection is available as
`slot_id` on an owned lease. `capabilities` lists each configured slot and
its observations, including unverified or reserved states. For explicit
operator reservations, use `reserve-capacity --slot SLOT`; requests without
`--slot` retain their original primary-host behavior.

A blocked slot continues to own its lease while an independent host can
admit work or finish cleanup.

### Host pools

A host pool admits several on-demand Debian leases on one Proxmox node at once,
each sized by the request and admitted against the host's live headroom. There
is no per-slot shape limit. Configure `host_pools.NAME` with `guest_ids`
(`first` and `last`, inclusive, exclusively assigned to the pool), `guest_user`,
`proxmox` (without `guest_id`), `capacity` and `dynamic`. The controller expands
the pool into one slot per guest ID, named `NAME-ID`, and tries the lowest free
ID. A pool-only allocator omits the top-level `proxmox` slot and sets
`controller_vm`.

- `dynamic` names the pool's clean template on the host's thin pool, sets
  `storage_type` to `lvmthin` or `zfspool` and omits `maximum`. Every lease of the pool
  shares its Proxmox `pool`; each owns only its guest ID.
- Pools on a node share the same storage, audit settings, protected IDs,
  leases and reservations. Guest and template ranges must be disjoint.
  The controller checks range overlap without enumerating IDs. Each slot
  still needs its own in-memory descriptor and witnessed binding.
- Each VM can use up to the node's hardware thread count. Other guests'
  vCPU counts do not consume an aggregate quota. CPU time is shared.
- Read guest usage before host memory. From available RAM subtract what
  each running VM can still claim up to the greater of its configured and
  leased sizes. Already resident pages count once. Bound this by total RAM
  less commitments. Running containers count at their use. A lease that can
  still start holds its RAM even before the guest appears. The explicit
  restart guarantee covers stopped, non-template `protected_guest_ids`.
  Ordinary idle guests have no such guarantee.
- `capacity.storage` names local LVM thin or ZFS storage. Use the smaller of
  Proxmox free data and the pinned helper's measurement. LVM must be writable
  with metadata above the [kernel low watermark](https://docs.kernel.org/admin-guide/device-mapper/thin-provisioning.html).
  An absent, inconsistent or failed observation closes admission.
- Deduct explicit storage reservations, disks still being placed and pending
  growth. Only a settled `scsi0` counts toward placement. A pending grow holds
  the difference until the guest confirms completion. Thin disks consume
  physical space as written. Admission does not guarantee that every guest
  can fill every virtual disk at once. Coordinate other writers separately.
- A request may consume the last measured unit. For example, 90 GiB free
  with a 10 GiB pending grow and a 5 GiB reservation leaves 75 GiB.
  Growth by 76 GiB fails before dispatch. `capabilities` reports the
  remaining shape rounded down to usable units. Held capacity displays
  gross physical free space. Neither view reserves the reported space.

Requests beyond hardware, available memory, available storage or enrolled
slots return `host_cpu`, `host_memory_headroom`, `host_storage_headroom` or
`pool_guest_ids_exhausted`. See the [upgrade and recovery notes](#physical-admission-upgrade-and-recovery).

On the host, install `export_pool_disk.pl` beside `lease-pool-ssh` and give one
system account an `authorized_keys` entry per key, restricted to the
controller's address with
`command="/opt/POOL/lease-pool-ssh FIRST LAST STORAGE"`. Permit sudo for
`export_pool_disk.pl inventory FIRST LAST STORAGE *`. The helper reports only the
named pool guest’s volumes or the pinned storage’s capacity. Set the pool's `inventory_command`
to the SSH command ending in `inventory`. The controller appends a guest ID
or `capacity`.
The helper's `read` mode, reached through `read-dynamic`, served the retired
capture worker and is no longer called.

Grant the mutation token the pool roles used for on-demand clones, with
`Datastore.AllocateSpace` on the thin pool and `VM.Clone` on the template. The
audit token needs `Sys.Audit` on the node, `VM.Audit` on `/vms` and
`Datastore.Audit` on the thin pool, so it can list every volume.

### On-demand Debian clones

A slot can materialize one disposable QEMU guest at a time from an enrolled
template. Keep its VM ID reserved for that scope. Use a dedicated Proxmox
pool, a distinct local directory storage and a clean, pinned Debian DHCP
template. The template should contain the task user, an SSH configuration
that uses the task key file, and QEMU Guest Agent. The qualified profile
uses the requested vCPU and memory values, with defaults for omitted fields.
The [provider memory schema](https://github.com/proxmox/qemu-server/blob/master/src/PVE/QemuServer/Memory.pm)
requires at least 16 MiB. That only establishes API validity. Boot and
readiness depend on the image and must be qualified at the requested size.
Disk capacity starts at the pinned boot volume size and rounds up to a whole GiB. The controller records a separate resize intent
when it needs to grow the boot volume.

An enrolled Debian dynamic recipe can also grow an active boot disk.
Install [the growth helper and its systemd timer](recipes/debian13-amd64)
on a disposable SCSI/ext4 image, verify the mounted root and guest-agent
file access, and set `dynamic.online_disk_growth` to true for that recipe.
The owner runs `lab-lease resize LEASE --disk-mib 9216` with an absolute
target; the controller rounds it up to a whole GiB. A held or overdue lease can
still grow. The controller checks the growth delta against live free space,
other pending writes and reservations, then journals the request before starting the Proxmox task.
Inspect the lease until it returns to ready with `allocated_disk_mib`.
Replaying the same target does not dispatch a second resize. The controller
requires the guest filesystem receipt before it reports completion or
proceeds with release. If the operation cannot be attributed or verified,
preserve the guest and inspect the recorded provider task.

Add a `dynamic` object to the slot. It declares the pool, template ID, name,
hardware UUID and boot volume, default CPU/RAM/disk and an
`inventory_command` for the exact enrolled storage scope. Enroll the mutation
token on the pool. The guest-specific ACL disappears when Proxmox deletes a
VM, so the pool grant must remain valid after release. Grant template clone,
pool allocation and configuration, scoped storage, and the existing bridge
separately. Use a distinct audit-only token for capacity.

Before a staging lifecycle test, verify the validity of both Proxmox tokens
and the restricted inventory grant for the entire acquire and release window. Confirm the audit token can read node, inventory and storage status,
and the provisioning token can read the enrolled template. An expired grant
needs renewal within the existing staging scope before admitting test work.

The restricted `export_dynamic_disk.pl` inventory invocation exposes only the
enrolled VM directory.
Keep this independent physical listing: a Proxmox API listing can omit files
when the caller lacks the volume permission.

The controller persists intent before submitting clone, start, stop and
delete. A missing acknowledgment is reconciled against uniquely matching
provider task history. Release is acknowledged after the provider reports
success and the guest, pool membership and physical volumes are absent.

A release asks Proxmox for a 20-second graceful shutdown that falls back to a
stop (`forceStop`), because the guest is discarded anyway. If a stop task still
fails, inspection reads the guest instead of holding the lease: a stopped guest
continues to removal, and a running one during release is stopped again. Only
a stop that keeps the disk is left for an operator, with the guest preserved.

### Apple worker enrollment

Run `lab-tart-worker` as the operator-managed Tart account on the Mac. Enroll a
single stopped template with its configuration digest, a dedicated private
worker state directory and an allowed
DHCP IPv4 scope. Connect the staging controller through a pinned SSH tunnel.
The worker HTTP listener binds to loopback. Supply a control credential.
Tasks never receive it and connect directly to the guest with their scoped
SSH key.

Run `lab-tart-worker CONFIG.json --preflight` to check the
existing template pin, control credential, idle slot and local headroom.
The command does not start a worker or boot a guest. Keep worker state and the
real configuration private. For routine simulator tests on an approved Mac,
use Xcode Simulator directly and shut down the task's simulator when finished.

In the controller's `additional_slots`, supply the local tunnel URL, the
worker identity, guest user and exact qualified shape under a `tart`
configuration. The worker records clone, start, stop and delete intents on
disk. Uncertain operations retain the slot. Before readiness, the clone
creates its own SSH host identity and installs the task public key. The
task's declared workspace is the project directory in its dedicated share.

Unversioned enrollment preserves the fixed worker protocol, including its
configured running limit, disk reserve, memory and storage floors, fixed
shape, reservation checks and `allow_running` semantics. Existing leases keep
their original binding and journal format.

For a separately qualified worker, set `capacity_version` to `2` both in
the worker configuration and the controller's `tart` object. This selects a
distinct binding and versioned operations. The protocol never falls back.
Keep the same worker identity and dedicated state across versions. Drain
leases, holds, reservations, tasks and workspaces before changing versions.
Stop the old worker and use a fresh slot ID for the new binding. A second
slot cannot share that worker identity or tunnel. Keep the historical binding.

Version 2 uses the pinned template's CPU and memory minima, physical threads,
the smaller of pressure-derived RAM and free plus file-backed pages, and
unprivileged workspace filesystem space. The worker sets CPU and memory on
the owned clone and verifies both before start. `disk_scope=workspace` denotes
the task share. The [macOS boot disk](https://tart.run/faq/#disk-resizing)
stays at its pinned size. Active leases exclude new reservations on this
exclusive worker until cleanup.

After a managed lease runs the Metal compute test from [Apple test workloads](apple-smoke/README.md),
record the qualification for that worker and pinned template. Set
`metal_qualified: true` in that slot's `tart` configuration to admit requests
with `{"os":"macos","gpu":"metal"}`. Recheck qualification when the recipe or
worker changes.

The trusted launcher runs `lab-prepare-task` with a private registry client
configuration, the registered controller ID, its CA, and a scoped issuer
credential. The task receives only a private access directory and passes
its `session.json` to `lab-lease --session`. It can query `capabilities`
and request `{"os":"macos","architecture":"arm64"}` through the usual
`acquire` command. Revoke the task
credential and clean up its local access files after the task's environment
has been released or explicitly handed over.

### Worker recipe maintenance

A dynamic Proxmox scope can include `qualification` with the SHA-256 of its
verified source image, `bootstrap_revision`, and `template_config_sha256`.
The operator verifies the source image and pins the resulting template config
with `DynamicScope.config_digest` at enrollment. The controller checks the
live template configuration, DHCP network profile, and permitted clone
storage. Before start it compares the clone's network profile while allowing
the provider-assigned MAC. Existing unversioned bindings retain their
configuration; changing an enrolled version requires a deliberate re-enrollment.

Run `lab-lease-maintenance OBSERVATION.json` with the current and desired recipes,
latest admitted lease owners, and observed spare capacity. It reports whether
the change entails a reboot, disk growth, or replacement and calculates
additional capacity while both generations exist. Use the reported blocker
before changing the worker. The command performs no provider writes.


### Physical admission upgrade and recovery

Follow the [platform release procedure](../deploy/README.md). Build the three
Linux binaries and dashboard together and the Apple worker from that same
commit. Preserve the exact old bundle, binaries, both helper files, image,
enrollment and private configuration. Keep an independently stored consistent
ledger snapshot and its matching witness as evidence. Keep credentials private.

1. Keep ingress fenced outside the platform throughout activation. The
   release script can restart the previous services automatically on a failed
   health check. It cannot restore host helpers. Clear queued background work
   as well as client requests. Reconcile outstanding imports, uploads, growth and
   provider tasks with the old controller. Its imports have no durable
   `image_import` record. Prove the remote helper has stopped before switching.
   Keep all active slots, reservations and held guests bound to the same IDs.
2. Stop the controller. Replace `lease-pool-ssh` and `export_pool_disk.pl`
   together under the existing restricted account. Verify `inventory capacity`
   and a scoped VMID read. Check that the controller, forced command,
   sudoers scope and host helper all support the same image protocol.
   Older helpers lack the versioned verbs. The new wrapper rejects
   unversioned fence and install commands and unexpected arguments.
   Do not admit work during a mixed-version interval.
3. Retain enrolled `dynamic.maximum` and `custom_images.max_disk_mib` fields
   exactly for binding identity and rollback. Linux ignores their limits
   and the historical `minimum_memory_mib`, `other_reserved_memory_mib`,
   `minimum_storage_mib`, `minimum_storage_percent` and `vcpu_commit_percent`
   policies. Keep the old image-store settings available for rollback.
4. Open the current ledger normally. Migration under its lock advances the
   witness, adds `lease.request_sized` with default zero and creates an empty
   `image_import(node,pool,sha256)` table. Prior rows keep the larger of
   defaults and requests. New rows carry one and use requested CPU/RAM.
   Check revision equality and unchanged controller generation, identities,
   lease ownership, deadlines, holds, image pins and pending operations.
5. Verify the image store can consume its measured space without exhausting
   the ledger and witness. Use an independently backed store and test the
   mount, ownership and byte accounting. On Linux, provision the private
   `images.directory` after mounting its filesystem. The controller requires
   the real absolute directory on a device distinct from the root filesystem
   and pins it through an open file descriptor under `/proc/self/fd`. If
   the mount changes, restore the expected filesystem and restart the
   controller before resuming imports. Verify the device identity and
   underlying pool capacity separately. Cancelled writes release partial
   files. Restart removes only owned registered partials and rehashes
   registered final blobs missing a witnessed record. Unmatched files stay
   untouched for reconciliation.
6. Each import holds its node in the ledger. A locked `custom-fence-v2 SHA256`
   invalidates older install tickets and checks one digest. `custom-page FIRST`
   bounds each inventory reply. The helper consumes one ticket per install,
   bounds decompression by scratch space and net pool capacity, and rechecks
   reservations before import. Verify template identity, boot volume, lock
   state and both clone grants before adoption. Keep incomplete templates
   held for investigation. Never remove a guest by ID alone.
   `custom-install-v2 SHA256 DISPLAY AVAILABLE_BYTES HELD_BYTES` receives
   the one-use ticket over standard input as a 36-byte lowercase UUID and
   LF followed immediately by the compressed bytes. The digest covers only
   the image. The fence reply and the root-only storage lock contain private
   ticket data. A new successful fence supersedes the previous ticket.
   Before starting a controller with custom pools, verify the exact helper
   pair and independently confirm that neither SSH nor sudo records these
   binary input or output streams. This deployment check includes startup
   reconciliation and reuse, both of which issue fences. Inventory and
   paging alone do not establish version compatibility. If policy requires
   stream recording, do not start this configuration. Preserve normal
   command auditing.
   Never forward a ticket via arguments, environment, shell tracing or
   diagnostic output. Check both ends using counts only. Test skew, stale
   and consumed tickets, short and malformed headers, and interruption
   before allowing uploads. Do not retry via an older protocol. The local
   deadline covers transfer, reply and normal waits after process launch.
   Cancellation signals the local groups and leaves a reaper for any child
   blocked in kernel I/O. Neither spawn time nor remote termination is
   bounded by that deadline. An interrupted helper may still own the lock
   and require reconciliation. Do not clear an ambiguous import by hand.
7. For rollback, keep admission fenced. Require no queued jobs and an empty
   `image_import` table. Check both active image pins and ready templates
   against each old `max_disk_mib`. Drain anything the old build cannot
   represent, including below-default CPU/RAM and version 2 Apple leases.
   Preserve holds until their owner resolves them. Even after automatic
   fallback, stop the services, restore the exact old helpers, configuration,
   worker and platform bundle and verify the complete pair. Start on the
   advanced ledger and witness. The old build ignores the extra table and
   column and writes zero by default. Never rewind either record or re-enroll
   to bypass a mismatch. Verify leases, holds, reservations, custom image
   access, renewal, cleanup and witness before admitting new work.
