# Pool images for every test VM

Status: active, planned 2026-12-12, reworked 2026-12-13. The candidate,
platform release `b1babbda`, passed disposable staging and the upgrade check
on a copy of the production ledger. Production is unchanged.

## Decision

Every test VM lives in an allocator pool. The owner decided on 2026-12-12
that hand-made test guests outside the pools must move into them, including
desktop-integration guests that need an operating system other than Debian.

On 2026-12-13 the owner decided that the platform offers exactly two kinds of
image:

- **The Debian lease image**, which the platform maintains. Each Debian pool
  keeps its one pinned template, as now.
- **Custom images**, which their owners supply. An owner builds an image,
  registers it with a pinned SHA-256 and retires it when it is done. The
  platform keeps no other per-operating-system recipes.

Pools on one Proxmox node share one capacity budget: admission counts every
lease, reservation and pool guest of that node, whichever pool it belongs to.
Protected guests, floors and guest ranges keep their meaning.

## Why

- Owners know what their guests need. A platform recipe per operating system
  would make the platform maintain desktops it does not use.
- A pinned digest keeps an owner's image reproducible and tamper-evident
  without the platform judging its contents. The allocator verifies only the
  SHA-256; signature and provenance details are the owner's attestation,
  stored and shown with the image.
- One template per digest keeps each template immutable. A lease's recorded
  identity then names exactly what it cloned, and the template is reused
  while the digest is unchanged.
- Sharing capacity by node, not by pool, keeps two pools on one host from
  each admitting against the same headroom.

## Design

1. A host pool serves either the Debian image (`recipe` absent or
   `debian13-amd64`) or custom images (`dynamic.custom_images` with
   `templates` and `max_disk_mib`). A custom-image pool has no fixed
   template. The top `templates` IDs of its guest range hold image
   templates; the rest are lease slots. A request names `recipe` (Debian or
   Apple) or `image`, never both. Any other recipe is refused as
   `unsupported_recipe`.
2. Pools whose `proxmox.node` matches share capacity. Their `capacity`
   settings must be identical, and their guest ID ranges and templates must
   not overlap. Each lease's commitment uses its own pool's default shape,
   or its image's disk size. Every pool host keeps a 20 GiB storage reserve
   (`capacity.minimum_storage_mib` 20480), the same on both pool hosts. The
   owner lowered the replacement pool host's reserve from 50 GiB on
   2026-12-12. Admission already counts every guest at its full disk size,
   so the larger reserve protected nothing and only refused leases.
3. The pool helper builds custom templates through its pinned forced
   command, so pool API tokens gain no privilege. It builds only in the
   pinned template range and grants only the pinned clone tokens, whose role
   must hold exactly `VM.Audit` and `VM.Clone`. Templates stay outside the
   Proxmox pool, so the pool's target role never reaches them.

### Custom images

- **Register.** `POST /v1/images` (`lab-lease image register`) takes a name,
  the SHA-256 of the compressed file and the image's readiness (`ssh` or
  `console`). It also accepts an optional display (`serial0`, `std` or
  `virtio`), an optional `https` URL and an optional provenance object of up
  to 2 KiB. Without a URL the owner uploads the file with
  `PUT /v1/images/{name}/content` (`lab-lease image upload`). With one, the
  allocator fetches it, trusting the system roots and an optional configured
  CA. Either way the file streams to the controller's image store while it
  is hashed. Inspecting an image that awaits its upload reports how many
  bytes the owner may still send, and the CLI checks that first. A file over
  the owner's remaining quota is cut off, and a digest mismatch is refused
  and nothing is kept.
- **Build.** A background worker builds the template for each stored digest
  in every custom-image pool, one job at a time and outside the controller
  lock. The worker records each step in the ledger before and after the job.
  The helper rechecks the SHA-256 and decompresses with a file-size limit of
  the pool's `max_disk_mib`. It then builds `lease-image-<first 12 hex>` in
  the lowest free template ID with a new hardware UUID and the marker
  `sha256=…`. When every pool holds the template, the image is `ready`. An
  existing template for that digest is reused without sending the file
  again. Every ten minutes the worker also compares each pool's templates
  with the ledger. It removes a template the ledger never recorded, such as
  one whose build reply was lost, unless an active image or unreleased lease
  needs its digest.
- **Lease.** `acquire` takes `image` as a registered name or
  `sha256:<digest>`. The lease records the template it was placed on. Every
  provider step, including clone, identity checks and deletion, checks that
  template's ID, name, UUID, volume, disk size and marker.
- **Who may use an image.** Only the task principal that registered it.
  Another principal gets `unknown_image`, the same answer as for a name that
  does not exist, so names do not leak. Two owners who register the same
  digest share its template and stored file.
- **Quotas.** The controller's `images` settings bound one file
  (`max_image_bytes`), one owner's stored bytes (`max_owner_bytes`), one
  owner's active images (`max_owner_images`) and the whole store
  (`max_store_bytes`). Each pool's `templates` count bounds the active digests
  across all owners, and `max_disk_mib` bounds each template's disk. A
  registration or upload over any bound is refused with the numbers. A
  shared digest counts against each owner who names it. Templates occupy
  host storage that admission sees as used, and the 20 GiB reserve still
  applies to leases.
- **Retire.** `POST /v1/images/{name}/retire` (`lab-lease image retire`)
  stops new leases of the image at once; they get `unknown_image`. Leases
  already running keep their guests until release. Garbage collection
  removes a digest's templates and stored file once no active name holds it
  and no unreleased lease uses it. The helper refuses to remove a template
  while any pool clone is in flight. A failed image keeps its error for the
  owner and counts against no quota; registering the name again replaces it.

### Image contract

An image registered with readiness `ssh` must:

- boot with SeaBIOS from a raw disk compressed with zstd, the SHA-256 being
  over the compressed bytes;
- run cloud-init with the NoCloud seed Proxmox attaches as `ide2`;
- run the QEMU guest agent, allowing file read and write;
- have the user `lease-task`, with sshd reading that user's keys from
  `/etc/ssh/lease_authorized_keys`. The allocator writes that file through
  the guest agent and reads `/etc/ssh/ssh_host_ed25519_key.pub` to pin the
  host key;
- admit inbound SSH on port 22.

A lease of such an image is ready when SSH with the task key works, as for
Debian. Any other image registers with readiness `console`. It can be leased
only with `"console": true`; it is ready once its guest runs, has no SSH
section, and its owner drives it with the console token.

The CachyOS desktop build is kept only as an
[example](../../allocator/examples/cachyos-desktop-custom-image/README.md) of
a compliant custom image, for Mac Mode to own.

### Own-VM console

The owner decided on 2026-12-12 that a lease may carry a console on its own
guest. A request asks for it with the requirement `"console": true`, and only
pools configured with `dynamic.console` offer it.

- **Grant.** When the lease becomes ready, the controller records the grant
  before any provider work. The pool's host helper then creates the Proxmox
  user `leaseconsole-LEASE@pve` with one ACL on `/vms/VMID`. The ACL's role
  has exactly `VM.Console` (VNC screen, keyboard and pointer, and `sendkey`),
  `VM.PowerMgmt` (reset, stop, start) and `VM.Config.CDROM`. The helper
  refuses a guest outside its pinned range or one not named for the lease.
  It also refuses if the role's privileges differ from that set.
- **Allowed ISOs.** A pool may name an ISO-only storage. Proxmox requires
  `Datastore.Audit` on an ISO's storage to attach it, so the grant adds that
  one privilege on that one storage. The allowed ISO set is the storage's
  content. A CD-ROM from that storage does not count as a foreign volume
  when the allocator checks the guest's identity before deletion.
- **Token.** `POST /v1/leases/{id}/console` (`lab-lease console`) is
  answered only to the lease's owner, over the task credential. It replaces
  the user's `console` token. The token has no privilege separation, so it
  has exactly the user's rights. Its expiry is the lease deadline plus the
  reclamation grace period. The reply carries the token ID and secret, the
  API endpoint, the node, the VM ID, the cluster CA and the ISO storage. The
  allocator stores no token secret: asking again rotates it, and after a
  renewal the owner asks again.
- **Revoke.** Release, expiry and any removal record the revocation before
  the guest is stopped, then delete the user. Deleting the user also deletes
  its tokens and ACLs. A lease cannot reach `released` while its console user
  remains, so a failed acquire that is later removed is revoked too.
- **Scope.** The host helper does the user and ACL work through its pinned
  forced command, so pool API tokens gain no privilege. The console role
  carries no `VM.Monitor` (the QEMU monitor is root-only in PVE 9.3), no
  `VM.Audit`, and no rights on other guests, the pool, the node or any lease
  storage. Without `VM.Config.Cloudinit`, Proxmox refuses any change to the
  cloud-init drive `ide2`, so a console cannot disturb the volume the
  deletion check expects.

## Open work

- [ ] The owner reviews the staged candidate, release `b1babbda`, before
  promotion.
- [ ] Roll out to production with the [runbook](#production-rollout) and
  run its verification.
- [ ] Move the hand-made test guests into pools; see
  [Migration of existing test guests](#migration-of-existing-test-guests).

## Readiness evidence

Unit tests cover:

- recipe and image parsing, registration and quotas;
- the console-only rule, template pins and range, and the garbage-collection
  plan;
- bounded hashing, node-shared capacity grouping and per-pool commitments;
- the console requirement, its state machine, helper commands and the ISO
  CD-ROM rule.

On 2026-12-13 the branch was rebased onto `main`. On Linux, every suite
passed: registry, dashboard, allocator and backup, plus the frontend's
typecheck, tests and build.

**Upgrade on a copy of the production ledger.** A consistent read-only copy
of the production ledger and its witness was restored on a disposable lease
VM. The production release's binary and the candidate each ran against
their own copy. The production write tokens kept their token IDs but got
random secrets there, so the slot identities matched while every provider
write was refused. Pool SSH used a key the hosts do not accept, and every
client, issuer, review and Apple worker credential was new. Only the
controller-generation check used a real credential: a new read-only token
on the controller VM alone, removed at teardown. The pool hosts logged only
unauthenticated requests from the copy.

Against copies of the same ledger, the baseline and the candidate answered
the same. This covered:

- capabilities, lease review and the recovery listing;
- task-credential issue for four owners;
- list, inspect, renew and release of each owner's leases, including the
  four live ones, and cross-owner refusal.

After the two new lease fields were removed and timestamps normalized, the
recorded responses matched exactly. The lease rows changed in the same way
under both. The candidate added the image tables and lease columns on its
first start. Two restarts left the schema byte-identical, and the previous
release then opened the migrated ledger and answered the same. A stale
witness, a missing witness and a foreign controller generation were refused
with `ledger_reconciliation_required` by both releases. A changed template
identity was refused at startup.

**Combined release.** Release `b1babbda` was built from the rebased commit
and passed `verify` and the packaging test. It was activated on a disposable
lease VM with the bundled units and an authenticated health check. The
registry held 84 copies of production records under staging credentials.
The dashboard read that registry and the staged allocator's lease review,
which ran a Debian pool and a custom-image pool on the replacement pool host.

- A Debian lease and a custom-image lease answered SSH with pinned host
  keys, reporting Debian 13 and CachyOS.
- A custom-image lease with a console got its grant, a working token and
  revocation at release; the old token then got 401.
- Activating the previous release with the previous configuration served a
  Debian lease through acquire, renew and release. Activating the candidate
  again found its images intact, and the ledger passed its integrity check.

In headless Chromium, the Leases tab of the staged dashboard showed two
current leases, then the console lease alone, then none, with each release
in history. The tab shows task, owner, phase and deadline. It does not label
a lease's image or console.

**Console cannot touch the cloud-init drive.** With a console token,
changing, replacing or deleting `ide2` got 403: Proxmox requires
`VM.Config.Cloudinit` for the cloud-init drive, which the console role lacks
and the helper refuses to grant. The same token attached and detached an
allowed ISO on `ide0`. The pre-deletion identity check therefore still finds
the cloud-init volume where it expects it. No code change was needed.

Earlier staging, before the rebase, showed the rest. The CachyOS example
registered, uploaded and built its template. Its leases passed SSH and the
console acceptance: screenshot, keys, ISO swap, reset, refusals and
revocation. Digest mismatches, quotas and owner-only use refused as designed,
and retirement and collection removed templates and files. That staging also
found a helper fault: `qm disk import` progress corrupted the helper's
reply. The helper now keeps child output off its reply, and the reconcile
pass removes a template nothing recorded. CachyOS ships `ufw` denying inbound
traffic, which is why the image contract requires inbound SSH.

Two caveats for owners. A hard reset loses guest writes that were not yet
flushed to disk. An IDE CD-ROM attached while the guest runs takes effect at
the next stop and start, not at a reset.

**Ownership matching.** At the owner's choice, the metrics CA key was
restored from the Drive registry backup onto the staging VM only. It issued
a staging dashboard client certificate valid for less than a day, ending
before the staging lease, and the key copy was then deleted. The staged
dashboard streamed guest reports from five of its six configured hosts,
including the pool host.

In Chromium, the Discrepancies view did not flag a running custom-image
lease or a running console lease, and the total stayed at 21. The
reconciliation matched each guest to its lease. The staging controller's
own guest, a lease the staged allocator does not know, stayed flagged as an
unregistered guest. After each release, the guest left the report with no
new finding. The staged lease review needs the production
`inventory_machines` mapping from node to machine record; without it, a
lease guest is reported as unregistered.

**Apple worker.** `lab-tart-worker --preflight`, built from the candidate
commit, ran read-only against the live worker configuration. It reported
the slot idle, the template verified, and memory and storage above their
floors. The Tart worker source is unchanged since the production release.

### Staging limits

- The Leases tab could label custom-image and console leases. That is a
  small follow-up, not a rollout blocker.
- The only Drive copy of the metrics CA key found is in the oldest retained
  registry snapshot. The registry records name a newer snapshot that
  retention has already pruned. Preserve the key independently before that
  snapshot ages out too.

## Production rollout

Concrete IDs, names and paths for this rollout are in the allocator's
registry record. Every step below is reversible until the custom-image pool
takes its first lease.

### 1. Preconditions and backups

1. Confirm the owner approved release `b1babbda` and that the controller
   runs the previous release `4c6b4959`.
2. Run the registry backup plan and confirm the new snapshot holds the
   ledger, its matched witness and the allocator configuration. Keep the
   previous release directory on the controller.
3. On each pool host, copy the helper files, the pool account's
   `authorized_keys` and its sudoers file to dated root-only backups. Put
   copies in the host's configuration backup on Drive.
4. Check capacity: a custom image's template takes up to `max_disk_mib` on
   the pool host's thin pool, which admission counts as used.

### 2. Pool hosts

On both pool hosts, install the new `lease-pool-ssh` and
`export_pool_disk.pl` from the release commit. The existing pins keep their
meaning. Before going on, check each existing pool's inventory through its
forced command as the pool account.

On the host that gets the custom-image pool:

1. Create the custom pool's Proxmox pool, a write user with a token, and its
   roles and ACLs as for a Debian pool, but with no template ACL. The pool's
   capacity reader is the host's existing meter token.
2. Create the clone role with exactly `VM.Audit` and `VM.Clone`, the console
   role `PREFIXConsole` with exactly `VM.Config.CDROM`, `VM.Console` and
   `VM.PowerMgmt`, and `PREFIXIsoReader` with `Datastore.Audit`.
3. Create an ISO-only directory storage for console ISOs.
4. Add one `authorized_keys` line for a new controller key, limited to the
   controller's address:

   ```text
   from="CONTROLLER",restrict,command="/opt/POOL/lease-pool-ssh FIRST LAST STORAGE templates=A-B max_disk=GIB bridge=BRIDGE clone=USER@pve:CLONEROLE,USER@pve!TOKEN:CLONEROLE console=PREFIX isos=ISOSTORAGE" KEY
   ```

5. Add the matching sudoers entries. Escape `,` and `:` in the clone grants
   (`\,` and `\:`), then run `visudo -c`:

   ```text
   ACCOUNT ALL=(root) NOPASSWD: /opt/POOL/export_pool_disk.pl inventory FIRST LAST STORAGE *, /opt/POOL/export_pool_disk.pl custom FIRST LAST STORAGE A-B GIB BRIDGE GRANTS *, /opt/POOL/export_pool_disk.pl console FIRST LAST STORAGE PREFIX ISOSTORAGE *
   ```

6. As the pool account, check that `custom-list` returns an empty list and
   that `inventory` refuses an ID outside the range.

Debian pools get no console line unless the owner asks for one.

### 3. Controller

1. Create the image store on the controller's large data disk, outside the
   backup set, owned by the allocator account. Add it to the allocator
   unit's `ReadWritePaths` drop-in and run `systemctl daemon-reload`.
2. Install the custom pool's write token and SSH key beside the existing
   credentials, mode 0600, owned by the allocator account.
3. Install the release directory under `/opt/lab-platform-releases`, link
   `dashboard/private`, and run `platform-release.sh verify`.
4. Activate `b1babbda` with the site health check, **keeping the current
   configuration**. The schema migrates on first start.
5. Check the live leases: each owner's leases list, inspect and renew as
   before. Check that the dashboard's Leases tab and its Discrepancies show
   no new findings.
6. Then add the configuration and restart `lab-allocator`:
   - a host pool with `dynamic.custom_images`
     (`{"templates": N, "max_disk_mib": M}`), no template fields, the host's
     shared `capacity` settings copied exactly, its own `pool`, write token
     and `inventory_command`, and `dynamic.console`
     (`{"iso_storage": "ISOSTORAGE"}`);
   - a top-level `images` object with `directory`, `max_image_bytes`,
     `max_owner_bytes`, `max_owner_images`, `max_store_bytes` and, only if a
     private CA serves image URLs, `fetch_ca_file`.

### 4. Verification

Use a task principal created for the check and revoke it afterwards.

1. **Debian.** On each Debian pool: acquire, SSH with the pinned host key,
   renew, release. The guest, its volumes and its pool membership are gone.
2. **Custom image.** Register the Debian lease image as a custom image and
   upload it. It must become `ready`, with a template in the template range.
   Lease it, SSH in, release it, retire it, and check that collection
   removed its template and stored file. Another principal must get
   `unknown_image`.
3. **Console.** Lease a custom image with `--console`. Take a VNC
   screenshot, attach and detach an allowed ISO, and reset. Confirm that
   `ide2` changes get 403, and that another guest's console gets 403.
   Release, then confirm the old token gets 401 and no console user
   remains.
4. **Dashboard.** During steps 2 and 3, the Leases tab lists each lease, and
   Discrepancies matches its guest to the lease. Both clear after release.
5. **Apple worker.** Run the same-commit `--preflight` on the Mac again
   just before activation.
6. Record the release ID, the backup snapshot, the checks and the new
   pool's pins in the allocator's registry record.

### Rollback

- **Before the custom pool is added (step 3.4–3.5).** A failed health check
  restores the previous release automatically. Otherwise run
  `platform-release.sh activate 4c6b4959… HEALTH_CHECK` from the previous
  release. The previous release opens the migrated ledger unchanged and
  ignores the new tables and columns.
- **After the custom pool is added.** Stop new custom leases by retiring
  every image, then release or let expire every custom-image lease. Restore
  the backed-up configuration and activate `4c6b4959`. Remove the custom
  pool's `authorized_keys` and sudoers lines. Remove its templates with
  `custom-remove`, or keep them for a later upgrade. The image store can stay
  on the data disk. Owners keep their image sources.
- **Ledger.** Never restore an older ledger copy over a newer witness. If
  the ledger or witness is damaged, recover the matched pair from the backup
  snapshot of step 1.2 under the
  [allocator's witness rules](../../allocator/README.md#fixed-proxmox-slot).

## Migration of existing test guests

After promotion, each owner moves its work to a lease and its hand-made
guest is deleted. Retired test guests keep no disk image; evidence files
are saved first.

| Guests | Owner | Path |
| --- | --- | --- |
| Three Mac Mode desktop-integration guests on the replacement pool host | Mac Mode | Its own CachyOS custom image, leased with a console |
| One Mac Mode Plasma guest on the production host | Mac Mode | Same; the production host runs no test VMs |
| Three expired hand-made guests on the retained pool host (Instax staging, a UX prototype, a site-finishing candidate) | Their task threads | Debian lease, or delete if the work is finished |

## Carried from archived plan 0009

From [production platform verification](archive/0009-production-platform-verification.md):

- [ ] Move the replacement Linux pool to dedicated NVMe storage when installed.
  Recheck capacity admission, guest protection and the lease lifecycle there.

## Out of scope

- Physical device passthrough, GPUs and multi-seat hardware.
- Windows guests.
