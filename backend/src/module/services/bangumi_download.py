"""Send a saved bangumi's torrents to the downloader on a user's request."""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.conf import settings
from module.conf.const import is_mikan_season_rss
from module.domain.filters import excludes_by_filter
from module.domain.ledger_states import AttemptState
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.domain.value_objects import ResponseModel
from module.repositories.bangumi import BangumiRepository
from module.repositories.ledger import LedgerRepository
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import held_answer, remove_to_download_again
from module.services.download_submit import send
from module.services.downloader.factory import create_downloader
from module.services.ledger_runtime import ledger_enabled
from module.services.rss_engine import RSSEngine

logger = logging.getLogger(__name__)


def _response(status_code: int, msg_en: str, msg_zh: str) -> ResponseModel:
    return ResponseModel(
        status=status_code == 200, status_code=status_code, msg_en=msg_en, msg_zh=msg_zh
    )


async def redownload_torrent(session: AsyncSession, torrent_id: int) -> ResponseModel:
    """Delete the torrent's task and add it again for its bangumi, or for
    the bangumi its name matches when it has none. In the downloader lane
    from a fresh read through the commit; the queue is handed back while
    the downloader answers. A task another bangumi also records is never
    deleted with its files (409). The turn that decides queues the row again
    and writes the old task's removal: when the downloader does not take the
    download now, the refresh goes on."""
    async with downloader_lane(), serialized(session):
        found = await _redownload_owners(session, torrent_id, fresh=True)
        if isinstance(found, ResponseModel):
            return found
        return await _redownload_locked(session, *found)


async def _redownload_owners(
    session: AsyncSession, torrent_id: int, fresh: bool
) -> tuple[Torrent, Bangumi] | ResponseModel:
    """The torrent and the bangumi it is re-downloaded for, or the response
    that refuses it."""
    torrent_repo = TorrentRepository(session)
    bangumi_repo = BangumiRepository(session)

    torrent = await torrent_repo.get_by_id(torrent_id, fresh=fresh)
    if not torrent:
        return _response(404, "Torrent not found in database.", "数据库中未找到该种子。")

    if torrent_repo.is_excluded(torrent):
        return _response(
            400, "Cannot download an excluded torrent.", "无法下载已排除的种子。"
        )

    bangumi = None
    if torrent.bangumi_id:
        bangumi = await bangumi_repo.get_by_id(torrent.bangumi_id, fresh=fresh)

    if not bangumi:
        matched = await bangumi_repo.match_torrent(torrent.name)
        if matched and fresh:
            matched = await bangumi_repo.get_by_id(matched.id, fresh=True)
        if matched and not excludes_by_filter(torrent.name, matched.filter):
            bangumi = matched

    if not bangumi:
        return _response(
            404,
            "Associated Bangumi rule not found or matched.",
            "未找到或匹配到关联的番剧规则。",
        )

    if bangumi.deleted:
        return _response(
            400,
            f"{bangumi.title} is disabled. Enable it before re-downloading its torrents.",
            f"{bangumi.title} 已禁用，请先启用再重新下载。",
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
    return torrent, bangumi


async def _redownload_locked(
    session: AsyncSession, torrent: Torrent, bangumi: Bangumi
) -> ResponseModel:
    if ledger_enabled(settings):
        return await _queue_for_inbox(session, torrent, bangumi)
    torrent_repo = TorrentRepository(session)
    downloader = create_downloader(settings)
    torrent_id, torrent_hash, torrent_name = torrent.id, torrent.hash, torrent.name
    owners = {bangumi.id} | ({torrent.bangumi_id} if torrent.bangumi_id else set())

    if torrent_hash:
        if await torrent_repo.get_hashes_owned_elsewhere([torrent_hash], owners):
            return _response(
                409,
                f"Another bangumi also has {torrent_name}; deleting its files would break that one. "
                "Re-download it from the downloader instead.",
                f"另一部番剧也有 {torrent_name}，删除它的文件会连带影响那部番剧，"
                "所以没有重新下载。请在下载器里处理这个任务。",
            )
    if held := await held_answer(session, owners):
        return held
    torrent.bangumi_id = bangumi.id
    torrent.picked = True
    await session.flush()
    await remove_to_download_again(session, torrent)
    await session.commit()

    sent = await send(session, downloader, [torrent_id])
    taken = torrent_id not in sent.waiting
    if taken and await torrent_repo.get_by_id(torrent_id, fresh=True) is None:
        return _response(
            409,
            f"{torrent_name} was removed while it was re-added; the downloader keeps the new task.",
            f"重新加入 {torrent_name} 期间它已被删除，下载器里保留新的任务。",
        )

    if torrent_id in sent.held:
        return _response(
            200,
            f"qBittorrent already has {torrent_name} as a torrent of your own, outside AutoBangumi's category and "
            "folder. Nothing was deleted or downloaded again; this show uses that one.",
            f"qBittorrent 里已有你自己添加的 {torrent_name}，它不在 AutoBangumi 的分类和文件夹中。"
            "所以没有删除，也没有重新下载；这部番会使用它。",
        )
    if taken:
        return _response(
            200,
            f"Successfully re-added {torrent_name} to downloader.",
            f"成功将 {torrent_name} 重新添加到下载器。",
        )
    row = await torrent_repo.get_by_id(torrent_id, fresh=True)
    if row is not None and row.state == TorrentState.DOWNLOADING:
        return _response(
            502,
            f"The downloader did not answer for {torrent_name}. Its old files go; if it did not get the "
            "download, an RSS refresh sends it again after a few minutes.",
            f"下载器没有回应 {torrent_name} 的下载请求。它的旧文件会被删除；如果下载器没有收到，"
            "几分钟后的 RSS 刷新会重新送出。",
        )
    if await torrent_repo.sendable_with_owner(torrent_id) is None:
        return _response(
            502,
            f"The downloader did not take {torrent_name}, and its old files go. Download it again later.",
            f"下载器没有接受 {torrent_name}，它的旧文件会被删除。请稍后再次下载。",
        )
    return _response(
        502,
        f"The downloader did not take {torrent_name}. Its old files go, and the next RSS refresh downloads "
        "it again.",
        f"下载器没有接受 {torrent_name}。它的旧文件会被删除，下一次 RSS 刷新会重新下载它。",
    )


def _live_message(name: str, attempt_id: int, state: AttemptState) -> tuple[str, str]:
    """Why a Download of a torrent with a live attempt queued nothing, by
    what the attempt does: only a ``downloading`` one may wait on a task the
    owner removed (``task_gone``, then Abandon under Needs you)."""
    if state is AttemptState.DOWNLOADING:
        return (
            f"{name} is downloading (attempt {attempt_id}), so nothing was queued. If you removed its task "
            "in PikPak, within about 30 minutes it ends by itself or shows under Needs you, where you can "
            "abandon it and download it again.",
            f"{name} 正在下载中（attempt {attempt_id}），所以没有排入下载。如果你已在 PikPak 删除了它的任务，"
            "约 30 分钟后它会自动解锁，或出现在「需要处理」，届时可放弃它并重新下载。",
        )
    if state is AttemptState.SUBMITTING:
        return (
            f"{name} is being sent to PikPak (attempt {attempt_id}), so nothing was queued. "
            "Wait for it to finish.",
            f"{name} 正在送出下载（attempt {attempt_id}），所以没有排入下载。请稍候它完成。",
        )
    return (
        f"{name} is downloaded and its files are being sorted (attempt {attempt_id}), so nothing was queued. "
        "Wait for it to finish.",
        f"{name} 已下载完成，正在整理文件（attempt {attempt_id}），所以没有排入下载。请稍候它完成。",
    )


async def wait_for_inbox(session: AsyncSession, torrent: Torrent, bangumi: Bangumi) -> str | None:
    """Inside a turn, no attempt of the torrent live: the row waits to be
    sent again, and from then on no download of it so far writes on it
    (``TorrentRepository.row_of_attempt``). The owner picked this release, so
    its bangumi's filter does not drop it. None once it waits;
    ``unsendable`` when the refresh's dispatch would never send it: the caller
    rolls the turn back. The row is marked as asked for by the owner: a
    refused send of a collection then waits for them
    (``InboxService._asked_collection``)."""
    torrent.bangumi_id = bangumi.id
    torrent.picked = True
    torrent.state = TorrentState.QUEUED
    await session.flush()
    torrents = TorrentRepository(session)
    await torrents.queue_again([torrent.id])
    if await torrents.sendable_with_owner(torrent.id) is None:
        return "unsendable"
    return None


async def _queue_for_inbox(session: AsyncSession, torrent: Torrent, bangumi: Bangumi) -> ResponseModel:
    """PikPak: the torrent is queued, then sent to a new inbox folder (a new
    attempt) right after the commit, by the refresh's own dispatch
    (``wake_inbox_dispatch``); the next refresh sends it if that wake is
    lost. Nothing is deleted: its earlier files stay where the ledger has
    them, and a new release of a placed episode waits for the owner. Only a row
    that dispatch would send (``TorrentRepository.sendable_with_owner``) is
    queued: one that would never be sent is refused and nothing changes. A
    torrent that already has a live attempt (submitting, downloading or inventorying) is refused
    409 and nothing changes: the dispatch could start no new attempt
    (``uq_attempt_live``), so a 200 would say queued while nothing is sent.
    The message says what the attempt is doing (``_live_message``)."""
    from module.scheduler.jobs.rss_refresh import wake_inbox_dispatch

    torrent_id, name, title = torrent.id, torrent.name, bangumi.title
    live = await LedgerRepository(session).live_attempt(torrent_id)
    if live is not None:
        state = AttemptState(live.state).value
        logger.info("[Redownload] %s already has live attempt %s (%s); not queued", name, live.id, state)
        return _response(409, *_live_message(name, live.id, AttemptState(live.state)))
    refused = await wait_for_inbox(session, torrent, bangumi)
    if refused is not None:
        await session.rollback()
        return _response(
            400,
            f"{name} would never be sent ({title} is inactive or waits for review, or the torrent has no "
            "link), so it was not queued.",
            f"{name} 不会被送出（{title} 未启用或等待审核，或种子没有链接），所以没有排入下载。",
        )
    await session.commit()
    wake_inbox_dispatch([torrent_id])
    return _response(
        200,
        f"Queued {name}; sending it to PikPak now.",
        f"已将 {name} 排入下载，正在送往 PikPak。",
    )


async def activate_pending(
    session: AsyncSession,
    bangumi_id: int,
    filter: str | None,
    included_hashes: list[str] | None,
    excluded_hashes: list[str] | None,
) -> ResponseModel:
    """Take the bangumi out of review (one change: a second activation of
    the same bangumi waits and finds it no longer pending), then download."""
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)
    async with serialized(session):
        success, message = await bangumi_repo.activate_pending(bangumi_id, filter)
        if not success:
            if message == "Bangumi not found":
                return _response(404, message, "找不到这部番剧，可能已被删除，请重新整理。")
            # A second click, or another tab, activated it first.
            return _response(
                409,
                "This bangumi is already active (an earlier click activated it).",
                "这部番剧已经启用了（刚才那次点击已经生效），不用再启用一次。",
            )

        bangumi = await bangumi_repo.get_by_id(bangumi_id)
        rss_id = bangumi.rss_id if bangumi else None
        # The picks are on the rows before the feed is read, so nothing that
        # goes wrong from here drops them.
        await torrent_repo.pick(included_hashes or [], bangumi_id, rss_id=rss_id)
        if excluded_hashes:
            await torrent_repo.exclude_hashes(excluded_hashes, bangumi_id, rss_id=rss_id)

        await session.commit()

    bangumi = await bangumi_repo.get_by_id(bangumi_id)
    if not bangumi:
        return _response(
            500,
            "Internal error: bangumi not found after activation",
            "内部错误：激活后未找到番剧",
        )

    downloader = create_downloader(settings)
    download_result = await RSSEngine.download_bangumi(session, downloader, bangumi_id)

    if download_result.ok:
        answer = _response(
            200,
            f"Bangumi activated. {download_result.message}",
            f"番剧已激活。{download_result.message_zh}",
        )
    else:
        answer = _response(
            200,
            f"Bangumi activated but download issue: {download_result.message}",
            f"番剧已激活，但下载出现问题：{download_result.message_zh}",
        )
    if download_result.waiting:
        answer.data = {"waiting": download_result.waiting}
    return answer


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
            f"Backfilled {title} from source. {result.message}",
            f"已从来源回补 {title}。{result.message_zh}",
        )

    return _response(
        200,
        f"Backfill finished for {title} with issue: {result.message}",
        f"{title} 回补完成，但出现问题：{result.message_zh}",
    )
