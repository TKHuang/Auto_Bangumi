"""Add and delete RSS feeds, with the bangumi and files that hang off them."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import lane_if, serialized
from module.conf import settings
from module.domain.filters import excludes_by_filter
from module.domain.value_objects import ResponseModel
from module.mikan.parser import extract_mikan_ids_from_rss
from module.models import BangumiCandidate, RSSItem
from module.network.request_contents import RequestContent
from module.repositories.bangumi import BangumiRepository
from module.repositories.rss import RSSRepository
from module.repositories.series import SeriesRepository
from module.repositories.torrent import TorrentRepository
from module.services import shown as shown_check
from module.services.bangumi_rules import revive_for_subscribe
from module.services.download_removal import remove_downloads
from module.services.downloader.factory import create_downloader
from module.services.downloader.interface import DownloaderRefused
from module.services.identity_resolver import (
    find_conflicting_mikan_subscription,
    resolve_series_for_rss,
)
from module.services.relocate import refuse_relocating
from module.services.rss_engine import RSSEngine
from module.services.search_adapter import AsyncRSSAnalyserAdapter
from module.services.shown import Shown

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeedAdded:
    """The feed was saved. ``rss_id`` is set only when the bangumi step was skipped."""

    rss_id: int | None = None


@dataclass(frozen=True)
class PreviewRejected:
    status_code: int
    detail: str


async def add_feed(
    session: AsyncSession,
    analyser: AsyncRSSAnalyserAdapter,
    rss: RSSItem,
    official_title: str | None,
    season: int | None,
    group_name: str | None,
    skip_bangumi: bool,
) -> FeedAdded | ResponseModel:
    """Save the feed and, for a non-aggregate feed, its bangumi.

    Returns the analyser's or a conflict's ``ResponseModel`` when the feed is
    rejected. Raises ``BangumiParsingError`` when the analyser cannot parse it.
    """
    if rss.name:
        rss_name = rss.name
    else:
        def _fetch_title():
            with RequestContent() as req:
                return req.get_rss_title(rss.url)
        rss_name = await asyncio.to_thread(_fetch_title) or rss.url

    data = None
    if not skip_bangumi and not rss.aggregate:
        data = await analyser.link_to_data(rss, official_title, season, group_name)
        if isinstance(data, ResponseModel) and not data.status:
            return data

    # The network reads are done; the checks and the writes are one change.
    async with serialized(session):
        saved = await _save_feed(session, rss, rss_name, data, official_title, skip_bangumi)
    if not isinstance(saved, int):
        return saved

    # The new card downloads in its own turns: its feed is read outside the
    # queue and checked again in it (``download_bangumi``), and a card whose
    # torrents the filter rejects all of turns pending review in that turn.
    downloader = create_downloader(settings)
    await RSSEngine.download_bangumi(
        session, downloader, saved, pending_filter=data.filter or ""
    )
    return FeedAdded()


async def _save_feed(
    session: AsyncSession,
    rss: RSSItem,
    rss_name: str,
    data,
    official_title: str | None,
    skip_bangumi: bool,
) -> FeedAdded | ResponseModel | int:
    """Save the feed (and its bangumi from ``data``); the id of a bangumi to
    download, or the answer when there is none. Inside ``mutation()``."""
    rss_repo = RSSRepository(session)
    bangumi_repo = BangumiRepository(session)

    if skip_bangumi:
        new_rss = await rss_repo.create({
            "url": rss.url, "name": rss_name,
            "aggregate": rss.aggregate, "parser": rss.parser, "enabled": True,
        })
        await session.commit()
        return FeedAdded(rss_id=new_rss.id)

    if rss.aggregate:
        await rss_repo.create({
            "url": rss.url, "name": rss_name,
            "aggregate": rss.aggregate, "parser": rss.parser, "enabled": True,
        })
        await session.commit()
        return FeedAdded()

    _, _mikan_subgroup_id = extract_mikan_ids_from_rss(
        data.rss_link if isinstance(data, BangumiCandidate) else None
    )

    if _mikan_subgroup_id is not None:
        # Same rule as subscribe_season: same show + fansub group.
        conflict = await find_conflicting_mikan_subscription(
            session, rss_link=data.rss_link, exclude_rss_id=None
        )
        if conflict is not None:
            _conflict_title = conflict.title
            return ResponseModel(
                status=False,
                status_code=409,
                msg_en=f"This RSS link is already subscribed in bangumi '{_conflict_title}'.",
                msg_zh=f"此 RSS 链接已在番剧「{_conflict_title}」中訂閱。",
            )
    elif isinstance(data, BangumiCandidate) and not official_title:
        existing_series = await SeriesRepository(session).find_by_canonical_title(
            data.official_title
        )
        if existing_series is not None:
            return ResponseModel(
                status=False,
                status_code=409,
                msg_en=(
                    f"Series '{data.official_title}' already exists "
                    f"(id={existing_series.id})."
                ),
                msg_zh=f"番剧「{data.official_title}」已存在（id={existing_series.id}）。",
            )

    if isinstance(data, BangumiCandidate) and data.rss_link:
        rss_links = data.rss_link.split(",") if data.rss_link else []
        existing_by_rss = await bangumi_repo.find_by_any_rss_link(rss_links)
        if existing_by_rss:
            _exist_title = existing_by_rss.title
            return ResponseModel(
                status=False,
                status_code=409,
                msg_en=f"This RSS link is already subscribed in bangumi '{_exist_title}'.",
                msg_zh=f"此 RSS 链接已在番剧「{_exist_title}」中訂閱。",
            )

    new_rss = await rss_repo.create({
        "url": rss.url, "name": rss_name,
        "aggregate": rss.aggregate, "parser": rss.parser, "enabled": True,
    })
    await session.flush()

    if not isinstance(data, BangumiCandidate):
        await session.commit()
        return FeedAdded()

    # Resolve or create Series — required since migration 0008
    # (Bangumi.series_id is NOT NULL).
    _resolved = await resolve_series_for_rss(
        session,
        rss_link=data.rss_link or rss.url,
        parsed_title=data.official_title or "",
        parsed_season=data.season,
        parsed_poster=data.poster_link,
    )
    _series_id = _resolved.series.id

    revived = []
    if _mikan_subgroup_id is not None:
        revived = await revive_for_subscribe(
            session, _series_id, _mikan_subgroup_id, rss_id=new_rss.id,
            rss_link_of=lambda _sg: data.rss_link, group_name=data.group_name,
        )
    created_id = revived[0] if revived else (await bangumi_repo.create({
        "series_id": _series_id,
        "group_name": data.group_name or "Unknown",
        "dpi": data.dpi,
        "source": data.source,
        "subtitle": data.subtitle,
        "rss_link": data.rss_link,
        "rss_id": new_rss.id,
        "mikan_subgroup_id": _mikan_subgroup_id,
        "filter": data.filter or "",
        "eps_collect": False,
        "offset": data.offset,
        "added": False,
        "deleted": False,
        "pending_review": False,
        "active": True,
    })).id
    await session.commit()
    return created_id


async def _cascade_delete_files(
    rss_repo: RSSRepository, rss_id: int, session: AsyncSession, only: set[int] | None = None
) -> None:
    """Trash PikPak/qBittorrent files for every torrent reachable from this RSS
    (of the bangumi in ``only``, when given). Raises ``DownloaderRefused``
    when the downloader fails, refuses or does not answer in time, so the
    feed stays for a retry instead of going with its files left behind. The
    caller holds the lane and the queue; the queue is handed back while the
    downloader answers."""
    hashes = await rss_repo.collect_cascade_hashes(rss_id, only=only)
    if not hashes:
        return
    tracked = await TorrentRepository(session).tracked_with_ownership(hashes)
    await session.commit()
    downloader = create_downloader(settings)
    try:
        done = await remove_downloads(session, downloader, hashes, tracked, delete_files=True)
    except TimeoutError as e:
        raise DownloaderRefused(f"The downloader did not answer the delete of {len(hashes)} torrent(s)") from e
    if not done:
        raise DownloaderRefused(f"The downloader refused to delete {len(hashes)} torrent(s)")


async def delete_feed(
    session: AsyncSession, rss_id: int, delete_files: bool, shown: Optional[Shown]
) -> bool:
    """The owner deletes a feed: it and the cards the page showed with it
    (``shown``, ``services/shown.py``), with their files when asked; refused
    ``RelocatingRefused`` while a RELOCATE moves one of them, files kept or
    not (the card's episode slots go either way). A page
    that no longer shows what the feed would delete answers 409
    ``stale_view`` before anything is deleted; a card that joins the feed
    or matches its new URL while the files go stays, without the feed
    (Wave 3B H2). False when the feed is gone."""
    cards = list(shown.cards) if shown is not None else []
    async with lane_if(delete_files, cards), serialized(session):
        if await RSSRepository(session).get_by_id(rss_id) is None:
            return False
        checked = await shown_check.require(session, shown, feeds=[rss_id])
        await refuse_relocating(session, checked.cards)
        await session.commit()
        return await delete_feed_of(session, rss_id, delete_files, only=set(checked.cards))


async def delete_feed_of(
    session: AsyncSession, rss_id: int, delete_files: bool, *, only: set[int]
) -> bool:
    """Delete the feed with the bangumi in ``only`` (and their files), as
    one change in the downloader lane when files go (``DownloaderRefused``
    keeps it all). The caller checked ``only`` against what the owner saw;
    any other bangumi of the feed, then or by the time the downloader
    answered, keeps its row and files and only loses the feed. Raises
    ``RelocatingRefused``, nothing deleted, while a RELOCATE moves a card
    of ``only``: the delete takes its episode slots in both modes."""
    rss_repo = RSSRepository(session)
    async with lane_if(delete_files, only), serialized(session):
        await refuse_relocating(session, sorted(only))
        if delete_files:
            await _cascade_delete_files(rss_repo, rss_id, session, only)
        result = await rss_repo.cascade_delete(rss_id, only=only)
        await session.commit()
        return result


MASK = "••••"


def mask_candidate_urls(candidates: list) -> list:
    """Candidates as the WebUI may see them: every MyBangumi token in
    ``rss_link`` cut to its last 4 characters (the feed's own URL is the
    fallback ``rss_link`` of an aggregate feed's candidate)."""
    from module.mikan.session_store import mask_my_bangumi_url

    for candidate in candidates:
        candidate.rss_link = mask_my_bangumi_url(candidate.rss_link) or ""
    return candidates


async def restore_masked_urls(session: AsyncSession, rss=None, candidates: list = ()) -> bool:
    """Put the stored URL back where the WebUI sent a masked one (it lists
    feeds masked, and every candidate it was answered): the full ``rss.url``
    sent with it (a feed not saved yet), the feed ``rss.id`` names, else the
    one stored feed with that masked URL. ``rss.url`` and every candidate's
    ``rss_link`` part are restored in place. False when a masked URL matches
    none of them."""
    from module.mikan.session_store import mask_my_bangumi_url

    stored = None

    async def restore(url: str) -> str | None:
        nonlocal stored
        if MASK not in url:
            return url
        if rss is not None and MASK not in rss.url and mask_my_bangumi_url(rss.url) == url:
            return rss.url
        if stored is None:
            stored = await RSSRepository(session).get_all()
        if rss is not None and rss.id is not None:
            same = [f for f in stored if f.id == rss.id and mask_my_bangumi_url(f.url) == url]
            if same:
                return same[0].url
        matches = {f.url for f in stored if mask_my_bangumi_url(f.url) == url}
        return matches.pop() if len(matches) == 1 else None

    if rss is not None:
        url = await restore(rss.url)
        if url is None:
            return False
        rss.url = url
    for candidate in candidates:
        parts = []
        for part in (candidate.rss_link or "").split(","):
            url = await restore(part)
            if url is None:
                return False
            parts.append(url)
        candidate.rss_link = ",".join(parts)
    return True


class FeedEdit:
    """What ``update_feed`` did."""

    UPDATED = "updated"
    MASKED_URL = "masked_url"
    NOT_FOUND = "not_found"


async def update_feed(session: AsyncSession, rss_id: int, data) -> str:
    """Save a feed edit (``RSSUpdate``) as one change: an unsubscribe or a
    subscribe that checks which Mikan account the feed belongs to sees it
    before or after the edit, never in between.

    A masked MyBangumi URL that is the stored one keeps it (the WebUI saves
    the feed it listed); any other masked URL is refused."""
    from module.mikan.session_store import mask_my_bangumi_url

    changes = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}
    async with serialized(session):
        rss_repo = RSSRepository(session)
        if "••••" in changes.get("url", ""):
            stored = await rss_repo.get_by_id(rss_id)
            if stored is None or mask_my_bangumi_url(stored.url) != changes["url"]:
                return FeedEdit.MASKED_URL
            del changes["url"]
        try:
            await rss_repo.update(rss_id, changes)
        except ValueError:
            await session.rollback()
            return FeedEdit.NOT_FOUND
        await session.commit()
        return FeedEdit.UPDATED


@dataclass(frozen=True)
class FeedsDeleted:
    deleted: int
    kept: int


async def delete_feeds(
    session: AsyncSession, rss_ids: list[int], delete_files: bool, shown: Optional[Shown]
) -> FeedsDeleted:
    """The owner deletes several feeds: ``shown`` names them with their
    cards as the page showed them, checked in one turn first (409
    ``stale_view``, or ``RelocatingRefused`` while a RELOCATE moves one of
    them; nothing deleted). Then each feed goes in its own change
    with only those cards: a feed whose files the downloader did not
    confirm deleting stays (``kept``)."""
    async with serialized(session):
        existing = [i for i in rss_ids if await RSSRepository(session).get_by_id(i) is not None]
        checked = await shown_check.require(session, shown, feeds=existing)
        await refuse_relocating(session, checked.cards)
        await session.commit()
    only = set(checked.cards)
    deleted = kept = 0
    for rss_id in existing:
        try:
            if await delete_feed_of(session, rss_id, delete_files, only=only):
                deleted += 1
        except DownloaderRefused as e:
            await session.rollback()
            logger.warning(f"[RSS] Feed {rss_id} kept: {e}")
            kept += 1
    return FeedsDeleted(deleted, kept)


async def pending_torrent_preview(
    session: AsyncSession, rss_id: int, bangumi_id: int, _filter: str | None
) -> list[dict] | PreviewRejected:
    rss_repo = RSSRepository(session)
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)

    rss = await rss_repo.get_by_id(rss_id)
    if not rss:
        return PreviewRejected(404, "RSS feed not found")
    if not rss.aggregate:
        return PreviewRejected(400, "This endpoint only works for aggregate RSS feeds")

    bangumi = await bangumi_repo.get_by_id(bangumi_id)
    if not bangumi or bangumi.rss_id != rss_id or not bangumi.pending_review:
        return PreviewRejected(404, "Pending bangumi not found")

    filter_value = bangumi.filter if _filter is None else _filter

    if (
        settings.bangumi_manage.eps_complete
        and settings.bangumi_manage.eps_complete_from_source
    ):
        await RSSEngine.collect_pending_candidates_from_source(session, bangumi_id)

    torrents = await torrent_repo.get_visible_by_bangumi(bangumi_id)
    return [
        {
            "name": torrent.name,
            "url": torrent.url,
            "homepage": torrent.homepage,
            "filter": excludes_by_filter(torrent.name, filter_value),
            "hash": torrent.hash,
        }
        for torrent in torrents
    ]


async def remove_pending(
    session: AsyncSession, rss_id: int, bangumi_ids: list[int]
) -> ResponseModel:
    """Delete the bangumi of ``bangumi_ids`` still pending review in this feed.
    A pending bangumi has no submitted task, so this calls no downloader and
    waits for no lock but the one change queue."""
    async with serialized(session):
        if not await RSSRepository(session).get_by_id(rss_id):
            return ResponseModel(
                status=False, status_code=404,
                msg_en="RSS feed not found", msg_zh="RSS 订阅不存在",
            )
        removed = await BangumiRepository(session).delete_pending_of_rss(rss_id, bangumi_ids)
        await session.commit()
    logger.info(f"[RSS] Removed {removed} pending bangumi of RSS {rss_id}")
    return ResponseModel(
        status=True, status_code=200,
        msg_en=f"Removed {removed} pending bangumi",
        msg_zh=f"已移除 {removed} 个待审核番剧",
        data={"removed": removed},
    )
