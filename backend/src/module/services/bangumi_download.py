"""Send a saved bangumi's torrents to the downloader on a user's request."""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.activation_lock import try_acquire_bangumi_activation_lock
from module.conf import settings
from module.conf.const import is_mikan_season_rss
from module.domain.filters import excludes_by_filter
from module.domain.value_objects import ResponseModel
from module.repositories.bangumi import BangumiRepository
from module.repositories.torrent import TorrentRepository
from module.services.download_submit import submit
from module.services.downloader.factory import create_downloader
from module.services.rss_engine import RSSEngine

logger = logging.getLogger(__name__)


def _response(status_code: int, msg_en: str, msg_zh: str) -> ResponseModel:
    return ResponseModel(
        status=status_code == 200, status_code=status_code, msg_en=msg_en, msg_zh=msg_zh
    )


async def redownload_torrent(session: AsyncSession, torrent_id: int) -> ResponseModel:
    torrent_repo = TorrentRepository(session)
    bangumi_repo = BangumiRepository(session)

    torrent = await torrent_repo.get_by_id(torrent_id)
    if not torrent:
        return _response(404, "Torrent not found in database.", "数据库中未找到该种子。")

    if torrent_repo.is_excluded(torrent):
        return _response(
            400, "Cannot download an excluded torrent.", "无法下载已排除的种子。"
        )

    bangumi = None
    if torrent.bangumi_id:
        bangumi = await bangumi_repo.get_by_id(torrent.bangumi_id)

    if not bangumi:
        matched = await bangumi_repo.match_torrent(torrent.name)
        if matched and not excludes_by_filter(torrent.name, matched.filter):
            bangumi = matched

    if not bangumi:
        return _response(
            404,
            "Associated Bangumi rule not found or matched.",
            "未找到或匹配到关联的番剧规则。",
        )

    if (
        torrent.hash
        and torrent.bangumi_id != bangumi.id
        and not await torrent_repo.check_new_by_hash([torrent.hash], bangumi.id)
    ):
        return _response(
            409,
            f"{bangumi.title} already has this torrent. Re-download it from that bangumi.",
            f"{bangumi.title} 已有这个种子，请从该番剧重新下载。",
        )

    downloader = create_downloader(settings)

    if torrent.hash:
        try:
            await downloader.torrents_delete(
                [torrent.hash],
                await torrent_repo.tracked_with_ownership([torrent.hash]),
                delete_files=True,
            )
        except Exception:
            logger.debug(f"Failed to delete old torrent {torrent.hash} before re-download (may not exist)")

    result = await submit(session, downloader, bangumi.save_path, [torrent])

    if result.ok:
        torrent.downloaded = True
        torrent.renamed_at = None
        torrent.renamed_file_count = None
        torrent.pikpak_cloud_path = result.save_path
        torrent.bangumi_id = bangumi.id
        await session.commit()
        return _response(
            200,
            f"Successfully re-added {torrent.name} to downloader.",
            f"成功将 {torrent.name} 重新添加到下载器。",
        )
    else:
        return _response(
            404,
            f"Failed to add {torrent.name} to downloader. It might already exist.",
            f"添加 {torrent.name} 失败，可能已存在。",
        )


async def activate_pending(
    session: AsyncSession,
    bangumi_id: int,
    filter: str | None,
    included_hashes: list[str] | None,
    excluded_hashes: list[str] | None,
) -> ResponseModel:
    activation_lock = await try_acquire_bangumi_activation_lock(bangumi_id)
    if activation_lock is None:
        return _response(
            409, "Bangumi activation is already running.", "该番剧正在激活中，请稍后再试。"
        )

    try:
        return await _activate_pending_locked(
            session, bangumi_id, filter, included_hashes, excluded_hashes
        )
    finally:
        activation_lock.release()


async def _activate_pending_locked(
    session: AsyncSession,
    bangumi_id: int,
    filter: str | None,
    included_hashes: list[str] | None,
    excluded_hashes: list[str] | None,
) -> ResponseModel:
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)
    success, message = await bangumi_repo.activate_pending(bangumi_id, filter)
    if not success:
        return _response(400, message, "该番剧不在待审核状态")

    if excluded_hashes:
        bangumi = await bangumi_repo.get_by_id(bangumi_id)
        await torrent_repo.exclude_hashes(
            excluded_hashes,
            bangumi_id,
            rss_id=bangumi.rss_id if bangumi else None,
        )

    await session.commit()

    bangumi = await bangumi_repo.get_by_id(bangumi_id)
    if not bangumi:
        return _response(
            500,
            "Internal error: bangumi not found after activation",
            "内部错误：激活后未找到番剧",
        )

    downloader = create_downloader(settings)
    download_result = await RSSEngine.download_bangumi(
        session,
        downloader,
        bangumi_id,
        included_hashes=included_hashes,
    )

    if download_result.ok:
        return _response(
            200,
            f"Bangumi activated and {download_result.message}",
            f"番剧已激活，{download_result.message}",
        )
    else:
        return _response(
            200,
            f"Bangumi activated but download issue: {download_result.message}",
            f"番剧已激活，但下载出现问题：{download_result.message}",
        )


async def backfill_from_source(session: AsyncSession, bangumi_id: int) -> ResponseModel:
    bangumi_repo = BangumiRepository(session)
    bangumi = await bangumi_repo.get_by_id(bangumi_id)
    if not bangumi:
        return _response(
            404, f"Can't find data with {bangumi_id}", f"无法找到 id {bangumi_id} 的数据"
        )

    if not is_mikan_season_rss(bangumi.rss_link):
        return _response(
            400,
            "Backfill from source requires a season-specific Mikan RSS link.",
            "来源回补需要 season-specific 的 Mikan RSS 链接。",
        )

    downloader = create_downloader(settings)
    result = await RSSEngine.download_bangumi(session, downloader, bangumi_id)
    title = bangumi.title

    if result.ok:
        return _response(
            200,
            f"Backfilled {title} from source, downloaded {result.count} torrents",
            f"已从来源回补 {title}，下载了 {result.count} 个种子",
        )

    return _response(
        200,
        f"Backfill finished for {title} with issue: {result.message}",
        f"{title} 回补完成，但出现问题：{result.message}",
    )
