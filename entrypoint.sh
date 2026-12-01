#!/bin/bash
# shellcheck shell=bash
set -e

umask "${UMASK:-022}"

groupmod -o -g "${PGID}" ab
usermod -o -u "${PUID}" ab

as_app() {
    if command -v gosu >/dev/null 2>&1; then
        gosu "${PUID}:${PGID}" "$@"
    else
        su-exec "${PUID}:${PGID}" "$@"
    fi
}

# The app writes only to its volumes (config.json, the database, posters,
# logs, tokens) and its home; the code stays owned by root. Something the
# app never writes may sit read-only inside a volume (a file or folder
# mounted into it): chown skips what it cannot change, and the start is
# decided by whether the app can write where it must.
mkdir -p /app/config /app/data
if ! chown -R ab:ab /app/config /app/data /home/ab 2>/dev/null; then
    echo "[entrypoint] Some files in /app/config, /app/data or /home/ab could not be chowned (read-only?); left as they are." >&2
fi

for dir in /app/config /app/data; do
    if ! as_app sh -c 'probe="$1/.ab-write-test.$$" && : > "$probe" && rm -f "$probe"' sh "$dir"; then
        echo "[entrypoint] ${dir} is not writable by ${PUID}:${PGID}; AutoBangumi cannot start." >&2
        exit 1
    fi
done

# exec keeps python as tini's child, so SIGTERM reaches it directly.
if command -v gosu >/dev/null 2>&1; then
    exec gosu "${PUID}:${PGID}" python3 main.py
fi
exec su-exec "${PUID}:${PGID}" python3 main.py
