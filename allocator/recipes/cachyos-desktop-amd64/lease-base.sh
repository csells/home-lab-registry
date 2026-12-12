#!/bin/sh
# Runs inside the freshly installed CachyOS system (arch-chroot), from the
# recipe directory, to add what the allocator needs in every lease: the guest
# agent, cloud-init, the task account and workspace, SSH that reads only the
# task key file, and a fresh identity on first boot. Safe to run again.
set -eu
here=$(dirname "$0")
pacman -Syu --noconfirm --needed qemu-guest-agent openssh cloud-init cloud-guest-utils sudo

# The installer created lease-task with a throwaway password; leases sign in
# with the task's key only. Root has no password either.
id lease-task >/dev/null
passwd -l lease-task >/dev/null
passwd -l root >/dev/null
printf 'lease-task ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/90-lease-task
chmod 440 /etc/sudoers.d/90-lease-task
visudo -cf /etc/sudoers.d/90-lease-task >/dev/null
install -d -m 0700 -o lease-task -g lease-task /home/lease-task/workspace
install -D -m 0644 "$here/lab-lease-workspace.conf" /etc/tmpfiles.d/lab-lease-workspace.conf
install -D -m 0644 "$here/10-lease-workspace.conf" \
    /etc/systemd/system/qemu-guest-agent.service.d/10-lease-workspace.conf

# The allocator writes the task's public key here through the guest agent.
[ -e /etc/ssh/lease_authorized_keys ] || install -m 0644 /dev/null /etc/ssh/lease_authorized_keys
install -d -m 0755 /etc/ssh/sshd_config.d
grep -Eq '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d/\*\.conf' /etc/ssh/sshd_config ||
    sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' /etc/ssh/sshd_config
cat > /etc/ssh/sshd_config.d/90-lease-task.conf <<'CONF'
Match User lease-task
    AuthorizedKeysFile /etc/ssh/lease_authorized_keys
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    DisableForwarding yes
CONF
chmod 644 /etc/ssh/sshd_config.d/90-lease-task.conf
check=$(mktemp -d)
ssh-keygen -q -t ed25519 -N '' -f "$check/key"
sshd -t -h "$check/key"
rm -rf "$check"

# CachyOS enables ufw with incoming traffic denied. Leases are reached over
# SSH, so add ufw's own rule entries for port 22; ufw loads them at boot.
if [ -f /etc/ufw/user.rules ]; then
    for rules in /etc/ufw/user.rules /etc/ufw/user6.rules; do
        [ -f "$rules" ] || continue
        grep -q -- '--dport 22 -j ACCEPT' "$rules" && continue
        any=0.0.0.0/0
        [ "$rules" = /etc/ufw/user6.rules ] && any=::/0
        sed -i "/^### RULES ###\$/a ### tuple ### allow tcp 22 $any any $any in\n-A ufw-user-input -p tcp --dport 22 -j ACCEPT\n" "$rules"
        [ "$rules" = /etc/ufw/user6.rules ] && sed -i 's/^-A ufw-user-input -p tcp --dport 22 -j ACCEPT$/-A ufw6-user-input -p tcp --dport 22 -j ACCEPT/' "$rules"
        grep -q -- '--dport 22 -j ACCEPT' "$rules"
    done
fi

install -D -m 0644 "$here/90-lease.cfg" /etc/cloud/cloud.cfg.d/90-lease.cfg
# Proxmox's seed asks for a package upgrade on first boot; a lease starts from
# the image as built, so that module is left out.
sed -i '/package[-_]update[-_]upgrade[-_]install/d' /etc/cloud/cloud.cfg
for unit in sshd.service cloud-init-main.service cloud-init-local.service \
    cloud-init-network.service cloud-init.service cloud-config.service cloud-final.service; do
    # Enable only real unit files; some cloud-init names are aliases.
    if [ -f "/usr/lib/systemd/system/$unit" ]; then systemctl enable "$unit" >/dev/null; fi
done
# The guest agent starts from its udev rule when the virtio port appears.
systemctl get-default | grep -qx graphical.target

# Every lease gets its own host keys, machine identity and cloud-init run.
rm -f /etc/ssh/ssh_host_*
rm -rf /var/lib/cloud
printf 'uninitialized\n' > /etc/machine-id
rm -f /var/lib/dbus/machine-id
pacman -Scc --noconfirm >/dev/null
