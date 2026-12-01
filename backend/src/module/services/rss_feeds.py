"""Add and delete RSS feeds, with the bangumi and files that hang off them."""

import asyncio
import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.bangumi_lock import bangumi_locks, hash_locks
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
from module.services.bangumi_rules import revive_for_subscribe
from module.services.downloader.factory import create_downloader
from module.services.downloader.interface import DownloaderRefused
from module.services.identity_resolver import (
    find_conflicting_mikan_subscription,
    resolve_series_for_rss,
)
from module.services.rss_engine import RSSEngine
from module.services.search_adapter import AsyncRSSAnalyserAdapter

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
    rss_repo = RSSRepository(session)
    bangumi_repo = BangumiRepository(session)

    if rss.name:
        rss_name = rss.name
    else:
        def _fetch_title():
            with RequestContent() as req:
                return req.get_rss_title(rss.url)
        rss_name = await asyncio.to_thread(_fetch_title) or rss.url

    if skip_bangumi:
        new_rss = await rss_repo.create({
            "url": rss.url, "name": rss_name,
            "aggregate": rss.aggregate, "parser": rss.parser, "enabled": True,
        })
        await session.commit()
        return FeedAdded(rss_id=new_rss.id)

    if not rss.aggregate:
        data = await analyser.link_to_data(rss, official_title, season, group_name)
        if isinstance(data, ResponseModel) and not data.status:
            return data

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

        if isinstance(data, BangumiCandidate):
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

            downloader = create_downloader(settings)
            download_result = await RSSEngine.download_bangumi(session, downloader, created_id)

            if download_result.all_filtered:
                await bangumi_repo.update_pending_review(created_id, True, data.filter)
                await session.commit()
                logger.info(
                    f"[RSS] Bangumi {data.official_title} set to pending review "
                    f"(all torrents filtered by: {data.filter})"
                )

        else:
            await session.commit()

        return FeedAdded()
    else:
        new_rss = await rss_repo.create({
            "url": rss.url, "name": rss_name,
            "aggregate": rss.aggregate, "parser": rss.parser, "enabled": True,
        })
        await session.commit()
        return FeedAdded()


async def _cascade_delete_files(
    rss_repo: RSSRepository, rss_id: int, session: AsyncSession, only: set[int] | None = None
) -> None:
    """Trash PikPak/qBittorrent files for every torrent reachable from this RSS
    (of the bangumi in ``only``, when given). Raises when the downloader fails
    or refuses, so the feed stays for a retry instead of going with its files
    left behind."""
    candidates = await rss_repo.collect_cascade_hashes(rss_id, only=only)
    if not candidates:
        return
    async with hash_locks(candidates):
        still = set(await rss_repo.collect_cascade_hashes(rss_id, only=only))
        hashes = [h for h in candidates if h in still]
        if not hashes:
            return
        downloader = create_downloader(settings)
        if not await downloader.torrents_delete(
            hashes,
            await TorrentRepository(session).tracked_with_ownership(hashes),
            delete_files=True,
        ):
            raise DownloaderRefused(f"The downloader refused to delete {len(hashes)} torrent(s)")


async def delete_feed(
    session: AsyncSession, rss_id: int, delete_files: bool, only: set[int] | None = None
) -> bool:
    """Delete the feed with its bangumi. Deleting files holds their locks so
    a refresh submit in flight is recorded first and its task removed with
    the rest; keeping files touches no downloader and waits for none.

    ``only``: the bangumi the user confirmed. A bangumi that reached the feed
    since (a path that skipped the feed's lock) keeps its row and files and
    only loses the feed."""
    rss_repo = RSSRepository(session)
    owners = await rss_repo.cascade_bangumi_ids(rss_id) if delete_files else []
    if only is not None:
        owners = [i for i in owners if i in only]
    async with bangumi_locks(owners):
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
    feeds masked): the feed ``rss.id`` names, else the one stored feed with
    that masked URL. ``rss.url`` and every candidate's ``rss_link`` part are
    restored in place. False when a masked URL matches no stored feed."""
    from module.mikan.session_store import mask_my_bangumi_url

    stored = None

    async def restore(url: str) -> str | None:
        nonlocal stored
        if MASK not in url:
            return url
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
    """Save a feed edit (``RSSUpdate``) under the feed's lock: an
    unsubscribe that checked the feed belongs to the Mikan account keeps it
    that way until its local step is done, and an edit made meanwhile waits.

    A masked MyBangumi URL that is the stored one keeps it (the WebUI saves
    the feed it listed); any other masked URL is refused."""
    from module.concurrency.rss_lock import shared_rss_locks
    from module.mikan.session_store import mask_my_bangumi_url

    changes = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}
    async with shared_rss_locks().hold(rss_id):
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


async def delete_feeds(session: AsyncSession, rss_ids: list[int], delete_files: bool) -> int:
    rss_repo = RSSRepository(session)
    owners = [
        bangumi_id
        for rss_id in rss_ids
        for bangumi_id in await rss_repo.cascade_bangumi_ids(rss_id)
    ] if delete_files else []
    async with bangumi_locks(owners):
        deleted = 0
        for rss_id in rss_ids:
            if delete_files:
                await _cascade_delete_files(rss_repo, rss_id, session)
            if await rss_repo.cascade_delete(rss_id):
                deleted += 1
            # Commit each feed: the next feed's file delete awaits the
            # downloader, which must not happen with a write pending.
            await session.commit()
        return deleted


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
        inserted = await RSSEngine.collect_pending_candidates_from_source(
            session, bangumi_id
        )
        if inserted:
            await session.commit()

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
    takes no lock."""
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
