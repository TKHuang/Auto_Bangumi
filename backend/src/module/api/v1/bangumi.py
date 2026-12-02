import logging
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from module.api.middleware.auth import get_current_user
from module.api.response import error_response, u_response
from module.concurrency.mutation import serialized
from module.database.engine import get_db_session
from module.mikan.account_client import get_mikan_account
from module.models.bangumi import BangumiRead, BangumiUpdate
from module.models.episode_version import FollowLatest, ResolveConflict, SwitchVersion
from module.repositories.bangumi import BangumiRepository
from module.repositories.torrent import TorrentRepository
from module.services import (
    bangumi_download,
    bangumi_rules,
    subscription,
    version_center,
)
from module.services.mikan_errors import ServiceError
from module.services.poster import refresh_poster_of, refresh_stale_posters
from module.services.shown import Shown, answers_stale_view, shown_now
from module.services.torrent_status import bangumi_torrent_status, completion_counts

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/bangumi", tags=["bangumi"])


def _no_ids():
    return JSONResponse(
        status_code=404,
        content={"msg_en": "No IDs provided", "msg_zh": "未提供 ID"},
    )


@router.get(
    "/get/all", response_model=list[BangumiRead], dependencies=[Depends(get_current_user)]
)
async def get_all_data(session: AsyncSession = Depends(get_db_session)):
    # DB-only — never call the downloader here. Clients fetch
    # /bangumi/completion-status separately to populate completed_count.
    # This avoids blocking the page render on slow backends like PikPak.
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)

    orm_bangumi_list = await bangumi_repo.get_listed()
    visible_counts = await torrent_repo.visible_counts_by_bangumi()
    schema_bangumi_list = []

    for orm_bangumi in orm_bangumi_list:
        schema_bangumi = BangumiRead.from_row(orm_bangumi)
        # Explicit so the contract is obvious: this endpoint NEVER returns
        # a real completion count; the frontend must call
        # /bangumi/completion-status separately.
        schema_bangumi.completed_count = None
        if orm_bangumi.id and orm_bangumi.id in visible_counts:
            counts = visible_counts[orm_bangumi.id]
            schema_bangumi.torrent_count = counts.torrents
            schema_bangumi.episode_count = counts.episodes
        schema_bangumi_list.append(schema_bangumi)

    return schema_bangumi_list


@router.get(
    "/completion-status",
    response_model=dict[int, int],
    dependencies=[Depends(get_current_user)],
)
async def get_completion_status(session: AsyncSession = Depends(get_db_session)):
    # Returns {bangumi_id: episodes downloaded} computed against live
    # downloader state. Split from /get/all so cards can render before this
    # resolves — PikPak's offline_list call can take seconds on a cold cache.
    counts = await completion_counts(session)
    if counts is None:
        return JSONResponse(
            status_code=503,
            content={
                "msg_en": "Downloader unavailable",
                "msg_zh": "下载器暂时不可用",
            },
        )
    return counts


@router.get(
    "/get/{bangumi_id}",
    response_model=BangumiRead,
    dependencies=[Depends(get_current_user)],
)
async def get_data(bangumi_id: int, session: AsyncSession = Depends(get_db_session)):
    bangumi_repo = BangumiRepository(session)
    data = await bangumi_repo.get_by_id(bangumi_id)
    if not data:
        return JSONResponse(
            status_code=404,
            content={"msg_en": f"Can't find data with {bangumi_id}", "msg_zh": f"无法找到 id {bangumi_id} 的数据"},
        )
    return BangumiRead.from_row(data)


@router.patch(
    "/update/{bangumi_id}",
    dependencies=[Depends(get_current_user)],
)
@answers_stale_view
async def update_rule(
    bangumi_id: int,
    data: BangumiUpdate,
    session: AsyncSession = Depends(get_db_session),
):
    return u_response(await bangumi_rules.update_rule(session, bangumi_id, data))


@router.delete(
    path="/delete/{bangumi_id}",
    dependencies=[Depends(get_current_user)],
)
@answers_stale_view
async def delete_rule(
    bangumi_id: int,
    file: bool = False,
    shown: Shown | None = Body(default=None, embed=True),
    session: AsyncSession = Depends(get_db_session),
):
    return u_response(await bangumi_rules.delete_rule(session, bangumi_id, file, shown))


@router.delete(
    path="/delete",
    dependencies=[Depends(get_current_user)],
)
@answers_stale_view
async def delete_many_rule(
    bangumi_id: list[int] = Body(...),
    file: bool = False,
    shown: Shown | None = Body(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    if not bangumi_id:
        return _no_ids()
    return u_response(await bangumi_rules.delete_rules(session, bangumi_id, file, shown))


@router.delete(
    path="/disable/{bangumi_id}",
    dependencies=[Depends(get_current_user)],
)
@answers_stale_view
async def disable_rule(
    bangumi_id: int,
    file: bool = False,
    shown: Shown | None = Body(default=None, embed=True),
    session: AsyncSession = Depends(get_db_session),
):
    return u_response(await bangumi_rules.disable_rule(session, bangumi_id, file, shown))


@router.delete(
    path="/disable",
    dependencies=[Depends(get_current_user)],
)
@answers_stale_view
async def disable_many_rule(
    bangumi_id: list[int] = Body(...),
    file: bool = False,
    shown: Shown | None = Body(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    if not bangumi_id:
        return _no_ids()
    return u_response(await bangumi_rules.disable_rules(session, bangumi_id, file, shown))


@router.patch(
    path="/enable/{bangumi_id}",
    dependencies=[Depends(get_current_user)],
)
async def enable_rule(bangumi_id: int, session: AsyncSession = Depends(get_db_session)):
    return u_response(await bangumi_rules.enable_rule(session, bangumi_id))


@router.delete(
    "/reset/all", dependencies=[Depends(get_current_user)]
)
async def reset_all(session: AsyncSession = Depends(get_db_session)):
    bangumi_repo = BangumiRepository(session)
    async with serialized(session):
        await bangumi_repo.delete_all()
        await session.commit()
    return JSONResponse(
        status_code=200,
        content={"msg_en": "Reset all rules successfully.", "msg_zh": "重置所有规则成功。"},
    )


@router.post(
    path="/refresh/poster/all",
    dependencies=[Depends(get_current_user)],
)
async def refresh_poster(session: AsyncSession = Depends(get_db_session)):
    await refresh_stale_posters(session)
    return JSONResponse(
        status_code=200,
        content={"msg_en": "Refresh poster link successfully.", "msg_zh": "刷新海报链接成功。"},
    )


@router.post(
    path="/refresh/poster/{bangumi_id}",
    dependencies=[Depends(get_current_user)],
)
async def refresh_poster_by_id(bangumi_id: int, session: AsyncSession = Depends(get_db_session)):
    if not await refresh_poster_of(session, bangumi_id):
        return JSONResponse(
            status_code=404,
            content={"msg_en": f"Can't find id {bangumi_id}", "msg_zh": f"无法找到 id {bangumi_id}"},
        )
    return JSONResponse(
        status_code=200,
        content={"msg_en": "Refresh poster link successfully.", "msg_zh": "刷新海报链接成功。"},
    )


@router.get(
    "/torrent/{bangumi_id}",
    response_model=list[dict[str, Any]],
    dependencies=[Depends(get_current_user)],
)
async def get_torrent_status(bangumi_id: int, session: AsyncSession = Depends(get_db_session)):
    return await bangumi_torrent_status(session, bangumi_id)


@router.post(
    "/torrent/download",
    dependencies=[Depends(get_current_user)],
)
async def download_torrent(torrent_id: int = Query(...), session: AsyncSession = Depends(get_db_session)):
    return u_response(await bangumi_download.redownload_torrent(session, torrent_id))


@router.post(
    path="/{bangumi_id}/activate",
    dependencies=[Depends(get_current_user)],
)
async def activate_pending_bangumi(
    bangumi_id: int,
    filter: str | None = Body(default=None, embed=True),
    included_hashes: list[str] | None = Body(default=None, embed=True),
    excluded_hashes: list[str] | None = Body(default=None, embed=True),
    session: AsyncSession = Depends(get_db_session),
):
    return u_response(
        await bangumi_download.activate_pending(
            session, bangumi_id, filter, included_hashes, excluded_hashes
        )
    )


@router.post(
    path="/{bangumi_id}/retrigger-rename",
    dependencies=[Depends(get_current_user)],
)
async def retrigger_rename(bangumi_id: int, session: AsyncSession = Depends(get_db_session)):
    return u_response(await bangumi_rules.retrigger_rename(session, bangumi_id))


@router.get(
    path="/rename-conflicts",
    dependencies=[Depends(get_current_user)],
)
async def list_rename_conflicts(
    bangumi_id: Optional[int] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    """List torrents that were not renamed: skipped on a name collision
    (``status`` ``conflict``) or failed (``status`` ``error``, with the reason
    in ``error``).

    A conflict stays on ``rename_status=CONFLICT`` and the auto-renamer
    will NOT retry it; an error is retried on every rename tick. The user must either delete one of the duplicates
    (``DELETE /bangumi/torrent/{torrent_id}``), tweak the bangumi rule so the
    targets no longer collide, or call
    ``POST /bangumi/rename-conflicts/{torrent_id}/retry`` to ask the renamer
    to try again on the next tick.
    """
    torrent_repo = TorrentRepository(session)
    bangumi_repo = BangumiRepository(session)
    rows = await torrent_repo.get_rename_conflicts(bangumi_id)
    unversioned = await version_center.unversioned_conflict_ids(session, [row.id for row in rows])
    rows = [row for row in rows if row.id in unversioned]

    bangumi_titles: dict[int, str] = {}
    for row in rows:
        if row.bangumi_id is None or row.bangumi_id in bangumi_titles:
            continue
        b = await bangumi_repo.get_by_id(row.bangumi_id)
        if b is not None:
            bangumi_titles[row.bangumi_id] = b.title

    return JSONResponse(
        status_code=200,
        content={
            "conflicts": [
                {
                    "torrent_id": row.id,
                    "bangumi_id": row.bangumi_id,
                    "bangumi_title": bangumi_titles.get(row.bangumi_id or -1, ""),
                    "torrent_name": row.name,
                    "torrent_hash": row.hash,
                    "conflict_target": row.rename_conflict_target,
                    "status": row.rename_status.value,
                    "error": row.rename_error,
                }
                for row in rows
            ],
        },
    )


@router.post(
    path="/rename-conflicts/{torrent_id}/retry",
    dependencies=[Depends(get_current_user)],
)
async def retry_rename_conflict(
    torrent_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    """Move a CONFLICT or ERROR row back to PENDING so the renamer retries it.

    Use after the user has manually resolved the collision (e.g. removed the
    duplicate file in the cloud, or changed the bangumi rule).
    """
    torrent_repo = TorrentRepository(session)
    async with serialized(session):
        torrent = await torrent_repo.get_by_id(torrent_id)
        if torrent is None:
            return JSONResponse(
                status_code=404,
                content={
                    "msg_en": f"Torrent {torrent_id} not found.",
                    "msg_zh": f"找不到 torrent {torrent_id}。",
                },
            )
        await torrent_repo.clear_rename_conflict(torrent_id)
        await session.commit()
    return JSONResponse(
        status_code=200,
        content={
            "msg_en": "Conflict cleared; renamer will retry on next tick.",
            "msg_zh": "冲突已清除，下一次重命名将重试。",
        },
    )


@router.post(
    path="/{bangumi_id}/backfill-source",
    dependencies=[Depends(get_current_user)],
)
async def backfill_source(bangumi_id: int, session: AsyncSession = Depends(get_db_session)):
    return u_response(await bangumi_download.backfill_from_source(session, bangumi_id))


def _content(result):
    if result.status_code >= 400:
        return u_response(result)
    return JSONResponse(status_code=result.status_code, content=result.data)


@router.get(path="/{bangumi_id}/episodes", dependencies=[Depends(get_current_user)])
async def list_episodes(bangumi_id: int, session: AsyncSession = Depends(get_db_session)):
    episodes = await version_center.list_episodes(session, bangumi_id)
    if episodes is None:
        return JSONResponse(status_code=404, content={"msg_en": "Bangumi not found", "msg_zh": "找不到番劇", "error_type": "not_found"})
    return JSONResponse(status_code=200, content=episodes)


@router.get(path="/episodes/{slot_id}", dependencies=[Depends(get_current_user)])
async def episode_detail(slot_id: int, session: AsyncSession = Depends(get_db_session)):
    detail = await version_center.episode_detail(session, slot_id)
    if detail is None:
        return JSONResponse(status_code=404, content={"msg_en": "Episode not found", "msg_zh": "找不到這一集", "error_type": "not_found"})
    return JSONResponse(status_code=200, content=detail)


@router.post(path="/episodes/{slot_id}/switch", dependencies=[Depends(get_current_user)])
async def switch_episode_version(slot_id: int, body: SwitchVersion, session: AsyncSession = Depends(get_db_session)):
    return u_response(await version_center.switch(session, slot_id, body.member_id, body.slot_version))


@router.post(path="/episodes/{slot_id}/follow-latest", dependencies=[Depends(get_current_user)])
async def follow_latest_version(slot_id: int, body: FollowLatest, session: AsyncSession = Depends(get_db_session)):
    return u_response(await version_center.follow_latest(session, slot_id, body.slot_version))


@router.post(path="/version-swaps/{swap_id}/retry", dependencies=[Depends(get_current_user)])
async def retry_version_swap(swap_id: int, session: AsyncSession = Depends(get_db_session)):
    return u_response(await version_center.retry_swap(session, swap_id))


@router.post(path="/version-swaps/{swap_id}/cancel", dependencies=[Depends(get_current_user)])
async def cancel_version_swap(swap_id: int, session: AsyncSession = Depends(get_db_session)):
    return u_response(await version_center.cancel_swap(session, swap_id))


@router.get(path="/version-swaps", dependencies=[Depends(get_current_user)])
async def list_version_swaps(
    limit: int = Query(default=20, ge=1, le=100),
    trigger: Optional[str] = Query(default=None),
    bangumi_id: Optional[int] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    return _content(await version_center.list_swaps(session, limit, trigger, bangumi_id))


@router.get(path="/version-conflicts", dependencies=[Depends(get_current_user)])
async def list_version_conflicts(
    bangumi_id: Optional[int] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    return _content(await version_center.list_conflicts(session, bangumi_id))


@router.post(path="/version-conflicts/{slot_id}/resolve", dependencies=[Depends(get_current_user)])
async def resolve_version_conflict(slot_id: int, body: ResolveConflict, session: AsyncSession = Depends(get_db_session)):
    return u_response(
        await version_center.resolve_conflict(session, slot_id, body.action, body.member_id, body.episode_key)
    )


class UnsubscribeBody(BaseModel):
    keep_bangumi: bool = True
    confirm_shared_rss: bool = False
    # ``shared_bangumis[].key`` of every card the owner confirmed.
    confirmed_bangumi_keys: Optional[list[str]] = None
    manual_mikan_url: Optional[str] = None
    # The card (and its feed) as ``GET /{id}/subscription`` showed it.
    shown: Optional[Shown] = None


@router.get(path="/{bangumi_id}/subscription", dependencies=[Depends(get_current_user)])
async def get_subscription(bangumi_id: int, session: AsyncSession = Depends(get_db_session)):
    source = await subscription.describe_source(session, bangumi_id)
    if source is None:
        return JSONResponse(
            status_code=404,
            content={
                "status": False, "error_code": "bangumi_not_found",
                "msg_en": f"Bangumi {bangumi_id} not found.", "msg_zh": f"找不到番剧 {bangumi_id}。",
            },
        )
    snap = get_mikan_account().snapshot()
    shown = await subscription.unsubscribe_shown(session, bangumi_id)
    # What an unsubscribe from this dialog acts on: send it back.
    return {**source.to_json(snap.state, snap.my_bangumi_rss_url), "shown": shown.model_dump(mode="json")}


@router.post(path="/{bangumi_id}/unsubscribe", dependencies=[Depends(get_current_user)])
async def unsubscribe(
    bangumi_id: int,
    body: UnsubscribeBody = Body(default_factory=UnsubscribeBody),
    session: AsyncSession = Depends(get_db_session),
):
    try:
        return await subscription.unsubscribe_card(
            session,
            get_mikan_account(),
            bangumi_id,
            keep_bangumi=body.keep_bangumi,
            confirm_shared_rss=body.confirm_shared_rss,
            confirmed_bangumi_keys=body.confirmed_bangumi_keys,
            manual_mikan_url=body.manual_mikan_url,
            shown=body.shown,
        )
    except ServiceError as error:
        return error_response(error)
