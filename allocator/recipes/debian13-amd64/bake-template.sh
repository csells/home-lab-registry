#!/bin/sh
# bake-template.sh DEVICE_OR_IMAGE -- apply lease-base.sh and guest-tools.sh
# offline to a Debian cloud disk (partition 1, ext4): a raw image file or a
# stopped template's boot disk on its Proxmox host. Run as root, and for a
# template only while no clone of it is in progress.
set -eu
dev=$1
here=$(dirname "$0")
loop=$(losetup -P --show -f "$dev")
root=$(mktemp -d)
cleanup() {
    # Package scripts can leave helpers (gpg-agent, dirmngr) running in the
    # chroot; stop them so the image is fully unmounted before any boot.
    fuser -km "$root" >/dev/null 2>&1 || :
    for m in dev/pts dev proc sys; do umount "$root/$m" 2>/dev/null || :; done
    for attempt in 1 2 3 4 5; do
        umount "$root" 2>/dev/null && break
        sleep 1
    done
    if mountpoint -q "$root"; then
        echo "bake-template: $root is still mounted; do not boot the image" >&2
        exit 1
    fi
    losetup -d "$loop"
    rmdir "$root"
}
trap cleanup EXIT
mount "${loop}p1" "$root"
for m in dev dev/pts proc sys; do mount --bind "/$m" "$root/$m"; done
cp /etc/resolv.conf "$root/etc/resolv.conf.bake"
mv "$root/etc/resolv.conf" "$root/etc/resolv.conf.keep" 2>/dev/null || :
cp "$root/etc/resolv.conf.bake" "$root/etc/resolv.conf"
rm -rf "$root/root/lease-recipe"
cp -R "$here" "$root/root/lease-recipe"
chroot "$root" /bin/sh /root/lease-recipe/lease-base.sh
chroot "$root" /bin/sh /root/lease-recipe/guest-tools.sh
rm -rf "$root/root/lease-recipe"
rm -f "$root/etc/resolv.conf" "$root/etc/resolv.conf.bake"
mv "$root/etc/resolv.conf.keep" "$root/etc/resolv.conf" 2>/dev/null || :
sync
