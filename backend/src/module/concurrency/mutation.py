"""The change queue and the downloader lane.

AutoBangumi has one owner and one process. Two locks order every change:

``mutation()``, the change queue: every write of a bangumi rule, a series,
a feed or its binding, a torrent row, a pending item, the merge history or
a version slot runs inside it, and so does the save of a Mikan login the
owner makes and of a logout. One ``asyncio.Lock`` per event loop, so two
changes never overlap and no check goes stale before the write that relies
on it. Its turns are short: reads that decide, the write and its commit.
No network call runs inside it, so a slow downloader never holds up an
edit in the WebUI.

``downloader_lane()``: every call that adds, deletes, moves or renames a
downloader task or file holds it from the read that decides the call
through the write that records it. Inside the lane, the change takes short
queue turns and hands the queue back for each downloader call
(``outside_queue(session)``), so the WebUI's database-only changes (an
edit, an enable, a resolve) go on meanwhile; another downloader change
waits for the lane. With qBittorrent, recording that a task is downloaded
or moved, and moving or deleting the torrent rows that stand for tasks,
happens only in the lane, so a removal that reads there which hashes it
owns sees every task another path could add meanwhile. The removal itself
is written down in that turn and done after it
(``services/download_removal.py``).

The rules:

1. The reads a change decides on, the change and its commit run in one
   queue turn. Never check, leave, then write; a change that must call the
   network in between holds the lane (downloader) or compares what it read
   again inside its next turn (``concurrency/seen.py``).
2. Enter the queue through ``serialized(session)``: it commits what the
   session read so far (no SQLite write may be pending while waiting), and
   inside it every ORM read refreshes the rows it returns
   (``populate_existing``).
3. Network reads (an RSS feed, a Mikan page, a Mikan POST, a search, a
   poster) run outside both, with a timeout; inside the next turn, read
   again what they relied on and change nothing when it moved.
4. Lock order: a feed's reservation (``rss_lock``), a Mikan target
   (``subscription``), the lane, the queue. Taking the lane while holding
   the queue raises: it would wait for a lane holder that waits for the
   queue.
5. Both are re-entrant within one asyncio task; a task it spawns waits.

The guard (``install_mutation_guard``) checks rule 1 inside an HTTP
request or a scheduled job (``checked_entry``): an ORM write of the tables
below outside the queue, and a downloader call that changes tasks or files
outside the lane or inside the queue (``downloader_change``,
``downloader_read``). With ``AB_STRICT_MUTATIONS`` set (the tests) it
raises; otherwise it logs a warning and keeps it for the WebUI
(``queue_warnings``), and the owner's action goes on.

One uvicorn worker runs the app and the scheduler on one event loop, so an
``asyncio.Lock`` is enough; a multi-worker deployment would need a file- or
DB-based lock.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import time
import weakref
from collections import deque
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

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
    "episode_slot",
    "slot_member",
    "version_swap",
    "torrent_manifest",
    "manifest_entry",
    "download_attempt",
    "cloud_file",
    "official_target",
    "ledger_op",
    "ledger_step",
    "legacy_bind_candidate",
    "downloader_add",
    "downloader_removal",
    "mikan_command",
})

#: How long one downloader call may take before the change gives up on it
#: (its result is then unknown: the rows still say what is wanted or owed,
#: and the owner's retry or a tick goes on from there).
DOWNLOADER_TIMEOUT = 180.0


@dataclass
class _Queue:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    owner: asyncio.Task | None = None
    depth: int = 0
    waits: list[float] = field(default_factory=list)

    def held(self) -> bool:
        return self.owner is not None and self.owner is asyncio.current_task()

    async def acquire(self) -> None:
        started = time.monotonic()
        await self.lock.acquire()
        self.waits.append(time.monotonic() - started)
        del self.waits[:-1000]
        self.owner, self.depth = asyncio.current_task(), 1

    def release(self) -> None:
        """Let the next waiter in. Only the task that holds the queue can:
        a task cancelled while it waited to take it again
        (``outside_queue``) holds nothing, and its ``finally`` must not
        let a third task in while another one is inside (Wave 3B H7)."""
        if not self.held():
            return
        self.owner, self.depth = None, 0
        self.lock.release()

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        if self.held():
            self.depth += 1
            try:
                yield
            finally:
                self.depth -= 1
            return
        await self.acquire()
        try:
            yield
        finally:
            self.release()


_queues: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Queue] = weakref.WeakKeyDictionary()
_lanes: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Queue] = weakref.WeakKeyDictionary()


def _of(registry) -> _Queue:
    loop = asyncio.get_running_loop()
    queue = registry.get(loop)
    if queue is None:
        queue = registry[loop] = _Queue()
    return queue


def _queue() -> _Queue:
    return _of(_queues)


def _lane() -> _Queue:
    return _of(_lanes)


def mutation_held() -> bool:
    """Whether the current task holds ``mutation()``."""
    try:
        return _queue().held()
    except RuntimeError:
        return False


def lane_held() -> bool:
    """Whether the current task holds ``downloader_lane()``."""
    try:
        return _lane().held()
    except RuntimeError:
        return False


def mutation_busy() -> bool:
    """Whether any task holds ``mutation()`` now."""
    return _queue().lock.locked()


@asynccontextmanager
async def mutation() -> AsyncIterator[None]:
    """Hold the change queue for the block (re-entrant per task)."""
    async with _queue().hold():
        yield


_busy: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, tuple[asyncio.Task, asyncio.Event]]] = (
    weakref.WeakKeyDictionary()
)


def _busy_cards() -> dict[int, tuple[asyncio.Task, asyncio.Event]]:
    loop = asyncio.get_running_loop()
    cards = _busy.get(loop)
    if cards is None:
        cards = _busy[loop] = {}
    return cards


def _held_by_others(cards: Iterable[int]) -> list[asyncio.Event]:
    me = asyncio.current_task()
    busy = _busy_cards()
    return [busy[c][1] for c in cards if c in busy and busy[c][0] is not me]


async def cards_free(cards: Iterable[int]) -> None:
    """Wait until no other task's downloader change works on ``cards``
    (a change that reads a card before a network call: what it reads then
    is what that change left)."""
    cards = [c for c in cards if c is not None]
    while busy := _held_by_others(cards):
        await busy[0].wait()


@contextmanager
def _working_on(cards: Iterable[int]) -> Iterator[None]:
    """Mark ``cards`` busy for this task until the block ends (a downloader
    change in flight on them)."""
    busy = _busy_cards()
    me = asyncio.current_task()
    mine = [c for c in dict.fromkeys(cards) if c is not None and c not in busy]
    for card in mine:
        busy[card] = (me, asyncio.Event())
    try:
        yield
    finally:
        for card in mine:
            _task, done = busy.pop(card)
            done.set()


@asynccontextmanager
async def downloader_lane(cards: Iterable[int] = ()) -> AsyncIterator[None]:
    """Hold the downloader lane for a change that calls the downloader
    (re-entrant per task). Taken before the queue, never inside it.
    ``cards``: the bangumi it works on; another change of one of them waits
    until this one is done (``serialized(..., cards=)``), so it never lands
    between this change's turns."""
    if mutation_held() and not lane_held():
        raise RuntimeError("downloader_lane() taken inside mutation(); take the lane first")
    async with _lane().hold():
        with _working_on(cards):
            yield


def lane_if(needed: bool, cards: Iterable[int] = ()):
    """The downloader lane when the change calls the downloader, else
    nothing: a change that only writes rows never waits for the downloader."""
    return downloader_lane(cards) if needed else nullcontext()


async def _writes_pending(session: AsyncSession) -> bool:
    if not isinstance(session, AsyncSession):
        return False
    if session.new or session.dirty or session.deleted:
        return True
    if not session.in_transaction():
        return False
    raw = await (await session.connection()).get_raw_connection()
    return bool(getattr(raw.driver_connection, "in_transaction", False))


@asynccontextmanager
async def outside_queue(
    session: Optional[AsyncSession] = None, *, timeout: Optional[float] = DOWNLOADER_TIMEOUT
) -> AsyncIterator[None]:
    """Hand the queue back for a network call (a downloader call inside the
    lane), then take it again; with ``timeout`` the call gives up after
    that many seconds (``TimeoutError``). Nothing may be pending to write:
    commit first, so no SQLite write lock is held while the network
    answers. Reads made before it are refreshed by the next ones (rule 2).
    """
    if session is not None and await _writes_pending(session):
        raise RuntimeError("commit before handing the queue back for a network call")
    queue = _queue()
    depth = queue.depth if queue.held() else 0
    if depth:
        queue.release()
    try:
        if timeout is None:
            yield
        else:
            async with asyncio.timeout(timeout):
                yield
    finally:
        if depth:
            await queue.acquire()
            queue.depth = depth


def recent_waits() -> list[float]:
    """Seconds each of the last ``mutation()`` entries waited (measuring)."""
    return list(_queue().waits)


def recent_lane_waits() -> list[float]:
    """Seconds each of the last ``downloader_lane()`` entries waited."""
    return list(_lane().waits)


@asynccontextmanager
async def serialized(session: AsyncSession, *, cards: Iterable[int] = ()) -> AsyncIterator[None]:
    """``mutation()`` for work on ``session``. Commits what the session did
    so far before it waits (rule 2); already inside, it only nests.

    ``cards``: the bangumi this change touches. While another task's
    downloader change works on one of them (``downloader_lane(cards=)``),
    this one waits for it to finish, then takes its queue turn: the two
    would otherwise interleave on one card (an edit landing between a
    save's file move and its write). Changes of other cards do not wait."""
    if mutation_held():
        async with mutation():
            yield
        return
    await session.commit()
    cards = [c for c in cards if c is not None]
    queue = _queue()
    while True:
        await cards_free(cards)
        await queue.acquire()
        if not _held_by_others(cards):
            break
        queue.release()
    try:
        yield
    finally:
        queue.release()


@asynccontextmanager
async def changing(
    session: AsyncSession, *, cards: Iterable[int] = (), downloader: bool = False
) -> AsyncIterator[None]:
    """One change of ``cards``: in the downloader lane when it calls the
    downloader (marking the cards busy meanwhile), then in the queue once
    no other downloader change works on them."""
    cards = [c for c in cards if c is not None]
    async with lane_if(downloader, cards), serialized(session, cards=cards):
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


_warnings: deque[dict] = deque(maxlen=50)


def queue_warnings() -> list[dict]:
    """The last changes that ran outside their queue in production (the
    WebUI shows them; the log has each one too)."""
    return list(_warnings)


def _violation(message: str) -> None:
    if _strict():
        raise MutationOutsideLock(message)
    logger.warning("[mutation] %s", message)
    _warnings.append({"at": datetime.now(timezone.utc).isoformat(), "message": message})


def _report(tables: set[str]) -> None:
    entry = _checked.get()
    if entry is None or mutation_held():
        return
    _violation(f"{entry} wrote {', '.join(sorted(tables))} outside mutation()")


def _check_downloader_call(name: str, *, changes: bool) -> None:
    entry = _checked.get()
    if entry is None:
        return
    if mutation_held():
        _violation(f"{entry} called the downloader ({name}) inside mutation()")
    elif changes and not lane_held():
        _violation(f"{entry} changed downloader tasks ({name}) outside downloader_lane()")


def downloader_change(fn):
    """Mark a downloader method that adds, deletes, moves or renames a task
    or a file: inside a checked entry it runs in the lane, outside the queue."""
    @functools.wraps(fn)
    async def checked(*args, **kwargs):
        _check_downloader_call(fn.__name__, changes=True)
        return await fn(*args, **kwargs)
    return checked


def downloader_read(fn):
    """Mark a downloader method that only reads: never inside the queue."""
    @functools.wraps(fn)
    async def checked(*args, **kwargs):
        _check_downloader_call(fn.__name__, changes=False)
        return await fn(*args, **kwargs)
    return checked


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


class _YieldingDownloader:
    """A downloader whose every call runs ``outside_queue(session)``: the
    change queue is handed back while it answers (with the downloader
    timeout) and taken again after. A change that runs in the lane and
    calls the downloader between its queue turns uses it, so no call site
    can hold the queue through a slow downloader."""

    def __init__(self, inner, session: AsyncSession):
        self._inner = inner
        self._session = session

    def __getattr__(self, name: str):
        attr = getattr(self._inner, name)
        if not callable(attr) or not asyncio.iscoroutinefunction(attr):
            return attr
        return _YieldingCall(attr, self._session)


class _YieldingCall:
    """One downloader coroutine method run outside the queue; any other
    attribute reads through (a mock's ``capabilities``)."""

    def __init__(self, call, session: AsyncSession):
        self._call = call
        self._session = session
        functools.update_wrapper(self, call)

    async def __call__(self, *args, **kwargs):
        async with outside_queue(self._session):
            return await self._call(*args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._call, name)


def yielding(downloader, session: AsyncSession):
    """``downloader`` that hands the change queue back for each call."""
    if isinstance(downloader, _YieldingDownloader) and downloader._session is session:
        return downloader
    return _YieldingDownloader(downloader, session)
