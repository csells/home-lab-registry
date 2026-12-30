#!/bin/bash
# Run only in the disposable guest. The fixed paths preserve Recoll's absolute URLs.
set -euo pipefail
umask 077
[[ "$UID" != 0 && "$PWD" =~ ^/home/[a-zA-Z0-9_.-]+/candidate$ && "$PWD" == "$(pwd -P)" ]]
code=$(realpath "$(dirname "$0")")
[[ "$code" == "$PWD/backup" || "$code" == "$PWD/checks/backup" || "$code" == "$PWD/drill-code" ]]
volume=$PWD/standalone
archive=$volume/archive
test "$(findmnt -n -M "$volume" -o FSTYPE)" = btrfs
test "$(sudo -n btrfs inspect-internal rootid "$archive")" = 5
test "$(realpath "$archive")" = "$archive"
test -f "$archive/receiver.json"
test ! -e "$archive/.drill"
test ! -e "$archive/.shared-rehearsal"
test ! -s replacement/locations.db-wal
test -s replacement/locations.db
case "${1:-}" in
    --preflight)
        command=(-c 'from pathlib import Path; from qualify_session_removal import isolated_archive; isolated_archive(Path.cwd()); print("Isolation verified")')
        ;;
    --run)
        test -L "$archive/library/current"
        test -f "$archive/work/drive-index.json"
        test ! -e "$archive/library/manifest.jsonl"
        sudo -n grep -qx VERIFIED "$volume/audit.log"
        command=("$code/qualify_session_removal.py")
        ;;
    *) exit 2 ;;
esac
exec 9>"$volume/drill.lock"
flock -n 9
if [[ "$1" == --run ]]; then
    python3 -B "$code/session_snapshot_space.py" --check "$volume"
fi
id=removal-drill-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
clone=$volume/$id
test ! -e "$clone"
sudo -n btrfs subvolume snapshot "$volume" "$clone" >/dev/null
subvol=$(sudo -n btrfs inspect-internal rootid "$clone")
[[ "$subvol" =~ ^[0-9]+$ && "$subvol" -ge 256 ]]
test "$(stat -c %d "$archive")" != "$(stat -c %d "$clone/archive")"
(set -C; echo "$id" > "$clone/archive/.drill")
cleanup() {
    # Do not retire a possibly running test after an SSH interruption.
    [[ "$(systemctl show "$id.service" -p ActiveState --value)" =~ ^(failed|inactive)$ ]] || return 1
    test "$(realpath "$clone")" = "$clone"
    test "$(sudo -n btrfs inspect-internal rootid "$clone")" = "$subvol"
    test "$(cat "$clone/archive/.drill")" = "$id"
    sudo -n btrfs subvolume delete "$clone" >/dev/null
    test ! -e "$clone"
}
trap cleanup EXIT
sudo -n systemd-run --quiet --wait --pipe --unit="$id" \
    -p User="$(id -un)" -p UMask=0077 -p LimitNOFILE=8192 -p WorkingDirectory="$PWD" \
    -p NoNewPrivileges=yes -p PrivateNetwork=yes -p PrivateTmp=yes -p PrivateDevices=yes \
    -p ProtectSystem=strict -p ProtectHome=tmpfs -p RestrictAddressFamilies=AF_UNIX \
    -p "BindReadOnlyPaths=$code $PWD/replacement/locations.db" \
    -p "BindPaths=$clone/archive:$archive" \
    -E "HOME=/tmp" -E "PYTHONPATH=$code" -E "SESSION_DRILL=$id" \
    -E "SESSION_HOST_NET=$(stat -Lc %i /proc/self/ns/net)" \
    /usr/bin/python3 -B "${command[@]}"
