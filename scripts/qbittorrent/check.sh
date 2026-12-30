#!/usr/bin/env bash
# Run the qBittorrent adapter's contract tests against real qBittorrents.
#
#   scripts/qbittorrent/check.sh                 4.6.7, 5.1.4 and 5.3.2
#   scripts/qbittorrent/check.sh 5.1.4 [5.2.0]   the versions you name
#
# Each version runs in its own throwaway container (abqbt-<pid>-<version>) on
# loopback, without DHT, PeX or LSD, with its downloads in a temporary folder.
# All of it is removed when the script ends, whatever the result. The tests:
# backend/src/tests/test_services/test_qbittorrent_contract.py. Needs Docker.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
VERSIONS=("$@")
[ ${#VERSIONS[@]} -gt 0 ] || VERSIONS=(4.6.7 5.1.4 5.3.2)
WORK=$(mktemp -d)
NAMES=()

cleanup() {
  [ ${#NAMES[@]} -eq 0 ] || docker rm -f "${NAMES[@]}" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

targets=()
for version in "${VERSIONS[@]}"; do
  name="abqbt-$$-$version"
  dir="$WORK/$version"
  mkdir -p "$dir/config/qBittorrent/config" "$dir/downloads"
  cat > "$dir/config/qBittorrent/config/qBittorrent.conf" <<'CONF'
[BitTorrent]
Session\DHTEnabled=false
Session\PeXEnabled=false
Session\LSDEnabled=false
Session\DefaultSavePath=/downloads
[LegalNotice]
Accepted=true
[Preferences]
WebUI\Port=8080
WebUI\AuthSubnetWhitelistEnabled=true
WebUI\AuthSubnetWhitelist=0.0.0.0/0
WebUI\HostHeaderValidation=false
WebUI\CSRFProtection=false
CONF
  NAMES+=("$name")
  docker run -d --name "$name" -e QBT_LEGAL_NOTICE=confirm -e QBT_WEBUI_PORT=8080 \
    -e PUID="$(id -u)" -e PGID="$(id -g)" --add-host host.docker.internal:host-gateway \
    -p 127.0.0.1::8080 -v "$dir/config:/config" -v "$dir/downloads:/downloads" \
    "qbittorrentofficial/qbittorrent-nox:$version-1" >/dev/null
  url="http://$(docker port "$name" 8080/tcp | head -1)"
  answer=
  for _ in $(seq 60); do
    answer=$(curl -s -m 2 "$url/api/v2/app/version" || true)
    [ "$answer" = "v$version" ] && break
    sleep 1
  done
  [ "$answer" = "v$version" ] || { echo "qBittorrent $version did not start: '$answer'" >&2; docker logs "$name" >&2; exit 1; }
  targets+=("$version=$url=$dir/downloads")
done

cd "$ROOT/backend"
AB_QBITTORRENT=$(IFS=,; echo "${targets[*]}") \
  uv run python -m pytest src/tests/test_services/test_qbittorrent_contract.py -q -k real
