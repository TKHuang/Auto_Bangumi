"""Resolve one row of the pending_torrent_enrichment queue.

``resolve_pending_row`` asks Mikan for its show: the scheduled drain
(``scheduler/jobs/enrichment_retry.py``) for every queued row, the pending
page's Retry for the one the owner clicked. ``resolve_with_mikan_url`` takes
the show from the owner. Both store the torrent the same way and answer the
same ``StoreOutcome``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.keyed_locks import KeyedLocks
from module.concurrency.mutation import serialized
from module.concurrency.rss_lock import shared_rss_locks
from module.domain.models.bangumi import Bangumi
from module.domain.models.pending_enrichment import PendingTorrentEnrichment
from module.mikan.parser import (
    MikanRef,
    build_canonical_bangumi_url,
    build_season_rss_url,
    parse_canonical_bangumi_url,
)
from module.repositories.bangumi import BangumiRepository
from module.repositories.mikan_ref import MikanEpisodeRefRepository
from module.repositories.rss import RSSRepository
from module.services.bangumi_rules import revive_for_subscribe
from module.services.identity_resolver import resolve_series_for_rss
from module.services.pending_enrichment import PendingEnrichmentService
from module.services.pipeline.rss_pipeline import (
    FeedItem,
    StoreOutcome,
    create_card,
    feed_item,
    finalize_resolved_item,
    store_in_card,
)

logger = logging.getLogger(__name__)

_resolving = KeyedLocks()
"""Per feed, the one resolve in flight. The others of the feed wait for it, so
a feed lock none of them gets is held by a refresh or a re-subscribe."""


@dataclass(frozen=True)
class QueuedRow:
    """Which queued row to resolve: another feed can queue the same hash
    after this row went."""

    info_hash: str
    rss_id: int
    first_seen_at: datetime

    @classmethod
    def of(cls, row: PendingTorrentEnrichment) -> "QueuedRow":
        return cls(row.info_hash, row.rss_id, row.first_seen_at)


@dataclass(frozen=True)
class Resolved:
    """Mikan named the show and the row left the queue."""

    mikan_bangumi_id: int
    mikan_subgroup_id: int
    outcome: StoreOutcome


@dataclass(frozen=True)
class StillPending:
    """The row stays queued with one more attempt and this error."""

    error: str


@dataclass(frozen=True)
class Gone:
    """The row left the queue, or another feed's row took its hash, while
    Mikan was asked. Nothing changed."""


@dataclass(frozen=True)
class Busy:
    """The row's feed is being refreshed or re-created. Mikan was not asked
    and no attempt counted."""


async def resolve_pending_row(
    session: AsyncSession, queued: QueuedRow, *, mikan_resolver: Any
) -> Resolved | StillPending | Gone | Busy:
    """Ask Mikan for ``queued``'s show, then store its bangumi and torrent and
    remove the row, or count the attempt on it. Commits.

    ``mikan_resolver``: any object with a ``resolve(info_hash)`` coroutine.

    The feed's lock (``shared_rss_locks``) is held throughout, so the refresh
    pipeline cannot queue the torrent again right after this removed it.
    Mikan is asked outside the change queue; what it answered is recorded in
    one turn of it, on the row as it is then. A resolve of the same feed in
    flight is waited for; a refresh or re-subscribe of it answers ``Busy``.
    """
    await session.commit()  # no wait for the feed keeps a database connection
    async with _resolving.hold([queued.rss_id]):
        lock = await shared_rss_locks().try_acquire(queued.rss_id)
        if lock is None:
            logger.debug(
                "[pending_resolve] %s skipped: rss_id=%d is being refreshed or recreated",
                queued.info_hash, queued.rss_id,
            )
            return Busy()
        try:
            return await _resolve(session, queued, mikan_resolver)
        finally:
            lock.release()


async def _resolve(
    session: AsyncSession, queued: QueuedRow, mikan_resolver: Any
) -> Resolved | StillPending | Gone:
    async with serialized(session):
        if await _queued_row(session, queued) is None:
            return Gone()
    ref: Optional[MikanRef] = None
    error = "resolver returned None"
    try:
        ref = await mikan_resolver.resolve(queued.info_hash)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.warning("[pending_resolve] %s failed: %s", queued.info_hash, error)
    async with serialized(session):
        row = await _queued_row(session, queued)
        if row is None:
            return Gone()
        outcome = StillPending(error) if ref is None else await _finalize(session, row, ref)
        if isinstance(outcome, StillPending):
            await PendingEnrichmentService(session).mark_attempted(
                queued.info_hash, error=outcome.error
            )
        await session.commit()
        return outcome


async def _queued_row(session: AsyncSession, queued: QueuedRow) -> Optional[PendingTorrentEnrichment]:
    """``queued`` as it is now; None when it left the queue."""
    row = await PendingEnrichmentService(session).get(queued.info_hash)
    return row if row is not None and QueuedRow.of(row) == queued else None


async def _finalize(
    session: AsyncSession, row: PendingTorrentEnrichment, ref: MikanRef
) -> Resolved | StillPending:
    info_hash = row.info_hash
    item = await _feed_item(session, row)
    if item is None:
        return StillPending(f"rss_id={row.rss_id} no longer exists")
    try:
        outcome = await finalize_resolved_item(session, item=item, mikan_ref=ref)
    except Exception as exc:
        logger.exception("[pending_resolve] finalize failed for %s: %s", info_hash, exc)
        await session.rollback()
        return StillPending(f"finalize_failed: {type(exc).__name__}: {exc}")
    logger.info("[pending_resolve] %s: %s", item.raw_name, outcome)
    return Resolved(ref.mikan_bangumi_id, ref.mikan_subgroup_id, outcome)


async def _feed_item(session: AsyncSession, row: PendingTorrentEnrichment) -> Optional[FeedItem]:
    """The feed item ``row`` was queued from; None when its feed is gone."""
    rss = await RSSRepository(session).get_by_id(row.rss_id)
    if rss is None:
        return None
    return feed_item(
        info_hash=row.info_hash,
        raw_name=row.raw_name,
        homepage=row.homepage or None,
        url=row.url,
        rss_id=row.rss_id,
        rss_link=rss.url,
        published_at=row.published_at,
    )


@dataclass(frozen=True)
class ResolvedPending:
    bangumi_id: int
    mikan_bangumi_url: str
    short_circuited: bool
    outcome: StoreOutcome


@dataclass(frozen=True)
class PendingChanged:
    """The queued row under the hash is not the one the owner looked at (it
    went and another feed queued the same hash). Nothing was changed."""

    rss_id: int
    first_seen_at: Optional[str]


def _seen_at(row: PendingTorrentEnrichment) -> Optional[str]:
    return row.first_seen_at.isoformat() if row.first_seen_at else None


def seen_pending(row: PendingTorrentEnrichment) -> dict[str, Any]:
    """The ``expect_*`` arguments naming ``row`` as the owner saw it."""
    return {"expect_rss_id": row.rss_id, "expect_first_seen_at": _seen_at(row)}


async def resolve_with_mikan_url(
    session: AsyncSession,
    info_hash: str,
    mikan_bangumi_url: str,
    title: str,
    season: int,
    *,
    expect_rss_id: int,
    expect_first_seen_at: str,
) -> ResolvedPending | PendingChanged | None:
    """The owner names the Mikan show and subgroup of a queued torrent
    (``https://mikanani.me/Home/Bangumi/<id>#<subgroup>``). None when the
    URL is not of that form or nothing is queued under ``info_hash``.

    ``expect_rss_id`` / ``expect_first_seen_at``: the queued row the owner
    saw (``GET /pending-resolution``), both required. When the row under
    the hash now is another one, nothing changes and ``PendingChanged``
    says what is queued.

    The torrent is stored under the show's card (``_card_for_owner``), the
    show is kept as the torrent's own (``mikan_episode_ref`` ``owner``), so
    a refresh that gets no answer from Mikan does not queue it again, and the
    queued row goes. All of it, from the read of the queued row through the
    commit, is one change (``mutation()``). Commits."""
    ids = parse_canonical_bangumi_url(mikan_bangumi_url)
    if ids is None:
        return None
    ref = MikanRef(mikan_bangumi_id=ids[0], mikan_subgroup_id=ids[1], canonical_title=title)
    queue = PendingEnrichmentService(session)

    async with serialized(session):
        row = await queue.get(info_hash)
        if row is None:
            return None
        if row.rss_id != expect_rss_id or _seen_at(row) != expect_first_seen_at:
            return PendingChanged(row.rss_id, _seen_at(row))
        item = await _feed_item(session, row)
        if item is None:
            # The feed was deleted; its queue goes with it.
            await queue.remove(info_hash)
            await session.commit()
            return None
        card, was_there = await _card_for_owner(session, item, ref, season)
        outcome = await store_in_card(session, card, item=item, mikan_ref=ref)
        await MikanEpisodeRefRepository(session).upsert(
            info_hash, "owner", mikan_bangumi_id=ref.mikan_bangumi_id,
            mikan_subgroup_id=ref.mikan_subgroup_id, canonical_title=title,
        )
        await queue.remove(info_hash)
        resolved = ResolvedPending(card.id, build_canonical_bangumi_url(*ids), was_there, outcome)
        await session.commit()
        return resolved


async def _card_for_owner(
    session: AsyncSession, item: FeedItem, ref: MikanRef, season: int
) -> tuple[Bangumi, bool]:
    """The card of the show and subgroup the owner named, and whether it was
    there and on already. The show is found by its Mikan id (never a title
    fallback series). In order: the card bound to its page URL, the enabled
    card of the show and subgroup, the show's tombstone brought back on
    (``revive_for_subscribe``: same id and settings, as any explicit
    subscribe), or a new card, which waits for no review. It is stamped with
    the URL."""
    mikan_id, subgroup_id = ref.mikan_bangumi_id, ref.mikan_subgroup_id
    canonical = build_canonical_bangumi_url(mikan_id, subgroup_id)
    repo = BangumiRepository(session)

    bound = await repo.get_by_mikan_bangumi_url(canonical)
    if bound is not None:
        if bound.mikan_subgroup_id == subgroup_id and bound.series.mikan_bangumi_id == mikan_id:
            return bound, True
        # A URL left on a card of another show or subgroup names nothing.
        bound.mikan_bangumi_url = None
        await session.flush()

    series = (await resolve_series_for_rss(
        session,
        rss_link=canonical,
        parsed_title=ref.canonical_title,
        parsed_season=season,
        mikan_ref=ref,
    )).series
    card = await repo.get_by_series_and_subgroup(series.id, subgroup_id)
    was_there = card is not None
    if card is None:
        revived = await revive_for_subscribe(
            session, series.id, subgroup_id, rss_id=item.rss_id,
            rss_link_of=lambda sg: build_season_rss_url(mikan_id, sg),
            group_name=item.parsed_group_name,
        )
        card = await repo.get_by_id(revived[0]) if revived else None
    if card is None:
        card = await create_card(session, series.id, item=item, mikan_ref=ref, added=True)
    if not card.mikan_bangumi_url:
        card.mikan_bangumi_url = canonical
    return card, was_there
