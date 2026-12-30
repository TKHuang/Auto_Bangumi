"""One lock per key, dropped when nobody holds or waits for it (the feed
reservations in ``rss_lock`` and the Mikan poster fetches)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field


@dataclass
class _Entry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class KeyedLocks:
    """One ``asyncio.Lock`` per key, dropped when nobody holds or waits."""

    def __init__(self) -> None:
        self._entries: dict[object, _Entry] = {}

    async def acquire(self, key) -> None:
        entry = self._entries.setdefault(key, _Entry())
        entry.users += 1
        try:
            await entry.lock.acquire()
        except BaseException:
            self._leave(key, entry)
            raise

    def release(self, key) -> None:
        entry = self._entries[key]
        entry.lock.release()
        self._leave(key, entry)

    def __len__(self) -> int:
        """Keys held or waited for now."""
        return len(self._entries)

    def in_use(self, key) -> bool:
        """Held or waited for: an ``acquire`` now would wait. A released lock
        with a waiter reads unlocked until the waiter runs."""
        return key in self._entries

    def _leave(self, key, entry: _Entry) -> None:
        entry.users -= 1
        if entry.users == 0:
            del self._entries[key]

    @asynccontextmanager
    async def hold(self, keys: Iterable) -> AsyncIterator[None]:
        held: list = []
        try:
            for key in sorted(set(keys)):
                await self.acquire(key)
                held.append(key)
            yield
        finally:
            for key in reversed(held):
                self.release(key)
