#!/bin/sh
# Runs inside the upstream Debian cloud image (chroot), from the recipe
# directory, to add what the allocator needs in every lease: the guest agent,
# the task account and workspace, SSH that reads only the task key file, and
# the online disk-growth helper. Safe to run again on an image that has them.
set -eu
export DEBIAN_FRONTEND=noninteractive
here=$(dirname "$0")
# Keep package scripts from starting services inside the chroot.
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
chmod 755 /usr/sbin/policy-rc.d
trap 'rm -f /usr/sbin/policy-rc.d' EXIT
apt-get update -q
apt-get upgrade -yq
apt-get install -yq --no-install-recommends qemu-guest-agent cloud-guest-utils e2fsprogs

id lease-task >/dev/null 2>&1 || useradd --create-home --shell /bin/bash lease-task
install -d -m 0700 -o lease-task -g lease-task /home/lease-task/workspace

# The allocator writes the task's public key here through the guest agent.
[ -e /etc/ssh/lease_authorized_keys ] || install -m 0644 /dev/null /etc/ssh/lease_authorized_keys
cat > /etc/ssh/sshd_config.d/90-lease-task.conf <<'EOF'
Match User lease-task
    AuthorizedKeysFile /etc/ssh/lease_authorized_keys
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    DisableForwarding yes
EOF
chmod 644 /etc/ssh/sshd_config.d/90-lease-task.conf

install -D -m 0755 "$here/lab-lease-grow" /usr/local/libexec/lab-lease-grow
install -m 0644 "$here/lab-lease-grow.service" "$here/lab-lease-grow.timer" /etc/systemd/system/
systemctl enable lab-lease-grow.timer >/dev/null 2>&1 ||
    ln -sf /etc/systemd/system/lab-lease-grow.timer /etc/systemd/system/timers.target.wants/lab-lease-grow.timer

# Every lease gets its own host keys and identity on first boot.
rm -f /etc/ssh/ssh_host_*
printf 'uninitialized\n' > /etc/machine-id
apt-get clean
rm -rf /var/lib/apt/lists/*
