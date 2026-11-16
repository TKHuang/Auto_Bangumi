#!/bin/bash
# Keep Jellyfin away from a broken PikPak mount and remount it.
#
# Each check asks the mounted rclone to list the PikPak root again through its
# own session; vfs/refresh skips the directory cache, which kept a plain ls of
# /media/pikpak passing while every real read failed.
#
# Jellyfin drops every show it cannot read during a library scan, so it is
# stopped while the mount fails and started once it reads again. rclone is
# restarted after MAX_FAILS failed checks; it runs pikpak-session.sh first,
# which logs in again if PikPak revoked the session.
set -u

INTERVAL="${PIKPAK_WATCHDOG_INTERVAL:-30}"
MAX_FAILS="${PIKPAK_WATCHDOG_MAX_FAILS:-4}"
OK_STAMP=/run/pikpak.ok
PAUSED=/run/jellyfin.paused-by-watchdog

if [ -f /run/rclone.skip ]; then
    echo "[watchdog] Skipped (no PikPak config)"
    exec sleep infinity
fi

mount_reads() {
    timeout 30 rclone rc --url http://127.0.0.1:5572/ vfs/refresh 2>/dev/null |
        grep -q '"": "OK"'
}

fails=0
while sleep "$INTERVAL"; do
    if mount_reads || { sleep 5 && mount_reads; }; then
        fails=0
        touch "$OK_STAMP"
        if [ -f "$PAUSED" ]; then
            echo "[watchdog] PikPak mount reads again, starting Jellyfin"
            supervisorctl start jellyfin
            rm -f "$PAUSED"
        fi
        continue
    fi
    fails=$((fails + 1))
    echo "[watchdog] /media/pikpak unreadable ($fails/$MAX_FAILS)"
    if [ ! -f "$PAUSED" ]; then
        echo "[watchdog] Stopping Jellyfin until the mount reads again"
        touch "$PAUSED"
        supervisorctl stop jellyfin
    fi
    if [ "$fails" -ge "$MAX_FAILS" ]; then
        echo "[watchdog] Restarting rclone"
        supervisorctl restart rclone
        fails=0
    fi
done
