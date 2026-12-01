"""Where a bangumi's episodes come from, and how to stop them (design §2
shape 2, §6 v2).

``describe_source`` is the one owner of "which feed feeds this bangumi":

- ``mikan_aggregate``: an aggregate feed on a Mikan ``/RSS/MyBangumi`` URL.
- ``other_aggregate``: any other aggregate feed.
- ``single_rss``: a non-aggregate feed that feeds this bangumi only.
- ``shared_rss``: a non-aggregate feed that feeds other bangumi too.
- ``none``: no feed (``rss_id`` is NULL and no feed has its ``rss_link``).

A bangumi's feed is its ``rss_id``; with none, a feed whose URL is one of
its ``rss_link`` URLs, the same fallback ``RSSRepository.cascade_delete``
uses. Siblings are exactly what ``cascade_delete`` would remove with it.

``unsubscribe_card`` stops one bangumi's source with one switch,
``keep_bangumi``:

- Mikan aggregate: unsubscribe on Mikan first. On any Mikan failure nothing
  local changes. Then keep the card (detached from the feed, files kept) or
  delete its files and torrents and bury the rule (``bury_rule``): a hidden
  tombstone, so items MyBangumi still holds never build it again.
  ``mikan_subscribe`` lifts the tombstones of the show it subscribes.
- Single feed: never calls Mikan. Keep: detach the bangumi, then delete the
  feed row. Delete: delete the feed with its bangumi and files.
- Shared feed: as single, for every sibling, only with
  ``confirm_shared_rss``.

Mikan is called with no bangumi lock held and no SQLite write pending; the
local steps call ``bury_rule`` / ``delete_feed``, which take their own
locks. The feed's lock is taken before any bangumi lock.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.rss_lock import shared_rss_locks
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent
from module.mikan.account_client import (
    MikanAccountClient,
    MikanAccountError,
)
from module.mikan.parser import (
    build_season_rss_url,
    extract_mikan_ids_from_rss,
    is_my_bangumi_url,
    parse_canonical_bangumi_url,
)
from module.mikan.session_store import mask_my_bangumi_url
from module.repositories.bangumi import BangumiRepository
from module.repositories.rss import RSSRepository
from module.repositories.series import SeriesRepository
from module.repositories.torrent import TorrentRepository
from module.services.bangumi_rules import bury_rule, owned_hashes, revive_for_subscribe
from module.services.mikan_errors import ServiceError, remote_error
from module.services.rss_feeds import delete_feed

logger = logging.getLogger(__name__)


class SourceKind(StrEnum):
    MIKAN_AGGREGATE = "mikan_aggregate"
    OTHER_AGGREGATE = "other_aggregate"
    SINGLE_RSS = "single_rss"
    SHARED_RSS = "shared_rss"
    NONE = "none"


def classify_feed(aggregate: Optional[bool], url: Optional[str], others: int) -> SourceKind:
    """The source kind of a bangumi fed by a feed with ``others`` other bangumi."""
    if url is None:
        return SourceKind.NONE
    if aggregate:
        return SourceKind.MIKAN_AGGREGATE if is_my_bangumi_url(url) else SourceKind.OTHER_AGGREGATE
    return SourceKind.SHARED_RSS if others > 0 else SourceKind.SINGLE_RSS


@dataclass
class SubscriptionSource:
    bangumi_id: int
    official_title: str
    kind: SourceKind
    rss_id: Optional[int]
    rss_name: Optional[str]
    rss_url_display: Optional[str]
    rss_enabled: Optional[bool]
    mikan_bangumi_id: Optional[int]
    mikan_subgroup_id: Optional[int]
    ids_from: Optional[str]
    shared_bangumis: list[dict[str, Any]] = field(default_factory=list)
    owned_torrent_count: int = 0
    deleted: bool = False
    pending_review: bool = False

    def to_json(self, account_state: str) -> dict[str, Any]:
        return {
            "bangumi_id": self.bangumi_id,
            "official_title": self.official_title,
            "kind": self.kind.value,
            "rss_id": self.rss_id,
            "rss_name": self.rss_name,
            "rss_url_display": self.rss_url_display,
            "rss_enabled": self.rss_enabled,
            "mikan_bangumi_id": self.mikan_bangumi_id,
            "mikan_subgroup_id": self.mikan_subgroup_id,
            "mikan_ids_from": self.ids_from,
            "mikan_account_state": account_state,
            "shared_bangumis": self.shared_bangumis,
            "owned_torrent_count": self.owned_torrent_count,
            "deleted": self.deleted,
            "pending_review": self.pending_review,
        }


async def _feed_of(session: AsyncSession, rss_id: Optional[int], rss_link: Optional[str]) -> Optional[RSSItem]:
    rss_repo = RSSRepository(session)
    if rss_id is not None:
        return await rss_repo.get_by_id(rss_id)
    links = [link.strip() for link in (rss_link or "").split(",") if link.strip()]
    if rss_link and rss_link.strip():
        links.append(rss_link.strip())
    feeds = await rss_repo.get_by_urls(sorted(set(links)))
    return min(feeds, key=lambda feed: feed.id) if feeds else None


async def _mikan_ids(session: AsyncSession, bangumi) -> tuple[Optional[int], Optional[int], Optional[str]]:
    bangumi_id = bangumi.series.mikan_bangumi_id
    subgroup_id = bangumi.mikan_subgroup_id
    source = "db" if bangumi_id and subgroup_id else None
    for found_from, ids in (
        ("rss_link", extract_mikan_ids_from_rss(bangumi.rss_link)),
        ("mikan_url", parse_canonical_bangumi_url(bangumi.mikan_bangumi_url) or (None, None)),
    ):
        if bangumi_id and subgroup_id:
            break
        bangumi_id = bangumi_id or ids[0]
        subgroup_id = subgroup_id or ids[1]
        source = found_from
    if not (bangumi_id and subgroup_id):
        row = (
            await session.execute(
                select(Torrent.mikan_bangumi_id, Torrent.mikan_subgroup_id)
                .where(
                    Torrent.bangumi_id == bangumi.id,
                    Torrent.mikan_bangumi_id.is_not(None),
                    Torrent.mikan_subgroup_id.is_not(None),
                )
                .limit(1)
            )
        ).first()
        if row:
            bangumi_id = bangumi_id or row[0]
            subgroup_id = subgroup_id or row[1]
            source = "torrent"
    if not (bangumi_id and subgroup_id):
        source = None
    return bangumi_id, subgroup_id, source


async def describe_source(session: AsyncSession, bangumi_id: int) -> Optional[SubscriptionSource]:
    """The source of one bangumi, or None when it does not exist."""
    bangumi_repo = BangumiRepository(session)
    rss_repo = RSSRepository(session)
    torrent_repo = TorrentRepository(session)
    bangumi = await bangumi_repo.get_by_id(bangumi_id)
    if bangumi is None:
        return None
    feed = await _feed_of(session, bangumi.rss_id, bangumi.rss_link)
    sibling_ids: list[int] = []
    if feed is not None and not feed.aggregate:
        sibling_ids = [i for i in await rss_repo.cascade_bangumi_ids(feed.id) if i != bangumi.id]
    kind = classify_feed(feed.aggregate if feed else None, feed.url if feed else None, len(sibling_ids))

    siblings = await bangumi_repo.get_by_ids(sibling_ids) if sibling_ids else {}
    shared = [
        {"id": bangumi.id, "official_title": bangumi.title, "deleted": bool(bangumi.deleted)}
    ] + [
        {"id": row.id, "official_title": row.title, "deleted": bool(row.deleted)}
        for row in sorted(siblings.values(), key=lambda row: row.id)
    ] if kind == SourceKind.SHARED_RSS else []

    if kind in (SourceKind.SINGLE_RSS, SourceKind.SHARED_RSS):
        owned = len(await rss_repo.collect_cascade_hashes(feed.id))
    else:
        owned = len(await owned_hashes(torrent_repo, bangumi))

    mikan_bangumi_id, mikan_subgroup_id, ids_from = await _mikan_ids(session, bangumi)
    return SubscriptionSource(
        bangumi_id=bangumi.id,
        official_title=bangumi.title,
        kind=kind,
        rss_id=feed.id if feed else None,
        rss_name=feed.name if feed else None,
        rss_url_display=mask_my_bangumi_url(feed.url) if feed else None,
        rss_enabled=feed.enabled if feed else None,
        mikan_bangumi_id=mikan_bangumi_id,
        mikan_subgroup_id=mikan_subgroup_id,
        ids_from=ids_from,
        shared_bangumis=shared,
        owned_torrent_count=owned,
        deleted=bool(bangumi.deleted),
        pending_review=bool(bangumi.pending_review),
    )


def _not_found(bangumi_id: int) -> ServiceError:
    return ServiceError(
        404, "bangumi_not_found",
        f"Bangumi {bangumi_id} not found.", f"找不到番剧 {bangumi_id}。",
    )


async def _local_bury_rule(session: AsyncSession, bangumi_id: int, remote: str) -> None:
    try:
        result = await bury_rule(session, bangumi_id)
    except Exception as exc:
        await session.rollback()
        logger.exception("[Subscription] Deleting bangumi %s after unsubscribe failed", bangumi_id)
        raise ServiceError(
            500, "local_failed",
            f"Unsubscribed on Mikan, but deleting the rule failed: {type(exc).__name__}. Retry.",
            f"已在 Mikan 退订，但删除本地规则失败：{type(exc).__name__}，请重试。",
            {"remote": remote},
        ) from None
    if not result.status and result.status_code != 404:
        raise ServiceError(
            500, "local_failed", result.msg_en, result.msg_zh, {"remote": remote}
        )


async def _stop_feed(session: AsyncSession, rss_id: int, keep_bangumi: bool) -> dict[str, Any]:
    """Delete the feed, keeping its bangumi (and files) or deleting them."""
    async with shared_rss_locks().hold(rss_id):
        if keep_bangumi:
            kept = await RSSRepository(session).delete_keeping_bangumi(rss_id)
            await session.commit()
            return {"rss_deleted": True, "kept_bangumi_ids": kept, "deleted_bangumi_ids": []}
        removed = await RSSRepository(session).cascade_bangumi_ids(rss_id)
        try:
            await delete_feed(session, rss_id, delete_files=True)
        except Exception as exc:
            await session.rollback()
            logger.exception("[Subscription] Deleting feed %s with its files failed", rss_id)
            raise ServiceError(
                502, "downloader_failed",
                f"Deleting the files failed: {type(exc).__name__}. Nothing was removed; retry.",
                f"删除文件失败：{type(exc).__name__}，未移除任何内容，请重试。",
            ) from None
        return {"rss_deleted": True, "kept_bangumi_ids": [], "deleted_bangumi_ids": removed}


async def unsubscribe_card(
    session: AsyncSession,
    account: MikanAccountClient,
    bangumi_id: int,
    *,
    keep_bangumi: bool = True,
    confirm_shared_rss: bool = False,
    manual_mikan_url: Optional[str] = None,
) -> dict[str, Any]:
    source = await describe_source(session, bangumi_id)
    if source is None:
        raise _not_found(bangumi_id)
    bangumi_repo = BangumiRepository(session)
    if await bangumi_repo.is_merged_loser(bangumi_id):
        raise ServiceError(
            409, "merged_loser",
            "This bangumi was merged into another one; unsubscribe that one, or undo the merge first.",
            "这部番已合并到其他番剧，请对合并后的番剧取消订阅，或先撤销合并。",
        )
    row = await bangumi_repo.get_by_id(bangumi_id)
    if row.deleted and row.mikan_subgroup_id is not None:
        enabled = await bangumi_repo.get_by_series_and_subgroup(row.series_id, row.mikan_subgroup_id)
        if enabled is not None:
            raise ServiceError(
                409, "enabled_duplicate",
                "Another, enabled card downloads this show; unsubscribe on that card.",
                "另一张启用中的卡片在追这部番，请在那张卡片上取消订阅。",
                {"bangumi_id": enabled.id},
            )

    if source.kind == SourceKind.MIKAN_AGGREGATE:
        mikan_bangumi_id, subgroup_id = source.mikan_bangumi_id, source.mikan_subgroup_id
        if not (mikan_bangumi_id and subgroup_id) and manual_mikan_url:
            parsed = parse_canonical_bangumi_url(manual_mikan_url)
            if parsed is None:
                raise ServiceError(
                    422, "invalid_mikan_url",
                    "Paste a Mikan URL of the form https://mikanani.me/Home/Bangumi/<id>#<subgroup>.",
                    "请贴上 https://mikanani.me/Home/Bangumi/<id>#<字幕组> 格式的 Mikan 链接。",
                )
            mikan_bangumi_id = mikan_bangumi_id or parsed[0]
            subgroup_id = subgroup_id or parsed[1]
        if not (mikan_bangumi_id and subgroup_id):
            raise ServiceError(
                422, "mikan_ids_missing",
                "Cannot tell which Mikan bangumi and subgroup this is; paste its Mikan URL.",
                "无法确定对应的 Mikan 番剧与字幕组，请贴上它的 Mikan 链接。",
            )
        await session.commit()
        remote = "unsubscribed"
        try:
            await account.unsubscribe_bangumi(mikan_bangumi_id, subgroup_id)
        except MikanAccountError as exc:
            raise remote_error(exc) from None
        if keep_bangumi:
            await BangumiRepository(session).detach_from_rss([bangumi_id])
            await session.commit()
            local = {"kept_bangumi_ids": [bangumi_id], "deleted_bangumi_ids": []}
        else:
            await _local_bury_rule(session, bangumi_id, remote)
            local = {"kept_bangumi_ids": [], "deleted_bangumi_ids": [bangumi_id]}
        return {"kind": source.kind.value, "remote": remote, "rss_deleted": False, **local}

    if source.kind in (SourceKind.SINGLE_RSS, SourceKind.SHARED_RSS):
        if source.kind == SourceKind.SHARED_RSS and not confirm_shared_rss:
            raise ServiceError(
                409, "shared_rss_confirm_required",
                "This RSS feeds other bangumi too. Confirm to remove the whole feed.",
                "这个 RSS 还供应其他番剧，确认后才会移除整条 RSS。",
                {"shared_bangumis": source.shared_bangumis, "rss_id": source.rss_id},
            )
        result = await _stop_feed(session, source.rss_id, keep_bangumi)
        return {"kind": source.kind.value, "remote": "skipped", **result}

    if source.kind == SourceKind.OTHER_AGGREGATE:
        raise ServiceError(
            400, "unsupported_source",
            "This bangumi comes from an aggregate feed that is not Mikan's; AutoBangumi cannot unsubscribe it there.",
            "这部番来自非 Mikan 的聚合 RSS，AutoBangumi 无法替你退订。",
            {"kind": source.kind.value},
        )
    raise ServiceError(
        400, "no_source",
        "This bangumi has no RSS feed; there is nothing to unsubscribe.",
        "这部番没有对应的 RSS，没有可取消的订阅。",
        {"kind": source.kind.value},
    )


# ------------------------------------------------------------ Mikan page side


async def my_bangumi_feeds(session: AsyncSession) -> list[RSSItem]:
    return [feed for feed in await RSSRepository(session).get_all_aggregate() if is_my_bangumi_url(feed.url)]


def bound_feed(feeds: list[RSSItem], my_bangumi_rss_url: Optional[str]) -> Optional[RSSItem]:
    """The account's aggregate feed: the one with its token, else the only one."""
    if my_bangumi_rss_url:
        token = my_bangumi_rss_url.split("token=", 1)[-1]
        for feed in feeds:
            if feed.url.split("token=", 1)[-1] == token:
                return feed
        return None
    return feeds[0] if len(feeds) == 1 else None


_background: set[asyncio.Task] = set()


def schedule_feed_refresh(rss_id: int) -> None:
    """Refresh one feed in the background, like ``POST /rss/refresh/{id}``."""

    async def _run() -> None:
        from module.scheduler.jobs.rss_refresh import (
            run_refresh_once,
            try_acquire_refresh_lock,
        )

        lock = await try_acquire_refresh_lock()
        if lock is None:
            logger.info("[Subscription] A refresh is running; feed %s refreshes on its next tick", rss_id)
            return
        try:
            await run_refresh_once(rss_id=rss_id)
        except Exception:
            logger.exception("[Subscription] Background refresh of feed %s failed", rss_id)
        finally:
            lock.release()

    task = asyncio.create_task(_run())
    _background.add(task)
    task.add_done_callback(_background.discard)


async def mikan_subscribe(
    session: AsyncSession,
    account: MikanAccountClient,
    *,
    mikan_bangumi_id: int,
    subgroup_id: Optional[int],
    language: int,
    trigger_refresh: bool,
    subgroup_name: Optional[str] = None,
) -> dict[str, Any]:
    """Subscribe on Mikan, then bring the show's tombstones back on and feed
    its detached cards from MyBangumi again (the owner changed their mind)."""
    try:
        await account.subscribe_bangumi(mikan_bangumi_id, subgroup_id, language)
    except MikanAccountError as exc:
        raise remote_error(exc) from None
    feed = bound_feed(await my_bangumi_feeds(session), account.snapshot().my_bangumi_rss_url)
    series = await SeriesRepository(session).get_by_mikan_id(mikan_bangumi_id)
    if series is not None:
        feed_id = feed.id if feed is not None else None
        await revive_for_subscribe(
            session, series.id, subgroup_id, rss_id=feed_id, group_name=subgroup_name,
            rss_link_of=lambda sg: build_season_rss_url(mikan_bangumi_id, sg),
        )
        if feed_id is not None:
            for row in await BangumiRepository(session).list_by_series(series.id):
                if row.rss_id is None and subgroup_id in (None, row.mikan_subgroup_id):
                    row.rss_id = feed_id
        await session.commit()
    refresh_rss_id = feed.id if feed is not None and feed.enabled else None
    scheduled = bool(trigger_refresh and refresh_rss_id is not None)
    if scheduled:
        schedule_feed_refresh(refresh_rss_id)
    return {
        "remote": "subscribed",
        "aggregate_rss_id": feed.id if feed is not None else None,
        "refresh_scheduled": scheduled,
    }


async def mikan_unsubscribe(
    session: AsyncSession,
    account: MikanAccountClient,
    *,
    mikan_bangumi_id: int,
    subgroup_id: Optional[int],
    keep_bangumi: bool,
) -> dict[str, Any]:
    """Unsubscribe on Mikan, then handle the rules the Mikan aggregate feed
    built for it (single-feed rules are left alone)."""
    await session.commit()
    remote = "unsubscribed"
    try:
        await account.unsubscribe_bangumi(mikan_bangumi_id, subgroup_id)
    except MikanAccountError as exc:
        raise remote_error(exc) from None

    rows = await BangumiRepository(session).mikan_rules([mikan_bangumi_id])
    targets = [
        row.bangumi_id
        for row in rows
        if (subgroup_id is None or row.mikan_subgroup_id == subgroup_id)
        and not row.unsubscribed
        and classify_feed(row.rss_aggregate, row.rss_url, 0) == SourceKind.MIKAN_AGGREGATE
    ]
    if keep_bangumi:
        await BangumiRepository(session).detach_from_rss(targets)
        await session.commit()
        return {"remote": remote, "kept_bangumi_ids": targets, "deleted_bangumi_ids": []}
    for target in targets:
        await _local_bury_rule(session, target, remote)
    return {"remote": remote, "kept_bangumi_ids": [], "deleted_bangumi_ids": targets}
