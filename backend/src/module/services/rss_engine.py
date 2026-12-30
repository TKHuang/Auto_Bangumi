"""RSS Engine Service - Async RSS feed processing with atomic transactions."""

import asyncio
import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.concurrency.seen import NETWORK_TIMEOUT, Seen, look, still
from module.domain.filters import excludes_by_filter
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import Torrent
from module.mikan.parser import (
    extract_mikan_ids_from_rss,
)
from module.network.request_contents import RequestContent
from module.repositories.bangumi import BangumiPatch, BangumiRepository
from module.repositories.torrent import TorrentRepository
from module.services.download_submit import send, waiting_words
from module.services.downloader.interface import DownloaderProtocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BackfillResult:
    ok: bool
    """The torrents the bangumi takes are stored (or there was nothing to
    take)."""
    message: str
    message_zh: str = ""
    count: int = 0
    """Torrents the downloader took."""
    all_filtered: bool = False
    waiting: int = 0
    """Stored torrents the downloader did not take; a later refresh sends
    them."""


_CHANGED = BackfillResult(
    ok=False,
    message="The bangumi changed while its feed was read; nothing was downloaded",
    message_zh="读取订阅源期间番剧发生了变化，没有下载任何内容。",
)
_NOT_FOUND = BackfillResult(ok=False, message="Bangumi not found", message_zh="找不到该番剧。")


class RSSEngine:
    """RSS Engine for feed processing and torrent management."""

    @staticmethod
    async def _record_pending_candidate(
        session: AsyncSession,
        *,
        torrent: Torrent,
        bangumi: Bangumi,
        rss_item,
        mikan_bangumi_id: int | None = None,
        mikan_subgroup_id: int | None = None,
        rss_id: int | None = None,
    ) -> bool:
        candidate_rss_id = rss_id if rss_id is not None else rss_item.id
        return await TorrentRepository(session).create_or_ignore({
            "bangumi_id": bangumi.id,
            "rss_id": candidate_rss_id,
            "name": torrent.name,
            "url": torrent.url,
            "homepage": torrent.homepage,
            "hash": torrent.hash,
            "mikan_bangumi_id": mikan_bangumi_id,
            "mikan_subgroup_id": mikan_subgroup_id,
        })

    @staticmethod
    async def collect_pending_candidates_from_source(
        session: AsyncSession,
        bangumi_id: int,
    ) -> int:
        """Store source-RSS torrents for a pending review bangumi.

        This mirrors eps_complete_from_source for manual review: a bangumi
        discovered from aggregate RSS can preview the whole source feed before
        activation, while keeping every torrent undownloaded until the user
        confirms the selection. The feed is fetched outside ``mutation()``;
        inside, the bangumi must still be the one it was fetched for
        (``concurrency/seen.py``), and the rows are written and committed.
        """
        bangumi_repo = BangumiRepository(session)
        bangumi = await bangumi_repo.get_by_id(bangumi_id)
        if not bangumi or not bangumi.pending_review or not bangumi.rss_link:
            return 0
        seen = await look(session, cards=[bangumi_id])
        await session.commit()

        def _fetch():
            with RequestContent() as req:
                legacy_torrents = req.get_torrents(bangumi.rss_link, _filter="")
                return [
                    Torrent(
                        name=t.name,
                        url=t.url,
                        homepage=t.homepage,
                        hash=t.hash,
                    )
                    for t in legacy_torrents
                ]

        try:
            async with asyncio.timeout(NETWORK_TIMEOUT):
                all_torrents = await asyncio.to_thread(_fetch)
        except Exception as exc:
            logger.warning(
                "[Engine] Failed to collect pending candidates from source for bangumi=%s: %s",
                bangumi_id,
                exc,
            )
            return 0

        async with serialized(session):
            if not await still(session, seen):
                logger.info("[Engine] bangumi=%s changed while its source feed was read", bangumi_id)
                return 0
            bangumi = await bangumi_repo.get_by_id(bangumi_id)
            inserted = await RSSEngine._record_pending_candidates(session, bangumi, all_torrents)
            await session.commit()
            return inserted

    @staticmethod
    async def _record_pending_candidates(
        session: AsyncSession, bangumi: Bangumi, all_torrents: list[Torrent]
    ) -> int:
        mikan_bangumi_id, mikan_subgroup_id = extract_mikan_ids_from_rss(
            bangumi.rss_link
        )
        if mikan_bangumi_id is not None and mikan_subgroup_id is not None:
            candidates = all_torrents
        else:
            _canonical = (
                bangumi.series.canonical_title
                if bangumi.series is not None
                else ""
            )
            title_matched = [
                torrent
                for torrent in all_torrents
                if _canonical and _canonical in torrent.name
            ]
            candidates = title_matched or all_torrents

        inserted = 0
        for torrent in candidates:
            if await RSSEngine._record_pending_candidate(
                session,
                torrent=torrent,
                bangumi=bangumi,
                rss_item=bangumi,
                rss_id=bangumi.rss_id,
                mikan_bangumi_id=mikan_bangumi_id,
                mikan_subgroup_id=mikan_subgroup_id,
            ):
                inserted += 1
        return inserted

    @staticmethod
    async def parse_rss_feed(url: str) -> list[Torrent]:
        """Parse RSS feed and extract torrents.

        Args:
            url: RSS feed URL

        Returns:
            List of Torrent objects
        """

        def _fetch():
            with RequestContent() as req:
                legacy_torrents = req.get_torrents(url, _filter="")
                return [
                    Torrent(
                        name=t.name,
                        url=t.url,
                        homepage=t.homepage,
                        hash=t.hash,
                    )
                    for t in legacy_torrents
                ]

        torrents = await asyncio.to_thread(_fetch)
        return torrents

    @staticmethod
    async def download_bangumi(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        bangumi_id: int,
        pending_filter: str | None = None,
    ) -> BackfillResult:
        """Download all episodes for bangumi (collection/backfill).

        Fetch the bangumi's feed outside the change queue, then write the rows
        first, in one turn: the bangumi must still be the one the feed was
        fetched for (``concurrency/seen.py``), else nothing happens; every
        torrent its filter lets through or the owner picked is stored, and
        ``eps_collect`` with them. Then ``send``
        (``services/download_submit.py``) hands the waiting ones to the
        downloader; what it does not take, the next refresh sends.

        With ``pending_filter``, a bangumi whose torrents the filter rejects
        all of is set to pending review with that filter, in the same queue
        turn (a new feed's or a recreate's card).

        Enter it with no write pending: it may wait for the lock.
        """
        bangumi = await BangumiRepository(session).get_by_id(bangumi_id)
        if not bangumi:
            return _NOT_FOUND
        rss_link = bangumi.rss_link
        seen = await look(session, cards=[bangumi_id])
        await session.commit()

        def _fetch():
            with RequestContent() as req:
                legacy_torrents = req.get_torrents(rss_link, _filter="")
                return [
                    Torrent(
                        name=t.name,
                        url=t.url,
                        homepage=t.homepage,
                        hash=t.hash,
                    )
                    for t in legacy_torrents
                ]

        async with asyncio.timeout(NETWORK_TIMEOUT):
            all_torrents = await asyncio.to_thread(_fetch)

        if not all_torrents:
            return BackfillResult(
                ok=False, message="No torrents found in RSS feed", message_zh="订阅源里没有找到种子。"
            )

        async with serialized(session, cards=[bangumi_id]):
            if not await still(session, seen):
                return _CHANGED
            stored = await RSSEngine._store(session, bangumi_id, all_torrents, pending_filter)
            await session.commit()
        if isinstance(stored, BackfillResult):
            return stored
        if not stored:
            return BackfillResult(ok=True, message="No new torrents to download", message_zh="没有需要下载的新种子。")

        sent = await send(session, downloader, stored)
        count = len(stored) - len(sent.waiting)
        if not sent.waiting:
            return BackfillResult(
                ok=True, count=count,
                message=f"Sent {count} torrents to the downloader",
                message_zh=f"已将 {count} 个种子送往下载器。",
            )
        message, message_zh = waiting_words(len(sent.waiting))
        return BackfillResult(
            ok=True, count=count, waiting=len(sent.waiting), message=message, message_zh=message_zh
        )

    @staticmethod
    async def _store(
        session: AsyncSession,
        bangumi_id: int,
        all_torrents: list[Torrent],
        pending_filter: str | None,
    ) -> list[int] | BackfillResult:
        """Inside a turn: the rows of what the bangumi takes from its feed,
        and the ids of those still to be sent."""
        bangumi_repo = BangumiRepository(session)
        torrent_repo = TorrentRepository(session)

        bangumi = await bangumi_repo.get_by_id(bangumi_id, fresh=True)
        if not bangumi:
            return _NOT_FOUND
        if bangumi.deleted:
            return BackfillResult(ok=False, message="Bangumi is disabled", message_zh="番剧已停用。")

        existing_by_hash = {
            existing.hash: existing
            for existing in await torrent_repo.get_by_bangumi(bangumi.id, fresh=True)
            if existing.hash
        }
        picked = {info_hash for info_hash, existing in existing_by_hash.items() if existing.picked}

        # Title match: only keep torrents whose name contains this bangumi's
        # canonical title, to avoid cross-contamination when a Mikan per-bangumi
        # feed returns torrents from other subgroups / shows.
        _canonical = bangumi.series.canonical_title if bangumi.series is not None else ""
        title_matched = []
        for torrent in all_torrents:
            if _canonical and _canonical in torrent.name:
                title_matched.append(torrent)

        # A per-bangumi Mikan RSS link is already scoped by bangumiId/subgroupid.
        # Fansub release titles often use aliases that do not contain Mikan's
        # canonical Chinese title, so title substring matching must not be the
        # deciding identity check for those feeds.
        matched = {id(torrent) for torrent in title_matched or all_torrents}

        # An owner's pick is taken whatever its name and the filter say.
        filtered_torrents = [
            torrent
            for torrent in all_torrents
            if (torrent.hash and torrent.hash.lower() in picked)
            or (id(torrent) in matched and not excludes_by_filter(torrent.name, bangumi.filter))
        ]

        if not filtered_torrents:
            if pending_filter is not None:
                await bangumi_repo.update_pending_review(bangumi_id, True, pending_filter)
                logger.info(
                    f"[Engine] Bangumi {bangumi.title} set to pending review "
                    f"(all torrents filtered by: {pending_filter})"
                )
            return BackfillResult(
                ok=False, message="All torrents filtered out", message_zh="所有种子都被过滤掉了。",
                all_filtered=True,
            )

        new_torrents = []
        for torrent in filtered_torrents:
            torrent.bangumi_id = bangumi.id
            torrent.rss_id = bangumi.rss_id
            existing = existing_by_hash.get(torrent.hash.lower()) if torrent.hash else None
            if existing and (
                existing.downloaded
                # A deselected one, not the hidden row of a pick.
                or (torrent_repo.is_excluded(existing) and (not existing.picked or existing.url))
            ):
                continue
            new_torrents.append(torrent)

        inserted_count = await torrent_repo.add_all_or_ignore(new_torrents)
        logger.debug("[Engine] download_bangumi: inserted %s/%s torrents", inserted_count, len(new_torrents))
        await bangumi_repo.update_simple(bangumi.id, BangumiPatch(eps_collect=True))
        return await torrent_repo.ids_of(bangumi.id, new_torrents)
