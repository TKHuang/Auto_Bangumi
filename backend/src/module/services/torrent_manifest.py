"""Fetch a torrent's ``.torrent`` and read the files it promises.

``fetch_manifest`` is a network read (``concurrency/mutation.py`` rule 3):
it runs outside the change queue, with a timeout, and writes nothing. The
bytes it gets are believed only through ``parse_manifest``, which refuses
them unless ``sha1(info)`` is the tracked info-hash; a magnet, a network
error, a timeout, a redirect away from http(s) or past ``MAX_REDIRECTS``
(a redirect's body is never read), a file too large (checked before each
chunk is kept), an answer sent compressed (decoding it could grow one chunk
past the limit), a malformed torrent (an integer too long to read too) and
a hash that differs all give None (and a log line), never a manifest. The
caller saves one with ``save_manifest`` in its next queue turn; a manifest
never changes, so saving it again is a no-op.

Tests and the dev stack never reach Mikan (``AGENTS.md``): tests hand in a
``fetcher``, and ``AB_MANIFEST_FIXTURE_DIR`` makes the default one read
``<dir>/<info_hash>.torrent`` instead of the network.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Optional

import httpx

from module.concurrency.mutation import mutation_held
from module.domain.ledger_states import ManifestSource
from module.domain.torrent_manifest import (
    Manifest,
    ManifestError,
    info_hash_in,
    info_hash_of,
    normalize_info_hash,
    parse_manifest,
)
from module.repositories.ledger import LedgerRepository

logger = logging.getLogger(__name__)

FETCH_TIMEOUT = 10.0
MAX_TORRENT_BYTES = 16 * 1024 * 1024
MAX_REDIRECTS = 5
FIXTURE_DIR_ENV = "AB_MANIFEST_FIXTURE_DIR"

Fetcher = Callable[[str, str], Awaitable[bytes]]
"""``(url, info_hash) -> bytes`` of the ``.torrent``; raises on failure."""


class TorrentTooLarge(ValueError):
    pass


class TorrentRefused(ValueError):
    """A ``.torrent`` source the fetcher will not read from."""


def _compressed(response: httpx.Response) -> bool:
    return any(coding.strip().lower() not in ("", "identity")
               for coding in response.headers.get("content-encoding", "").split(","))


def fixture_fetcher(directory: str | os.PathLike[str]) -> Fetcher:
    """A fetcher that reads ``<directory>/<info_hash>.torrent`` and never
    the network; never through a symlink or out of ``directory``."""
    root = Path(directory)

    async def fetch(_url: str, info_hash: str) -> bytes:
        path = root / f"{normalize_info_hash(info_hash)}.torrent"
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise TorrentRefused(f"{path.name} is a link or out of {root}")
        if path.stat().st_size > MAX_TORRENT_BYTES:
            raise TorrentTooLarge(f"{path.name} is over {MAX_TORRENT_BYTES} bytes")
        return path.read_bytes()

    return fetch


async def http_fetcher(url: str, info_hash: str) -> bytes:
    """GET ``url`` through the configured proxy, at most ``MAX_TORRENT_BYTES``.
    Redirects are followed here, at most ``MAX_REDIRECTS``, each only to
    http(s) and with its body never read (HTTPX reads the first chunk of a
    redirect it follows itself, decoded). With ``AB_MANIFEST_FIXTURE_DIR``
    set, the fixture file instead."""
    fixtures = os.getenv(FIXTURE_DIR_ENV)
    if fixtures:
        return await fixture_fetcher(fixtures)(url, info_hash)
    from module.conf import settings
    from module.network.proxy import proxy_url

    async with httpx.AsyncClient(proxy=proxy_url(settings.proxy), follow_redirects=False) as client:
        target = url
        for _ in range(MAX_REDIRECTS + 1):
            async with client.stream("GET", target, headers={"Accept-Encoding": "identity"}) as response:
                if 300 <= response.status_code < 400:
                    location = response.headers.get("location")
                    if not location:
                        raise TorrentRefused(f"HTTP {response.status_code} with no Location")
                    target = str(response.url.join(location))
                    if not is_torrent_url(target):
                        raise TorrentRefused(f"redirected to {httpx.URL(target).scheme}:, not http(s)")
                    continue
                if not is_torrent_url(str(response.url)):
                    raise TorrentRefused(f"answered from {response.url.scheme}:, not http(s)")
                response.raise_for_status()
                if _compressed(response):
                    raise TorrentRefused(f"sent with Content-Encoding {response.headers['content-encoding']!r}")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > MAX_TORRENT_BYTES:
                        raise TorrentTooLarge(f"over {MAX_TORRENT_BYTES} bytes")
                    data.extend(chunk)
                return bytes(data)
        raise TorrentRefused(f"more than {MAX_REDIRECTS} redirects")


def is_torrent_url(url: str) -> bool:
    """A URL a ``.torrent`` may be fetched from: http(s), not a magnet."""
    return (url or "").strip().lower().startswith(("http://", "https://"))


async def fetch_manifest(
    url: str,
    expected_hash: str,
    *,
    fetcher: Optional[Fetcher] = None,
    timeout: float = FETCH_TIMEOUT,
) -> Optional[Manifest]:
    """The files the ``.torrent`` at ``url`` promises, proven to be the
    torrent of ``expected_hash``; None when that cannot be shown. Never in
    the change queue (raises ``RuntimeError`` there)."""
    if mutation_held():
        raise RuntimeError("fetch_manifest is a network read: never inside mutation()")
    try:
        info_hash = normalize_info_hash(expected_hash)
    except ManifestError:
        logger.warning("[manifest] not a v1 info-hash: %r", expected_hash)
        return None
    if not is_torrent_url(url):
        logger.info("[manifest] %s: no .torrent to fetch (not an http URL)", info_hash[:12])
        return None
    fetch = fetcher or http_fetcher
    try:
        async with asyncio.timeout(timeout):
            data = await fetch(url, info_hash)
    except TimeoutError:
        logger.warning("[manifest] %s: fetch timed out after %ss", info_hash[:12], timeout)
        return None
    except Exception as e:
        logger.warning("[manifest] %s: fetch failed: %s: %s", info_hash[:12], type(e).__name__, e)
        return None
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_TORRENT_BYTES:
        logger.warning("[manifest] %s: fetched no torrent bytes", info_hash[:12])
        return None
    try:
        manifest = parse_manifest(bytes(data), info_hash)
    except (ManifestError, ValueError, RecursionError) as e:
        logger.warning("[manifest] %s: refused: %s", info_hash[:12], e)
        return None
    logger.info("[manifest] %s: %d files, %d bytes", info_hash[:12], len(manifest.files), manifest.total_size)
    return manifest


async def fetch_info_hash(url: str) -> Optional[str]:
    """The info-hash of the torrent behind ``url``: what the link spells out,
    else that of the ``.torrent`` it gives; None when neither tells. A
    network read like ``fetch_manifest``."""
    if known := info_hash_in(url):
        return known
    if mutation_held():
        raise RuntimeError("fetch_info_hash is a network read: never inside mutation()")
    if not is_torrent_url(url) or os.getenv(FIXTURE_DIR_ENV):
        return None  # the fixtures are found by their hash
    try:
        async with asyncio.timeout(FETCH_TIMEOUT):
            return info_hash_of(await http_fetcher(url, ""))
    except Exception as e:
        logger.warning("[manifest] no info-hash from a link: %s: %s", type(e).__name__, e)
        return None


async def save_fetched(repo: LedgerRepository, manifest: Manifest) -> bool:
    """Record a fetched manifest (``torrent_file``); False when the hash
    already has one. Run inside the caller's queue turn."""
    return await repo.save_manifest(manifest, ManifestSource.TORRENT_FILE)
