"""Process-wide per-bangumi and per-info-hash locks.

The RSS refresh holds a bangumi's lock from the fresh read of a torrent
through its submit and the commit that records it. Disabling, deleting or
moving that bangumi's downloader tasks takes the same lock before it reads
the tasks to act on, so it waits for at most one in-flight submit and then
sees the torrent that submit recorded.

One info-hash may belong to two bangumi (one torrent row each); they share
one downloader task. A delete of a bangumi's tasks holds ``hash_locks`` of
the hashes it deletes from the moment it decides they are its own alone
through the downloader call, and ``download_submit.submit`` holds the same
locks around its downloader call. So a submit of the same hash for another
bangumi either lands first (and the delete sees that bangumi's row and keeps
the task) or after the delete (and adds the task again). Take hash locks
after any bangumi lock, never the other way round.

A series lock (``series_locks``) makes "no other card the WebUI lists holds
this show" true from the check through the commit that relies on it: an
enable of a hidden card and a merge undo of the same show each hold it, so
two cards of one show can never both come back. Take it last, after any
bangumi lock, and await nothing but the database inside it.

One uvicorn worker runs the app and the scheduler on one event loop, so an
``asyncio.Lock`` is enough. A multi-worker deployment would need a file- or
DB-based lock.
"""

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

    def locked(self, key) -> bool:
        entry = self._entries.get(key)
        return entry is not None and entry.lock.locked()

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


_bangumi = KeyedLocks()
_hashes = KeyedLocks()
_series = KeyedLocks()


@asynccontextmanager
async def bangumi_locks(bangumi_ids: Iterable[int]) -> AsyncIterator[None]:
    """Hold the lock of every bangumi in ``bangumi_ids`` for the block.

    Taken in id order, so two callers that need overlapping sets cannot
    deadlock. Never enter it with an SQLite write pending: the holder may
    need that write lock before it lets go.
    """
    async with _bangumi.hold(bangumi_ids):
        yield


def bangumi_locked(bangumi_id: int) -> bool:
    """Whether someone holds the bangumi's lock now (tests and asserts)."""
    return _bangumi.locked(bangumi_id)


@asynccontextmanager
async def hash_locks(hashes: Iterable[str]) -> AsyncIterator[None]:
    """Hold the lock of every info-hash in ``hashes`` (any case) for the
    block, in sorted order. Never enter it with an SQLite write pending, and
    never take a bangumi lock inside it."""
    async with _hashes.hold(h.lower() for h in hashes if h):
        yield


@asynccontextmanager
async def series_locks(series_ids: Iterable[int]) -> AsyncIterator[None]:
    """Hold the lock of every series in ``series_ids`` for the block, in
    sorted order. The innermost lock: take it after any bangumi lock, and
    never take another lock inside it."""
    async with _series.hold(series_ids):
        yield
