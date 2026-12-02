"""The one queue every change waits in.

AutoBangumi has one owner and one process. Every change to a bangumi rule,
a series, a feed or its binding, a torrent row, a pending item, the merge
history, a downloader task or a file runs inside ``mutation()``: one
``asyncio.Lock`` per event loop, so two changes never overlap and no check
can go stale before the write that relies on it.

The rules:

1. The reads a change decides on, the change and its commit run in one
   ``mutation()`` block. Never check, leave, then write.
2. Enter it through ``serialized(session)``: it commits what the session
   read so far (no SQLite write may be pending while waiting: the holder
   may need the write lock), and inside it every ORM read refreshes the
   rows it returns (``populate_existing``), so a row loaded before the wait
   shows what is committed now.
3. Network reads (an RSS feed, a Mikan page, a Mikan subscribe POST) run
   outside. Inside, read again what they relied on and change nothing when
   it moved (report it; the owner looks again).
4. Downloader calls that add, delete, move or rename tasks or files run
   inside: they are the change.
5. It is re-entrant within one asyncio task, so a service that takes it can
   call another that does. A task it spawns is another task and waits.
6. A feed's lock (``rss_lock``) is a reservation a refresh skips; take it
   before ``mutation()`` and never wait for one inside (``try_acquire`` is
   fine).

``install_mutation_guard`` makes rule 1 checkable: inside an HTTP request or
a scheduled job (``checked_entry``), a flush or an ORM insert, update or
delete of the tables above outside ``mutation()`` raises
``MutationOutsideLock`` when ``AB_STRICT_MUTATIONS`` is set (the tests set
it) and logs an error otherwise.

One uvicorn worker runs the app and the scheduler on one event loop, so an
``asyncio.Lock`` is enough; a multi-worker deployment would need a file- or
DB-based lock.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import weakref
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import UpdateBase

logger = logging.getLogger(__name__)

GUARDED_TABLES = frozenset({
    "bangumi",
    "series",
    "rssitem",
    "torrent",
    "pending_torrent_enrichment",
    "bangumi_merge_history",
})


@dataclass
class _Queue:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    owner: asyncio.Task | None = None
    depth: int = 0
    waits: list[float] = field(default_factory=list)


_queues: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Queue] = weakref.WeakKeyDictionary()


def _queue() -> _Queue:
    loop = asyncio.get_running_loop()
    queue = _queues.get(loop)
    if queue is None:
        queue = _queues[loop] = _Queue()
    return queue


def mutation_held() -> bool:
    """Whether the current task holds ``mutation()``."""
    try:
        queue = _queue()
    except RuntimeError:
        return False
    return queue.owner is not None and queue.owner is asyncio.current_task()


def mutation_busy() -> bool:
    """Whether any task holds ``mutation()`` now."""
    return _queue().lock.locked()


@asynccontextmanager
async def mutation() -> AsyncIterator[None]:
    """Hold the one change queue for the block (re-entrant per task)."""
    queue = _queue()
    task = asyncio.current_task()
    if queue.owner is task and task is not None:
        queue.depth += 1
        try:
            yield
        finally:
            queue.depth -= 1
        return
    started = time.monotonic()
    await queue.lock.acquire()
    queue.waits.append(time.monotonic() - started)
    del queue.waits[:-1000]
    queue.owner, queue.depth = task, 1
    try:
        yield
    finally:
        queue.owner, queue.depth = None, 0
        queue.lock.release()


def recent_waits() -> list[float]:
    """Seconds each of the last ``mutation()`` entries waited (measuring)."""
    return list(_queue().waits)


@asynccontextmanager
async def serialized(session: AsyncSession) -> AsyncIterator[None]:
    """``mutation()`` for work on ``session``. Commits what the session did
    so far before it waits (rule 2); already inside, it only nests."""
    if not mutation_held():
        await session.commit()
    async with mutation():
        yield


# ---------------------------------------------------------------- the guard

_checked: ContextVar[str | None] = ContextVar("mutation_checked_entry", default=None)


class MutationOutsideLock(RuntimeError):
    """A guarded table was written outside ``mutation()``."""


@contextmanager
def checked_entry(name: str) -> Iterator[None]:
    """Mark the work below (an HTTP request, a scheduled job) as one whose
    writes must run inside ``mutation()``."""
    token = _checked.set(name)
    try:
        yield
    finally:
        _checked.reset(token)


def _strict() -> bool:
    return os.getenv("AB_STRICT_MUTATIONS", "") not in ("", "0")


def _report(tables: set[str]) -> None:
    entry = _checked.get()
    if entry is None or mutation_held():
        return
    message = f"{entry} wrote {', '.join(sorted(tables))} outside mutation()"
    if _strict():
        raise MutationOutsideLock(message)
    logger.error("[mutation] %s", message)


def _tables_of_flush(session: Session) -> set[str]:
    tables: set[str] = set()
    for obj in (*session.new, *session.deleted, *session.dirty):
        name = getattr(obj, "__tablename__", None)
        if name in GUARDED_TABLES and (obj in session.new or obj in session.deleted or session.is_modified(obj)):
            tables.add(name)
    return tables


def _before_flush(session: Session, _context, _instances) -> None:
    tables = _tables_of_flush(session)
    if tables:
        _report(tables)


def _do_orm_execute(state) -> None:
    statement = state.statement
    if isinstance(statement, UpdateBase):
        table = getattr(getattr(statement, "table", None), "name", None)
        if table in GUARDED_TABLES:
            _report({table})
        return
    if state.is_select and mutation_held() and not state.session.dirty:
        state.update_execution_options(populate_existing=True)


_installed = False


def install_mutation_guard() -> None:
    """Check every session's writes (idempotent)."""
    global _installed
    if _installed:
        return
    event.listen(Session, "before_flush", _before_flush)
    event.listen(Session, "do_orm_execute", _do_orm_execute)
    _installed = True
