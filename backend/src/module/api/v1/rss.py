import logging

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from module.api.middleware.auth import get_current_user
from module.api.response import u_response
from module.concurrency.mutation import serialized
from module.conf import settings
from module.conf.log import mask_secrets
from module.database.engine import get_db_session
from module.domain.value_objects import APIResponse, BangumiParsingError, ResponseModel
from module.mikan.session_store import mask_my_bangumi_url
from module.models import (
    BangumiCandidate,
    RSSItem,
    RSSUpdate,
)
from module.models.bangumi import BangumiRead
from module.repositories.bangumi import BangumiRepository
from module.repositories.rss import RSSRepository
from module.services.collector import RecreateRefused, SeasonCollectorService
from module.services.downloader.factory import create_downloader
from module.services.downloader.interface import DownloaderRefused
from module.services.relocate import RelocatingRefused
from module.services.rss_feeds import (
    FeedEdit,
    PreviewRejected,
    add_feed,
    delete_feed,
    delete_feeds,
    mask_candidate_urls,
    pending_torrent_preview,
    remove_pending,
    restore_masked_urls,
    update_feed,
)
from module.services.search_adapter import AsyncRSSAnalyserAdapter
from module.services.shown import FeedChange, Shown, answers_stale_view, shown_now
from module.services.torrent_status import rss_torrent_status

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/rss", tags=["rss"])

analyser = AsyncRSSAnalyserAdapter()


def _parsing_error_response(e: BangumiParsingError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "status": False,
            "status_code": 422,
            "error_type": "bangumi_parsing_failed",
            "msg_en": e.msg_en,
            "msg_zh": e.msg_zh,
            "partial_data": {
                "raw_title": e.raw_title,
                "group": e.partial_data.get("group"),
                "season": e.partial_data.get("season"),
                "resolution": e.partial_data.get("resolution"),
                "subtitle": e.partial_data.get("subtitle"),
            },
        },
    )


def _masked_url_response() -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "msg_en": "Paste the whole RSS URL; a masked one names no saved feed.",
            "msg_zh": "请贴上完整的 RSS 链接，遮罩过的链接对不上任何已保存的 RSS。",
        },
    )


@router.get(
    path="", response_model=list[RSSItem], dependencies=[Depends(get_current_user)]
)
async def get_rss(session: AsyncSession = Depends(get_db_session)):
    """Every feed, with a MyBangumi token cut to its last 4 characters in
    the URL and the last error: the token reads the owner's subscriptions
    from anywhere. The backend reads the stored URL by feed id."""
    rss_repo = RSSRepository(session)
    return [
        RSSItem.model_validate(feed).model_copy(update={
            "url": mask_my_bangumi_url(feed.url),
            "last_error": mask_secrets(feed.last_error) if feed.last_error else feed.last_error,
        })
        for feed in await rss_repo.get_all()
    ]


@router.post(
    path="/add", dependencies=[Depends(get_current_user)]
)
async def add_rss(
    rss: RSSItem,
    official_title: str | None = None,
    season: int | None = None,
    group_name: str | None = None,
    skip_bangumi: bool = False,
    session: AsyncSession = Depends(get_db_session),
):
    try:
        result = await add_feed(
            session, analyser, rss, official_title, season, group_name, skip_bangumi
        )
    except BangumiParsingError as e:
        return _parsing_error_response(e)
    if isinstance(result, ResponseModel):
        return u_response(result)
    if result.rss_id is not None:
        # The new feed as the add dialog now shows it: its subscribe sends
        # this back (``services/shown.py``).
        shown = await shown_now(session, feeds=[result.rss_id], change="recreate")
        return JSONResponse(
            status_code=200,
            content={
                "status": True, "msg_en": "RSS added successfully.", "msg_zh": "RSS 添加成功。",
                "rss_id": result.rss_id, "shown": shown.model_dump(mode="json"),
            },
        )
    return JSONResponse(
        status_code=200,
        content={"msg_en": "RSS added successfully.", "msg_zh": "RSS 添加成功。"},
    )


@router.post(
    path="/enable/many",
    response_model=APIResponse,
    dependencies=[Depends(get_current_user)],
)
async def enable_many_rss(rss_ids: list[int], session: AsyncSession = Depends(get_db_session)):
    rss_repo = RSSRepository(session)
    async with serialized(session):
        for rss_id in rss_ids:
            await rss_repo.enable(rss_id)
        await session.commit()
    return u_response(ResponseModel(
        status=True, status_code=200,
        msg_en="Enable RSS successfully.", msg_zh="启用 RSS 成功。",
    ))


_FILES_NOT_DELETED = {
    "msg_en": "The downloader did not confirm deleting the files; the RSS feed was kept. Try again.",
    "msg_zh": "下载器未确认删除文件，已保留该 RSS 订阅。请重试。",
}


@router.get(
    path="/targets",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def get_targets(
    rss_id: list[int] = Query(...),
    change: FeedChange = "delete",
    session: AsyncSession = Depends(get_db_session),
):
    """What deleting (``change=delete``) or recreating these feeds
    touches, as a page shows it before the owner confirms: ``shown`` (send
    it back with the change) and the cards it lists."""
    shown = await shown_now(session, feeds=rss_id, change=change)
    rows = await BangumiRepository(session).get_by_ids(list(shown.cards))
    return {
        "shown": shown.model_dump(),
        "bangumi": [
            {
                "id": row.id,
                "rss_id": row.rss_id,
                "official_title": row.title,
                "group_name": row.group_name,
                "deleted": bool(row.deleted),
                "version": row.version,
            }
            for row in (rows[i] for i in sorted(rows))
        ],
    }


@router.delete(
    path="/delete/{rss_id}",
    dependencies=[Depends(get_current_user)],
)
@answers_stale_view
async def delete_rss(
    rss_id: int,
    file: bool = False,
    shown: Shown | None = Body(default=None, embed=True),
    session: AsyncSession = Depends(get_db_session),
):
    try:
        deleted = await delete_feed(session, rss_id, file, shown)
    except DownloaderRefused:
        return JSONResponse(status_code=502, content=_FILES_NOT_DELETED)
    except RelocatingRefused as refused:
        return u_response(refused.answer)
    if deleted:
        return JSONResponse(
            status_code=200,
            content={"msg_en": "Delete RSS successfully.", "msg_zh": "删除 RSS 成功。"},
        )
    else:
        return JSONResponse(
            status_code=404,
            content={"msg_en": "Delete RSS failed.", "msg_zh": "删除 RSS 失败。"},
        )


@router.post(
    path="/delete/many",
    response_model=APIResponse,
    dependencies=[Depends(get_current_user)],
)
@answers_stale_view
async def delete_many_rss(
    rss_ids: list[int] = Body(...),
    file: bool = False,
    shown: Shown | None = Body(default=None, embed=True),
    session: AsyncSession = Depends(get_db_session),
):
    try:
        result = await delete_feeds(session, rss_ids, file, shown)
    except RelocatingRefused as refused:
        return u_response(refused.answer)
    if result.kept:
        return u_response(ResponseModel(
            status=False, status_code=502,
            msg_en=(
                f"Deleted {result.deleted} RSS feeds; {result.kept} kept because the "
                "downloader did not confirm deleting their files. Try again."
            ),
            msg_zh=(
                f"已删除 {result.deleted} 个 RSS 订阅；{result.kept} 个因下载器未确认删除文件而保留，请重试。"
            ),
        ))
    return u_response(ResponseModel(
        status=True, status_code=200,
        msg_en=f"Deleted {result.deleted} RSS feeds.", msg_zh=f"已删除 {result.deleted} 个 RSS 订阅。",
    ))


@router.patch(
    path="/disable/{rss_id}",
    dependencies=[Depends(get_current_user)],
)
async def disable_rss(rss_id: int, session: AsyncSession = Depends(get_db_session)):
    rss_repo = RSSRepository(session)
    async with serialized(session):
        result = await rss_repo.disable(rss_id)
        await session.commit()
    if result:
        return JSONResponse(
            status_code=200,
            content={"msg_en": "Disable RSS successfully.", "msg_zh": "禁用 RSS 成功。"},
        )
    else:
        return JSONResponse(
            status_code=404,
            content={"msg_en": "Disable RSS failed.", "msg_zh": "禁用 RSS 失败。"},
        )


@router.post(
    path="/disable/many",
    response_model=APIResponse,
    dependencies=[Depends(get_current_user)],
)
async def disable_many_rss(rss_ids: list[int], session: AsyncSession = Depends(get_db_session)):
    rss_repo = RSSRepository(session)
    async with serialized(session):
        for rss_id in rss_ids:
            await rss_repo.disable(rss_id)
        await session.commit()
    return u_response(ResponseModel(
        status=True, status_code=200,
        msg_en="Disable RSS successfully.", msg_zh="禁用 RSS 成功。",
    ))


@router.patch(
    path="/update/{rss_id}",
    dependencies=[Depends(get_current_user)],
)
async def update_rss(
    rss_id: int, data: RSSUpdate,
    current_user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    outcome = await update_feed(session, rss_id, data)
    if outcome == FeedEdit.MASKED_URL:
        return JSONResponse(
            status_code=422,
            content={
                "msg_en": "Paste the whole RSS URL; a masked one cannot be saved.",
                "msg_zh": "请贴上完整的 RSS 链接，遮罩过的链接无法保存。",
            },
        )
    if outcome == FeedEdit.NOT_FOUND:
        return JSONResponse(
            status_code=404,
            content={"msg_en": "Update RSS failed.", "msg_zh": "更新 RSS 失败。"},
        )
    return JSONResponse(
        status_code=200,
        content={"msg_en": "Update RSS successfully.", "msg_zh": "更新 RSS 成功。"},
    )


@router.post(
    path="/refresh/all",
    dependencies=[Depends(get_current_user)],
)
async def refresh_all():
    """Refresh every enabled feed via the same pipeline the scheduler uses.

    Returns 409 if the cron tick is currently in progress so two refreshes
    never share the per-feed RssLockRegistry concurrently.
    """
    from module.scheduler.jobs.rss_refresh import (
        run_refresh_once,
        try_acquire_refresh_lock,
    )

    lock = await try_acquire_refresh_lock()
    if lock is None:
        return JSONResponse(
            status_code=409,
            content={
                "msg_en": "RSS refresh already in progress; try again shortly.",
                "msg_zh": "RSS 刷新正在进行，请稍后再试。",
            },
        )
    try:
        result = await run_refresh_once(rss_id=None)
    finally:
        lock.release()
    if not result.ok:
        return JSONResponse(
            status_code=500,
            content={
                "msg_en": "Refresh all RSS failed.",
                "msg_zh": "刷新 RSS 失败。",
                "error": result.error,
            },
        )
    return JSONResponse(
        status_code=200,
        content={"msg_en": "Refresh all RSS successfully.", "msg_zh": "刷新 RSS 成功。"},
    )


@router.post(
    path="/refresh/{rss_id}",
    dependencies=[Depends(get_current_user)],
)
async def refresh_rss(rss_id: int):
    """Refresh a single feed via the same pipeline the scheduler uses."""
    from module.scheduler.jobs.rss_refresh import (
        run_refresh_once,
        try_acquire_refresh_lock,
    )

    lock = await try_acquire_refresh_lock()
    if lock is None:
        return JSONResponse(
            status_code=409,
            content={
                "msg_en": "RSS refresh already in progress; try again shortly.",
                "msg_zh": "RSS 刷新正在进行，请稍后再试。",
            },
        )
    try:
        result = await run_refresh_once(rss_id=rss_id)
    finally:
        lock.release()
    if not result.ok:
        return JSONResponse(
            status_code=500,
            content={
                "msg_en": "Refresh RSS failed.",
                "msg_zh": "刷新 RSS 失败。",
                "error": result.error,
            },
        )
    return JSONResponse(
        status_code=200,
        content={"msg_en": "Refresh RSS successfully.", "msg_zh": "刷新 RSS 成功。"},
    )


@router.get(
    path="/torrent",
    response_model=list[dict],  # type: ignore[type-arg]
    dependencies=[Depends(get_current_user)],
)
async def get_torrent(rss_id: int, session: AsyncSession = Depends(get_db_session)):
    return await rss_torrent_status(session, rss_id)


@router.post(
    path="/recreate/{rss_id}",
    response_model=list[BangumiCandidate],
    dependencies=[Depends(get_current_user)],
)
async def recreate_rss_rules(
    rss_id: int,
    official_title: str | None = None,
    season: int | None = None,
    group_name: str | None = None,
    session: AsyncSession = Depends(get_db_session),
):
    rss_repo = RSSRepository(session)
    rss = await rss_repo.get_by_id(rss_id)

    if not rss:
        return JSONResponse(
            status_code=404,
            content={"msg_en": "RSS feed not found.", "msg_zh": "RSS订阅未找到。"},
        )

    try:
        local_analyser = AsyncRSSAnalyserAdapter()

        if rss.aggregate:
            logger.info(f"[RSS] Recreate aggregate RSS: {rss.name}")

            torrents = await local_analyser.get_rss_torrents(rss.url, full_parse=True, apply_filter=False)
            if not torrents:
                return JSONResponse(
                    status_code=404,
                    content={"msg_en": "Cannot find any torrent in the RSS feed.", "msg_zh": "无法在 RSS 订阅中找到任何种子。"},
                )

            bangumi_list = await local_analyser.torrents_to_data(torrents, rss, full_parse=True)
            if not bangumi_list:
                return JSONResponse(
                    status_code=404,
                    content={"msg_en": "Cannot parse any torrent from the RSS feed.", "msg_zh": "无法解析 RSS 订阅中的任何种子。"},
                )

            logger.info(f"[RSS] Recreate found {len(bangumi_list)} bangumi rules")
            return mask_candidate_urls(bangumi_list)

        else:
            logger.info(f"[RSS] Recreate non-aggregate RSS: {rss.name}")
            result = await local_analyser.link_to_data(rss, official_title, season, group_name)

            if isinstance(result, BangumiCandidate):
                return mask_candidate_urls([result])
            else:
                return JSONResponse(
                    status_code=result.status_code,
                    content={"msg_en": result.msg_en, "msg_zh": result.msg_zh},
                )

    except BangumiParsingError as e:
        return _parsing_error_response(e)
    except Exception as e:
        reason = mask_secrets(str(e))
        logger.error(f"[RSS] Recreate rules failed: {reason}")
        return JSONResponse(
            status_code=500,
            content={"msg_en": f"Failed to parse RSS feed: {reason}", "msg_zh": f"解析 RSS 订阅失败：{reason}"},
        )


@router.post(
    "/analysis", response_model=BangumiCandidate, dependencies=[Depends(get_current_user)]
)
async def analysis(rss: RSSItem, session: AsyncSession = Depends(get_db_session)):
    if not await restore_masked_urls(session, rss):
        return _masked_url_response()
    data = await analyser.link_to_data(rss)
    if isinstance(data, BangumiCandidate):
        return mask_candidate_urls([data])[0]
    else:
        return u_response(data)


@router.post(
    "/analysis/torrents", response_model=list[dict], dependencies=[Depends(get_current_user)]  # type: ignore[type-arg]
)
async def analysis_torrents(
    rss: RSSItem, _filter: str | None = None, title_raw: str | None = None,
    session: AsyncSession = Depends(get_db_session),
):
    if not await restore_masked_urls(session, rss):
        return _masked_url_response()
    return await analyser.analyse_torrents(rss, _filter or "", title_raw or "")


@router.post(
    "/collect", response_model=APIResponse, dependencies=[Depends(get_current_user)]
)
@answers_stale_view
async def download_collection(data: BangumiCandidate, session: AsyncSession = Depends(get_db_session)):
    if not await restore_masked_urls(session, None, [data]):
        return _masked_url_response()
    downloader = create_downloader(settings)
    result = await SeasonCollectorService.collect_season(session, downloader, data, data.rss_link)
    return u_response(result)


@router.post(
    "/subscribe", response_model=APIResponse, dependencies=[Depends(get_current_user)]
)
async def subscribe(
    data: BangumiCandidate, rss: RSSItem, file: bool = False,
    included_hashes: list[str] | None = Body(default=None),
    excluded_hashes: list[str] | None = Body(default=None),
    shown: Shown | None = Body(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    if not await restore_masked_urls(session, rss, [data]):
        return _masked_url_response()
    downloader = create_downloader(settings)
    try:
        result = await SeasonCollectorService.subscribe_season(
            session, downloader, data, parser=rss.parser, delete_files=file,
            included_hashes=included_hashes,
            excluded_hashes=excluded_hashes,
            shown=shown,
        )
        return u_response(result)
    except RecreateRefused as e:
        return u_response(e.response())
    except ValueError as e:
        return u_response(ResponseModel(
            status=False, status_code=409,
            msg_en=str(e),
            msg_zh=f"该番剧已从其他 RSS 源订阅。请先删除现有订阅。({e})",
        ))


@router.post(
    "/subscribe/batch", response_model=APIResponse, dependencies=[Depends(get_current_user)]
)
async def subscribe_batch(
    bangumi_list: list[BangumiCandidate], rss: RSSItem, file: bool = False,
    torrent_selections: list[dict[str, list[str]]] | None = Body(default=None),
    shown: Shown | None = Body(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    if not await restore_masked_urls(session, rss, bangumi_list):
        return _masked_url_response()
    downloader = create_downloader(settings)
    try:
        result = await SeasonCollectorService.subscribe_batch(
            session, downloader, bangumi_list, rss.id, parser=rss.parser, delete_files=file,
            torrent_selections=torrent_selections,
            shown=shown,
        )
        return u_response(result)
    except RecreateRefused as e:
        return u_response(e.response())
    except Exception as e:
        logger.error(f"Batch subscription failed: {e}")
        return u_response(ResponseModel(
            status=False, status_code=500,
            msg_en=f"Batch subscription failed: {str(e)}",
            msg_zh=f"批量订阅失败: {str(e)}",
        ))


@router.get(
    path="/pending-counts",
    response_model=dict[str, dict[str, int]],
    dependencies=[Depends(get_current_user)],
)
async def get_pending_counts(session: AsyncSession = Depends(get_db_session)):
    """``/{rss_id}/pending-count`` for every feed at once:
    ``{"counts": {"<rss_id>": pending_count}}``."""
    feeds = await RSSRepository(session).get_all()
    by_rss = await BangumiRepository(session).pending_counts_by_rss()
    counts: dict[str, int] = {}
    for rss in feeds:
        count, has_bangumi = by_rss.get(rss.id, (0, False))
        if count == 0 and not rss.aggregate and not has_bangumi:
            count = 1
        counts[str(rss.id)] = count
    return {"counts": counts}


@router.get(
    path="/{rss_id}/pending-count",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def get_pending_count(rss_id: int, session: AsyncSession = Depends(get_db_session)):
    rss_repo = RSSRepository(session)
    bangumi_repo = BangumiRepository(session)

    rss = await rss_repo.get_by_id(rss_id)
    if not rss:
        return JSONResponse(
            status_code=404,
            content={"detail": "RSS feed not found"},
        )

    count = await bangumi_repo.count_pending_by_rss_id(rss_id)
    if count == 0 and not rss.aggregate:
        bangumi = await bangumi_repo.get_by_rss(rss_id)
        if not bangumi:
            count = 1
    return {"pending_count": count}


@router.get(
    path="/{rss_id}/pending",
    response_model=list[BangumiRead],
    dependencies=[Depends(get_current_user)],
)
async def get_pending_bangumi(rss_id: int, session: AsyncSession = Depends(get_db_session)):
    bangumi_repo = BangumiRepository(session)
    rows = await bangumi_repo.get_pending_review(rss_id=rss_id)
    return [BangumiRead.from_row(row) for row in rows]


@router.get(
    path="/aggregate/pending/{rss_id}",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def get_pending_bangumi_list(rss_id: int, session: AsyncSession = Depends(get_db_session)):
    rss_repo = RSSRepository(session)
    bangumi_repo = BangumiRepository(session)

    rss = await rss_repo.get_by_id(rss_id)
    if not rss:
        return JSONResponse(
            status_code=404,
            content={"detail": "RSS feed not found"},
        )
    if not rss.aggregate:
        return JSONResponse(
            status_code=400,
            content={"detail": "This endpoint only works for aggregate RSS feeds"},
        )

    pending_list = await bangumi_repo.get_pending_review(rss_id=rss_id)

    bangumi_data = []
    for bangumi in pending_list:
        bangumi_data.append({
            "id": bangumi.id,
            "rss_id": bangumi.rss_id,
            "official_title": bangumi.title,
            "year": bangumi.year,
            "season": bangumi.season,
            "group_name": bangumi.group_name,
            "dpi": bangumi.dpi,
            "source": bangumi.source,
            "subtitle": bangumi.subtitle,
            "filter": bangumi.filter,
            "rss_link": bangumi.rss_link,
            "poster_link": bangumi.poster,
            "pending_review": bangumi.pending_review,
            "global_filter_matches": (
                [m.strip() for m in bangumi.global_filter_matches.split(",")]
                if bangumi.global_filter_matches
                else []
            ),
        })

    active_count = await bangumi_repo.count_active_by_rss_id(rss_id)

    return {
        "pending_count": len(pending_list),
        "active_count": active_count,
        "bangumi": bangumi_data,
    }


@router.delete(
    path="/aggregate/pending/{rss_id}",
    response_model=APIResponse,
    dependencies=[Depends(get_current_user)],
)
async def remove_pending_bangumi(
    rss_id: int,
    bangumi_ids: list[int] = Body(...),
    session: AsyncSession = Depends(get_db_session),
):
    return u_response(await remove_pending(session, rss_id, bangumi_ids))


@router.get(
    path="/aggregate/pending/{rss_id}/{bangumi_id}/torrents",
    response_model=list[dict],  # type: ignore[type-arg]
    dependencies=[Depends(get_current_user)],
)
async def get_pending_torrent_preview(
    rss_id: int,
    bangumi_id: int,
    _filter: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    result = await pending_torrent_preview(session, rss_id, bangumi_id, _filter)
    if isinstance(result, PreviewRejected):
        return JSONResponse(
            status_code=result.status_code,
            content={"detail": result.detail},
        )
    return result
