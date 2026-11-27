"""Per-RSS asyncio lock registry with skip-if-held semantics (spec §9.1).

RSS refresh (cron) and manual refresh API share this registry. If a refresh
is already running for an rss_id, new attempts return None instead of
queueing — the caller logs and skips.

A re-subscribe (``collector.subscribe``) waits for the feed's lock with
``hold`` and keeps it until it finishes, so a refresh skips the feed
meanwhile. The lock lives in memory: a restart can never leave a feed
marked as being recreated. Take it before any bangumi lock.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional


class RssLockRegistry:
    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}
        self._registry_mutex = asyncio.Lock()

    async def try_acquire(self, rss_id: int) -> Optional[asyncio.Lock]:
        """Return the acquired lock on success, or None if already held.

        Caller is responsible for calling `.release()` exactly once.
        """
        async with self._registry_mutex:
            lock = self._locks.setdefault(rss_id, asyncio.Lock())
            if lock.locked():
                return None
            await lock.acquire()
            return lock

    @asynccontextmanager
    async def hold(self, rss_id: int) -> AsyncIterator[None]:
        """Wait for the feed's lock and hold it for the ``async with`` body."""
        async with self._registry_mutex:
            lock = self._locks.setdefault(rss_id, asyncio.Lock())
        async with lock:
            yield


_shared: Optional[RssLockRegistry] = None


def shared_rss_locks() -> RssLockRegistry:
    """The one registry the refresh, the re-subscribe and the enrichment
    retry share (the app runs as one uvicorn worker)."""
    global _shared
    if _shared is None:
        _shared = RssLockRegistry()
    return _shared
