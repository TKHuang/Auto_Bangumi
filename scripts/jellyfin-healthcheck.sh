#!/bin/bash
# Healthy only when Jellyfin answers and, when PikPak is configured, the
# watchdog read PikPak through the mount in the last 3 minutes.
curl --noproxy localhost -fsS http://localhost:8096/health >/dev/null || exit 1
[ -f /run/rclone.skip ] && exit 0
[ -n "$(find /run/pikpak.ok -mmin -3 2>/dev/null)" ] || { echo "PikPak mount unreadable"; exit 1; }
