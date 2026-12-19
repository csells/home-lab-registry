# Example: a CachyOS desktop custom image

This directory is an **example**, not a platform recipe. The platform
maintains one lease image, Debian. Every other operating system is a custom
image that its owner builds, registers and retires. Mac Mode owns this one.
Copy the directory into the owning project, which then maintains it.

[`build-image.sh`](build-image.sh) builds a CachyOS KDE Plasma desktop disk
from the signed CachyOS ISO on a Proxmox host. The output is a
zstd-compressed raw disk. [`lease-base.sh`](lease-base.sh) and
[`90-lease.cfg`](90-lease.cfg) make the image meet the allocator's SSH
contract:

- cloud-init reads its first-boot NoCloud seed from the `ide2` drive;
- the QEMU guest agent runs, and file read and write are allowed;
- user `lease-task` exists, and sshd reads that user's keys from
  `/etc/ssh/lease_authorized_keys`, which the allocator writes through the
  guest agent;
- the firewall admits inbound SSH on port 22;
- the disk boots with SeaBIOS and fits the measured scratch and pool space.

An image that skips any of these can still be leased, but only with a
console. Register it with `--readiness console`.

## Register and lease it

```sh
sha=$(sha256sum cachyos-desktop.raw.zst | cut -d' ' -f1)
lab-lease image register cachyos-desktop --sha256 "$sha" --readiness ssh \
    --display virtio --provenance '{"iso_sha256":"…","signer":"…"}'
lab-lease image upload cachyos-desktop cachyos-desktop.raw.zst
lab-lease image show cachyos-desktop        # wait for "state": "ready"
lab-lease acquire --image cachyos-desktop --console …
lab-lease image retire cachyos-desktop      # when it is no longer needed
```

The allocator checks the file's SHA-256 against the registration, builds one
template per digest in each custom-image pool and removes it once the image is
retired and no lease uses it. Only the task principal that registered an image
can lease it.
