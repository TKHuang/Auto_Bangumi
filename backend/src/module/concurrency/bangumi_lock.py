"""Process-wide per-bangumi locks.

The RSS refresh holds a bangumi's lock from the fresh read of a torrent
through its submit and the commit that records it. Disabling, deleting or
moving that bangumi's downloader tasks takes the same lock before it reads
the tasks to act on, so it waits for at most one in-flight submit and then
sees the torrent that submit recorded.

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


_entries: dict[int, _Entry] = {}


async def _acquire(bangumi_id: int) -> None:
    entry = _entries.setdefault(bangumi_id, _Entry())
    entry.users += 1
    try:
        await entry.lock.acquire()
    except BaseException:
        _leave(bangumi_id, entry)
        raise


def _release(bangumi_id: int) -> None:
    entry = _entries[bangumi_id]
    entry.lock.release()
    _leave(bangumi_id, entry)


def _leave(bangumi_id: int, entry: _Entry) -> None:
    entry.users -= 1
    if entry.users == 0:
        del _entries[bangumi_id]


@asynccontextmanager
async def bangumi_locks(bangumi_ids: Iterable[int]) -> AsyncIterator[None]:
    """Hold the lock of every bangumi in ``bangumi_ids`` for the block.

    Taken in id order, so two callers that need overlapping sets cannot
    deadlock. Never enter it with an SQLite write pending: the holder may
    need that write lock before it lets go.
    """
    held: list[int] = []
    try:
        for bangumi_id in sorted(set(bangumi_ids)):
            await _acquire(bangumi_id)
            held.append(bangumi_id)
        yield
    finally:
        for bangumi_id in reversed(held):
            _release(bangumi_id)
