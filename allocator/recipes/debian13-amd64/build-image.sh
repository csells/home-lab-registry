#!/bin/sh
# build-image.sh SOURCE_TEMPLATE WORK_VMID STORAGE > IMAGE.raw.zst
# Builds the versioned lease image on a Proxmox host: full-clones the source
# template to a temporary guest, bakes guest-tools.sh into it offline, writes
# the boot disk as zstd-compressed raw to stdout and destroys the clone.
# Record the image's SHA-256 and version in the allocator's registry record;
# `lab-allocator CONFIG --install-images` installs it on every host pool.
set -eu
source=$1 work=$2 storage=$3
here=$(dirname "$0")
[ ! -e "/etc/pve/nodes/$(hostname)/qemu-server/$work.conf" ] || { echo "guest $work exists" >&2; exit 1; }
cleanup() { qm destroy "$work" --purge 1 >/dev/null 2>&1 || :; }
trap cleanup EXIT
qm clone "$source" "$work" --name lease-image-build --full 1 --storage "$storage" >&2
volume=$(qm config "$work" | sed -n 's/^scsi0: \([^,]*\),.*/\1/p')
pvesm path "$volume" >/dev/null
case "$(pvesm status --storage "$storage" | awk 'NR==2{print $2}')" in
    lvmthin) lvchange -ay "$(pvesm path "$volume" | sed 's#^/dev/##')" >&2 ;;
esac
sh "$here/bake-template.sh" "$(pvesm path "$volume")" >&2
zstd -q -T0 -10 -c < "$(pvesm path "$volume")"
