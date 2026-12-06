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
independent ledger witness. Install the Linux allocator and storage workers
from the same release and put the portable lab-restore-workspace binary beside
lab-lease-exporter and lab-checkpoint-worker. On the Mac, install lab-tart-worker
under the enrolled Tart account. Keep the existing read-only capture and
storage roles. For a task that targets another platform, place that platform's
lab-restore-workspace at restore-helpers/RECIPE/lab-restore-workspace beside
lab-lease or provide its parent directory with --restore-helpers.
The helper needs no OpenSSL installation inside the guest. The Native lease
client bundles workflow builds Linux x86-64, macOS arm64, and Windows x86-64
clients, then packages native registry discovery and both guest restore helpers
beside each executable.
A Windows registry credential file must grant access only to its owner, SYSTEM,
and Administrators. Extract the matching bundle and keep its `restore-helpers/` directory beside
the client. Task commands require no Node or Python runtime.

During a staged switch, first verify the provider's pinned identities and
capacity reads. Stop the old controller and exporter timer at an idle point.
Preserve a consistent copy of the database and witness with the old service
definition, then start the candidate as the sole controller and resume the
exporter. For a binary rollback, keep the current database and witness together
and start the old controller against them after stopping the candidate. Reconcile
offline if their revision or the provider generation differs.

### Fixed Proxmox slot

The original slot uses one pre-provisioned Proxmox VM. The operator prepares
a verified Debian 13 guest and a stopped,
clean disk snapshot. The controller receives a TLS-verified Proxmox token
scoped to that guest for status, guest-agent audit and file writes, power and
snapshot rollback. This credential is confined to its enrolled guest.
Before starting the fixed slot the controller checks live Proxmox memory, guest
commitments, and storage. It preserves the configured host floors and protected
guests, including protected guests that are currently stopped. Prepare a non-admin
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
release an untouched lease through the normal exporter before enrolling
the recipe.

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
the hardware and guest mapping before admission and start. Enroll the
stopped-disk exporter through the usual fixed-slot process.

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
  `capacity.minimum_memory_mib`, `capacity.minimum_storage_mib`,
  `capacity.other_reserved_memory_mib`, and `capacity.protected_guest_ids`.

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
uses the smaller of physical available memory and total memory less running
and protected guest commitments. It then subtracts other reserved memory and
the slot's configured allocation. Storage must have room for the slot's
maximum virtual disk writes above the host floor. Missing protected guests,
invalid telemetry, or a failed read cause an immediate rejection. A rejected
request leaves no lease or start task. The ledger serializes only this pool's
requests. Keep out-of-band work coordinated and configure other reservations
explicitly until shared reservation discovery is implemented.

| Request | Body or result |
| --- | --- |
| POST /v1/leases | Task name, request key, recipe `debian13-amd64`, duration in seconds, and `ssh_public_key` (OpenSSH Ed25519 with no comment). Immediate capacity rejection, or a recorded lease ID. |
| GET /v1/leases/{id} | Inspect the journal and advance observed provider tasks. Ready leases include the guest's reported SSH endpoint after its key is installed. |
| POST /v1/leases/{id}/renew | Duration in seconds. Extends an active lease from now without shortening its existing deadline. |
| POST /v1/leases/{id}/release | Stops the owned slot, verifies its workspace checkpoint and restores its clean snapshot. Poll inspect until released. |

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
so a DHCP address change does not weaken the host identity check. Automated credential issuance, lifecycle registry projection, automatic discovery of
reservations outside this controller, and unattended checkpoint export remain open. Lost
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
task files. A registry reader token only authorizes discovery. Each shared
service's registry record specifies its own access procedure.

```sh
lab-lease --record <record-id> --registry-client <lab-registry-client> \
  --ca <ca.pem> --token-file <task-token> acquire --task <task> \
  --request-key <unique-key> --seconds 900 --ssh-public-key <key.pub>
```

Use the same options with `inspect <id>`, `renew <id> --seconds 900`, or
`release <id>` to preserve the workspace and return the slot. The client
returns JSON, with structured rejection details on stderr and exit status 2.
Capacity rejections require a new caller decision. The client never retries
mutations automatically.

A task with a supplied manifest uses `lab-lease --session SESSION capabilities`
and `lab-lease --session SESSION leases` to find suitable recipes and its own
recent environments. The same input works for acquisition, renewal and
checkpoint recovery. Both discovery responses include `checkpoint_limits` for
the protocol's compressed and expanded byte ceilings and maximum archive entry
count. An individual storage worker may enforce a lower configured limit.

Use `lab-lease --session SESSION contract` or the authenticated
`GET /v1/contract` to discover the core routes and versioned JSON schemas for
acquisition, renewal and release. Capability discovery reports the same API
version and the currently qualified recipes. Requests still need to fit the
live capacity and task's authorization.


## Reclamation

Leases are disposable staging guests: their work belongs in Git or the task's
own outputs, so the allocator never captures them. `release <id>` and expiry
after grace both stop the guest and remove it with no checkpoint: a dynamic or
Apple guest is deleted and a fixed slot rolls back to its clean snapshot. Older
clients may still send `--preserve-checkpoint` or `--discard-disposable-data`;
both mean the same release. A lease that was waiting for an export when this
policy shipped is removed the same way.

Set `reclamation.verifier_token_file` to a separate private bearer credential;
it enables automatic reclamation, which every new lease uses. The default
`reclamation.grace_seconds` is 7200, and a lease remains renewable during grace.

The owner can set `hold <id> --mode disk --reason <reason>` or explicitly
preserve the running guest with `--mode running`. A disk hold permits shutdown
and prevents reset even after backup. Use `hold <id> --mode clear` to remove
the hold.

The final-export routes below remain for leases recorded before this policy;
release no longer creates export work.

The separate verifier uses `GET /v1/final-export` to discover pending work and
`GET /v1/final-export/{id}` to inspect the exact lease, guest and challenge. It uses `POST` on that route with
the challenge and one of these outcomes.

- `failed` with a short reason. The disk stays reserved and the error is
  visible to the owner. After 24 hours the pending export requires owner
  review. The owner can use `retry-export <id>` after repairing the cause.
  Retry resets the failure window and rotates the verifier challenge. The storage tag stays fixed so the worker can recover an earlier successful write.
  After 24 hours the owner can also record `retain-failed-export <id>
  --reason <reason>`, or explicitly authorize discard with
  `discard-failed-export <id> --confirm-lease <id> --reason <reason>`.
  The controller journals the exact discard decision with its reset intent.
- `verified` with the full encrypted repository snapshot ID, expected
  `/lease-{id}.tar.gz` path, independently downloaded SHA-256, `storage_managed: true` and `restore_verified: true`. The
  controller checks the stopped guest and its observed start history, records
  the receipt, and completes rollback through the same durable task journal.
  Repeating the exact receipt is safe. Inspect returns the checkpoint path,
  snapshot and digest after release.

Use a dedicated slot under exclusive controller control. Proxmox task history
is a supplementary consistency check. It cannot fence host-root actions or
writes to a stopped guest disk. The pilot expects the verifier to download and
check the archive through a trusted storage integration before posting.
The 30-day retain-through timestamp records the policy. Notification delivery
and delegated reviewer identities remain open.


### Backup worker

Run `lab-lease-exporter CONFIG.json` once per scheduling tick.
Configure the private controller `endpoint`, `ca_file`, scoped
`verifier_token_file`, private `lock_file`, and the owned `guest_id`.
Supply `capture_command` and `restic_command` as argument arrays. The capture
command receives the guest and lease IDs. The operator-provided adapter must
independently verify the exact stopped guest and export only its declared
workspace and evidence. The backup adapter runs restic against the intended
encrypted repository without exposing repository secrets to task agents.
The worker applies configurable `max_archive_bytes` and `command_timeout`
limits, looks up existing snapshots by export challenge, downloads the archive
to compare SHA-256, and submits a receipt only after that succeeds. A failed
attempt leaves the disk reserved. Use one scheduler for this slot.

The staged worker can run under systemd. Provisioning a durable least-privilege
capture and backup transport for stable is still required. The qualification
uses operator-owned forwarding that never grants provider or backup credentials
to the worker. Deploying this worker alongside a storage service or allowing
task agents to retrieve artifacts independently requires a scoped adapter.


### Retention, recovery and delegated renewal

Owners can use `pin <id> --reason <reason>` and `unpin <id>` for a released
checkpoint created by the backup worker. For automatic expiry, enable
`purge_expired_checkpoints` in the controller's `reclamation` configuration
and the worker configuration. Use this only with a backup policy that protects
these snapshots from external pruning while the allocator retains them. The
worker checks the exact snapshot, lease path and tags before forgetting it.
It does not prune repository-wide data. Expiry stays outstanding until the
worker independently confirms the snapshot is absent. Metadata remains.

Set `recovery.endpoint` and `recovery.worker_token_file` in the controller.
Run `lab-checkpoint-worker` with the private TLS listener settings, controller HTTPS
endpoint and CA, the separate recovery worker token, and a read-only Restic
adapter. Recovery never receives the task's general credential. An owner can
run `recover <id> --output <archive.tar.gz>` after release. A short-lived
single-use ticket grants only the exact checkpoint. Both sides verify the
archive digest. The client saves it privately and refuses to overwrite
existing files. A valid recovery ticket defers expiry for a short window.

The owner can issue a task runner a renewal-only credential with
`delegate-renewal <id> --duration-seconds <window> --extension-seconds <step>
--write-token <private-file>`. A timer or job uses that token with
`delegated-renew <id>`. An authorized owner can rotate or revoke it.
The runner has no access to task inspection, SSH, artifacts or release.
It cannot extend a lease past the declared delegation window. Owner renewals
remain independent and may keep a lease active beyond that window.


### Incremental checkpoints

Set `recovery.accept_uploads` in the controller configuration and
`accept_uploads` in the recovery worker configuration to enable uploads.
Set the recovery worker's `restic_command` to the read role and
`upload_command` to the write role. Uploads use the writer to store and
verify the checkpoint. Each owner download uses the reader. For existing
single-adapter installations, omitting `upload_command` keeps the original
command for both operations. Leave uploads disabled for a read-only worker.

Have the task runner publish a consistent, immutable workspace archive at
its declared checkpoint interval. Submit it with
`checkpoint <id> --archive <archive.tar.gz> --request-key <checkpoint-key>`.
Use a new key for new bytes and the same key when retrying a transmission.
When the key is omitted, the client uses the digest. A periodic job can
submit the current completed archive without creating another snapshot
for unchanged bytes.
The controller issues a short-lived grant for the declared size and digest.
The worker reads the stored archive back before acknowledging the checkpoint.
A failed upload leaves the existing acknowledged versions available.

Inspect the lease for recent checkpoint IDs, request and verification times,
and errors. Use `recover <id> --checkpoint-id <version-id> --output <file>`
with an acknowledged version, including while a failed final export is held.
Use the same `--checkpoint-id` with `pin` or `unpin` for that version.
The same 30-day post-release retention policy applies to each version.
The calling task runner owns archive consistency and checkpoint cadence.
The pilot does not infer a consistent copy of files while they are changing.


### Shared capacity reservations

Configure `reservation_tokens` with a separate credential for each
orchestration principal. Use `reserve-capacity` with a request key,
purpose, memory in MiB, and storage in MiB. Use `list-reservations` and
`release-reservation <id>` with the same principal. A reservation
persists until that principal releases it. Task credentials cannot
modify reservations.

Both lease admission and reservations check live host capacity and the
same SQLite ledger. Requests that exceed protected headroom are rejected
immediately with a memory or storage reason. Multiple hosts and deployers
that act outside this allocator still need a shared admission authority.

### Restricting backup access

Run `lab-restic-scope` on the storage side with a private configuration
that sets `role` to `read`, `write`, or `expire` and binds the underlying
`restic_command` to a dedicated encrypted allocator repository. Use
separate credentials for the three command endpoints. Keep repository
secrets on the storage side. The writer can upload and verify checkpoints.
The reader can dump a verified allocator archive. The expiry credential
can remove an exact managed snapshot and check the repository index.
Set the exporter's optional `retention_command` to the expiry endpoint.
The standalone restic role uses a trusted deployment configuration.
Never allow a caller to supply that configuration or repository argument.

For an SSH adapter, bind each key to `lab-restic-scope <private-role-config>
--ssh-original-command` with OpenSSH's `restrict` and `command` key options.
Configure the role and repository on the storage side. Each forced command
parses arguments as data and refuses shell and out-of-role commands. Use
independent OS accounts for the deployed roles when their repository
credentials differ.


### Export-failure notifications

Configure a separate `reclamation.alert_token_file` on the controller and give
only that credential to a scheduled `lab-lease-alert CONFIG` worker. The worker
can read and acknowledge alerts. It has no lease, export or storage authority.
A failed final export and its alert are recorded together in the lease ledger.
Repeated failures of the same export attempt create one notification.

The worker configuration contains `endpoint`, `ca_file`, `alert_token_file`,
`lock_file` and either a `delivery_command` argument array or a
`delivery_by_owner` map from exact task principals to argument arrays.
An exact owner entry takes precedence over the default. An empty entry
disables delivery for that owner and leaves the alert pending. The recipient
reads one JSON object on standard input with the alert ID, owner, lease ID,
failure time and event kind. Use the alert ID as the delivery idempotency key and return success only
after accepting the alert durably. A failed command or interrupted acknowledgment
leaves the same event pending for retry. The delivery command receives no raw
export diagnostics. The allocator retains its normal failure and disk-hold
behavior while delivery is unavailable.

### Task credential issuance

Configure `task_issuer_tokens` with one secret file per trusted job launcher.
The launcher issues a scoped credential with `issue-task-credential
--task-ref <task-ref> --seconds <duration> --write-token <private-file>`.
Give the task only the issued credential, its own SSH key and the CA.
The launcher cannot acquire, inspect or operate task leases with its issuer
credential. Each launcher owns a separate task namespace.

Issue again for the same task reference to rotate access without changing
ownership or the existing lease. `revoke-task-credential --task-ref
<task-ref>` revokes controller access and delegated renewal for that task.
Guest SSH stays bound to the active lease until its separately verified
provider cleanup. Task credential expiry does not delete the guest.

### Cold capture for an ext4 Linux slot

Install `export_slot_disk.pl` on the Proxmox host as an operator-owned forced
command. Bind its five arguments to one VM ID, guest name, SMBIOS UUID, exact
LVM volume and maximum raw byte count. The source identity may call only
`read-slot`. It can read the entire stopped slot disk, so give this identity
only to the trusted capture worker. The provider holds the Proxmox config lock
until the compressed raw stream finishes or times out. It opens no guest
filesystem. Administrative storage writes outside Proxmox still require
operator coordination.

On the isolated worker, use `lab-cold-capture CONFIG GUEST LEASE` as the
exporter's capture command. Install Debian's `guestfish` and its QEMU
appliance there. Configure `source_command` as an argument array for the
pinned SSH command, `spool_dir` as a disposable private directory,
`disk_bytes` as the exact raw size, and `max_spool_bytes` as a bounded
temporary allocation. Set `guest_id`, the absolute `workspace` and optionally
`appliance_memory_mib`. Allow for transfer plus appliance boot in the export
timeout. Use a service-managed temporary directory that is cleaned on worker
termination. A stale or full spool must leave the lease held.

For a slot that accepts an arbitrary workload up to an enrolled disk size,
set the capture budget for the full disk. Provision the spool for the largest
simultaneous captures plus filesystem and working-space headroom. Check
available bytes from the capture worker before enabling a larger disk shape
or adding another export worker. Host storage free space and the worker's
mounted spool capacity are separate limits.

Captures run one at a time under the exporter's worker lock, so each capture
first removes disk images that an earlier, killed capture left in the spool.
The stopped-disk stream may take 180 seconds plus `seconds_per_gib` (default
20) per GiB of disk; the exporter's `capture_seconds_per_gib` extends its own
command timeout the same way. Give the exporter unit a start timeout longer
than the largest disk's capture. For host pools, put the spool on a
thin-provisioned volume mounted with `discard` and set `capture_capacity` so
admission checks it (see [Host pools](#host-pools)).

The reader checks stream completion and size before opening the explicit raw
image read-only in a network-disabled appliance. The supported recipe has one
x86-64 Linux root GPT partition with ext4. The reader checks the protected
lease identity written at admission before archiving the declared workspace.
A missing or mismatched identity, unsupported layout or unreadable workspace
fails the export and preserves the stopped slot. Leases predating the marker
need operator review. Lease owners should place their work and evidence in the
declared workspace. OS data elsewhere on the disk is outside the archive.

If an operator started the guest during an export failure, the original start
seal keeps the disk held. Reconcile only after confirming the exact disk and
its current stopped state, preserving a read-only workspace capture, and
checking that provider history contains exactly one additional successful start.
Stop the controller and exporter before running the offline operation.

```sh
lab-allocator CONFIG.json --reconcile-final-export RECONCILIATION.json
```

The private reconciliation file contains `lease_id`, `additional_start` (the
full Proxmox task UPID), `workspace_sha256` from the preserved capture, and a
short `reason`. The controller verifies the enrolled guest, generation, disk
and complete start history before sealing the updated history. The receipt is
durable, and repeating the same input returns that receipt. Restart the normal
controller and exporter so they can capture and verify a fresh checkpoint before
reclamation. Any later start invalidates the new seal. If storage already has
an unacknowledged archive for that lease, the exporter also checks that the
new capture matches it before proceeding.

### Operator lease review

Set the controller's optional `review_token_file` to a dedicated secret
readable by the controller and its authorized dashboard. Configure the
dashboard's private `lease-review.json` with the allocator HTTPS `endpoint`,
its `ca_file`, and a private `token_file`. The dashboard offers
the **Leases** tab at `/#leases` behind its usual operator login. Existing
`/leases` bookmarks open the same tab. Current shows leases through final export and reset.
Released leases are available under History. The reader can view ownership,
renewal deadlines, review holds, export failures, available checkpoint counts
and the latest checkpoint's verification and retention dates. Requests are
paged and made when the operator opens, refreshes or expands the history.
The review credential cannot issue leases, retrieve artifacts or change holds.

Set the dashboard's optional `inventory_machines` in `lease-review.json` to a
map from enrolled Proxmox node names to their registry machine IDs. The existing
review credential can read `GET /v1/lease-review?scope=inventory`, which projects
only the active dynamic clone identities. The dashboard matches each tuple
against a fresh authenticated host observation and displays a link to leases.
It requests the projection on guest identity or power-state changes and manual
reconciliation. Unchanged heartbeats use the cached comparison. If the
projection is unavailable, the dashboard surfaces the ownership check as
unverified. The read-only join has no authority over placement or cleanup.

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

### Matching replacement and workspace restore

Use `resume <predecessor> --task <task> --request-key <new-operation-key>
--seconds <duration> --identity <new-private-key>` with the owner's ordinary
credential. The task client requires the adjacent `lab-restore-workspace`
helper and a fresh Ed25519 identity. The controller reserves the selected recovery point until the replacement acknowledges the restore or releases the slot. An interrupted restore can resume using the same request key. The controller records the predecessor,
requirements and chosen acknowledged checkpoint on the replacement. The
default selects a retained final checkpoint, otherwise the newest available
incremental one. Use `--checkpoint-id` for a particular incremental version.

The client verifies the archive on download and again in the new guest before
installing it in the task's workspace. An existing nonempty workspace is
preserved. Repeating the same request reports the existing restore and leaves
any subsequent edits intact. The result identifies the captured scope and
timestamp. Files outside that scope and changes after an incremental
checkpoint are outside the recovery point.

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


### Recovery verification and retries

Before acknowledging an archive the worker extracts it into an empty private
directory using the same extractor and limits as the guest. Allow temporary
space for both a decompressed tar stream and its extracted files, up to 2 GiB
each. The limit covers headers and padding. The protocol accepts up to 20,000
entries and 512 MiB of compressed input. Provision temporary storage for those
files and the compressed copies held during transfer and verification. On Linux
the validator also has memory and CPU limits. An incompatible final checkpoint
leaves the original disk held.
The verifier must attest both managed storage and successful restore validation.

An owner retry keeps the original storage challenge. The worker looks up that
challenge and verifies any snapshot already written before creating another.
At retention expiry the worker also reconciles attempts without a receipt by
their exact challenge and archive path. Command failures report the stage, exit
status and a recognized diagnostic without publishing raw stderr.

### Multi-host placement preflight

`lab-placement INPUT` matches a Linux recipe against fresh, trusted observations
from eligible workers. Each observation supplies a registry machine ID, timestamp,
qualified recipe resources, measured memory and disk headroom, and the configured
post-start minimums. It prefers the smallest available worker that fits and reports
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
matching replacements require a newly qualified binding. The endpoint is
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
back to its pinned clean snapshot. Configure the export worker's `slots` map
with the same slot key, VM ID and a distinct, pinned capture command. Keep both
bindings configured while a lease or reservation is active. A slot name stays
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

The exporter uses the lease's recorded slot to select the capture command.
Only a verified retained checkpoint permits reset. A blocked slot continues to
own its lease while an independent host can admit work or finish cleanup.

### Host pools

A host pool admits several on-demand Debian leases on one Proxmox node at once,
each sized by the request and admitted against the host's live headroom. There
is no per-slot shape limit. Configure `host_pools.NAME` with `guest_ids`
(`first` and `last`, at most 64 IDs reserved for the pool), `guest_user`,
`proxmox` (without `guest_id`), `capacity` and `dynamic`. The controller expands
the pool into one slot per guest ID, named `NAME-ID`, and tries the lowest free
ID. A pool-only allocator omits the top-level `proxmox` slot and sets
`controller_vm`.

- `dynamic` names the pool's clean template on the host's thin pool, sets
  `storage_type` to `lvmthin` or `zfspool` and omits `maximum`. Every lease of the pool
  shares its Proxmox `pool`; each owns only its guest ID.
- `capacity.storage` is the thin pool (LVM thin or ZFS). Admission counts the larger of what the
  host reports and what the ledger has committed for every pool guest, so a
  lease that is still cloning, stopped or growing keeps its share. Memory is
  the smaller of available memory and total memory less committed guests,
  counting VMs at their maximum and running containers at their use.
  Storage is the smaller of the pool's free data and its size less every
  volume's provisioned size, so thin overcommit cannot exhaust the pool. A
  lease waiting for export or deletion keeps only its disk.
- `capacity.vcpu_commit_percent` (100–1600) bounds committed vCPUs as a
  percentage of the host's hardware threads. One lease cannot exceed the
  thread count.
- `capacity.capture_spool_volume` names a capture spool on the same thin pool.
  It holds one capture at a time, so admission counts it as the largest lease
  disk rather than its virtual size.
- The top-level `capture_capacity` (`proxmox` audit access, `storage`,
  `spool_volume`, `minimum_storage_mib` and optional local `spool_dir`) checks
  room to capture each new disk. Admission skips it when the pool's own
  measurement already holds the spool claim.

Refusals name the limit with numbers, for example `host_cpu`,
`host_cpu_headroom`, `host_memory_headroom`, `host_storage_headroom`,
`capture_capacity` or `pool_guest_ids_exhausted`. A configured `maximum` on a
single-guest scope returns `slot_shape_limit` before headroom is measured.

On the host, install `export_pool_disk.pl` beside `lease-pool-ssh` and give one
system account an `authorized_keys` entry per key, restricted to the
controller's address with
`command="/opt/POOL/lease-pool-ssh FIRST LAST STORAGE"`. Permit sudo for
`export_pool_disk.pl inventory FIRST LAST STORAGE *` and
`export_pool_disk.pl read FIRST LAST STORAGE *`. The helper lists only the
named pool guest's volumes from LVM and streams only a stopped pool guest's
exact boot volume under its Proxmox lock. Set the pool's `inventory_command`
to the SSH command ending in `inventory`; the controller appends the guest ID.
In the exporter, add `pools.NAME` with the same `guest_ids` and a
`capture_command` whose cold-capture configuration sets `guest_ids`,
`dynamic_source: true` and a `disk_bytes` and `max_spool_bytes` above the
largest disk the host can hold.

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
adjusts CPU, RAM and raw disk size within configured bounds. Disk capacity
rounds up to a whole GiB. The controller records a separate resize intent
when it needs to grow the boot volume.

An enrolled Debian dynamic recipe can also grow an active boot disk.
Install [the growth helper and its systemd timer](recipes/debian13-amd64)
on a disposable SCSI/ext4 image, verify the mounted root and guest-agent
file access, and set `dynamic.online_disk_growth` to true for that recipe.
The owner runs `lab-lease resize LEASE --disk-mib 9216` with an absolute
whole-GiB target. The controller checks the live storage floor and existing
reservations, then journals the request before starting the Proxmox task.
Inspect the lease until it returns to ready with `allocated_disk_mib`.
Replaying the same target does not dispatch a second resize. The controller
requires the guest filesystem receipt before it reports completion or
proceeds with release. If the operation cannot be attributed or verified,
preserve the guest and inspect the recorded provider task. The verified
size also governs stopped-disk export and matching replacement admission.

Add a `dynamic` object to the slot. It declares the pool, template ID, name,
hardware UUID and boot volume, default and maximum CPU/RAM/disk, and an
`inventory_command` for the exact enrolled storage scope. Enroll the mutation
token on the pool. The guest-specific ACL disappears when Proxmox deletes a
VM, so the pool grant must remain valid after release. Grant template clone,
pool allocation and configuration, scoped storage, and the existing bridge
separately. Use a distinct audit-only token for capacity.

Before a staging lifecycle test, verify the validity of both Proxmox tokens
and the restricted capture grant for the entire acquire, export and release
window. Confirm the audit token can read node, inventory and storage status,
and the provisioning token can read the enrolled template. An expired grant
needs renewal within the existing staging scope before admitting test work.

Configure the exporter slot with `dynamic_capture: true`. Its restricted
`export_dynamic_disk.pl` command checks the lease-derived name, hardware UUID,
generation, pinned raw file, expected allocation size and stopped state
under the Proxmox lock.
The helper's inventory invocation exposes only the enrolled VM directory.
Keep this independent physical listing: a Proxmox API listing can omit files
when the caller lacks the volume permission.

The controller persists intent before submitting clone, start, stop and
delete. A missing acknowledgment is reconciled against uniquely matching
provider task history. A verified checkpoint must precede ordinary
deletion. Release is acknowledged after the provider reports success and
the guest, pool membership and physical volumes are absent. The owner can
reuse the retained checkpoint to create a matching replacement.

### Apple worker enrollment

Run `lab-tart-worker` as the operator-managed Tart account on the Mac. Enroll a
single stopped template with its configuration digest, a dedicated private
worker state directory, measured memory and storage floors, and an allowed
DHCP IPv4 scope. Connect the staging controller through a pinned SSH tunnel.
The worker HTTP listener binds to loopback. Supply different control and
capture credentials. Tasks receive neither credential and connect directly to
the guest with their scoped SSH key.

Run `lab-tart-worker CONFIG.json --preflight` to check the
existing template pin, credential separation, idle slot and local headroom.
The command does not start a worker or boot a guest. Keep worker state and the
real configuration private. For routine simulator tests on an approved Mac,
use Xcode Simulator directly and shut down the task's simulator when finished.

In the controller's `additional_slots`, supply the local tunnel URL, the
worker identity, guest user and exact qualified shape under a `tart`
configuration. The worker records clone, start, stop and delete intents on
disk. Uncertain operations retain the slot. Before readiness, the clone
creates its own SSH host identity and installs the task public key. The
task's declared workspace is the project directory in its dedicated share.

After a managed lease runs the Metal compute test from [Apple test workloads](apple-smoke/README.md),
record the qualification for that worker and pinned template. Set
`metal_qualified: true` in that slot's `tart` configuration to admit requests
with `{"os":"macos","gpu":"metal"}`. Recheck qualification when the recipe or
worker changes.

Enroll the matching export slot with `workspace_capture: true` and call
`lab-tart-capture` with the private capture configuration. Capture reads the
exact stopped workspace. The normal exporter validates the archive and
checks an encrypted readback before the controller permits deletion.

The trusted launcher runs `lab-prepare-task` with a private registry client
configuration, the registered controller ID, its CA, and a scoped issuer
credential. The task receives only a private access directory and passes
its `session.json` to `lab-lease --session`. It can query `capabilities`
and request `{"os":"macos","architecture":"arm64"}` through the usual
`acquire` command. A replacement uses a fresh SSH key. Revoke the task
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
