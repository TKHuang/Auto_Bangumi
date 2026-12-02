"""Service layer for pending_torrent_enrichment queue.

The queue holds torrents we couldn't resolve to a Mikan ID at fetch time.
A scheduled drain job re-tries each entry; success removes the row,
failure increments attempt_count + records last_error.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.pending_enrichment import PendingTorrentEnrichment


class PendingEnrichmentService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def enqueue(
        self,
        *,
        info_hash: str,
        raw_name: str,
        homepage: Optional[str],
        url: str,
        rss_id: int,
        published_at: Optional[datetime],
    ) -> None:
        """Insert or ignore (info_hash is PK). Idempotent on duplicate hash."""
        stmt = sqlite_insert(PendingTorrentEnrichment).values(
            info_hash=info_hash,
            raw_name=raw_name,
            homepage=homepage or "",
            url=url,
            rss_id=rss_id,
            published_at=published_at,
            first_seen_at=datetime.now(timezone.utc),
            attempt_count=0,
        )
        stmt = stmt.on_conflict_do_nothing(index_elements=["info_hash"])
        await self.session.execute(stmt)

    async def get(self, info_hash: str) -> Optional[PendingTorrentEnrichment]:
        return (
            await self.session.execute(
                select(PendingTorrentEnrichment).where(PendingTorrentEnrichment.info_hash == info_hash)
            )
        ).scalar_one_or_none()

    async def list_pending(self) -> list[PendingTorrentEnrichment]:
        result = await self.session.execute(
            select(PendingTorrentEnrichment).order_by(
                PendingTorrentEnrichment.first_seen_at
            )
        )
        return list(result.scalars().all())

    async def mark_attempted(
        self, info_hash: str, *, error: str, rss_id: Optional[int] = None,
        first_seen_at: Optional[datetime] = None,
    ) -> None:
        """Count an attempt; with ``rss_id`` / ``first_seen_at`` only on the
        row read before the attempt (another feed may have queued the hash
        since)."""
        stmt = update(PendingTorrentEnrichment).where(PendingTorrentEnrichment.info_hash == info_hash)
        if rss_id is not None:
            stmt = stmt.where(PendingTorrentEnrichment.rss_id == rss_id)
        if first_seen_at is not None:
            stmt = stmt.where(PendingTorrentEnrichment.first_seen_at == first_seen_at)
        await self.session.execute(
            stmt.values(
                attempt_count=PendingTorrentEnrichment.attempt_count + 1,
                last_error=error,
                last_attempt_at=datetime.now(timezone.utc),
            )
        )

    async def remove(self, info_hash: str) -> None:
        await self.session.execute(
            delete(PendingTorrentEnrichment).where(
                PendingTorrentEnrichment.info_hash == info_hash
            )
        )


@dataclass(frozen=True)
class ResolvedPending:
    bangumi_id: int
    mikan_bangumi_url: str
    short_circuited: bool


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

    The show is found by its Mikan id (never a title fallback series). Its
    card is, in order: the card already bound to this URL, the enabled card
    of the show and subgroup, the show's tombstone brought back on
    (``revive_for_subscribe``: same id and settings, as any explicit
    subscribe), or a new card. The card is stamped with the URL so later
    items of the show bind to it; the queued row goes. All of it, from the
    read of the queued row through the commit, is one change
    (``mutation()``). Commits."""
    from module.concurrency.mutation import serialized
    from module.mikan.parser import parse_canonical_bangumi_url
    from module.repositories.rss import RSSRepository

    ids = parse_canonical_bangumi_url(mikan_bangumi_url)
    if ids is None:
        return None

    async with serialized(session):
        row = (
            await session.execute(
                select(PendingTorrentEnrichment).where(PendingTorrentEnrichment.info_hash == info_hash)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        if row.rss_id != expect_rss_id or _seen_at(row) != expect_first_seen_at:
            return PendingChanged(row.rss_id, _seen_at(row))
        pending_rss_id = row.rss_id
        if await RSSRepository(session).get_by_id(pending_rss_id) is None:
            # The feed was deleted; its queue goes with it.
            await PendingEnrichmentService(session).remove(info_hash)
            await session.commit()
            return None
        return await _resolve_locked(session, info_hash, ids, title, season, pending_rss_id)


async def _resolve_locked(session, info_hash, ids, title, season, pending_rss_id) -> "ResolvedPending":
    from module.conf import settings
    from module.mikan.parser import (
        MikanRef,
        build_canonical_bangumi_url,
        build_season_rss_url,
    )
    from module.repositories.bangumi import BangumiRepository
    from module.services.bangumi_rules import revive_for_subscribe
    from module.services.identity_resolver import resolve_series_for_rss

    mikan_id, subgroup_id = ids
    canonical = build_canonical_bangumi_url(mikan_id, subgroup_id)
    repo = BangumiRepository(session)
    service = PendingEnrichmentService(session)

    existing = await repo.get_by_mikan_bangumi_url(canonical)
    if existing is not None and (
        existing.mikan_subgroup_id != subgroup_id or existing.series.mikan_bangumi_id != mikan_id
    ):
        # A URL left on a card of another show or subgroup names nothing.
        existing.mikan_bangumi_url = None
        await session.flush()
        existing = None
    if existing is not None:
        await service.remove(info_hash)
        await session.commit()
        return ResolvedPending(existing.id, canonical, True)

    resolved = await resolve_series_for_rss(
        session,
        rss_link=canonical,
        parsed_title=title,
        parsed_season=season,
        mikan_ref=MikanRef(mikan_bangumi_id=mikan_id, mikan_subgroup_id=subgroup_id, canonical_title=title),
    )
    series_id = resolved.series.id
    current = await repo.get_by_series_and_subgroup(series_id, subgroup_id)
    short_circuited = current is not None
    if current is None:
        revived = await revive_for_subscribe(
            session, series_id, subgroup_id, rss_id=pending_rss_id,
            rss_link_of=lambda sg: build_season_rss_url(mikan_id, sg),
        )
        current = await repo.get_by_id(revived[0]) if revived else None
    if current is None:
        current = await repo.create({
            "series_id": series_id,
            "mikan_subgroup_id": subgroup_id,
            "group_name": "Unknown",
            "rss_link": "",
            "rss_id": pending_rss_id,
            "filter": ",".join(settings.rss_parser.filter),
            "eps_collect": False,
            "offset": 0,
            "added": True,
            "deleted": False,
            "pending_review": False,
            "active": True,
        })
    if not current.mikan_bangumi_url:
        current.mikan_bangumi_url = canonical
    bangumi_id = current.id
    await service.remove(info_hash)
    await session.commit()
    return ResolvedPending(bangumi_id, canonical, short_circuited)
