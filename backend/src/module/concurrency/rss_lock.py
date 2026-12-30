"""Per-RSS asyncio lock registry with skip-if-held semantics (spec §9.1).

RSS refresh (cron) and manual refresh API share this registry. If a refresh
is already running for an rss_id, new attempts return None instead of
queueing — the caller logs and skips.

A re-subscribe (``collector.subscribe``) waits for the feed's lock with
``hold`` and keeps it until it finishes, so a refresh skips the feed
meanwhile. The lock lives in memory: a restart can never leave a feed
marked as being recreated. Take it before the lane and the queue: ``hold``
raises inside either, where it could wait for a holder that waits for them.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

from module.concurrency.keyed_locks import KeyedLocks
from module.concurrency.mutation import lane_held, mutation_held


class _HeldFeed:
    """A feed lock ``try_acquire`` took; ``release`` it exactly once."""

    def __init__(self, locks: KeyedLocks, rss_id: int) -> None:
        self._locks = locks
        self._rss_id = rss_id

    def release(self) -> None:
        self._locks.release(self._rss_id)


class RssLockRegistry:
    """One lock per feed, dropped when nobody holds or waits for it."""

    def __init__(self) -> None:
        self._locks = KeyedLocks()

    async def try_acquire(self, rss_id: int) -> Optional[_HeldFeed]:
        """Return the acquired lock on success, or None if already held or
        waited for; it never waits.

        Caller is responsible for calling `.release()` exactly once.
        """
        if self._locks.in_use(rss_id):
            return None
        await self._locks.acquire(rss_id)
        return _HeldFeed(self._locks, rss_id)

    @asynccontextmanager
    async def hold(self, rss_id: int) -> AsyncIterator[None]:
        """Wait for the feed's lock and hold it for the ``async with`` body."""
        if lane_held() or mutation_held():
            raise RuntimeError(
                "take a feed's reservation before the downloader lane and the change queue"
            )
        async with self._locks.hold([rss_id]):
            yield

    def held_count(self) -> int:
        """Feeds whose lock is held or waited for now."""
        return len(self._locks)


_shared: Optional[RssLockRegistry] = None


def shared_rss_locks() -> RssLockRegistry:
    """The one registry the refresh, the re-subscribe and the enrichment
    retry share (the app runs as one uvicorn worker)."""
    global _shared
    if _shared is None:
        _shared = RssLockRegistry()
    return _shared
