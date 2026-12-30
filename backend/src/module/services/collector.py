"""Season Collector Service - Async bangumi collection and subscription."""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import Literal, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.concurrency.rss_lock import shared_rss_locks
from module.concurrency.seen import NETWORK_TIMEOUT, Seen, look, still
from module.conf import settings
from module.domain.filters import excludes_by_filter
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
from module.services.download_removal import (
    NOTHING,
    Left,
    Owed,
    finish_removal,
    held_answer,
    remove_cards_downloads,
    removing,
)
from module.services.download_submit import send, waiting_words
from module.services.downloader.interface import DownloaderProtocol
from module.services.identity_resolver import (
    find_conflicting_mikan_subscription,
    resolve_series_for_rss,
)
from module.services.ledger_runtime import ledger_enabled
from module.services.mikan_errors import ServiceError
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


@dataclass(frozen=True)
class Subscribed:
    """What a ``subscribe`` did, and what of the old cards' downloads is
    left to remove."""

    outcomes: list[SubscribeOutcome]
    left: Left


class RecreateRefused(Exception):
    """A feed recreate that did not happen: nothing was changed;
    ``response`` says what the owner sees."""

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


@dataclass(frozen=True)
class FeedChoice:
    """The feed a recreate replaces the cards of, and those cards, as the
    owner's page showed them (``shown``, ``change="recreate"``). A recreate
    deletes exactly these cards, in one turn, and only while the feed's own
    cards are these, at these versions (409 ``stale_view`` otherwise,
    Wave 3B H1). Ids are never handed out twice (migration 0017)."""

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


async def _replace_cards(
    session: AsyncSession,
    choice: FeedChoice,
    items: list["SubscribeItem"],
    *,
    delete_files: bool,
    partial: bool,
    created_ids: set[int],
) -> tuple[list[SubscribeOutcome], Owed]:
    """The one turn of a recreate (``removing``): the cards the owner saw go
    with their downloads and ``items`` come; what the turn left to remove."""
    if not await choice.holds(session):
        raise RecreateRefused.changed()
    old_ids, rss_id = list(choice.members), choice.rss_id
    if held := await held_answer(session, old_ids):
        raise RecreateRefused(held.status_code, held.msg_en, held.msg_zh, held.error_type)
    owed = await remove_cards_downloads(session, old_ids) if delete_files else NOTHING
    if old_ids:
        # gc_series=False: the inserts below reuse these series rows;
        # removing them now would FK-violate those inserts. Series GC
        # belongs to the user-initiated bangumi DELETE only.
        deleted_count = await BangumiRepository(session).delete_many(old_ids, gc_series=False)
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
    return outcomes, owed


def _card_changed(title: str) -> ResponseModel:
    return ResponseModel(
        status=False,
        status_code=409,
        msg_en=f"{title} changed while its episodes were searched; nothing was downloaded. Try again.",
        msg_zh=f"搜索期间「{title}」已变更，未下载任何内容。请重试。",
    )


async def _mark_rss(session: AsyncSession, rss_id: int, status: str) -> None:
    """The feed's status as the page shows it. A write that fails changes
    nothing else: what was subscribed stays."""
    try:
        async with serialized(session):
            await RSSRepository(session).set_status(rss_id, status)
            await session.commit()
    except Exception as e:
        await session.rollback()
        logger.warning(f"[Collector] Failed to set RSS status to {status}: {e}")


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
    # ``eps_collect`` is written with the torrents (``download_bangumi``).
    data.eps_collect = False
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
        "eps_collect": False,
        "offset": data.offset,
        "added": True,
        "deleted": False,
        "pending_review": False,
        "active": True,
    })).id
    if revived:
        await BangumiRepository(session).update_simple(bangumi_id, BangumiPatch(eps_collect=False))
    # The picks are on the rows before the feed is read, so nothing that goes
    # wrong from here drops them.
    await TorrentRepository(session).pick(item.included_hashes, bangumi_id, rss_id=rss_id)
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

        # The search above is network only. The rows are written first, in one
        # turn, then sent (services/download_submit.py).
        async with serialized(session, cards=[bangumi.id]):
            if not await still(session, seen):
                return _card_changed(_title)
            torrent_ids = await SeasonCollectorService._store(session, bangumi, legacy_torrents)
            await session.commit()

        if not torrent_ids:
            logger.info(
                f"No new torrents for {_title} (all duplicates filtered by database)."
            )
            return ResponseModel(
                status=False,
                status_code=404,
                msg_en=f"No new episodes found for {_title}.",
                msg_zh=f"{_title} 没有找到新剧集。",
            )

        sent = await send(
            session, downloader, torrent_ids,
            unowned_path=bangumi.save_path or gen_save_path(settings.downloader.path, _title, _season),
        )
        if not sent.waiting:
            if sent.held >= set(torrent_ids):
                return ResponseModel(
                    status=True,
                    status_code=200,
                    msg_en=f"All episodes for {_title} already in download client.",
                    msg_zh=f"{_title} 的所有剧集已在下载客户端中。",
                )
            logger.info(f"Collections of {_title} Season {_season} completed.")
            return ResponseModel(
                status=True,
                status_code=200,
                msg_en=f"Collections of {_title} Season {_season} completed.",
                msg_zh=f"收集 {_title} 第 {_season} 季完成。",
            )
        if bangumi.id is None:
            # No rule owns these rows, so nothing sends them later.
            return ResponseModel(
                status=False,
                status_code=502,
                msg_en=f"The downloader did not take {len(sent.waiting)} torrents of {_title}. Collect it again later.",
                msg_zh=f"下载器没有接受 {_title} 的 {len(sent.waiting)} 个种子，请稍后再收集一次。",
            )
        msg_en, msg_zh = waiting_words(len(sent.waiting))
        # With PikPak waiting for the next refresh is the normal course.
        waits = ledger_enabled(settings)
        return ResponseModel(
            status=waits,
            status_code=200 if waits else 502,
            msg_en=f"Collections of {_title} Season {_season} are saved. {msg_en}",
            msg_zh=f"{_title} 第 {_season} 季已保存。{msg_zh}",
        )

    @staticmethod
    async def _store(
        session: AsyncSession, bangumi: BangumiCandidate, legacy_torrents: list
    ) -> list[int]:
        """Inside a turn: the rows of what the collect takes, ``eps_collect``
        with them, and the ids of those still to be sent."""
        torrent_repo = TorrentRepository(session)
        picked = set() if bangumi.id is None else {
            row.hash for row in await torrent_repo.get_by_bangumi(bangumi.id, fresh=True) if row.picked
        }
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
            if (t.hash and t.hash.lower() in picked) or not excludes_by_filter(t.name, bangumi.filter)
        ]
        await torrent_repo.add_all_or_ignore(torrents)
        if torrents and bangumi.id is not None:
            bangumi.eps_collect = True
            await BangumiRepository(session).update_simple(bangumi.id, BangumiPatch(eps_collect=True))
        return await torrent_repo.ids_of(bangumi.id, torrents)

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
    ) -> Subscribed:
        """Replace every bangumi of ``rss_id`` with ``items`` and download them.

        Holds the feed's reservation (``shared_rss_locks().hold``) to the
        end, so a refresh skips the feed meanwhile; nothing about it is
        stored, so a restart cannot leave the feed skipped. Then:

        1. One turn (``_replace_cards``) deletes the feed's old cards and
           inserts ``items``. ``expect`` (the feed and the cards the owner's
           page showed, checked by ``subscribe_season`` /
           ``subscribe_batch`` in their own turn) must still hold and no
           unfinished operation may hold the old cards, else
           ``RecreateRefused`` (409), nothing changed. With
           ``delete_files`` the same turn decides the removal of the old
           cards' downloads (``services/download_removal.py``); without,
           nothing outside is touched and the new cards take over the tasks
           the downloader still holds.
        2. That removal runs, as far as it goes now; a tick does the rest.
           A download that still has to be deleted is deleted before the
           same torrent is sent again (``send``).

        Then each new card downloads in its own turns (``download_bangumi``:
        its feed is read outside the queue and the lane, its rows are written
        first). With ``partial``, an item that fails to insert or download is
        reported and the others go on. Otherwise its error aborts the call:
        the RSS is marked Error and the error is raised. Either way the cards
        and the torrents stored stay, and the refresh sends what still waits.
        """
        created_ids: set[int] = set()

        async with shared_rss_locks().hold(rss_id):
            try:
                async with removing(session, expect.members, delete_files):
                    outcomes, owed = await _replace_cards(
                        session, expect, items, delete_files=delete_files, partial=partial,
                        created_ids=created_ids,
                    )
                left = await finish_removal(session, downloader, owed)

                for index, (item, outcome) in enumerate(zip(items, outcomes)):
                    if outcome.bangumi_id is None:
                        continue
                    try:
                        result = await RSSEngine.download_bangumi(
                            session,
                            downloader,
                            outcome.bangumi_id,
                            pending_filter=item.data.filter or "",
                        )
                        outcomes[index] = replace(outcome, download=result)
                    except Exception as e:
                        if not partial:
                            raise
                        logger.error(
                            f"[Collector] Failed to download torrents for {outcome.title}: {e}"
                        )
                        outcomes[index] = replace(outcomes[index], kind="download_failed")

                await _mark_rss(session, rss_id, "Success")
                return Subscribed(outcomes, left)

            except RecreateRefused:
                await session.rollback()
                raise
            except Exception as e:
                logger.error(
                    f"[Collector] Subscription for RSS ID {rss_id} failed, "
                    f"rolling back: {e}"
                )
                await session.rollback()
                await _mark_rss(session, rss_id, "Error")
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
                await _mark_rss(session, data.rss_id, "Error")
            raise

        done = await SeasonCollectorService.subscribe(
            session,
            downloader,
            rss_id,
            [SubscribeItem(data, included_hashes or [], excluded_hashes or [])],
            delete_files=delete_files,
            partial=False,
            expect=choice,
        )
        [outcome] = done.outcomes
        result = outcome.download
        data = done.left.data() or {}
        msg_en, msg_zh = result.message, result.message_zh
        if result.waiting:
            data["waiting"] = result.waiting
            msg_en, msg_zh = f"Subscribed {title}. {msg_en}", f"已订阅 {title}。{msg_zh}"
        return done.left.added_to(ResponseModel(
            status=result.ok,
            status_code=200 if result.ok else 406,
            msg_en=msg_en,
            msg_zh=msg_zh,
            data=data or None,
        ))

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
        done = await SeasonCollectorService.subscribe(
            session, downloader, rss_id, items, delete_files=delete_files, partial=True,
            expect=choice,
        )
        outcomes = done.outcomes

        total = len(bangumi_list)
        subscribed = [o for o in outcomes if o.kind == "subscribed"]
        # A card whose torrents wait, or that got none, is subscribed but not done.
        results = [(o.title, o.download) for o in subscribed if o.download is not None]
        waits = [r.waiting for _, r in results if r.waiting]
        review = [title for title, r in results if r.all_filtered]
        nothing = [(title, r) for title, r in results if not r.ok and not r.all_filtered]
        done_count = len(subscribed) - len(waits) - len(review) - len(nothing)
        failed_titles = [
            o.title for o in outcomes if o.kind in ("failed", "download_failed")
        ]
        if done_count == total:
            msg_en, msg_zh = f"Successfully subscribed {done_count} bangumi.", f"成功订阅 {done_count} 个番剧。"
        elif subscribed:
            said = []
            if done_count:
                said.append((f"Subscribed {done_count}/{total} bangumi.", f"订阅了 {done_count}/{total} 个番剧。"))
            if waits:
                en, zh = waiting_words(sum(waits))
                said.append((f"{len(waits)} bangumi are subscribed but not downloaded yet: {en}",
                             f"{len(waits)} 个番剧已订阅但尚未下载：{zh}"))
            if review:
                said.append((f"Waiting for your review, the filter left nothing: {', '.join(review)}.",
                             f"过滤后没有种子，等待你审核：{', '.join(review)}。"))
            if nothing:
                said.append((
                    "Subscribed, nothing downloaded: " + "; ".join(f"{t} ({r.message})" for t, r in nothing) + ".",
                    "已订阅但没有下载任何内容：" + "；".join(f"{t}（{r.message_zh}）" for t, r in nothing) + "。"))
            if failed_titles:
                said.append((f"Failed: {', '.join(failed_titles)}", f"失败：{', '.join(failed_titles)}"))
            msg_en, msg_zh = " ".join(e for e, _ in said), "".join(z for _, z in said)
        else:
            msg_en, msg_zh = "Failed to subscribe any bangumi.", "未能订阅任何番剧。"
        answer = ResponseModel(
            status=bool(subscribed), status_code=200 if subscribed else 500, msg_en=msg_en, msg_zh=msg_zh
        )
        data = done.left.data() or {}
        if waits:
            data["waiting"] = sum(waits)
        answer.data = data or None
        return done.left.added_to(answer)
