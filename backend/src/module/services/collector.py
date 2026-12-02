"""Season Collector Service - Async bangumi collection and subscription."""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import Literal, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.concurrency.rss_lock import shared_rss_locks
from module.conf import settings
from module.domain.models.torrent import Torrent
from module.domain.value_objects import ResponseModel, TrackedTorrent, gen_save_path
from module.mikan.parser import extract_mikan_ids_from_rss
from module.models import BangumiCandidate
from module.repositories.bangumi import BangumiPatch, BangumiRepository
from module.repositories.rss import RSSRepository
from module.repositories.torrent import TorrentRepository
from module.services.bangumi_rules import revive_for_subscribe
from module.services.download_submit import (
    mark_submitted,
    submit,
    undo_submitted,
)
from module.services.downloader.interface import DownloaderProtocol
from module.services.identity_resolver import (
    find_conflicting_mikan_subscription,
    resolve_series_for_rss,
)
from module.services.rss_engine import BackfillResult, RSSEngine

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubscribeItem:
    """One bangumi to subscribe, with the user's manual torrent choices."""

    data: BangumiCandidate
    included_hashes: list[str] = field(default_factory=list)
    excluded_hashes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SubscribeOutcome:
    """``bangumi_id`` is set when ``kind`` is "subscribed" or
    "download_failed": the bangumi was saved, and "download_failed" means its
    download raised. ``download`` stays None when the download was not
    attempted or raised."""

    title: str
    kind: Literal["subscribed", "duplicate", "failed", "download_failed"]
    bangumi_id: int | None = None
    download: BackfillResult | None = None


async def _mark_rss_error(session: AsyncSession, rss_id: int) -> None:
    try:
        async with serialized(session):
            await RSSRepository(session).set_status(rss_id, "Error")
            await session.commit()
    except Exception as e:
        logger.warning(f"[Collector] Failed to set RSS status to Error: {e}")


async def _resolve_rss_id(session: AsyncSession, data: BangumiCandidate, parser: str) -> int:
    """The RSS row for ``data``: its ``rss_id`` if that row exists, else the
    row with its ``rss_link``, else a new one. Sets ``data.rss_id``."""
    rss_repo = RSSRepository(session)
    title = data.official_title or ""

    if data.rss_id and await rss_repo.get_by_id(data.rss_id) is None:
        logger.warning(
            "[Collector] RSS ID %s missing for %s; rebuilding RSS "
            "identity from rss_link=%s",
            data.rss_id,
            title,
            data.rss_link,
        )
        data.rss_id = None
    if data.rss_id:
        return data.rss_id

    for rss_item in await rss_repo.get_all():
        if rss_item.url == data.rss_link:
            data.rss_id = rss_item.id
            # The RSS may carry the channel title ("搜索結果:X") it was
            # created with before the bangumi title was parsed.
            if title and rss_item.name != title:
                rss_item.name = title
                await session.flush()
                logger.debug(f"[Collector] Updated RSS name to '{title}'")
            logger.debug(f"[Collector] Found existing RSS with ID {data.rss_id}")
            return rss_item.id

    new_rss = await rss_repo.create({
        "url": data.rss_link,
        "name": title,
        "aggregate": False,
        "parser": parser,
        "enabled": True,
    })
    data.rss_id = new_rss.id
    await session.flush()
    logger.debug(f"[Collector] Created new RSS with ID {data.rss_id}")
    return new_rss.id


async def _insert(
    session: AsyncSession,
    rss_id: int,
    item: SubscribeItem,
    seen: set[tuple[int, int | None]],
) -> int | None:
    """Insert ``item`` as a bangumi of ``rss_id`` and return its id.

    Returns None when ``seen`` already holds its (series_id,
    mikan_subgroup_id) identity: aggregate feeds can expose two torrent name
    variants of one identity (spec §6.2 partial UNIQUE), and inserting both
    would poison the whole transaction with one IntegrityError.
    """
    data = item.data
    title = data.official_title or ""
    data.added = True
    data.eps_collect = True
    data.rss_id = rss_id

    resolved = await resolve_series_for_rss(
        session,
        rss_link=data.rss_link,
        parsed_title=title,
        parsed_season=data.season or 1,
        parsed_poster=data.poster_link,
    )
    series_id = resolved.series.id
    _, subgroup_id = extract_mikan_ids_from_rss(data.rss_link)
    if (series_id, subgroup_id) in seen:
        logger.info(
            "[Collector] Skip duplicate identity in batch: "
            "series_id=%s subgroup_id=%s (title=%s)",
            series_id, subgroup_id, title,
        )
        return None
    seen.add((series_id, subgroup_id))

    revived = await revive_for_subscribe(
        session, series_id, subgroup_id, rss_id=rss_id,
        rss_link_of=lambda _sg: data.rss_link, group_name=data.group_name,
    ) if subgroup_id is not None else []
    bangumi_id = revived[0] if revived else (await BangumiRepository(session).create({
        "series_id": series_id,
        "mikan_subgroup_id": subgroup_id,
        "group_name": data.group_name or "Unknown",
        "dpi": data.dpi,
        "source": data.source,
        "subtitle": data.subtitle,
        "rss_link": data.rss_link,
        "rss_id": rss_id,
        "filter": data.filter or "",
        "eps_collect": True,
        "offset": data.offset,
        "added": True,
        "deleted": False,
        "pending_review": False,
        "active": True,
    })).id
    if item.excluded_hashes:
        await TorrentRepository(session).exclude_hashes(
            item.excluded_hashes, bangumi_id, rss_id=rss_id
        )
        logger.info(
            f"[Collector] Inserted {len(item.excluded_hashes)} excluded torrents "
            f"for {title}"
        )
    return bangumi_id


class SeasonCollectorService:
    """Service for collecting full seasons and managing subscriptions."""

    @staticmethod
    async def collect_season(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        bangumi: BangumiCandidate,
        link: Optional[str] = None,
    ) -> ResponseModel:
        """Collect all episodes for a bangumi season.

        Args:
            session: Async database session
            downloader: Downloader client
            bangumi: Bangumi to collect episodes for
            link: Optional direct RSS link (if None, uses SearchTorrent)

        Returns:
            ResponseModel with collection status
        """
        _title = bangumi.official_title or ""
        _season = bangumi.season or 1
        logger.info(f"Start collecting {_title} Season {_season}...")

        def _fetch_torrents():
            from module.searcher import SearchTorrent

            with SearchTorrent() as st:
                if not link:
                    return st.search_season(bangumi)
                else:
                    return st.get_torrents(link, bangumi.filter)

        legacy_torrents = await asyncio.to_thread(_fetch_torrents)

        # The search above is network only. From the database check of
        # which torrents are new through the record (or the rollback) it is
        # one change, in the one queue.
        async with serialized(session):
            return await SeasonCollectorService._collect(
                session, downloader, bangumi, legacy_torrents
            )

    @staticmethod
    async def _collect(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        bangumi: BangumiCandidate,
        legacy_torrents: list,
    ) -> ResponseModel:
        _title = bangumi.official_title or ""
        _season = bangumi.season or 1
        bangumi_repo = BangumiRepository(session)
        torrent_repo = TorrentRepository(session)
        torrents = [
            Torrent(
                name=t.name,
                url=t.url,
                homepage=t.homepage,
                hash=t.hash,
                bangumi_id=bangumi.id,
                rss_id=bangumi.rss_id,
            )
            for t in legacy_torrents
        ]

        # Use hash-based deduplication to prevent duplicate torrents (against database)
        if torrents:
            hashes = [t.hash for t in torrents if t.hash]
            new_hashes = await torrent_repo.check_new_by_hash(hashes, bangumi.id)
            new_torrents = [t for t in torrents if t.hash in new_hashes]
        else:
            new_torrents = []

        if not new_torrents:
            logger.info(
                f"No new torrents for {_title} (all duplicates filtered by database)."
            )
            return ResponseModel(
                status=False,
                status_code=404,
                msg_en=f"No new episodes found for {_title}.",
                msg_zh=f"{_title} 没有找到新剧集。",
            )

        # Pre-filter against downloader existing hashes
        already_in_qb_torrents = []
        qb_torrents = await downloader.torrents_info(
            await torrent_repo.tracked_by_hashes([t.hash for t in new_torrents if t.hash])
        )
        qb_existing_hashes = {t.hash.lower() for t in qb_torrents if t.hash}

        if qb_existing_hashes:
            truly_new_torrents = []
            for t in new_torrents:
                if t.hash and t.hash.lower() in qb_existing_hashes:
                    # Already in downloader - mark as downloaded for DB sync
                    t.downloaded = True
                    already_in_qb_torrents.append(t)
                else:
                    truly_new_torrents.append(t)

            if already_in_qb_torrents:
                logger.info(
                    f"[Collector] Found {len(already_in_qb_torrents)} torrents already in downloader "
                    f"for {_title}, will sync to database"
                )
            new_torrents = truly_new_torrents

        if not new_torrents:
            # All torrents already exist in downloader
            # Add them to database for tracking, mark as collected
            logger.info(f"All episodes for {_title} already in downloader.")
            bangumi.eps_collect = True
            await bangumi_repo.update_simple(bangumi.id, BangumiPatch(eps_collect=True))
            await session.flush()

            if already_in_qb_torrents:
                await torrent_repo.add_all_or_ignore(already_in_qb_torrents)
                await session.flush()
                logger.info(
                    f"[Collector] Synced {len(already_in_qb_torrents)} existing torrents to database "
                    f"for {_title}"
                )

            await session.commit()
            return ResponseModel(
                status=True,
                status_code=200,
                msg_en=f"All episodes for {_title} already in download client.",
                msg_zh=f"{_title} 的所有剧集已在下载客户端中。",
            )

        all_torrents_to_add = new_torrents + already_in_qb_torrents
        await torrent_repo.add_all_or_ignore(all_torrents_to_add)

        await session.commit()

        # --- Phase 2: NETWORK I/O (no DB transaction held) ---
        successfully_added_hashes: list[str] = []

        try:
            save_path = bangumi.save_path or gen_save_path(
                settings.downloader.path, _title, _season
            )
            result = await submit(
                session, downloader, save_path, new_torrents, rollback=True
            )

            if result.ok:
                logger.info(f"Collections of {_title} Season {_season} completed.")
                successfully_added_hashes = result.added

                # --- Phase 3: SHORT write transaction ---
                await mark_submitted(session, bangumi.id, result)
                bangumi.eps_collect = True
                await bangumi_repo.update_simple(bangumi.id, BangumiPatch(eps_collect=True))
                await session.commit()

                return ResponseModel(
                    status=True,
                    status_code=200,
                    msg_en=f"Collections of {_title} Season {_season} completed.",
                    msg_zh=f"收集 {_title} 第 {_season} 季完成。",
                )
            else:
                logger.warning(f"Already collected {_title} Season {_season}.")
                return ResponseModel(
                    status=False,
                    status_code=409,
                    msg_en=f"Collection of {_title} Season {_season} failed.",
                    msg_zh=f"收集 {_title} 第 {_season} 季失败, 种子已经添加。",
                )

        except Exception as e:
            logger.error(f"[Collector] Collection failed: {e}")
            # The common rollback: it keeps a task another bangumi owns.
            await undo_submitted(
                session,
                downloader,
                dict.fromkeys(successfully_added_hashes, save_path),
                {bangumi.id} if bangumi.id else set(),
            )
            raise

    @staticmethod
    async def subscribe(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        rss_id: int,
        items: list[SubscribeItem],
        *,
        delete_files: bool,
        partial: bool,
    ) -> list[SubscribeOutcome]:
        """Replace every bangumi of ``rss_id`` with ``items`` and download them.

        WRITE: delete the RSS's bangumi and insert ``items`` in one commit.
        NETWORK, with no transaction held: remove the old bangumi's downloader
        tasks (``delete_files`` keeps or deletes their files), then download
        each new bangumi. Excluded rows and hashes another bangumi also owns
        are not removed. Returns one outcome per item, in order.

        With ``partial``, an item that fails to insert or download is
        reported and the others go on. Otherwise its error aborts the call.
        Any abort rolls back the transaction, removes the torrents this call
        submitted, marks the RSS Error, and raises.

        Holds the feed's lock (``shared_rss_locks().hold``) throughout, so a
        refresh skips the feed meanwhile; nothing about the recreate is
        stored, so a restart cannot leave the feed skipped. Inside it the
        whole recreate is one change in the one queue (``mutation()``),
        downloads included: an explicit, rare action the owner waits for.
        """
        bangumi_repo = BangumiRepository(session)
        torrent_repo = TorrentRepository(session)
        rss_repo = RSSRepository(session)
        submitted: dict[str, str] = {}
        created_ids: set[int] = set()

        async with shared_rss_locks().hold(rss_id), serialized(session):
            try:
                old_tasks: list[tuple[list[str], str, list[TrackedTorrent], int]] = []
                existing = await bangumi_repo.get_by_rss(rss_id)
                old_ids = [b.id for b in existing]
                for bangumi in existing:
                    db_torrents = await torrent_repo.get_visible_by_bangumi(bangumi.id)
                    hash_list = [t.hash for t in db_torrents if t.hash]
                    if hash_list:
                        old_tasks.append((
                            hash_list,
                            bangumi.title,
                            TorrentRepository.tracked(db_torrents),
                            bangumi.series_id,
                        ))
                if existing:
                    # gc_series=False: the inserts below reuse these series rows;
                    # removing them now would FK-violate those inserts. Series GC
                    # belongs to the user-initiated bangumi DELETE only.
                    deleted_count = await bangumi_repo.delete_many(
                        old_ids, gc_series=False
                    )
                    logger.info(
                        f"[Collector] Deleted {deleted_count} bangumi from RSS ID "
                        f"{rss_id} before inserting {len(items)} new ones"
                    )

                outcomes: list[SubscribeOutcome] = []
                seen: set[tuple[int, int | None]] = set()
                for item in items:
                    title = item.data.official_title or ""
                    try:
                        bangumi_id = await _insert(session, rss_id, item, seen)
                    except Exception as e:
                        if not partial:
                            raise
                        logger.error("[Collector] Failed to insert %s: %r", title, e)
                        outcomes.append(SubscribeOutcome(title, "failed"))
                        continue
                    if bangumi_id is None:
                        outcomes.append(SubscribeOutcome(title, "duplicate"))
                        continue
                    created_ids.add(bangumi_id)
                    outcomes.append(SubscribeOutcome(title, "subscribed", bangumi_id))

                await session.commit()
                logger.info(
                    f"[Collector] Committed {len(created_ids)}/{len(items)} bangumi "
                    f"for RSS ID {rss_id}"
                )

                # A hash another bangumi (an old one kept elsewhere, or a new
                # one of this feed) owns keeps its task.
                for candidates, title, tracked, series_id in old_tasks:
                    shared = await torrent_repo.get_hashes_owned_elsewhere(
                        candidates, created_ids
                    ) | await torrent_repo.get_hashes_downloaded_by(
                        candidates, created_ids
                    )
                    hash_list = [
                        h for h in candidates if TorrentRepository._norm(h) not in shared
                    ]
                    if not hash_list:
                        continue
                    await downloader.torrents_delete(
                        hash_list,
                        torrent_repo.deleted_with_ownership(hash_list, tracked, series_id),
                        delete_files=delete_files,
                    )
                    logger.info(
                        f"[Collector] Deleted {len(hash_list)} torrents for {title} "
                        f"(delete_files={delete_files})"
                    )

                for index, (item, outcome) in enumerate(zip(items, outcomes)):
                    if outcome.bangumi_id is None:
                        continue
                    try:
                        result = await RSSEngine.download_bangumi(
                            session,
                            downloader,
                            outcome.bangumi_id,
                            included_hashes=item.included_hashes,
                        )
                        submitted.update(dict.fromkeys(result.added, result.save_path))
                        outcomes[index] = replace(outcome, download=result)
                        if result.all_filtered:
                            await bangumi_repo.update_pending_review(
                                outcome.bangumi_id, True, item.data.filter
                            )
                            await session.commit()
                            logger.info(
                                f"[Collector] Bangumi {outcome.title} set to pending "
                                f"review (all torrents filtered by: {item.data.filter})"
                            )
                    except Exception as e:
                        if not partial:
                            raise
                        logger.error(
                            f"[Collector] Failed to download torrents for {outcome.title}: {e}"
                        )
                        outcomes[index] = replace(outcomes[index], kind="download_failed")

                await rss_repo.set_status(rss_id, "Success")
                await session.commit()
                return outcomes

            except Exception as e:
                logger.error(
                    f"[Collector] Subscription for RSS ID {rss_id} failed, "
                    f"rolling back: {e}"
                )
                await undo_submitted(session, downloader, submitted, created_ids)
                await _mark_rss_error(session, rss_id)
                raise

    @staticmethod
    async def subscribe_season(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        data: BangumiCandidate,
        parser: str = "mikan",
        delete_files: bool = False,
        included_hashes: list[str] | None = None,
        excluded_hashes: list[str] | None = None,
    ) -> ResponseModel:
        """Subscribe one bangumi: ``subscribe`` with one item, all or nothing.

        The RSS comes from ``data.rss_id`` or ``data.rss_link`` and is created
        when missing. Raises ValueError when another RSS already subscribes
        this Mikan show and fansub group.
        """
        title = data.official_title or ""
        try:
            async with serialized(session):
                rss_id = await _resolve_rss_id(session, data, parser)
                existing = await find_conflicting_mikan_subscription(
                    session, rss_link=data.rss_link, exclude_rss_id=rss_id
                )
                if existing:
                    group_name = data.group_name or "Unknown"
                    logger.warning(
                        f"[Collector] Bangumi already subscribed from different RSS: "
                        f"official_title='{title}', season={data.season or 1}, "
                        f"group='{group_name}' (existing RSS ID: {existing.rss_id}, "
                        f"new RSS ID: {rss_id})"
                    )
                    raise ValueError(
                        f"Bangumi '{title}' (group: {group_name}) is already subscribed "
                        f"from another RSS source (ID: {existing.rss_id}). Delete the existing subscription first."
                    )
                await session.commit()
        except Exception as e:
            logger.error(f"[Collector] Failed to subscribe bangumi {title}: {e}")
            await session.rollback()
            if data.rss_id:
                await _mark_rss_error(session, data.rss_id)
            raise

        [outcome] = await SeasonCollectorService.subscribe(
            session,
            downloader,
            rss_id,
            [SubscribeItem(data, included_hashes or [], excluded_hashes or [])],
            delete_files=delete_files,
            partial=False,
        )
        result = outcome.download
        return ResponseModel(
            status=result.ok,
            status_code=200 if result.ok else 406,
            msg_en=result.message,
            msg_zh=result.message,
        )

    @staticmethod
    async def subscribe_batch(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        bangumi_list: list[BangumiCandidate],
        rss_id: int,
        parser: str = "mikan",
        delete_files: bool = False,
        torrent_selections: list[dict[str, list[str]]] | None = None,
    ) -> ResponseModel:
        """Subscribe ``bangumi_list`` to ``rss_id``: ``subscribe`` with
        partial success. ``torrent_selections[i]`` holds the manual choices
        for ``bangumi_list[i]``."""
        if not bangumi_list:
            return ResponseModel(
                status=False,
                status_code=400,
                msg_en="No bangumi provided for batch subscription.",
                msg_zh="未提供任何番剧进行批量订阅。",
            )

        selections = torrent_selections or []
        items = []
        for index, data in enumerate(bangumi_list):
            selection = selections[index] if index < len(selections) else {}
            items.append(SubscribeItem(
                data,
                included_hashes=[h for h in selection.get("included_hashes", []) if h],
                excluded_hashes=[h for h in selection.get("excluded_hashes", []) if h],
            ))

        outcomes = await SeasonCollectorService.subscribe(
            session, downloader, rss_id, items, delete_files=delete_files, partial=True
        )

        total = len(bangumi_list)
        success_count = sum(o.kind == "subscribed" for o in outcomes)
        failed_titles = [
            o.title for o in outcomes if o.kind in ("failed", "download_failed")
        ]
        if success_count == total:
            return ResponseModel(
                status=True,
                status_code=200,
                msg_en=f"Successfully subscribed {success_count} bangumi.",
                msg_zh=f"成功订阅 {success_count} 个番剧。",
            )
        elif success_count > 0:
            return ResponseModel(
                status=True,
                status_code=200,
                msg_en=f"Subscribed {success_count}/{total} bangumi. Failed: {', '.join(failed_titles)}",
                msg_zh=f"订阅了 {success_count}/{total} 个番剧。失败：{', '.join(failed_titles)}",
            )
        else:
            return ResponseModel(
                status=False,
                status_code=500,
                msg_en="Failed to subscribe any bangumi.",
                msg_zh="未能订阅任何番剧。",
            )
