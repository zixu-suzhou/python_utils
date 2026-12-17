#!/bin/bash
# Mount Bosch CIFS shares with the current Kerberos ticket (run `kinit` first).
# Usage: ./cifs_mount.sh [name ...]      (default: all)
# Names: 03_Exchange 04_PER Parking common
# Requires: sudo apt install cifs-utils keyutils krb5-user
#
# DFS paths are mounted via their resolved real share; the kernel cannot follow
# bosch.com DFS referrals with krb5. Resolve a new one with:
#   smbclient //si-bcd146.apac.bosch.com/DfsCN --use-kerberos=required -c 'cd <path>'
# and read the "Unable to follow dfs referral [...]" line. If smbclient follows it
# silently, mount the DFS path once and read the share from /proc/fs/cifs/DebugData.

set -euo pipefail

declare -A SHARES=(
    # \\bosch.com\dfsrb\DfsCN\DIV\XC\Engineering\domain\AS-ENG\03_Exchange
    [03_Exchange]='//szh0fs07.APAC.BOSCH.COM/xccn_2409_165$'
    # \\bosch.com\dfsrb\DfsCN\DIV\XC\Engineering\domain\WAVE3\04_PER
    [04_PER]='//szh0fs07.APAC.BOSCH.COM/xccn_2110_192$'
    # \\abtvdfs2.de.bosch.com\ismdfs\loc\szh\DA\Parking
    [Parking]='//szh-soc4.apac.bosch.com/urmszh_i_2006_014$'
    # \\bosch.com\dfsrb\DfsCN\LOC\Szh\Common
    [common]='//szh0fs06.apac.bosch.com/common$'
)

if ! klist -s; then
    echo "No valid Kerberos ticket, run: kinit $(id -un)@APAC.BOSCH.COM" >&2
    exit 1
fi

names=("$@")
[[ ${#names[@]} -eq 0 ]] && names=(03_Exchange 04_PER Parking common)

opts="sec=krb5,cruid=$(id -u),vers=3.1.1,uid=$(id -u),gid=$(id -g),file_mode=0755,dir_mode=0755,soft"

for name in "${names[@]}"; do
    share="${SHARES[$name]:-}"
    if [[ -z "$share" ]]; then
        echo "Unknown share: $name (known: ${!SHARES[*]})" >&2
        exit 1
    fi
    mp="/mnt/$name"
    if mountpoint -q "$mp"; then
        echo "$mp already mounted"
        continue
    fi
    sudo mkdir -p "$mp"
    echo "Mounting $share -> $mp"
    sudo mount -t cifs "$share" "$mp" -o "$opts"
done
