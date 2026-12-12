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
- [ ] The owner reviews the staged candidate before promotion.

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
| Three Mac Mode desktop-integration guests on the replacement pool host | Mac Mode | CachyOS recipe lease, after the open question below |
| One Mac Mode Plasma guest on the production host | Mac Mode | Same; the production host runs no test VMs |
| Three expired hand-made guests on the retained pool host (Instax staging, a UX prototype, a site-finishing candidate) | Their task threads | Debian lease, or delete if the work is finished |

## Open question

Mac Mode's desktop tests drive the guest's virtual keyboard and pointer and
read its console from the Proxmox host. A lease exposes SSH only. Either the
allocator offers an owner-scoped console capability for a lease's own guest
(virtual input and screenshots), or Mac Mode injects input inside the guest.
The owner decides which before the Mac Mode guests migrate.

## Carried from archived plan 0009

From [production platform verification](archive/0009-production-platform-verification.md):

- [ ] Move the replacement Linux pool to dedicated NVMe storage when installed.
  Recheck capacity admission, guest protection and the lease lifecycle there.

## Out of scope

- Physical device passthrough, GPUs and multi-seat hardware.
- Windows guests.
