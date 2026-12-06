#!/bin/sh
# build-image.sh UPSTREAM_RAW SHA512 VERSION > VERSION.raw.zst
# Builds the versioned lease image from the official Debian 13 genericcloud
# amd64 raw image (https://cloud.debian.org/images/cloud/trixie/, pinned by its
# SHA512SUMS entry): verifies it, sizes the disk to 8 GiB, applies this recipe
# offline and writes zstd-compressed raw to stdout. Run as root on a Proxmox
# host with sgdisk, losetup and zstd. Record the image's SHA-256 and VERSION in
# the allocator's registry record; `lab-allocator CONFIG --install-images`
# installs it on every host pool.
set -eu
upstream=$1 sha512=$2 version=$3
here=$(cd "$(dirname "$0")" && pwd)
printf '%s  %s\n' "$sha512" "$upstream" | sha512sum -c --quiet - >&2
work=$(mktemp -d /var/tmp/lease-image.XXXXXX)
trap 'rm -rf "$work"' EXIT
cp --sparse=always "$upstream" "$work/disk.raw"
truncate -s 8G "$work/disk.raw"
# Move the backup GPT to the new end of the disk; cloud-init grows the root
# partition on first boot.
sgdisk -e "$work/disk.raw" >&2
sh "$here/bake-template.sh" "$work/disk.raw" >&2
loop=$(losetup -P --show -f "$work/disk.raw")
mkdir "$work/root"
mount "${loop}p1" "$work/root" || { losetup -d "$loop"; exit 1; }
mkdir -p "$work/root/etc/lab-lease"
printf 'version=%s\nupstream=%s\nupstream_sha512=%s\n' "$version" "$(basename "$upstream")" "$sha512" \
    > "$work/root/etc/lab-lease/image"
umount "$work/root"
losetup -d "$loop"
zstd -q -T0 -10 -c < "$work/disk.raw"
