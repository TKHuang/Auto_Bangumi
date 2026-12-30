"""RSS Engine Service - Async RSS feed processing with atomic transactions."""

import asyncio
import logging
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.concurrency.seen import NETWORK_TIMEOUT, Seen, look, still
from module.domain.filters import excludes_by_filter
from module.domain.models.bangumi import Bangumi, ReadOwed
from module.domain.models.torrent import Torrent
from module.mikan.parser import (
    extract_mikan_ids_from_rss,
)
from module.network.request_contents import RequestContent
from module.repositories.bangumi import BangumiPatch, BangumiRepository
from module.repositories.rss import RSSRepository
from module.repositories.torrent import TorrentRepository
from module.services.download_submit import Stand, send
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
    stand: Stand = Stand()
    """Where the stored torrents are; a later refresh sends what did not
    arrive."""
    unread: bool = False
    """The bangumi still owes the first read of its feed (``read_owed``); a
    later refresh reads it."""

    @property
    def open(self) -> dict[str, int]:
        """What a refresh still has to do for it, as the ``data`` of an answer:
        a key only for what there is."""
        return ({"waiting": self.stand.open} if self.stand.open else {}) | ({"unread": 1} if self.unread else {})


_CHANGED = BackfillResult(
    ok=False,
    message="The bangumi changed while its feed was read; nothing was downloaded",
    message_zh="读取订阅源期间番剧发生了变化，没有下载任何内容。",
)
_NOT_FOUND = BackfillResult(ok=False, message="Bangumi not found", message_zh="找不到该番剧。")
_UNREAD_YET = BackfillResult(
    ok=False, unread=True,
    message="Its feed could not be read yet; an RSS refresh reads it again, while the bangumi is enabled.",
    message_zh="暂时无法读取它的订阅源；只要番剧处于启用状态，之后的 RSS 刷新会再读一次。",
)
_STOPPED = BackfillResult(
    ok=False,
    message="Its download stopped on an error; an RSS refresh goes on with it, while the bangumi is enabled.",
    message_zh="它的下载因错误中断；只要番剧处于启用状态，之后的 RSS 刷新会继续。",
)
_UNREADABLE = BackfillResult(
    ok=False,
    message="The feed could not be read; nothing was downloaded. Try again later.",
    message_zh="无法读取订阅源，没有下载任何内容。请稍后再试。",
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

        try:
            async with asyncio.timeout(NETWORK_TIMEOUT):
                all_torrents = await RSSEngine.parse_rss_feed(bangumi.rss_link)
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
        """The torrents the feed lists. Raises ``FeedUnread`` when it gives no
        feed; an empty feed lists none."""

        def _fetch():
            with RequestContent() as req:
                return [
                    Torrent(name=t.name, url=t.url, homepage=t.homepage, hash=t.hash)
                    for t in req.get_torrents(url, _filter="")
                ]

        return await asyncio.to_thread(_fetch)

    @staticmethod
    async def first_read(
        session: AsyncSession, downloader: DownloaderProtocol, bangumi_id: int
    ) -> BackfillResult:
        """``download_bangumi`` of a card that was just saved or activated:
        that is committed, so what goes wrong from here is told and never
        raised, for a refresh goes on from the rows."""
        try:
            return await RSSEngine.download_bangumi(session, downloader, bangumi_id)
        except Exception as exc:
            await session.rollback()
            logger.exception("[Engine] the download of bangumi=%s stopped: %r", bangumi_id, exc)
            bangumi = await BangumiRepository(session).get_by_id(bangumi_id, fresh=True)
            unread = bangumi is not None and bangumi.read_owed is not None
            await session.commit()
            return replace(_STOPPED, unread=unread)

    @staticmethod
    async def download_bangumi(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        bangumi_id: int,
    ) -> BackfillResult:
        """Download all episodes for bangumi (collection/backfill), and pay
        the first read it may owe since it was subscribed or activated
        (``Bangumi.read_owed``).

        Fetch the bangumi's feed outside the change queue, then write the rows
        first, in one turn: the bangumi must still be the one the feed was
        fetched for (``concurrency/seen.py``), else nothing happens; every
        torrent its filter lets through or the owner picked is stored,
        ``eps_collect`` with them, and the read is no longer owed. Then
        ``send`` (``services/download_submit.py``) hands the waiting ones to
        the downloader; what it does not take, the next refresh sends.

        A feed that cannot be read is an answer, never an exception: what was
        committed before this call stands, and an owed read stays owed.

        Enter it with no write pending: it may wait for the lock.
        """
        bangumi = await BangumiRepository(session).get_by_id(bangumi_id, fresh=True)
        if not bangumi:
            return _NOT_FOUND
        rss_link, owed = bangumi.rss_link, bangumi.read_owed is not None
        seen = await look(session, cards=[bangumi_id])
        await session.commit()

        try:
            async with asyncio.timeout(NETWORK_TIMEOUT):
                all_torrents = await RSSEngine.parse_rss_feed(rss_link)
        except Exception as exc:
            logger.warning("[Engine] the feed of bangumi=%s could not be read: %r", bangumi_id, exc)
            if not owed:
                return _UNREADABLE
            # An activated card may have rows already: those need no feed.
            waiting = [t.id for t in await TorrentRepository(session).get_sendable() if t.bangumi_id == bangumi_id]
            await session.commit()
            stand = await send(session, downloader, waiting)
            words, words_zh = stand.words()
            return replace(
                _UNREAD_YET, count=len(stand.held | stand.sent), stand=stand,
                message=f"{_UNREAD_YET.message} {words}".strip(), message_zh=_UNREAD_YET.message_zh + words_zh)

        async with serialized(session, cards=[bangumi_id]):
            if not await still(session, seen):
                return replace(_CHANGED, unread=owed)
            stored = await RSSEngine._store(session, bangumi_id, all_torrents)
            await session.commit()
        if isinstance(stored, BackfillResult):
            return stored
        if not stored:
            return BackfillResult(ok=True, message="No new torrents to download", message_zh="没有需要下载的新种子。")

        stand = await send(session, downloader, stored)
        count = len(stand.held | stand.sent)
        if stand.open:
            message, message_zh = stand.words()
            return BackfillResult(ok=True, count=count, stand=stand, message=message, message_zh=message_zh)
        if not count:
            return _CHANGED
        return BackfillResult(
            ok=True, count=count, stand=stand,
            message=f"Sent {count} torrents to the downloader",
            message_zh=f"已将 {count} 个种子送往下载器。",
        )

    @staticmethod
    async def _store(
        session: AsyncSession,
        bangumi_id: int,
        all_torrents: list[Torrent],
    ) -> list[int] | BackfillResult:
        """Inside a turn: the rows of what the bangumi takes from its feed,
        and the ids of those still to be sent. Its feed was read, so it owes
        no first read any more; one just subscribed whose filter leaves
        nothing waits for the owner's review with that filter."""
        bangumi_repo = BangumiRepository(session)
        torrent_repo = TorrentRepository(session)

        bangumi = await bangumi_repo.get_by_id(bangumi_id, fresh=True)
        if not bangumi:
            return _NOT_FOUND
        if bangumi.deleted:
            return BackfillResult(
                ok=False, message="Bangumi is disabled", message_zh="番剧已停用。",
                unread=bangumi.read_owed is not None)
        owed, bangumi.read_owed = bangumi.read_owed, None
        if owed is not None and bangumi.rss_id is not None:
            await session.flush()
            await RSSRepository(session).first_reads_paid(bangumi.rss_id)
        if not all_torrents:
            return BackfillResult(
                ok=False, message="No torrents found in RSS feed", message_zh="订阅源里没有找到种子。")

        known = await torrent_repo.get_by_bangumi(bangumi.id, fresh=True)
        by_hash = {row.hash: row for row in known if row.hash}
        by_link = {row.url: row for row in known if row.url}
        picked = {info_hash for info_hash, row in by_hash.items() if row.picked}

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
            if owed == ReadOwed.SUBSCRIBED:
                await bangumi_repo.update_pending_review(bangumi_id, True, bangumi.filter)
                logger.info(
                    f"[Engine] Bangumi {bangumi.title} set to pending review "
                    f"(all torrents filtered by: {bangumi.filter})"
                )
            return BackfillResult(
                ok=False, message="All torrents filtered out", message_zh="所有种子都被过滤掉了。",
                all_filtered=True,
            )

        new_torrents = []
        for torrent in filtered_torrents:
            torrent.bangumi_id = bangumi.id
            torrent.rss_id = bangumi.rss_id
            existing = by_hash.get(torrent.hash.lower()) if torrent.hash else by_link.get(torrent.url)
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
