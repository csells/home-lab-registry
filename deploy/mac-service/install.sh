#!/bin/sh
# Install the home-lab-service helper and its sudoers rule on a Mac.
# Run as the account that will own the services, not with sudo:
#   sh install.sh [--owner NAME] [--prefix /opt/home-lab/] [--dry-run]
# sudo asks for the administrator password once. --dry-run renders the
# helper and sudoers rule into a temporary directory and installs nothing.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
OWNER=$(id -un)
PREFIX=/opt/home-lab/
DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --owner) OWNER=$2; shift 2 ;;
    --prefix) PREFIX=$2; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    *) echo "usage: install.sh [--owner NAME] [--prefix DIR/] [--dry-run]" >&2; exit 2 ;;
  esac
done
printf '%s' "$OWNER" | grep -Eq '^[a-z_][a-z0-9_-]{0,31}$' || { echo "invalid owner: $OWNER" >&2; exit 2; }
case "$PREFIX" in
  /*/) ;;
  *) echo "prefix must be an absolute path ending in /" >&2; exit 2 ;;
esac
case "$PREFIX" in *..*|*[!A-Za-z0-9/._-]*) echo "prefix contains unsupported characters" >&2; exit 2 ;; esac

T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
# Only the two configuration lines change; the defaults reproduce the source.
sed -e "s|^OWNER=.*|OWNER=$OWNER|" -e "s|^PREFIX=.*|PREFIX=$PREFIX|" \
  "$HERE/home-lab-service" > "$T/home-lab-service"
printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/home-lab-service\n' "$OWNER" > "$T/sudoers"

if [ "$DRY" = 1 ]; then
  shasum -a 256 "$T/home-lab-service"
  cat "$T/sudoers"
  exit 0
fi
[ "$(id -u)" != 0 ] || { echo "run as the owning account, without sudo" >&2; exit 2; }
sudo /bin/sh -eu -c "
  install -d -o '$OWNER' -g staff -m 0755 '$PREFIX'
  install -d -o root -g wheel -m 0755 /usr/local/sbin
  install -o root -g wheel -m 0755 '$T/home-lab-service' /usr/local/sbin/home-lab-service
  visudo -cf '$T/sudoers'
  install -o root -g wheel -m 0440 '$T/sudoers' /etc/sudoers.d/home-lab-service
  visudo -c >/dev/null
"
# The sudoers rule must work without a password.
sudo -n -l /usr/local/sbin/home-lab-service >/dev/null
shasum -a 256 /usr/local/sbin/home-lab-service
echo "helper installed; sudoers rule validated"
