"""RSS Engine Service - Async RSS feed processing with atomic transactions."""

import asyncio
import logging
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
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
from module.services.download_submit import mark_submitted, submit, undo_submitted
from module.services.downloader.interface import DownloaderProtocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BackfillResult:
    ok: bool
    message: str
    count: int = 0
    all_filtered: bool = False
    added: list[str] = field(default_factory=list)
    save_path: str = ""


_CHANGED = BackfillResult(
    ok=False,
    message="The bangumi changed while its feed was read; nothing was downloaded",
)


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
        included_hashes: list[str] | None = None,
        pending_filter: str | None = None,
    ) -> BackfillResult:
        """Download all episodes for bangumi (collection/backfill).

        Fetch the bangumi's feed outside the change queue and the lane,
        then in the downloader lane: READ in a queue turn (the bangumi must
        still be the one the feed was fetched for, ``concurrency/seen.py``,
        else nothing happens), NETWORK through ``submit``, then a SHORT
        WRITE in the next queue turn, after the same check. So a delete or
        move of the bangumi waits for this submit and sees it recorded, one
        that came first is seen here, and a bangumi that was disabled,
        deleted, moved to another feed or replaced while its feed was read
        gets nothing. No DB write lock is held during the slow downloader
        call, and rows the downloader rejects stay undownloaded for the next
        RSS refresh to retry. If the SHORT WRITE fails or the bangumi
        changed while the downloader answered, the torrents this call added
        to the downloader (not ones it already held) are removed again.

        With ``pending_filter``, a bangumi whose torrents the filter rejects
        all of is set to pending review with that filter, in the same queue
        turn (a new feed's or a recreate's card).

        Enter it with no write pending: it may wait for the lock.
        """
        bangumi = await BangumiRepository(session).get_by_id(bangumi_id)
        if not bangumi:
            return BackfillResult(ok=False, message="Bangumi not found")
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
            return BackfillResult(ok=False, message="No torrents found in RSS feed")

        async with downloader_lane(cards=[bangumi_id]), serialized(session):
            if not await still(session, seen):
                return _CHANGED
            return await RSSEngine._download_locked(
                session, downloader, bangumi_id, all_torrents, included_hashes, seen,
                pending_filter,
            )

    @staticmethod
    async def _download_locked(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        bangumi_id: int,
        all_torrents: list[Torrent],
        included_hashes: list[str] | None,
        seen: Seen,
        pending_filter: str | None = None,
    ) -> BackfillResult:
        """``download_bangumi`` after the fetch, in the lane and the queue."""
        bangumi_repo = BangumiRepository(session)
        torrent_repo = TorrentRepository(session)

        bangumi = await bangumi_repo.get_by_id(bangumi_id, fresh=True)
        if not bangumi:
            return BackfillResult(ok=False, message="Bangumi not found")
        if bangumi.deleted:
            return BackfillResult(ok=False, message="Bangumi is disabled")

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
        if not title_matched:
            title_matched = all_torrents

        if not title_matched:
            logger.debug(
                f"[Engine] download_bangumi {bangumi_id}: no torrent in "
                f"{bangumi.rss_link} matched canonical {_canonical!r}; skipping backfill"
            )
            return BackfillResult(ok=True, message="No torrents matched bangumi title")

        included_hash_set = {
            h.lower() for h in (included_hashes or []) if h
        }

        filtered_torrents = [
            torrent
            for torrent in title_matched
            if (torrent.hash and torrent.hash.lower() in included_hash_set)
            or not excludes_by_filter(torrent.name, bangumi.filter)
        ]

        if not filtered_torrents:
            if pending_filter is not None:
                await bangumi_repo.update_pending_review(bangumi_id, True, pending_filter)
                await session.commit()
                logger.info(
                    f"[Engine] Bangumi {bangumi.title} set to pending review "
                    f"(all torrents filtered by: {pending_filter})"
                )
            return BackfillResult(
                ok=False, message="All torrents filtered out", all_filtered=True
            )

        existing_torrents = await torrent_repo.get_by_bangumi(bangumi.id, fresh=True)
        existing_by_hash = {
            existing.hash: existing
            for existing in existing_torrents
            if existing.hash
        }

        new_torrents = []
        for torrent in filtered_torrents:
            torrent.bangumi_id = bangumi.id
            torrent.rss_id = bangumi.rss_id

            if torrent.hash:
                existing = existing_by_hash.get(torrent.hash)
                if existing and (
                    existing.downloaded or torrent_repo.is_excluded(existing)
                ):
                    continue
                new_torrents.append(torrent)
            else:
                new_torrents.append(torrent)

        if not new_torrents:
            return BackfillResult(ok=True, message="No new torrents to download")

        # --- Phase 2: NETWORK I/O (downloader call, no DB transaction) ---
        result = await submit(
            session, downloader, bangumi.save_path, new_torrents, rollback=True
        )
        if not result.ok:
            return BackfillResult(
                ok=False,
                message=f"Downloader rejected {len(new_torrents)} torrents",
            )

        # --- Phase 3: SHORT write transaction (persist results) ---
        if not await still(session, seen):
            logger.info(
                f"[Engine] download_bangumi {bangumi_id}: the bangumi changed while the "
                "downloader answered; removing what this call added"
            )
            await undo_submitted(
                session, downloader, dict.fromkeys(result.added, result.save_path), {bangumi_id},
            )
            return _CHANGED
        try:
            inserted_count = await torrent_repo.add_all_or_ignore(new_torrents)
            logger.debug("[Engine] download_bangumi: inserted %s/%s torrents", inserted_count, len(new_torrents))
            await mark_submitted(session, bangumi.id, result)
            await bangumi_repo.update_simple(bangumi.id, BangumiPatch(eps_collect=True))
            await session.commit()
        except Exception as e:
            logger.error(
                f"[Engine] download_bangumi {bangumi_id}: saving the submitted "
                f"torrents failed, removing them from the downloader: {e}"
            )
            await undo_submitted(
                session, downloader, dict.fromkeys(result.added, result.save_path),
                {bangumi_id},
            )
            raise

        return BackfillResult(
            ok=True,
            message=f"Downloaded {len(new_torrents)} torrents",
            count=len(new_torrents),
            added=result.added,
            save_path=result.save_path,
        )
