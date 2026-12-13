# Pool images for every test VM

Status: active, planned 2026-12-12, reworked 2026-12-13. Development and
disposable staging only; production is unchanged.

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
  storage.

## Qualification and acceptance

- [x] Unit tests cover recipe and image parsing, registration, quotas, the
  console-only rule, template pins and range, the garbage-collection plan,
  bounded hashing, node-shared capacity grouping and per-pool commitments.
- [x] Unit tests cover the console requirement, the console state machine,
  helper command construction and the ISO CD-ROM rule.
- [x] A CachyOS lease acquired with a console returned a working token on
  the earlier recipe candidate; see the console evidence below. The console
  feature is unchanged since.
- [x] In disposable staging against the real lab, with a candidate in its own
  lease using dedicated least-privilege credentials and with a Debian pool
  and a custom-image pool on one host:
  - [x] The CachyOS example image registers and uploads as a custom image,
    and its template is built in the template range.
  - [x] A lease of it with SSH readiness accepts the task key. A lease with
    `--console` passes the console acceptance again: screenshot, keys, ISO
    swap, reset, refusals and revocation at release.
  - [x] A digest mismatch is refused and nothing is stored. Another principal
    cannot see or lease the image. A quota refusal reports its numbers.
  - [x] Retiring an image refuses new leases, and garbage collection removes
    its template and file once no lease uses it.
  - [x] A Debian lease works unchanged.
- [ ] The owner reviews the staged candidate before promotion.

Custom-image staging evidence, 2026-12-13. The candidate ran with a Debian
pool and a custom-image pool sharing the replacement pool host. The custom
pool had two lease slots and two template IDs, a 40 GiB image disk limit, and
store quotas of 6 GiB per file, 7 GiB and two images per owner and 8 GiB in
all. A second task principal was configured to test owner-only use.

- **Register and build.** The CachyOS example image was registered with its
  pinned SHA-256 and attested ISO provenance. Its 5.46 GB file uploaded and
  verified in 16 s, and its template was ready about 70 s later.
- **SSH readiness.** A lease was ready in 172 s. Over SSH with the task key
  it reported `ID=cachyos`, an active guest agent and sshd, and
  `graphical.target`. It released in 7 s.
- **Console.** A lease with `--console` was ready in 178 s and passed the
  console acceptance again: screenshot, `sendkey` and typing, the allowed
  ISO attached while another storage's was refused, and reset. VNC on the
  image template, on a protected guest and every out-of-scope endpoint got
  403. The token's effective rights were exactly the three console
  privileges and ISO read access. Release took 9 s and left no user, ACL
  or token secret; the old token got 401.
- **Console-only images.** The same digest registered under a second name
  with readiness `console` reused the template without a rebuild. It was
  refused without `--console`. With one it was ready in 43 s, with no SSH
  section.
- **URL registration.** An image registered by `https` URL was fetched with
  the configured CA, verified and built in 21 s, then leased by digest with
  SSH in 44 s.
- **Refusals.** An upload announcing 9 GB was refused with the bytes left.
  A mismatched upload and a mismatched download were refused, and nothing
  was stored. A third image was refused by the owner's count. A third digest
  was refused because both template IDs were in use. The other principal
  got `unknown_image` for inspecting, leasing by name or digest and
  retiring, and `unknown_lease` for the owner's lease.
- **Retirement and collection.** Retiring an image refused new leases at
  once while a running lease kept its guest and the template. After that
  lease was released, collection removed the template, its volumes and
  grants and the stored file. Retiring the second name of a shared digest
  kept the template the first name still needed.
- **Debian.** A Debian lease was ready in 45 s, accepted SSH, renewed and
  released in 7 s.

The first build exposed a fault. `qm disk import` writes progress to
standard output, which corrupted the helper's reply, so the ledger never
recorded a template that had been built. The helper now keeps child output
off its reply. The unrecorded template was removed with the helper, and the
reconcile pass now removes any such template that nothing needs.

Console staging evidence, 2026-12-12. A CachyOS lease acquired with
`--console` was ready in 174 s with the grant recorded. Proxmox showed one
user with two ACLs, neither propagating: the console role on the lease's
guest and ISO read access on the ISO storage. `lab-lease console` returned a
token without privilege separation that expires at the deadline plus grace.

From the lease shell, the token:
- opened a VNC console through `vncproxy` and `vncwebsocket` and captured
  the Plasma lock screen;
- switched to a text console with `sendkey` and typed the login name over
  VNC;
- attached an ISO from the allowed storage, which the guest saw after a
  token-driven stop and start, while an ISO from another storage was refused;
- reset the guest.

Every other request got 403: VNC on another guest and on a protected guest,
a protected guest's configuration, its own guest's configuration, the QEMU
monitor, node status and the lease storage. Proxmox reported the token's
effective rights as exactly the three console privileges on its own guest
and `Datastore.Audit` on the ISO storage, with none at the root, the node,
the lease storage, access control or pools.

Asking for a token again replaced the previous one, which then got 401.
Release with the ISO still attached finished in 13 s. It deleted the guest,
the user, its ACLs and its token. The first run showed that Proxmox keeps a
deleted user's token secrets, so the helper now removes the user's tokens
before deleting the user and checks that no secret remains. A second cycle
left nothing behind. The helper and the pool tokens refused everything out
of scope.

Two caveats for owners. A hard reset loses guest writes that were not yet
flushed to disk. An IDE CD-ROM attached while the guest runs takes effect
at the next stop and start, not at a reset.

Earlier recipe staging, 2026-12-12, before the custom-image rework: the
same CachyOS image as a platform recipe reached ready in 173 s, reported
`ID=cachyos`, `graphical.target` and an active guest agent, and released
cleanly. Its first build passed readiness but refused SSH because CachyOS
ships `ufw` denying inbound traffic. That is why the image contract requires
inbound SSH and why readiness alone does not count as acceptance.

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
