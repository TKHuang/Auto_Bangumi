#!/bin/bash
# shellcheck shell=bash
set -e

umask "${UMASK:-022}"

groupmod -o -g "${PGID}" ab
usermod -o -u "${PUID}" ab

# The app writes only to its volumes (config.json, the database, posters,
# logs, tokens) and its home; the code stays owned by root.
mkdir -p /app/config /app/data
chown -R ab:ab /app/config /app/data /home/ab

# exec keeps python as tini's child, so SIGTERM reaches it directly.
if command -v gosu >/dev/null 2>&1; then
    exec gosu "${PUID}:${PGID}" python3 main.py
fi
exec su-exec "${PUID}:${PGID}" python3 main.py
