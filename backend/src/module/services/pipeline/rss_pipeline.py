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
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.concurrency.rss_lock import RssLockRegistry
from module.concurrency.seen import Seen, look, still
from module.conf import settings
from module.domain.filters import excludes_by_filter
from module.domain.parser.season import season_from_title
from module.mikan.parser import MikanRef, build_season_rss_url
from module.mikan.resolver import MikanResolver
from module.repositories.bangumi import BangumiRepository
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
    globally_filtered: bool = False
    global_filter_matches: tuple[str, ...] = ()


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
) -> bool:
    """Persist the Series → Bangumi → Torrent chain for a resolved feed item.

    Shared by ``RssPipeline._process_item`` (live RSS refresh) and the
    enrichment_retry drain job. The caller-supplied ``mikan_ref`` (from the
    Mikan episode page) wins over whatever could be parsed from ``rss_link``
    query parameters (review H-2). Every outcome it decides (a new or matched
    torrent, one the bangumi's filter excludes, a new bangumi held for review)
    removes the matching pending_enrichment row; an exception keeps it queued.

    Returns whether the torrent is stored under the show's rule: False when
    the rule is disabled or its filter excludes the torrent.
    """
    stored = await _persist_resolved_item(session, item=item, mikan_ref=mikan_ref)
    await PendingEnrichmentService(session).remove(item.info_hash)
    return stored


async def _persist_resolved_item(
    session: AsyncSession,
    *,
    item: FeedItem,
    mikan_ref: MikanRef,
) -> bool:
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

    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)

    bangumi = await bangumi_repo.get_by_series_and_subgroup(
        resolved.series.id, mikan_ref.mikan_subgroup_id
    )
    if bangumi is None and await bangumi_repo.has_disabled_for_series_and_subgroup(
        resolved.series.id, mikan_ref.mikan_subgroup_id
    ):
        logger.debug(
            "[pipeline] skip item of a disabled rule: hash=%s series=%s subgroup=%s",
            item.info_hash,
            resolved.series.id,
            mikan_ref.mikan_subgroup_id,
        )
        return False
    authoritative_rss_link = build_season_rss_url(
        mikan_ref.mikan_bangumi_id,
        mikan_ref.mikan_subgroup_id,
    )
    if bangumi is None:
        filter_value = ",".join(settings.rss_parser.filter)
        matched_filter_value = ",".join(item.global_filter_matches)
        bangumi = await bangumi_repo.create({
            "series_id": resolved.series.id,
            "mikan_subgroup_id": mikan_ref.mikan_subgroup_id,
            "rss_id": item.rss_id,
            "rss_link": authoritative_rss_link,
            "group_name": item.parsed_group_name or "Unknown",
            "filter": filter_value,
            "active": True,
            "pending_review": item.globally_filtered,
            "global_filter_matches": matched_filter_value if item.globally_filtered else None,
        })
        if item.globally_filtered:
            await torrent_repo.create_or_ignore({
                "bangumi_id": bangumi.id,
                "rss_id": item.rss_id,
                "name": item.raw_name,
                "url": item.url,
                "hash": item.info_hash,
                "homepage": item.homepage,
                "mikan_bangumi_id": mikan_ref.mikan_bangumi_id,
                "mikan_subgroup_id": mikan_ref.mikan_subgroup_id,
            })
            logger.debug(
                "[pipeline] created pending review for globally filtered item: hash=%s bangumi=%s filter=%s",
                item.info_hash,
                bangumi.id,
                filter_value,
            )
            return True
    elif excludes_by_filter(item.raw_name, bangumi.filter):
        if bangumi.pending_review:
            await torrent_repo.create_or_ignore({
                "bangumi_id": bangumi.id,
                "rss_id": item.rss_id,
                "name": item.raw_name,
                "url": item.url,
                "hash": item.info_hash,
                "homepage": item.homepage,
                "mikan_bangumi_id": mikan_ref.mikan_bangumi_id,
                "mikan_subgroup_id": mikan_ref.mikan_subgroup_id,
            })
        logger.debug(
            "[pipeline] skip torrent excluded by bangumi filter: hash=%s bangumi=%s filter=%s",
            item.info_hash,
            bangumi.id,
            bangumi.filter,
        )
        return bangumi.pending_review

    await torrent_repo.create_or_ignore({
        "bangumi_id": bangumi.id,
        "rss_id": item.rss_id,
        "name": item.raw_name,
        "url": item.url,
        "hash": item.info_hash,
        "homepage": item.homepage,
        "mikan_bangumi_id": mikan_ref.mikan_bangumi_id,
        "mikan_subgroup_id": mikan_ref.mikan_subgroup_id,
    })
    # A rule made just now takes the global filter, which may have grown
    # since the torrent was queued.
    return not excludes_by_filter(item.raw_name, bangumi.filter)
