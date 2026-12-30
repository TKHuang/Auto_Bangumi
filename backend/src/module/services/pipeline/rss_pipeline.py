"""End-to-end RSS feed processor: lock → resolve → create | enqueue.

This is the single chokepoint for the RSS refresh path. It owns:
  - per-RSS concurrency (skip-if-held, spec §9.1)
  - Mikan enrichment via the rate-limited resolver (spec §8.3)
  - branching: resolved → create torrent + bangumi; unresolved → enqueue
    in pending_torrent_enrichment

Callers (rss_refresh job, manual refresh API) pass already-fetched feed
items as a list of FeedItem dataclasses, so the pipeline stays framework-
free and is easy to test with fakes.

Note: MikanResolver.resolve() takes info_hash (not homepage_url) — it
fetches the episode page keyed by hash and returns a MikanRef or None.
The homepage field on FeedItem is used only to decide whether to attempt
resolution (Branch A: no homepage → skip resolver entirely).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.concurrency.rss_lock import RssLockRegistry
from module.concurrency.seen import Seen, look, still
from module.conf import settings
from module.domain.filters import excludes_by_filter, matching_global_filters
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import TorrentState
from module.domain.parser.season import season_from_title
from module.domain.parser.title_parser import TitleParser
from module.mikan.parser import MikanRef, build_season_rss_url
from module.mikan.resolver import MikanResolver
from module.repositories.bangumi import BangumiRepository
from module.repositories.mikan_ref import MikanEpisodeRefRepository
from module.repositories.torrent import TorrentRepository
from module.services.identity_resolver import resolve_series_for_rss
from module.services.pending_enrichment import PendingEnrichmentService

logger = logging.getLogger(__name__)


@dataclass
class FeedItem:
    """Raw RSS item shape consumed by the pipeline."""

    info_hash: str
    raw_name: str
    homepage: Optional[str]
    url: str
    rss_id: int
    published_at: Optional[datetime]
    rss_link: str           # RSS subscribe URL (Mikan format gives bangumiId+subgroupid)
    parsed_title: str       # title parsed from torrent name
    parsed_season: int
    parsed_poster: Optional[str]
    parsed_group_name: Optional[str] = None
    parsed_dpi: Optional[str] = None
    parsed_source: Optional[str] = None
    parsed_subtitle: Optional[str] = None
    globally_filtered: bool = False
    global_filter_matches: tuple[str, ...] = ()


def feed_item(
    *,
    info_hash: str,
    raw_name: str,
    homepage: Optional[str],
    url: str,
    rss_id: int,
    rss_link: str,
    published_at: Optional[datetime] = None,
) -> FeedItem:
    """The item of a torrent, from its name and the global filter: the one
    builder, for the feed and for the pending queue. A name that does not
    parse is its own title, season 1. It takes about a millisecond of CPU
    time: build a whole feed's items in a thread."""
    try:
        parsed = TitleParser.raw_parser(raw_name)
    except Exception:
        parsed = None
    matches = matching_global_filters(raw_name, settings.rss_parser.filter)
    return FeedItem(
        info_hash=info_hash,
        raw_name=raw_name,
        homepage=homepage,
        url=url,
        rss_id=rss_id,
        published_at=published_at,
        rss_link=rss_link,
        parsed_title=(parsed and parsed.official_title) or raw_name,
        parsed_season=(parsed and parsed.season) or 1,
        parsed_poster=parsed.poster_link if parsed else None,
        parsed_group_name=(parsed and parsed.group_name) or None,
        parsed_dpi=parsed.dpi if parsed else None,
        parsed_source=parsed.source if parsed else None,
        parsed_subtitle=parsed.subtitle if parsed else None,
        globally_filtered=bool(matches),
        global_filter_matches=matches,
    )


class StoreOutcome(StrEnum):
    """What became of a torrent whose show is known. Only a ``STORED`` one is
    downloaded."""

    STORED = "stored"
    #: Stored under a card that waits for the owner's review.
    HELD_FOR_REVIEW = "held_for_review"
    #: The card's own filter rejects its name; no row is made.
    EXCLUDED_BY_FILTER = "excluded_by_filter"
    #: The show's rule is disabled or was unsubscribed; no row is made.
    RULE_DISABLED = "rule_disabled"
    #: The owner left this torrent out of the card, or dropped it.
    DESELECTED = "deselected"


@dataclass
class PipelineResult:
    skipped_locked: bool = False
    items_seen: int = 0
    items_enqueued: int = 0
    items_resolved: int = 0
    items_failed: int = 0
    #: Items dropped because their feed changed (URL, enabled, deleted)
    #: while they were fetched or resolved; the next refresh reads them again.
    items_stale: int = 0


class _Pending(Exception):
    """Internal control-flow signal: this item went to the pending queue."""


class _Stale(Exception):
    """Internal control-flow signal: the feed changed under this item."""


class RssPipeline:
    def __init__(
        self,
        session: AsyncSession,
        *,
        lock_registry: RssLockRegistry,
        mikan_resolver: MikanResolver,
    ) -> None:
        self.session = session
        self.lock_registry = lock_registry
        self.mikan_resolver = mikan_resolver
        self._pending = PendingEnrichmentService(session)
        self._bangumi_repo = BangumiRepository(session)
        self._torrent_repo = TorrentRepository(session)

    async def run_for_feed(
        self, rss_id: int, items: list[FeedItem], *, seen: Optional[Seen] = None
    ) -> PipelineResult:
        """Process every item in `items` under a per-RSS lock.

        If another task holds rss_id's lock, returns immediately with
        skipped_locked=True (spec §9.1).

        ``seen``: the feed as it was when its items were fetched (the caller
        looked before the fetch; now when None). An item is written only
        while the feed is still that feed (``concurrency/seen.py``): one
        edited to another URL, disabled or deleted meanwhile gets nothing
        from items read for the old one.
        """
        result = PipelineResult()
        if seen is None:
            seen = await look(self.session, feeds=[rss_id])
            await self.session.commit()

        lock = await self.lock_registry.try_acquire(rss_id)
        if lock is None:
            logger.info("[pipeline] skip rss_id=%d (lock held)", rss_id)
            result.skipped_locked = True
            return result

        try:
            for item in items:
                result.items_seen += 1
                try:
                    await self._process_item(item, seen)
                    result.items_resolved += 1
                except _Pending:
                    result.items_enqueued += 1
                except _Stale:
                    result.items_stale += 1
                except Exception as exc:
                    await self.session.rollback()
                    logger.exception("[pipeline] item failed: hash=%s error=%s", item.info_hash, exc)
                    result.items_failed += 1
        finally:
            lock.release()

        return result

    async def _process_item(self, item: FeedItem, seen: Seen) -> None:
        # Try to resolve via Mikan using info_hash as the page key.
        #
        # Note: homepage may be missing in some RSS feeds, but resolution is
        # still possible via info_hash alone. We therefore resolve first and
        # only fall back to pending/global-filter decisions on failure.
        #
        # The Mikan read is network: outside the change queue. What it
        # decides is written and committed per item inside it, so a WebUI
        # change waits for at most one item and every tombstone check sees
        # what is committed now.
        mikan_ref = await self.mikan_resolver.resolve(item.info_hash)
        if mikan_ref is None and item.globally_filtered:
            logger.debug(
                "[pipeline] skip globally filtered unresolved item: hash=%s name=%s",
                item.info_hash,
                item.raw_name,
            )
            return
        async with serialized(self.session):
            if not await still(self.session, seen):
                logger.info(
                    "[pipeline] rss_id=%d changed while its items were read; dropping %s",
                    item.rss_id, item.info_hash,
                )
                raise _Stale
            # The owner may have named the show while Mikan was asked.
            mikan_ref = await MikanEpisodeRefRepository(self.session).named_by_owner(item.info_hash) or mikan_ref
            if mikan_ref is None:
                await self._pending.enqueue(
                    info_hash=item.info_hash,
                    raw_name=item.raw_name,
                    homepage=item.homepage,
                    url=item.url,
                    rss_id=item.rss_id,
                    published_at=item.published_at,
                )
                await self.session.commit()
                raise _Pending

            # Resolved → ensure Series + Bangumi + Torrent exist.
            await finalize_resolved_item(
                self.session, item=item, mikan_ref=mikan_ref
            )
            await self.session.commit()


async def finalize_resolved_item(
    session: AsyncSession,
    *,
    item: FeedItem,
    mikan_ref: MikanRef,
) -> StoreOutcome:
    """Persist the Series → Bangumi → Torrent chain for a resolved feed item.

    Shared by ``RssPipeline._process_item`` (live RSS refresh) and
    ``resolve_pending_row``. The caller-supplied ``mikan_ref`` (from the
    Mikan episode page) wins over whatever could be parsed from ``rss_link``
    query parameters (review H-2). Every outcome removes the matching
    pending_enrichment row; an exception keeps it queued.
    """
    card = await _card_of(session, item=item, mikan_ref=mikan_ref)
    if card is None:
        outcome = StoreOutcome.RULE_DISABLED
    else:
        outcome = await store_in_card(session, card, item=item, mikan_ref=mikan_ref)
    await PendingEnrichmentService(session).remove(item.info_hash)
    return outcome


async def _card_of(session: AsyncSession, *, item: FeedItem, mikan_ref: MikanRef) -> Optional[Bangumi]:
    """The card of the item's show and subgroup as it is now, a new one when
    there is none; None when its rule is disabled."""
    # A Mikan show page is one season: its title's marker wins over the
    # torrent name's. Only a new series takes it; a known one keeps its season.
    title_season = season_from_title(mikan_ref.canonical_title)
    resolved = await resolve_series_for_rss(
        session=session,
        rss_link=item.rss_link,
        parsed_title=item.parsed_title,
        parsed_season=title_season if title_season is not None else item.parsed_season,
        parsed_poster=item.parsed_poster,
        mikan_ref=mikan_ref,
    )

    repo = BangumiRepository(session)
    subgroup_id = mikan_ref.mikan_subgroup_id
    card = await repo.get_by_series_and_subgroup(resolved.series.id, subgroup_id)
    if card is not None:
        # A long-lived session may have read it before the owner changed it.
        await session.refresh(card, ["active", "pending_review", "filter"])
        return card
    if await repo.has_disabled_for_series_and_subgroup(resolved.series.id, subgroup_id):
        return None
    return await create_card(
        session, resolved.series.id, item=item, mikan_ref=mikan_ref,
        pending_review=item.globally_filtered,
        global_filter_matches=",".join(item.global_filter_matches) or None,
    )


async def create_card(
    session: AsyncSession, series_id: int, *, item: FeedItem, mikan_ref: MikanRef, **columns: Any
) -> Bangumi:
    """A new card of the series and the reference's subgroup, described by the
    item's name and fed by its feed. ``columns``: what the caller decides."""
    return await BangumiRepository(session).create({
        "series_id": series_id,
        "mikan_subgroup_id": mikan_ref.mikan_subgroup_id,
        "rss_id": item.rss_id,
        "rss_link": build_season_rss_url(mikan_ref.mikan_bangumi_id, mikan_ref.mikan_subgroup_id),
        "group_name": item.parsed_group_name or "Unknown",
        "dpi": item.parsed_dpi,
        "source": item.parsed_source,
        "subtitle": item.parsed_subtitle,
        "filter": ",".join(settings.rss_parser.filter),
        "active": True,
        **columns,
    })


async def store_in_card(
    session: AsyncSession, card: Bangumi, *, item: FeedItem, mikan_ref: MikanRef
) -> StoreOutcome:
    """Store the item's torrent under ``card`` and say what became of it: the
    one answer every way to resolve a torrent gives."""
    torrents = TorrentRepository(session)
    row = await torrents.row_in_bangumi(item.info_hash, card.id)
    picked = row is not None and row.picked
    # A release picked before any feed brought it is a hidden placeholder.
    unfilled = picked and row.state is TorrentState.EXCLUDED and not row.url
    if not card.active:
        outcome = StoreOutcome.RULE_DISABLED
    elif row is not None and row.state is TorrentState.EXCLUDED and not unfilled:
        outcome = StoreOutcome.DESELECTED
    elif card.pending_review:
        # The review lists what the filter would leave out too.
        outcome = StoreOutcome.HELD_FOR_REVIEW
    elif not picked and excludes_by_filter(item.raw_name, card.filter):
        outcome = StoreOutcome.EXCLUDED_BY_FILTER
    else:
        outcome = StoreOutcome.STORED
    if (row is None or unfilled) and outcome in (StoreOutcome.STORED, StoreOutcome.HELD_FOR_REVIEW):
        await torrents.create_or_ignore({
            "bangumi_id": card.id,
            "rss_id": item.rss_id,
            "name": item.raw_name,
            "url": item.url,
            "hash": item.info_hash,
            "homepage": item.homepage,
            "mikan_bangumi_id": mikan_ref.mikan_bangumi_id,
            "mikan_subgroup_id": mikan_ref.mikan_subgroup_id,
        })
    logger.debug("[pipeline] hash=%s bangumi=%s: %s", item.info_hash, card.id, outcome)
    return outcome
