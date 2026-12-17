#!/bin/bash
# One-off cleanup for Raspberry Pi OS and Ubuntu machines running AnyDesk.
# Run over SSH as the account that runs computer_health and owns the tray.
# Stay connected until the service restarts. Close any separate AnyDesk
# probes first. The updated health monitor uses the same lock as this script.
#
#   bash ~/ida-scripts/clean_anydesk.sh --dry-run
#   bash ~/ida-scripts/clean_anydesk.sh
#
# The preview needs no sudo. Cleanup requires administrator sudo access for
# this run only. The monitor's restart-only permission is insufficient.
set -euo pipefail

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

usage="Usage: bash clean_anydesk.sh [--dry-run]"
(( $# <= 1 )) || fail "$usage"
case ${1-} in
    --help|-h)
        echo "$usage"
        echo 'Preview old AnyDesk shared-memory files on Linux. With --dry-run, stop after the preview.'
        echo 'Otherwise type CLEAN over SSH to close AnyDesk sessions, clean up and restart the service.'
        exit 0 ;;
    --dry-run|'') ;;
    *) fail "$usage" ;;
esac

[[ $(uname -s) == Linux ]] || fail 'Linux only. This cleanup supports Raspberry Pi OS and Ubuntu.'
(( EUID != 0 )) || fail 'Run as the computer_health user without sudo. The script asks for sudo when needed.'
mountpoint -q /dev/shm && [[ $(stat -f -c %T /dev/shm) == tmpfs ]] ||
    fail 'Expected /dev/shm to be a tmpfs mount.'

# Use the same 15-minute cutoff for the preview and deletion, even if the
# prompt stays open. Restrict both scans to regular, single-link files.
cutoff=$(date -d '15 minutes ago' +%s)
files=(/dev/shm -maxdepth 1 -regextype posix-extended -type f -links 1
       \( -uid "$UID" -o -uid 0 \) '!' -newerct "@$cutoff"
       -regex '/dev/shm/ad_(mailbox|qipcmtx|qipcshm|qipcq|qipcctrl)_[0-9][[:alnum:]_.-]*')

df -h /dev/shm
preview=$(find "${files[@]}" -printf '%b\n' |
    awk '{blocks += $1} END {if (NR) printf "%d files, %.1f MiB", NR, blocks / 2048}')
if [[ -z $preview ]]; then
    echo 'No matching AnyDesk files older than 15 minutes.'
    exit 0
fi
echo "Potential cleanup on $(hostname) — $preview"
if [[ ${1-} == --dry-run ]]; then
    exit 0
fi

command -v lsof >/dev/null || fail 'Install lsof with sudo apt install lsof and try again.'
[[ $(systemctl show --property=LoadState --value anydesk.service) == loaded ]] ||
    fail 'Could not find a loaded anydesk.service on this computer.'
echo 'This closes AnyDesk sessions. Stay connected over SSH until the service restarts.'
read -r -p 'Type CLEAN to continue or press Enter to cancel: ' answer </dev/tty
if [[ $answer != CLEAN ]]; then
    echo 'Cancelled. Nothing changed.'
    exit 0
fi

sudo -v
state_dir="$HOME/.local/state/ida-scripts"
mkdir -p "$state_dir"
exec 9>>"$state_dir/anydesk-restart"
flock -w 30 9 || fail 'Monitor or cleanup busy. Try again later.'

restore_anydesk() {
    echo 'Starting AnyDesk…'
    sudo systemctl start anydesk.service || fail 'Start failed. Check sudo systemctl status anydesk.service.'
    sleep 3
    systemctl is-active --quiet anydesk.service || fail 'AnyDesk is down. Check sudo systemctl status anydesk.service.'
    echo 'AnyDesk service is active. Test an incoming connection.'
    df -h /dev/shm
}
trap restore_anydesk EXIT
trap 'exit 1' HUP INT TERM

echo 'Stopping AnyDesk and checking for open files…'
sudo systemctl stop anydesk.service
# Exit 1 is normal if stopping the service already closed the tray.
pkill -TERM -u "$UID" -x anydesk || [[ $? == 1 ]] ||
    fail 'Could not close AnyDesk processes. Nothing deleted.'
sleep 5

# Our working directory gives lsof a known entry, even on an idle mount.
cd /dev/shm
running=$(sudo ps -e -o comm= | awk '$1 == "anydesk" {print}')
opened=$(sudo lsof -nP -Fn /dev/shm)
if [[ -n $running || $opened == *'/dev/shm/ad_'* ]] ||
   ! grep -Fxq 'n/dev/shm' <<<"$opened"; then
    fail 'Could not confirm that AnyDesk files are idle. Nothing deleted.'
fi

sudo find "${files[@]}" -delete
echo 'Removed matching AnyDesk files.'
