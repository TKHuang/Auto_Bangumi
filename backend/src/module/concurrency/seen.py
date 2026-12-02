"""What a network read relied on, checked again inside the change queue.

The read-network-write shape every slow change uses (the scheduled refresh,
a backfill, a season collect, a feed recreate, a poster, adding a feed):

1. ``look(session, feeds=..., cards=..., series=...)`` before the network
   call: the rows it relies on, each by id with the columns that decide
   what the result may change.
2. The network call, outside the queue, with a timeout.
3. Inside the next queue turn, ``still(session, seen)``: the same rows
   with the same values, else the result is dropped (``Stale``) and
   nothing local changes; the next run or the owner tries again.

Ids are never handed out twice (migration 0017), so a row that went and
came back under the same id cannot pass for the one that was read.
``fetch_then_change`` runs the three steps.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Optional, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import mutation_held, serialized
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series

#: The columns that decide what a network result may change. ``version``
#: moves with every change of a deciding column (``domain/models/
#: versioning.py``), so a card whose filter, folder or feed changed while
#: the network answered does not hold either (Wave 3B H6).
_FACTS: dict[str, tuple[Any, tuple]] = {
    "feed": (RSSItem, (RSSItem.version, RSSItem.url, RSSItem.enabled, RSSItem.aggregate)),
    "card": (Bangumi, (
        Bangumi.version, Bangumi.series_id, Bangumi.mikan_subgroup_id, Bangumi.rss_id,
        Bangumi.deleted, Bangumi.active, Bangumi.pending_review, Bangumi.rss_link,
    )),
    "series": (Series, (
        Series.version, Series.mikan_bangumi_id, Series.canonical_title, Series.season, Series.root_path,
    )),
}

#: How long a network read for a change may take (an RSS feed, a search,
#: a poster); the change is dropped after that.
NETWORK_TIMEOUT = 120.0

T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True)
class Seen:
    """The rows a network call relied on: ``(kind, id) -> values`` (None
    for a row that was not there)."""

    rows: tuple[tuple[str, int, Optional[tuple]], ...] = ()

    def __add__(self, other: "Seen") -> "Seen":
        return Seen(self.rows + other.rows)

    def ids(self, kind: str) -> list[int]:
        return [row_id for k, row_id, _ in self.rows if k == kind]

    def value(self, kind: str, row_id: int, column: str) -> Any:
        """The value ``column`` had when it was looked at; None for a row
        that was not there."""
        names = [c.key for c in _FACTS[kind][1]]
        for k, i, facts in self.rows:
            if k == kind and i == row_id:
                return None if facts is None else facts[names.index(column)]
        raise KeyError((kind, row_id))


class Stale:
    """What ``fetch_then_change`` returns when a row it relied on moved
    while the network answered. Nothing local changed."""

    def __init__(self, what: str = ""):
        self.what = what

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"Stale({self.what!r})"


async def _facts(session: AsyncSession, kind: str, ids: Iterable[int]) -> dict[int, tuple]:
    ids = [i for i in ids if i is not None]
    if not ids:
        return {}
    model, columns = _FACTS[kind]
    stmt = select(model.id, *columns).where(model.id.in_(ids))
    return {row[0]: tuple(row[1:]) for row in (await session.execute(stmt)).all()}


async def look(
    session: AsyncSession,
    *,
    feeds: Iterable[int] = (),
    cards: Iterable[int] = (),
    series: Iterable[int] = (),
) -> Seen:
    """The current values of the rows a network call will rely on."""
    rows: list[tuple[str, int, Optional[tuple]]] = []
    for kind, ids in (("feed", feeds), ("card", cards), ("series", series)):
        ids = [i for i in dict.fromkeys(ids) if i is not None]
        found = await _facts(session, kind, ids)
        rows += [(kind, i, found.get(i)) for i in ids]
    return Seen(tuple(rows))


async def still(session: AsyncSession, seen: Seen) -> bool:
    """Every row of ``seen`` is there (or still missing) with the same
    values. Read inside the queue turn that acts on the network result."""
    for kind in _FACTS:
        wanted = {row_id: facts for k, row_id, facts in seen.rows if k == kind}
        if not wanted:
            continue
        found = await _facts(session, kind, wanted)
        if any(found.get(row_id) != facts for row_id, facts in wanted.items()):
            return False
    return True


async def fetch_then_change(
    session: AsyncSession,
    seen: Seen,
    fetch: Callable[[], Awaitable[T]],
    change: Callable[[T], Awaitable[R]],
    *,
    timeout: Optional[float] = NETWORK_TIMEOUT,
    what: str = "",
) -> R | Stale:
    """Fetch outside the queue (giving up after ``timeout``), then, in one
    queue turn, run ``change`` on the result only while ``seen`` still
    holds. ``fetch`` errors propagate; nothing local changed then."""
    if mutation_held():
        raise RuntimeError("fetch_then_change fetches outside mutation(); call it outside")
    await session.commit()
    if timeout is None:
        result = await fetch()
    else:
        async with asyncio.timeout(timeout):
            result = await fetch()
    async with serialized(session):
        if not await still(session, seen):
            return Stale(what)
        return await change(result)
