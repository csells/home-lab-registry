#!/bin/sh
# Runs inside the template image (chroot) to give every lease root and Docker.
# Leases are disposable staging VMs deleted on release, so the task user gets
# passwordless sudo and a working Docker daemon for image builds.
set -eu
export DEBIAN_FRONTEND=noninteractive
# Keep package scripts from starting services inside the chroot.
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
chmod 755 /usr/sbin/policy-rc.d
trap 'rm -f /usr/sbin/policy-rc.d' EXIT
apt-get update -q
apt-get install -yq --no-install-recommends docker.io docker-cli docker-buildx containerd ca-certificates iptables
systemctl enable docker.service containerd.service >/dev/null 2>&1 || ln -sf /lib/systemd/system/docker.service /etc/systemd/system/multi-user.target.wants/docker.service
usermod -aG docker lease-task
printf 'lease-task ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/90-lease-task
chmod 440 /etc/sudoers.d/90-lease-task
visudo -cf /etc/sudoers.d/90-lease-task >/dev/null
apt-get clean
rm -rf /var/lib/apt/lists/*
docker --version
