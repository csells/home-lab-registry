#!/bin/sh
# build-image.sh ISO_VOLUME SIGNATURE VERSION BUILD_VMID STORAGE BRIDGE > VERSION.raw.zst
#
# Builds the CachyOS desktop lease image from the official CachyOS desktop ISO
# (https://iso.cachyos.org/desktop/261123/): verifies its SHA-256 and detached
# OpenPGP signature against the documented signing fingerprint, boots it in a
# temporary build guest, installs KDE Plasma with the release's headless
# installer (ext4, BIOS GRUB), applies lease-base.sh in the installed system and
# writes the zstd-compressed raw disk to stdout. ISO_VOLUME is the ISO's
# Proxmox volume ID, such as local:iso/cachyos-desktop-linux-261123.iso. The build guest and its disk
# are deleted afterwards. Run as root on a Proxmox host with network access;
# BUILD_VMID must be free. Record the image's SHA-256 and VERSION in the
# allocator's registry record; `lab-allocator CONFIG --install-images` installs
# it on the pool's template.
set -eu
volume=$1 sig=$2 version=$3 vmid=$4 store=$5 bridge=$6
iso=$(pvesm path "$volume")
here=$(cd "$(dirname "$0")" && pwd)
ISO_SHA256=bb9d4c4091ef6445e78f1a67052d9d3f22bdff2608f3b2e226bac99bb0b708ec
SIGNER=882DCFE48E2051D48E2562ABF3B607488DB35A47
ISO_LABEL=2026-11-23-00-22-34-00
DISK_GIB=20

log() { printf 'build-image: %s\n' "$*" >&2; }
fail() { log "$*"; exit 1; }

case $version in *[!a-z0-9.-]*|'') fail "invalid version";; esac
case $vmid in *[!0-9]*|'') fail "invalid build guest ID";; esac
[ ! -e "/etc/pve/qemu-server/$vmid.conf" ] || fail "guest $vmid already exists"

printf '%s  %s\n' "$ISO_SHA256" "$iso" | sha256sum -c --quiet - >&2
keys=$(mktemp -d)
curl -fsSL "https://keys.openpgp.org/vks/v1/by-fingerprint/$SIGNER" |
    gpg --homedir "$keys" --batch --quiet --import >&2
gpg --homedir "$keys" --batch --status-fd 1 --verify "$sig" "$iso" 2>/dev/null |
    awk -v s="$SIGNER" '$1=="[GNUPG:]" && $2=="VALIDSIG" && ($3==s || $NF==s) {f=1} END {exit !f}' ||
    fail "the ISO signature does not verify against $SIGNER"
rm -rf "$keys"
log "ISO digest and signature verified"

work=$(mktemp -d /var/tmp/cachyos-image.XXXXXX)
created=
cleanup() {
    if [ -n "$created" ]; then
        qm stop "$vmid" --skiplock 1 >/dev/null 2>&1 || :
        qm destroy "$vmid" --purge 1 --destroy-unreferenced-disks 1 >/dev/null 2>&1 || :
    fi
    mountpoint -q "$work/iso" 2>/dev/null && umount "$work/iso"
    rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' INT TERM

mkdir "$work/iso"
mount -o loop,ro "$iso" "$work/iso"
cp "$work/iso/arch/boot/x86_64/vmlinuz-linux-cachyos" "$work/vmlinuz"
cp "$work/iso/arch/boot/x86_64/initramfs-linux-cachyos.img" "$work/initramfs"
umount "$work/iso"

name="lease-image-build-$(printf '%s' "$version" | tr . -)"
qm create "$vmid" --name "$name" --description "Temporary $version image build; deleted when the build ends" \
    --memory 8192 --cores 4 --cpu host --agent enabled=1 --ostype l26 \
    --scsihw virtio-scsi-pci --scsi0 "$store:$DISK_GIB,discard=on,ssd=1" \
    --ide2 "$volume,media=cdrom" --net0 "virtio,bridge=$bridge" --serial0 socket --vga std \
    --args "-kernel $work/vmlinuz -initrd $work/initramfs -append 'archisobasedir=arch archisosearchuuid=$ISO_LABEL cow_spacesize=10G copytoram=n console=ttyS0,115200 console=tty0'" >&2
created=1
qm start "$vmid" >&2

guest() { qm guest exec "$vmid" --timeout 120 -- "$@"; }
# Prints the command's stdout; fails when it exits non-zero.
run() {
    out=$(guest "$@") || return 1
    printf '%s' "$out" | python3 -c '
import json, sys
d = json.load(sys.stdin)
sys.stdout.write(d.get("out-data", ""))
sys.stderr.write(d.get("err-data", ""))
sys.exit(d.get("exitcode", 1))'
}
wait_for() {
    limit=$1; shift
    i=0
    until "$@" >/dev/null 2>&1; do
        i=$((i + 5)); [ "$i" -lt "$limit" ] || return 1
        sleep 5
    done
}

wait_for 600 qm guest cmd "$vmid" ping || fail "the live system's guest agent never answered"
wait_for 300 run sh -c 'ip -4 route | grep -q ^default && getent hosts mirror.cachyos.org' ||
    fail "the live system has no network"
log "live system is up"

# The target must be the build guest's own blank virtual disk.
run sh -c '[ "$(lsblk -bdno SIZE /dev/sda)" = '"$((DISK_GIB * 1073741824))"' ] && [ -z "$(lsblk -nro FSTYPE,MOUNTPOINT /dev/sda | tr -d " \n")" ]' >/dev/null ||
    fail "/dev/sda is not the blank ${DISK_GIB} GiB build disk"

user_pass=$(openssl rand -hex 24)
root_pass=$(openssl rand -hex 24)
printf '{"install_type":"simple","headless_mode":true,"device":"/dev/sda","fs_name":"ext4","allow_auto_partition":true,"user_name":"lease-task","user_pass":"%s","root_pass":"%s","desktop":"kde","bootloader":"grub","hostname":"cachyos-lease","timezone":"UTC","os_prober":false}\n' \
    "$user_pass" "$root_pass" |
    qm guest exec "$vmid" --pass-stdin 1 -- sh -c 'umask 077; mkdir -p /run/lease-install; cat > /run/lease-install/settings.json' >/dev/null
unset user_pass root_pass
qm guest exec "$vmid" --timeout 1 -- sh -c \
    'cachyos-installer --config /run/lease-install/settings.json > /run/lease-install/log 2>&1; echo $? > /run/lease-install/rc' >/dev/null || :
log "installer started"
wait_for 5400 run test -s /run/lease-install/rc || fail "the installer did not finish"
rc=$(run cat /run/lease-install/rc)
run rm -f /run/lease-install/settings.json >/dev/null
[ "$rc" = 0 ] || { run tail -40 /run/lease-install/log >&2 || :; fail "the installer exited $rc"; }
log "installer finished"

root=$(run sh -c "lsblk -nrpo NAME,FSTYPE /dev/sda | awk '\$2==\"ext4\" {print \$1}'")
[ "$(printf '%s\n' "$root" | grep -c .)" = 1 ] || fail "expected one ext4 root partition, found: $root"
run sh -c "mountpoint -q /mnt || mount $root /mnt; rm -rf /mnt/root/lease-recipe; mkdir -p /mnt/root/lease-recipe /mnt/etc/lab-lease" >/dev/null
for f in lease-base.sh 90-lease.cfg lab-lease-workspace.conf 10-lease-workspace.conf; do
    qm guest exec "$vmid" --pass-stdin 1 -- sh -c "cat > /mnt/root/lease-recipe/$f" < "$here/$f" >/dev/null
done
printf 'version=%s\nupstream=%s\nupstream_sha256=%s\n' "$version" "$(basename "$iso")" "$ISO_SHA256" |
    qm guest exec "$vmid" --pass-stdin 1 -- sh -c 'cat > /mnt/etc/lab-lease/image' >/dev/null
qm guest exec "$vmid" --timeout 1 -- sh -c \
    'arch-chroot /mnt sh /root/lease-recipe/lease-base.sh > /run/lease-install/base.log 2>&1; echo $? > /run/lease-install/base.rc' >/dev/null || :
wait_for 3600 run test -s /run/lease-install/base.rc || fail "lease-base.sh did not finish"
rc=$(run cat /run/lease-install/base.rc)
[ "$rc" = 0 ] || { run tail -40 /run/lease-install/base.log >&2 || :; fail "lease-base.sh exited $rc"; }
run sh -c 'rm -rf /mnt/root/lease-recipe; sync; umount -R /mnt' >/dev/null
log "lease setup applied"

qm guest exec "$vmid" --timeout 5 -- systemctl poweroff >/dev/null 2>&1 || :
wait_for 300 sh -c "qm status $vmid | grep -q stopped" || qm stop "$vmid" >/dev/null
disk=$(pvesm path "$store:vm-$vmid-disk-0")
zstd -q -T0 -10 -c < "$disk"
log "image written"
