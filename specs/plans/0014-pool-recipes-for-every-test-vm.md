# Pool recipes for every test VM

Status: active, planned 2026-12-12. Development and disposable staging only;
production is unchanged.

## Decision

Every test VM lives in an allocator pool. The owner decided on 2026-12-12
that hand-made test guests outside the pools must move into them, including
desktop-integration guests that need an operating system other than the
pinned Debian lease image.

A host may carry several host pools, one per recipe. Each pool names its
recipe, its own pinned and provenance-checked image, its own template and
its own guest ID range. Pools on the same Proxmox node share one capacity
budget: admission counts every lease, reservation and pool guest of that
node, whichever pool it belongs to. A request picks a recipe; the
controller considers only pools that offer it. Protected guests, floors and
guest ranges keep their current meaning.

A recipe's template may also declare a display profile (serial console,
standard VGA or virtio graphics), so a desktop recipe boots with a graphical
console while server recipes keep the serial console.

## Why

- One pool per recipe keeps each slot's recorded identity, template check,
  qualification hash and release path exactly as they are now. Routing
  several templates through one slot would change every provider operation
  and the persisted slot bindings.
- Sharing capacity by node, rather than by pool, keeps two recipe pools on
  one host from each admitting against the same headroom.
- Images stay reproducible: each recipe builds from a pinned upstream
  artifact whose checksum and, where published, signature are verified
  before use, and the allocator refuses a template that does not carry the
  configured image digest.

## Design

1. `host_pools.NAME.recipe` names the pool's recipe. It defaults to
   `debian13-amd64`. A recipe name is a lowercase identifier and cannot be
   the Apple recipe. `capabilities` lists every enrolled recipe and each
   pool's recipe.
2. Pools whose `proxmox.node` matches share capacity. Their `capacity`
   settings must be identical and their guest ID ranges and templates must
   not overlap; otherwise the configuration is refused. Admission, the
   ledger's commitments and open reservations are summed across the node's
   pools. Each lease's commitment uses its own pool's default shape.
   Every pool host keeps a 20 GiB storage reserve
   (`capacity.minimum_storage_mib` 20480), the same on both pool hosts. The
   owner lowered the replacement pool host's reserve from 50 GiB on
   2026-12-12. Admission already counts every guest at its full disk size,
   so the larger reserve protected nothing and only refused leases.
3. A request's `recipe` may be any enrolled recipe. An unknown recipe is
   refused with `unsupported_recipe` before any provider work.
4. The pool helper's pinned image arguments accept an optional display
   profile (`serial0`, `std` or `virtio`). The helper creates the template
   with that display; the default stays the serial console.
5. `lab-allocator --install-images` installs each pool's image on its own
   template, as it does now.

### CachyOS desktop recipe

`cachyos-desktop-amd64` builds from the official CachyOS desktop ISO. The
build verifies the ISO's SHA-256 and its detached OpenPGP signature against
the documented signing fingerprint, installs with the release's headless
installer (KDE Plasma, ext4, BIOS GRUB) in a temporary build guest, and
then adds what every lease needs: the guest agent, cloud-init with its
network configuration left to NetworkManager, the `lease-task` account with
passwordless sudo and a workspace, SSH that reads only the task key file,
fresh host keys and machine identity on first boot, and an image stamp.
The build guest is deleted after export. Only the image digest, its
version and the upstream ISO digest are recorded.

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

- [x] Unit tests cover recipe parsing, node-shared capacity grouping,
  per-pool commitment shapes and recipe refusal.
- [x] In disposable staging against the real lab, a candidate allocator
  runs in its own lease with dedicated least-privilege credentials and two
  staging pools on one host: Debian and CachyOS.
- [x] A Debian lease and a CachyOS lease are each acquired, reach ready,
  accept the task's SSH key, renew and release, and their guests are
  deleted. The CachyOS guest reports its OS identity, a graphical Plasma
  session target and the qemu guest agent.
- [x] A concurrent lease on the second pool is admitted against the
  combined headroom, and a request that exceeds the shared headroom is
  refused with numbers.
- [x] Unit tests cover the console requirement, the console state machine,
  helper command construction and the ISO CD-ROM rule.
- [x] A CachyOS lease acquired with a console returns a working token. From
  the lease shell it opens a VNC console through the Proxmox API,
  takes a screenshot, sends keys, attaches an allowed ISO and resets the
  guest. The token is refused on another guest, on a protected guest, and on
  node, storage and access endpoints. Release deletes the user and token.
- [x] The pool token still cannot touch a protected guest, and the helper
  refuses console work outside its range or for a guest with another name.
- [ ] The owner reviews the staged candidate before promotion.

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

Staging evidence, 2026-12-12: a Debian lease was ready in 73 s and a CachyOS
lease in 173 s. Both accepted the task key and renewed. The CachyOS guest reported
`ID=cachyos`, `graphical.target`, a running Plasma login manager and an active
guest agent. Both releases completed in 6–11 s and left no guest or volume
behind. With the Debian lease active, both pools reported the same reduced
headroom. A 40 GiB request was refused with the free disk, the reserve and the
request size. An unenrolled recipe was refused as `unsupported_recipe`. The
first CachyOS image passed readiness but was unreachable because CachyOS ships
`ufw` denying inbound traffic. The recipe now adds the SSH rule, and that is why
readiness alone does not count as acceptance.

## Migration of existing test guests

After promotion, each owner moves its work to a lease and its hand-made
guest is deleted. Retired test guests keep no disk image; evidence files
are saved first.

| Guests | Owner | Path |
| --- | --- | --- |
| Three Mac Mode desktop-integration guests on the replacement pool host | Mac Mode | CachyOS recipe lease with a console |
| One Mac Mode Plasma guest on the production host | Mac Mode | Same; the production host runs no test VMs |
| Three expired hand-made guests on the retained pool host (Instax staging, a UX prototype, a site-finishing candidate) | Their task threads | Debian lease, or delete if the work is finished |

## Carried from archived plan 0009

From [production platform verification](archive/0009-production-platform-verification.md):

- [ ] Move the replacement Linux pool to dedicated NVMe storage when installed.
  Recheck capacity admission, guest protection and the lease lifecycle there.

## Out of scope

- Physical device passthrough, GPUs and multi-seat hardware.
- Windows guests.
