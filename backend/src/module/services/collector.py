"""Season Collector Service - Async bangumi collection and subscription."""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import Literal, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, outside_queue, serialized
from module.concurrency.rss_lock import shared_rss_locks
from module.concurrency.seen import NETWORK_TIMEOUT, Seen, look, still
from module.conf import settings
from module.domain.models.torrent import Torrent
from module.domain.value_objects import ResponseModel, gen_save_path
from module.mikan.parser import extract_mikan_ids_from_rss
from module.models import BangumiCandidate
from module.models.bangumi import BangumiRead
from module.repositories.bangumi import BangumiPatch, BangumiRepository
from module.repositories.rss import RSSRepository
from module.repositories.torrent import TorrentRepository
from module.services import shown as shown_check
from module.services.bangumi_rules import revive_for_subscribe
from module.services.download_removal import remove_downloads
from module.services.download_submit import (
    mark_submitted,
    submit,
    undo_submitted,
)
from module.services.downloader.interface import DownloaderProtocol, DownloaderRefused
from module.services.identity_resolver import (
    find_conflicting_mikan_subscription,
    resolve_series_for_rss,
)
from module.services.ledger_runtime import ledger_enabled
from module.services.mikan_errors import ServiceError
from module.services.relocate import relocating_cards_of, relocating_refusal
from module.services.rss_engine import BackfillResult, RSSEngine
from module.services.shown import STALE_VIEW, Shown, shown_now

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


class RecreateRefused(Exception):
    """A feed recreate that did not happen, or not all of it; ``response``
    says what the owner sees. The old cards and their rows stay, so running
    it again retries."""

    def __init__(self, status_code: int, msg_en: str, msg_zh: str, error_type: str | None = None):
        super().__init__(msg_en)
        self.status_code = status_code
        self.msg_en = msg_en
        self.msg_zh = msg_zh
        self.error_type = error_type

    def response(self) -> ResponseModel:
        return ResponseModel(
            status=False, status_code=self.status_code, msg_en=self.msg_en, msg_zh=self.msg_zh,
            error_type=self.error_type,
        )

    @classmethod
    def stale(cls, error: ServiceError) -> "RecreateRefused":
        return cls(error.status_code, error.msg_en, error.msg_zh, STALE_VIEW)

    @classmethod
    def changed(cls) -> "RecreateRefused":
        return cls(
            409,
            "The feed or its bangumi changed before they could be replaced; nothing "
            "was changed. Reload and try again.",
            "画面已过期：订阅源或其番剧在替换前已变更，未做任何改动。请重新整理后重试。",
            STALE_VIEW,
        )

    @classmethod
    def changed_after_delete(cls) -> "RecreateRefused":
        return cls(
            409,
            "The feed or its bangumi changed while their old downloads were removed; "
            "the bangumi were kept. Reload and try again.",
            "移除旧下载任务期间订阅源或其番剧已变更，番剧已保留。请重新整理后重试。",
            STALE_VIEW,
        )

    @classmethod
    def not_deleted(cls, title: str) -> "RecreateRefused":
        return cls(
            502,
            f"The downloader did not confirm removing the old downloads of {title}; "
            "the old bangumi and their records were kept. Try again.",
            f"下载器未确认移除「{title}」的旧下载任务，已保留旧番剧及其记录。请重试。",
        )


@dataclass(frozen=True)
class FeedChoice:
    """The feed a recreate replaces the cards of, and those cards, as the
    owner's page showed them (``shown``, ``change="recreate"``). A recreate
    deletes exactly these cards: it starts only while the feed's own cards
    are these, at these versions (409 ``stale_view`` otherwise, before any
    downloader call, Wave 3B H1), and replaces them only while they still
    are. Ids are never handed out twice (migration 0017)."""

    rss_id: int
    rss_link: str | None
    shown: Shown

    @property
    def members(self) -> tuple[int, ...]:
        return tuple(sorted(self.shown.cards))

    @classmethod
    async def take(
        cls, session: AsyncSession, rss_id: int, rss_link: str | None, shown: Shown | None
    ) -> "FeedChoice":
        """In a queue turn; raises ``stale_view`` when ``shown`` is not the
        feed's cards now."""
        checked = await shown_check.require(session, shown, feeds=[rss_id], change="recreate")
        return cls(rss_id, rss_link, checked)

    async def holds(self, session: AsyncSession) -> bool:
        try:
            await shown_check.require(session, self.shown, feeds=[self.rss_id], change="recreate")
        except ServiceError:
            return False
        conflict = await find_conflicting_mikan_subscription(
            session, rss_link=self.rss_link, exclude_rss_id=self.rss_id
        ) if self.rss_link else None
        return conflict is None


@dataclass(frozen=True)
class _OldCards:
    """A feed's cards before a recreate and the tasks it removes."""

    choice: FeedChoice
    tasks: list[tuple[list[str], str]]


async def _read_old_cards(
    session: AsyncSession, rss_id: int, choice: FeedChoice
) -> _OldCards:
    """Step 1 of a recreate, in its queue turn: the cards the owner saw."""
    if not await choice.holds(session):
        raise RecreateRefused.changed()
    if moving := await relocating_cards_of(session, list(choice.members)):
        answer = relocating_refusal(moving)
        raise RecreateRefused(409, answer.msg_en, answer.msg_zh, "relocating")
    torrent_repo = TorrentRepository(session)
    old_ids = set(choice.members)
    tasks = []
    old_cards = await BangumiRepository(session).get_by_ids(choice.members)
    for bangumi in (old_cards[i] for i in choice.members):
        rows = await torrent_repo.get_visible_by_bangumi(bangumi.id)
        hashes = [t.hash for t in rows if t.hash]
        # A hash a card outside this feed owns keeps its task.
        shared = await torrent_repo.get_hashes_owned_elsewhere(hashes, old_ids)
        mine = [h for h in hashes if TorrentRepository._norm(h) not in shared]
        if mine:
            tasks.append((mine, bangumi.title))
    await session.commit()
    return _OldCards(choice, tasks)


async def _delete_old_tasks(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    old: _OldCards,
    delete_files: bool,
) -> None:
    """Step 2 of a recreate, in the lane and outside the queue: anything but
    a confirmed delete stops the recreate before a row is deleted."""
    for hashes, title in old.tasks:
        try:
            done = await remove_downloads(
                session, downloader, hashes, delete_files=delete_files,
            )
        except (TimeoutError, DownloaderRefused) as e:
            logger.warning(f"[Collector] Removing the old downloads of {title} failed: {e!r}")
            done = False
        if done is False:
            raise RecreateRefused.not_deleted(title)
        logger.info(
            f"[Collector] Deleted {len(hashes)} torrents for {title} "
            f"(delete_files={delete_files})"
        )


async def _replace_cards(
    session: AsyncSession,
    rss_id: int,
    old: _OldCards,
    items: list["SubscribeItem"],
    partial: bool,
    created_ids: set[int],
) -> list[SubscribeOutcome]:
    """Step 3 of a recreate, in its queue turn."""
    if not await old.choice.holds(session):
        raise RecreateRefused.changed_after_delete() if old.tasks else RecreateRefused.changed()
    bangumi_repo = BangumiRepository(session)
    if old.choice.members:
        # gc_series=False: the inserts below reuse these series rows;
        # removing them now would FK-violate those inserts. Series GC
        # belongs to the user-initiated bangumi DELETE only.
        deleted_count = await bangumi_repo.delete_many(list(old.choice.members), gc_series=False)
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
        f"[Collector] Committed {len(created_ids)}/{len(items)} bangumi for RSS ID {rss_id}"
    )
    return outcomes


class _CardChanged(Exception):
    """The card a season collect is for changed while the downloader answered."""


def _card_changed(title: str) -> ResponseModel:
    return ResponseModel(
        status=False,
        status_code=409,
        msg_en=f"{title} changed while its episodes were searched; nothing was downloaded. Try again.",
        msg_zh=f"搜索期间「{title}」已变更，未下载任何内容。请重试。",
    )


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
        parsed_season=data.season if data.season is not None else 1,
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
        if bangumi.id:
            # A saved card: the page must show it as it is (its version),
            # and the search uses its feed, filter and folder as they are
            # now, never the ones the page sent (Wave 3B H4).
            async with serialized(session):
                await shown_check.require(
                    session,
                    Shown(cards={bangumi.id: bangumi.version}) if bangumi.version is not None else None,
                    cards=[bangumi.id],
                )
                row = await BangumiRepository(session).get_by_id(bangumi.id, fresh=True)
                saved = BangumiRead.from_row(row)
                bangumi = BangumiCandidate.model_validate(
                    {**saved.model_dump(), "version": saved.version}
                )
                if link:
                    link = bangumi.rss_link
                await session.commit()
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

        # The card the search is for, as it is now (concurrency/seen.py): a
        # card disabled, deleted or moved while the search ran gets nothing.
        seen = await look(session, cards=[bangumi.id]) if bangumi.id else Seen()
        await session.commit()
        async with asyncio.timeout(NETWORK_TIMEOUT):
            legacy_torrents = await asyncio.to_thread(_fetch_torrents)

        # The search above is network only. From the database check of
        # which torrents are new through the record (or the rollback) it is
        # one change in the downloader lane, with short queue turns around
        # each downloader call.
        async with downloader_lane(cards=[bangumi.id]), serialized(session):
            if not await still(session, seen):
                return _card_changed(_title)
            return await SeasonCollectorService._collect(
                session, downloader, bangumi, legacy_torrents, seen
            )

    @staticmethod
    async def _collect(
        session: AsyncSession,
        downloader: DownloaderProtocol,
        bangumi: BangumiCandidate,
        legacy_torrents: list,
        seen: Seen,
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

        # Pre-filter against downloader existing hashes (a read: the queue
        # is handed back while the downloader answers, then checked again).
        # With PikPak no task speaks for a row that was never sent: a task of
        # its hash is another card's download, and a new row gets its own.
        already_in_qb_torrents = []
        qb_existing_hashes: set[str] = set()
        if not ledger_enabled(settings):
            tracked = await torrent_repo.tracked_by_hashes([t.hash for t in new_torrents if t.hash])
            await session.commit()
            async with outside_queue(session):
                qb_torrents = await downloader.torrents_info(tracked)
            if not await still(session, seen):
                return _card_changed(_title)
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

                if not await still(session, seen):
                    raise _CardChanged(_title)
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
            await session.rollback()
            # The common rollback: it keeps a task another bangumi owns.
            await undo_submitted(
                session,
                downloader,
                successfully_added_hashes,
                {bangumi.id} if bangumi.id else set(),
            )
            if isinstance(e, _CardChanged):
                return _card_changed(_title)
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
        expect: FeedChoice,
    ) -> list[SubscribeOutcome]:
        """Replace every bangumi of ``rss_id`` with ``items`` and download them.

        Holds the feed's reservation (``shared_rss_locks().hold``) to the
        end, so a refresh skips the feed meanwhile; nothing about it is
        stored, so a restart cannot leave the feed skipped. Then, in the
        downloader lane:

        1. One queue turn reads the feed's cards and their tasks. ``expect``
           (the feed and the cards the owner's page showed, checked by
           ``subscribe_season`` / ``subscribe_batch`` in their own turn)
           must still hold, else ``RecreateRefused`` (409), nothing changed.
        2. The old cards' tasks are deleted (``delete_files`` keeps or
           deletes their files) with the queue handed back. A hash a card
           outside the old ones owns keeps its task. When the downloader
           refuses, fails or times out, the old cards and their rows stay
           and ``RecreateRefused`` (502) says the recreate is not done;
           running it again retries.
        3. One queue turn deletes the old cards and inserts ``items``,
           after checking the feed and its cards did not move meanwhile.

        Then each new card downloads in its own turns (``download_bangumi``:
        its feed is read outside the queue and the lane). With ``partial``,
        an item that fails to insert or download is reported and the others
        go on. Otherwise its error aborts the call: the torrents this call
        submitted are removed again, the RSS is marked Error, and the error
        is raised.
        """
        submitted: list[str] = []
        created_ids: set[int] = set()

        async with shared_rss_locks().hold(rss_id):
            try:
                async with downloader_lane():
                    async with serialized(session):
                        old = await _read_old_cards(session, rss_id, expect)
                    await _delete_old_tasks(session, downloader, old, delete_files)
                    async with serialized(session):
                        outcomes = await _replace_cards(
                            session, rss_id, old, items, partial, created_ids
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
                            pending_filter=item.data.filter or "",
                        )
                        submitted.extend(result.added)
                        outcomes[index] = replace(outcome, download=result)
                    except Exception as e:
                        if not partial:
                            raise
                        logger.error(
                            f"[Collector] Failed to download torrents for {outcome.title}: {e}"
                        )
                        outcomes[index] = replace(outcomes[index], kind="download_failed")

                async with serialized(session):
                    await RSSRepository(session).set_status(rss_id, "Success")
                    await session.commit()
                return outcomes

            except RecreateRefused:
                await session.rollback()
                raise
            except Exception as e:
                logger.error(
                    f"[Collector] Subscription for RSS ID {rss_id} failed, "
                    f"rolling back: {e}"
                )
                await session.rollback()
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
        *,
        shown: Shown | None,
    ) -> ResponseModel:
        """Subscribe one bangumi: ``subscribe`` with one item, all or nothing.

        The RSS comes from ``data.rss_id`` or ``data.rss_link`` and is created
        when missing. Raises ValueError when another RSS already subscribes
        this Mikan show and fansub group. ``shown``: the feed and its cards
        as the owner's page showed them (an empty ``Shown`` when the page
        showed no feed: then only a feed this call creates is used); they
        are replaced only while they are still those (``FeedChoice``),
        else ``RecreateRefused`` (409 ``stale_view``).
        """
        title = data.official_title or ""
        try:
            async with serialized(session):
                known = {feed.id for feed in await RSSRepository(session).get_all()}
                rss_id = await _resolve_rss_id(session, data, parser)
                if rss_id not in known and shown is not None and shown == Shown():
                    # A feed this call created: the page could show nothing of it.
                    shown = await shown_now(session, feeds=[rss_id], change="recreate")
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
                choice = await FeedChoice.take(session, rss_id, data.rss_link, shown)
                await session.commit()
        except ServiceError as e:
            await session.rollback()
            raise RecreateRefused.stale(e) from None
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
            expect=choice,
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
        *,
        shown: Shown | None,
    ) -> ResponseModel:
        """Subscribe ``bangumi_list`` to ``rss_id``: ``subscribe`` with
        partial success. ``torrent_selections[i]`` holds the manual choices
        for ``bangumi_list[i]``. ``shown``: the feed and its cards as the
        recreate preview showed them; a feed whose cards changed since
        answers 409 ``stale_view`` before any downloader call."""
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

        try:
            async with serialized(session):
                choice = await FeedChoice.take(session, rss_id, None, shown)
                await session.commit()
        except ServiceError as e:
            await session.rollback()
            raise RecreateRefused.stale(e) from None
        outcomes = await SeasonCollectorService.subscribe(
            session, downloader, rss_id, items, delete_files=delete_files, partial=True,
            expect=choice,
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
