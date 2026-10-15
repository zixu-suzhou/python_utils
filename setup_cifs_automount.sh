#!/bin/bash
# Configure persistent (systemd automount) CIFS mounts for 03_Exchange, 04_PER and Parking.
#
# Usage: sudo ./setup_cifs_automount.sh [username]     (default: current user)
#
# Adds fstab entries with x-systemd.automount + sec=krb5,cruid=<uid>: the share is
# mounted on first access using that user's Kerberos ticket (/tmp/krb5cc_<uid>,
# obtained and renewed by sssd at login), so no password is stored on disk.
# Access before a ticket exists fails; `kinit` and access again.
#
# Idempotent: re-running replaces the managed fstab block.

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Must run as root: sudo $0 $*" >&2
    exit 1
fi

USERNAME="${1:-${SUDO_USER:-$(id -un)}}"
MARKER="# >>> cifs automount (managed by setup_cifs_automount.sh) >>>"
MARKER_END="# <<< cifs automount <<<"

UID_N="$(id -u "$USERNAME")"
GID_N="$(id -g "$USERNAME")"

# share|mountpoint
SHARES=(
    '//szh0fs07.APAC.BOSCH.COM/xccn_2409_165$|/mnt/03_Exchange'
    '//szh0fs07.APAC.BOSCH.COM/xccn_2110_192$|/mnt/04_PER'
    '//szh-soc4.apac.bosch.com/urmszh_i_2006_014$|/mnt/Parking'
)

OPTS="sec=krb5,cruid=${UID_N},vers=3.1.1,uid=${UID_N},gid=${GID_N},file_mode=0755,dir_mode=0755,soft,_netdev,nofail,x-systemd.automount,x-systemd.idle-timeout=600"

BACKUP="/etc/fstab.bak.$(date +%Y%m%d%H%M%S)"
cp -a /etc/fstab "$BACKUP"
echo "Backed up /etc/fstab -> $BACKUP"

# Drop any previously managed block, then append a fresh one.
sed -i "/^${MARKER//\//\\/}$/,/^${MARKER_END//\//\\/}$/d" /etc/fstab

{
    echo "$MARKER"
    for entry in "${SHARES[@]}"; do
        share="${entry%%|*}"
        mp="${entry##*|}"
        mkdir -p "$mp"
        printf '%s %s cifs %s 0 0\n' "$share" "$mp" "$OPTS"
    done
    echo "$MARKER_END"
} >> /etc/fstab

echo "Unmounting existing manual mounts (if any)"
for entry in "${SHARES[@]}"; do
    mp="${entry##*|}"
    mountpoint -q "$mp" && umount "$mp" && echo "  umounted $mp" || true
done

systemctl daemon-reload
for entry in "${SHARES[@]}"; do
    mp="${entry##*|}"
    unit="$(systemd-escape -p --suffix=automount "$mp")"
    systemctl restart "$unit"
done

echo
echo "Verifying (first access triggers the mount)..."
for entry in "${SHARES[@]}"; do
    mp="${entry##*|}"
    if ls "$mp" >/dev/null 2>&1; then
        echo "  OK  $mp"
    else
        echo "  FAIL $mp -- check: journalctl -u $(systemd-escape -p --suffix=mount "$mp")"
    fi
done

echo "Done."
