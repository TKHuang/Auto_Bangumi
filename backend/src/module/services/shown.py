"""What the owner's page showed, checked before a change acts on it.

A change that deletes, rebuilds or rebinds rows (delete a card or a feed,
recreate a feed's cards, unsubscribe, collect a season, rebind a card to
another feed) is the owner's answer to what a page showed them. The page
sends back the versions it showed (``Shown``): each feed and card by id
with its ``version``, and for a feed every card the change would touch
with it (``feed_targets``). The change, inside its queue turn or lane,
reads the same set again (``require``) and goes on only when the ids and
versions are exactly the ones shown; anything else answers 409
``stale_view`` ("the page is out of date, reload and try again") before a
downloader call. A request without versions (a page loaded before this
check existed, or another client) gets the same answer. It then acts only
on what was shown: a card that joined the feed later is left alone.

Versions move with every change of a deciding column (database triggers,
``domain/models/versioning.py``) and ids are never handed out twice
(migration 0017), so a row that changed, or a new row under an old id,
never passes for the one the owner saw.
"""
from __future__ import annotations

import functools
from collections.abc import Iterable
from typing import Literal, Optional

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.repositories.rss import RSSRepository
from module.services.mikan_errors import ServiceError

STALE_VIEW = "stale_view"

#: What a change of a feed does to its cards: ``delete`` removes the feed
#: with every card it reaches (its own and those that match its URL only by
#: ``rss_link``, ``RSSRepository.cascade_delete``); ``recreate`` replaces
#: its own cards only (a card kept after an unsubscribe still names the
#: URL and must not go).
FeedChange = Literal["delete", "recreate"]


class Shown(BaseModel):
    """The rows a page showed, ``id -> version``. A feed comes with every
    card a change of it touches (``feed_targets``)."""

    feeds: dict[int, int] = Field(default_factory=dict)
    cards: dict[int, int] = Field(default_factory=dict)


def stale_view(missing: bool = False, remote: Optional[str] = None) -> ServiceError:
    """409 ``stale_view``. ``remote``: what Mikan already did for this
    request (it answered before the local step found the page stale)."""
    if missing:
        en = "This page was loaded before AutoBangumi checked what it shows. Reload the page and try again."
        zh = "这个页面是旧版本载入的，无法确认画面内容。请重新整理页面后再试。"
    elif remote is not None:
        en = (f"Mikan {remote} the show, but the card changed while Mikan answered; nothing local "
              "was changed. Reload and try again.")
        zh = "Mikan 已处理这部番，但等待回应期间卡片已变更，本地未做任何改动。请重新整理后再试。"
    else:
        en = "What this page shows changed meanwhile; nothing was changed. Reload and try again."
        zh = "画面已过期：期间内容已变更，未做任何改动。请重新整理后再试。"
    data: dict = {"error_type": STALE_VIEW}
    if remote is not None:
        data["remote"] = remote
    return ServiceError(409, STALE_VIEW, en, zh, data)


async def _versions(session: AsyncSession, model, ids: Iterable[int]) -> dict[int, int]:
    ids = sorted({i for i in ids if i is not None})
    if not ids:
        return {}
    rows = await session.execute(select(model.id, model.version).where(model.id.in_(ids)))
    return {row_id: version for row_id, version in rows.all()}


async def feed_targets(
    session: AsyncSession, rss_ids: Iterable[int], change: FeedChange = "delete"
) -> dict[int, list[int]]:
    """Each existing feed with the cards ``change`` of it touches."""
    repo = RSSRepository(session)
    targets: dict[int, list[int]] = {}
    for rss_id in dict.fromkeys(rss_ids):
        if await repo.get_by_id(rss_id) is None:
            continue
        if change == "delete":
            targets[rss_id] = await repo.cascade_bangumi_ids(rss_id)
        else:
            targets[rss_id] = list((await session.execute(
                select(Bangumi.id).where(Bangumi.rss_id == rss_id)
            )).scalars())
    return targets


async def shown_now(
    session: AsyncSession,
    *,
    feeds: Iterable[int] = (),
    cards: Iterable[int] = (),
    change: FeedChange = "delete",
) -> Shown:
    """What a page shows now: ``feeds`` with the cards ``change`` of them
    touches, and ``cards``."""
    targets = await feed_targets(session, feeds, change)
    card_ids = [*cards, *(card for members in targets.values() for card in members)]
    return Shown(
        feeds=await _versions(session, RSSItem, targets),
        cards=await _versions(session, Bangumi, card_ids),
    )


async def require(
    session: AsyncSession,
    shown: Optional[Shown],
    *,
    feeds: Iterable[int] = (),
    cards: Iterable[int] = (),
    change: FeedChange = "delete",
    remote: Optional[str] = None,
    gone_ok: bool = False,
) -> Shown:
    """Inside the turn that acts: the rows a change of ``feeds`` and
    ``cards`` touches now are exactly the ones ``shown``, at the same
    versions. Raises ``stale_view`` otherwise, and when nothing was shown.
    ``gone_ok``: a shown row that no longer exists is left out (deleting
    it again changes nothing); every row there now must still be shown."""
    if shown is None:
        raise stale_view(missing=True, remote=remote)
    now = await shown_now(session, feeds=feeds, cards=cards, change=change)
    if gone_ok:
        shown = Shown(
            feeds={i: v for i, v in shown.feeds.items() if i in now.feeds},
            cards={i: v for i, v in shown.cards.items() if i in now.cards},
        )
    if now != shown:
        raise stale_view(remote=remote)
    return now


def answers_stale_view(route):
    """A route whose change checks ``Shown``: a stale page answers 409."""
    from module.api.response import error_response

    @functools.wraps(route)
    async def wrapper(*args, **kwargs):
        try:
            return await route(*args, **kwargs)
        except ServiceError as exc:
            if exc.error_code != STALE_VIEW:
                raise
            return error_response(exc)

    return wrapper
