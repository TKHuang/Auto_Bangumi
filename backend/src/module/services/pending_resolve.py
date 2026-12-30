"""Resolve one row of the pending_torrent_enrichment queue.

The scheduled drain (``scheduler/jobs/enrichment_retry.py``) runs it for
every queued row, the pending page's Retry for the one the owner clicked.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.keyed_locks import KeyedLocks
from module.concurrency.mutation import serialized
from module.concurrency.rss_lock import shared_rss_locks
from module.domain.models.pending_enrichment import PendingTorrentEnrichment
from module.domain.parser.title_parser import TitleParser
from module.mikan.parser import MikanRef
from module.repositories.rss import RSSRepository
from module.services.pending_enrichment import PendingEnrichmentService
from module.services.pipeline.rss_pipeline import FeedItem, finalize_resolved_item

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
    """Mikan named the show and the row left the queue. ``stored``: the
    torrent is stored under the show's rule; False when that rule is disabled
    or its filter excludes the torrent."""

    mikan_bangumi_id: int
    mikan_subgroup_id: int
    stored: bool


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
        stored = await finalize_resolved_item(session, item=item, mikan_ref=ref)
    except Exception as exc:
        logger.exception("[pending_resolve] finalize failed for %s: %s", info_hash, exc)
        await session.rollback()
        return StillPending(f"finalize_failed: {type(exc).__name__}: {exc}")
    logger.debug("[pending_resolve] %s resolved and persisted", info_hash)
    return Resolved(
        ref.mikan_bangumi_id,
        ref.mikan_subgroup_id,
        stored=stored,
    )


async def _feed_item(session: AsyncSession, row: PendingTorrentEnrichment) -> Optional[FeedItem]:
    """The feed item ``row`` was queued from; None when its feed is gone."""
    rss = await RSSRepository(session).get_by_id(row.rss_id)
    if rss is None:
        return None
    title, season, poster = await asyncio.to_thread(_parse_torrent_title, row.raw_name)
    return FeedItem(
        info_hash=row.info_hash,
        raw_name=row.raw_name,
        homepage=row.homepage or None,
        url=row.url,
        rss_id=row.rss_id,
        published_at=row.published_at,
        rss_link=rss.url,
        parsed_title=title,
        parsed_season=season,
        parsed_poster=poster,
    )


def _parse_torrent_title(torrent_name: str) -> tuple[str, int, Optional[str]]:
    """The title, season and poster in the name; the raw name and season 1
    when it does not parse, so a malformed row can still be resolved."""
    try:
        parsed = TitleParser().raw_parser(torrent_name)
    except Exception:
        parsed = None
    if not parsed:
        return torrent_name, 1, None
    return (
        parsed.official_title or torrent_name,
        parsed.season or 1,
        getattr(parsed, "poster_link", None),
    )
