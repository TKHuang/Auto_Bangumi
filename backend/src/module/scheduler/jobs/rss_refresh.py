"""RSS refresh scheduled job.

Periodically refreshes all enabled RSS feeds at configured interval.

Flow per RSS feed:
  1. Fetch raw torrent items from the RSS URL.
  2. Apply global filter (exclusion patterns from settings.rss_parser.filter).
  3. Parse each torrent name via TitleParser to build FeedItem dataclasses.
  4. Delegate to RssPipeline.run_for_feed — which handles:
       - per-RSS concurrency lock (skip-if-held)
       - Mikan enrichment (resolve → create bangumi + torrent)
       - pending queue for unresolvable items
  5. After all feeds, trigger downloader for any un-downloaded torrents.
     With PikPak (the inbox) this runs once more after the feeds, whether
     any feed was read or not: a re-download the owner queued is sent even
     while the only feed is disabled or cannot be read.
     A re-download the owner queues is also sent at once, through the same
     ``_submit_to_inbox`` (``wake_inbox_dispatch``); this pass catches what
     a lost wake left. Each re-download that wake sends (its attempt live
     and its row recorded) runs the ledger tick early
     (``rename.wake_ledger_soon``), so the homepage card shows a download
     PikPak finished at once without waiting for the next tick; a refused,
     failed or skipped one wakes nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession  # type: ignore[unused-import]  # used in type hints below

from ...concurrency.mutation import (
    checked_entry,
    downloader_lane,
    outside_queue,
    serialized,
)
from ...concurrency.registry import build_mikan_limiter_from_settings
from ...concurrency.rss_lock import shared_rss_locks
from ...concurrency.seen import NETWORK_TIMEOUT, look, still
from ...conf import settings
from ...database.engine import AsyncSessionLocal
from ...domain.filters import (
    excludes_by_filter,
    matching_global_filters,
)
from ...domain.inbox_paths import InboxPathError
from ...domain.ledger_states import AttemptState
from ...domain.models.torrent import Torrent
from ...domain.parser.title_parser import TitleParser
from ...domain.value_objects import BangumiParsingError, folder_key
from ...mikan.client import MikanClient
from ...mikan.parser import extract_mikan_ids_from_rss
from ...mikan.resolver import MikanResolver
from ...network.proxy import proxy_url
from ...repositories.bangumi import BangumiRepository
from ...repositories.ledger import LedgerRepository
from ...repositories.mikan_ref import MikanEpisodeRefRepository
from ...repositories.rss import RSSRepository
from ...repositories.torrent import TorrentRepository
from ...services.download_submit import SubmitResult, submit
from ...services.downloader import create_downloader
from ...services.inbox import Listed
from ...services.ledger_runtime import inbox_service, ledger_enabled
from ...services.pipeline.rss_pipeline import FeedItem, RssPipeline
from ...services.rss_engine import RSSEngine
from .rename import wake_ledger_soon

logger = logging.getLogger(__name__)



def _build_feed_item(
    torrent: Torrent,
    rss_id: int,
    rss_url: str,
    parsed_title: str,
    parsed_season: int,
    parsed_poster: Optional[str],
    parsed_group_name: Optional[str] = None,
    globally_filtered: bool = False,
    global_filter_matches: tuple[str, ...] = (),
) -> FeedItem:
    """Convert a raw Torrent + parse result into a FeedItem for the pipeline."""
    return FeedItem(
        info_hash=torrent.hash or "",
        raw_name=torrent.name,
        homepage=torrent.homepage,
        url=torrent.url,
        rss_id=rss_id,
        published_at=None,  # parse_rss_feed does not expose publish time
        rss_link=rss_url,
        parsed_title=parsed_title,
        parsed_season=parsed_season,
        parsed_poster=parsed_poster,
        parsed_group_name=parsed_group_name,
        globally_filtered=globally_filtered,
        global_filter_matches=global_filter_matches,
    )


def _parse_torrent_title(
    torrent_name: str,
) -> tuple[str, int, Optional[str], Optional[str]]:
    """Parse torrent name and extract title, season, poster, group_name fields.

    Returns (parsed_title, parsed_season, parsed_poster, parsed_group_name).
    Falls back to the raw name as title and season=1 on parse failure.
    """
    try:
        parser = TitleParser()
        bangumi_data = parser.raw_parser(torrent_name)
        if bangumi_data:
            return (
                bangumi_data.official_title or torrent_name,
                bangumi_data.season or 1,
                getattr(bangumi_data, "poster_link", None),
                getattr(bangumi_data, "group_name", None) or None,
            )
    except BangumiParsingError:
        pass
    except Exception:
        pass
    return torrent_name, 1, None, None


def feed_error_text(exc: BaseException) -> str:
    """The error a feed shows in the WebUI: the exception's message with
    every secret (a MyBangumi token in a URL) masked."""
    from module.conf.log import mask_secrets

    return mask_secrets(str(exc))


async def _trigger_downloads(
    session: AsyncSession,
    downloader,
) -> None:
    """Send every torrent ``get_downloadable`` returns to the downloader.

    One torrent at a time, each one turn of the downloader lane: READ it
    again in a queue turn, NETWORK through ``submit`` (which hands the
    queue back while the downloader answers), then a SHORT WRITE of that
    one row in the next queue turn, committed before the lane moves on. So
    no SQLite write lock is held while the downloader answers, a WebUI edit
    never waits for the downloader, a WebUI change that deletes or moves
    tasks waits for at most one submit, and the rest of the run sees what
    the WebUI wrote meanwhile:

    - a disable, delete or move of the bangumi waits for the one submit in
      flight, then sees it recorded and acts on its task with the user's
      own choice of keeping or deleting files; later rows of that bangumi
      get no more submits;
    - a row the user re-downloaded or moved meanwhile is not overwritten;
    - the next submit of the same hash for another subscription finds where
      this one was saved;
    - a write that fails (``database is locked``) loses only its own row,
      which stays undownloaded for the next refresh, like a rejected submit.
    """
    torrent_repo = TorrentRepository(session)
    if ledger_enabled(settings):
        await _submit_to_inbox(session)
        return
    downloadable = await torrent_repo.get_downloadable()
    if not downloadable:
        return

    owners = [(t.id, t.bangumi_id) for t in downloadable]
    for torrent_id, bangumi_id in owners:
        async with downloader_lane(), serialized(session):
            await _submit_one(session, downloader, torrent_id, bangumi_id)


async def _submit_to_inbox(
    session: AsyncSession,
    wanted: Optional[set[int]] = None,
    on_submitted: Optional[Callable[[], None]] = None,
) -> None:
    """PikPak: every torrent ``get_downloadable`` lists (``wanted``: of
    those, only these) to its own inbox folder (``InboxService.submit``,
    which takes the lane and its own queue turns, and reads the row again in
    the turn that creates the attempt and in the one that begins the send),
    then the row marked downloaded in a queue turn, as ``_submit_one`` does,
    only while a live attempt holds it (a ``throttled`` send, or a folder or
    listing that failed, waits ``submitting`` for ``recover_submitting``,
    which asks the owner again where its send begins and puts the row back
    to wait when the cloud refuses it). The refresh and a
    re-download's wake both send through here, so a row one of them sent, or
    the owner disabled, excluded or filtered out before its send began, is
    never sent by the other; and a row whose newest attempt changed since
    this pass listed it (the other dispatch sent it, and the cloud may have
    refused it) is left to the next refresh. A torrent that already has a
    live attempt (a crash after its submit) is only marked. A send the cloud
    refused (``duplicate``, ``rejected``) failed its attempt: the row stays
    waiting and the next refresh sends it again. An inbox that is not beside
    the library submits nothing. ``on_submitted`` is called once per row
    recorded with a live attempt, right after that row, never for a row
    that was refused, failed or skipped."""
    downloadable = await TorrentRepository(session).get_downloadable()
    owners = [(t.id, t.bangumi_id) for t in downloadable if wanted is None or t.id in wanted]
    newest = await LedgerRepository(session).newest_attempts([torrent_id for torrent_id, _ in owners])
    listed = {torrent_id: Listed.of(newest.get(torrent_id)) for torrent_id, _ in owners}
    await session.commit()
    if not owners:
        return
    try:
        inbox = inbox_service(session, settings)
    except InboxPathError as exc:
        logger.error("[rss_refresh] no download is submitted: %s", exc)
        return
    for torrent_id, bangumi_id in owners:
        async with serialized(session):
            rows = await _still_downloadable(session, torrent_id, bangumi_id)
            if rows is None:
                continue
            torrent, bangumi = rows
            row = _Submitted(torrent_id, torrent.hash, bangumi.id)
            name, save_path = torrent.name, bangumi.save_path
        try:
            attempt_id = await inbox.submit(torrent_id, partial(_still_downloadable, session, torrent_id, bangumi_id),
                                            listed[torrent_id], partial(_owner_wants, session, torrent_id, bangumi_id))
        except Exception as exc:
            await session.rollback()
            logger.error("[rss_refresh] submit to the inbox failed for torrent %s: %s", name, exc)
            continue
        async with serialized(session):
            holder = await LedgerRepository(session).live_attempt(torrent_id)
            live = holder is not None
            await session.commit()
            if not live:
                if attempt_id is None:
                    logger.warning("[rss_refresh] torrent %s was not sent: it changed or was sent since it was "
                                   "listed, or it has no info-hash the inbox can take", name)
                else:
                    logger.warning("[rss_refresh] attempt %s of torrent %s ended without a task (refused, or "
                                   "withdrawn before its send); see its note", attempt_id, name)
                continue
            if attempt_id is None:
                logger.info("[rss_refresh] torrent %s was not sent again: attempt %s (%s) already holds it "
                            "(uq_attempt_live); the row is only marked downloaded", name, holder.id,
                            AttemptState(holder.state).value)
            await _record_submitted(
                session, row, name,
                SubmitResult(ok=True, save_path=save_path, submitted=[row.torrent_hash], added=[]),
            )
        if on_submitted is not None:
            on_submitted()


async def _still_downloadable(session: AsyncSession, torrent_id: int, bangumi_id: int):
    """``(torrent, bangumi)`` while the torrent still waits for the
    downloader under that bangumi and passes its filter, else None."""
    rows = await TorrentRepository(session).sendable_with_owner(torrent_id)
    if rows is None or rows[1].id != bangumi_id:
        return None
    return rows


async def _owner_wants(session: AsyncSession, torrent_id: int, bangumi_id: int):
    """``_still_downloadable`` whether or not the row is marked downloaded,
    which a dispatch that saw this attempt live may already have done: the
    question at the send boundary is only whether the owner turned it off."""
    rows = await TorrentRepository(session).wanted_with_owner(torrent_id)
    if rows is None or rows[1].id != bangumi_id:
        return None
    return rows


_woken: set[int] = set()
_waking = False
_wake_tasks: set[asyncio.Task] = set()


def wake_inbox_dispatch(torrent_ids: Iterable[int]) -> None:
    """Send these queued torrents to the inbox now, in the background,
    through ``_submit_to_inbox`` as the refresh does. Torrents woken while a
    run sends join that run. Only these torrents are sent: a refused one
    still waits for the refresh, which also sends what a lost wake (a
    restart) left queued."""
    global _waking
    _woken.update(torrent_ids)
    if _waking:
        return
    task = asyncio.get_running_loop().create_task(_send_woken(), name="inbox wake")
    _waking = True
    _wake_tasks.add(task)
    task.add_done_callback(_wake_tasks.discard)


async def _send_woken() -> None:
    global _waking
    try:
        while _woken:
            wanted = set(_woken)
            _woken.clear()
            try:
                with checked_entry("inbox wake"):
                    async with AsyncSessionLocal() as session:
                        await _submit_to_inbox(session, wanted, on_submitted=wake_ledger_soon)
            except Exception as exc:
                logger.exception("[rss_refresh] sending re-downloads failed; the next refresh sends them: %s", exc)
    finally:
        _waking = False


async def _submit_one(
    session: AsyncSession, downloader, torrent_id: int, bangumi_id: int
) -> None:
    """Submit and record one torrent, in the lane and the queue."""
    rows = await TorrentRepository(session).downloadable_with_owner(torrent_id)
    if rows is None:
        return
    torrent, bangumi = rows
    if bangumi.id != bangumi_id:
        return

    if excludes_by_filter(torrent.name, bangumi.filter):
        logger.debug(
            "[rss_refresh] skip filtered torrent: bangumi=%s name=%s filter=%s",
            bangumi.id,
            torrent.name,
            bangumi.filter,
        )
        return

    row = _Submitted(torrent_id, torrent.hash, bangumi.id)
    named = torrent.pikpak_cloud_path
    if torrent.hash and named and folder_key(named) != folder_key(bangumi.save_path):
        if not await _settle_other_folder(session, downloader, row, torrent.name, named):
            return

    try:
        result = await submit(session, downloader, bangumi.save_path, [torrent])
    except Exception as exc:
        logger.error(
            "[rss_refresh] download failed for torrent %s: %s",
            torrent.name, exc,
        )
        return
    if not result.ok:
        return
    logger.debug(
        "[rss_refresh] triggered download: name=%s save_path=%s",
        torrent.name, result.save_path,
    )
    await _record_submitted(session, row, torrent.name, result)


async def _settle_other_folder(
    session: AsyncSession, downloader, row: "_Submitted", torrent_name: str, named: str
) -> bool:
    """A row waiting for the downloader names another folder than its
    bangumi's: a merge undo moved it back after a submit for the winner whose
    record write was lost. Returns whether to submit it now.

    A hash the downloader holds is in that folder: record it there and do not
    submit (a second submit leaves the task where it is). Otherwise forget the
    folder, committed before the submit, so a record write that fails after
    it cannot leave the row naming a folder its task is not in.
    """
    try:
        async with outside_queue(session):
            held = {h.lower() for h in await downloader.held_hashes([row.torrent_hash])}
    except Exception as exc:
        logger.warning(
            "[rss_refresh] cannot tell whether %s is already downloading; the "
            "next refresh tries again: %s",
            torrent_name, exc,
        )
        return False
    if row.torrent_hash.lower() in held:
        await _record_submitted(
            session, row, torrent_name,
            SubmitResult(ok=True, save_path=named, submitted=[row.torrent_hash], added=[]),
        )
        return False
    try:
        cleared = await TorrentRepository(session).clear_location_if_downloadable(
            row.torrent_id, row.torrent_hash, row.bangumi_id
        )
        await session.commit()
    except Exception as exc:
        await session.rollback()
        logger.error(
            "[rss_refresh] could not clear the old folder of %s; the next "
            "refresh tries again: %s",
            torrent_name, exc,
        )
        return False
    return cleared


@dataclass(frozen=True)
class _Submitted:
    """The row a submit was for. SQLite reuses the id of a deleted row, so
    the write matches all three."""

    torrent_id: int
    torrent_hash: str | None
    bangumi_id: int


async def _record_submitted(
    session: AsyncSession,
    row: _Submitted,
    torrent_name: str,
    result: SubmitResult,
) -> None:
    """Record one accepted submit and commit it.

    A failed write is rolled back, which expires every ORM object in the
    session; callers read their rows again before using them. A row that
    changed without the bangumi's lock (a re-download that recorded it
    first) is left as it is, and so is the task.
    """
    torrent_repo = TorrentRepository(session)
    try:
        recorded = await torrent_repo.mark_downloaded_if_downloadable(
            row.torrent_id, row.torrent_hash, row.bangumi_id, result.save_path
        )
        await session.commit()
    except Exception as exc:
        await session.rollback()
        logger.error(
            "[rss_refresh] could not record submitted torrent %s; the next "
            "refresh submits it again: %s",
            torrent_name, exc,
        )
        return
    if not recorded:
        logger.info(
            "[rss_refresh] torrent %s changed while it was submitted; its row "
            "and task are left as they are",
            torrent_name,
        )


def _supports_source_backfill(rss_link: str | None) -> bool:
    if not rss_link:
        return False
    bangumi_id, subgroup_id = extract_mikan_ids_from_rss(rss_link)
    return bangumi_id is not None and subgroup_id is not None


async def _run_eps_completion(
    session: AsyncSession,
    downloader,
    *,
    rss_id: int,
) -> None:
    if not settings.bangumi_manage.eps_complete:
        return

    bangumi_repo = BangumiRepository(session)
    bangumi_list = await bangumi_repo.get_by_rss(rss_id)

    if not bangumi_list:
        return

    for bangumi in bangumi_list:
        if bangumi.deleted or bangumi.pending_review or not bangumi.active:
            continue
        if bangumi.eps_collect:
            continue

        if settings.bangumi_manage.eps_complete_from_source:
            if not _supports_source_backfill(bangumi.rss_link):
                logger.debug(
                    "[rss_refresh] skip source backfill for bangumi=%s rss_link=%s",
                    bangumi.id,
                    bangumi.rss_link,
                )
                continue
            result = await RSSEngine.download_bangumi(
                session, downloader, bangumi.id
            )
            logger.info(
                "[rss_refresh] source backfill bangumi=%s result=%s",
                bangumi.id,
                result,
            )


@dataclass(frozen=True)
class _Feed:
    """The fields of one RSS row the refresh loop reads.

    Copied up front: a rolled-back write while an earlier feed is refreshed
    expires every ORM object in the session, and reading an expired row
    outside the greenlet raises ``MissingGreenlet``.
    """

    id: int
    name: str
    url: str

    @classmethod
    def of(cls, row) -> "_Feed":
        return cls(id=row.id, name=row.name, url=row.url)


_rss_refresh_lock = asyncio.Lock()


@dataclass(frozen=True)
class RefreshRunResult:
    ok: bool
    error: str | None = None


async def try_acquire_refresh_lock() -> asyncio.Lock | None:
    if _rss_refresh_lock.locked():
        return None
    await _rss_refresh_lock.acquire()
    return _rss_refresh_lock


async def rss_refresh_job() -> None:
    """Refresh all enabled RSS feeds.

    Registered with scheduler at settings.program.rss_time interval (default 900s).
    Delegates feed processing to RssPipeline for lock + mikan enrichment + create.
    Errors are logged but do not crash the scheduler.

    The scheduler never overlaps two runs of one schedule; the process-wide
    ``_rss_refresh_lock`` also keeps this tick and the "Refresh all"
    endpoint from running at the same time.  Per-feed locking (``RssLockRegistry``)
    still applies for the manual refresh path defined in api/v1/rss.py.
    """
    lock = await try_acquire_refresh_lock()
    if lock is None:
        logger.info("[rss_refresh] previous tick still running — skipping")
        return

    try:
        await run_refresh_once(rss_id=None)
    finally:
        lock.release()


def is_refresh_in_progress() -> bool:
    """Whether the scheduler-side refresh tick is currently holding the lock."""
    return _rss_refresh_lock.locked()


async def run_refresh_once(rss_id: int | None = None) -> RefreshRunResult:
    """Single-pass refresh — used by both the scheduler job and the
    ``/api/v1/rss/refresh/...`` endpoints so both paths share the same
    ``RssPipeline`` + per-feed ``RssLockRegistry`` semantics.

    Pass ``rss_id`` to scope the pass to a single feed (manual refresh of
    one RSS subscription); ``None`` iterates every enabled feed (cron tick
    or "Refresh all" button).
    """
    try:
        async with AsyncSessionLocal() as session:
            downloader = create_downloader(settings)
            limiter = build_mikan_limiter_from_settings()
            lock_registry = shared_rss_locks()

            async with MikanClient(
                base_url=settings.mikan.base_url,
                timeout_seconds=settings.mikan.timeout_seconds,
                proxy=proxy_url(settings.proxy),
            ) as mikan_client:
                mikan_ref_repo = MikanEpisodeRefRepository(session)
                resolver = MikanResolver(
                    client=mikan_client,
                    limiter=limiter,
                    mikan_ref_repo=mikan_ref_repo,
                )

                pipeline = RssPipeline(
                    session,
                    lock_registry=lock_registry,
                    mikan_resolver=resolver,
                )

                rss_repo = RSSRepository(session)
                if rss_id is None:
                    rss_rows = await rss_repo.get_enabled()
                else:
                    one = await rss_repo.get_by_id(rss_id)
                    rss_rows = [one] if one else []
                rss_items = [_Feed.of(row) for row in rss_rows]

                global_filter_rules = settings.rss_parser.filter

                for rss in rss_items:
                    # The feed as it is before its fetch: what the fetch and
                    # every item resolved from it rely on (concurrency/seen.py).
                    seen = await look(session, feeds=[rss.id])
                    await session.commit()
                    if seen.value("feed", rss.id, "url") != rss.url:
                        continue
                    if rss_id is None and not seen.value("feed", rss.id, "enabled"):
                        # Disabled after this run listed it (Wave 3B H8):
                        # the scheduled run reads enabled feeds only.
                        continue
                    try:
                        async with asyncio.timeout(NETWORK_TIMEOUT):
                            raw_torrents = await RSSEngine.parse_rss_feed(rss.url)
                    except Exception as exc:
                        logger.error(
                            "[rss_refresh] fetch failed rss_id=%d name=%s: %s",
                            rss.id, rss.name, exc,
                        )
                        async with serialized(session):
                            if await still(session, seen):
                                await rss_repo.update_status(rss.id, "Error", feed_error_text(exc))
                            await session.commit()
                        continue

                    feed_items: list[FeedItem] = []
                    for torrent in raw_torrents:
                        if not torrent.hash:
                            logger.debug(
                                "[rss_refresh] skip torrent with no hash: %s",
                                torrent.name,
                            )
                            continue

                        global_filter_matches = matching_global_filters(
                            torrent.name, global_filter_rules
                        )
                        globally_filtered = bool(global_filter_matches)
                        if globally_filtered:
                            logger.debug(
                                "[rss_refresh] global-filtered candidate: %s", torrent.name
                            )

                        parsed_title, parsed_season, parsed_poster, parsed_group_name = (
                            await asyncio.to_thread(_parse_torrent_title, torrent.name)
                        )
                        feed_items.append(
                            _build_feed_item(
                                torrent=torrent,
                                rss_id=rss.id,
                                rss_url=rss.url,
                                parsed_title=parsed_title,
                                parsed_season=parsed_season,
                                parsed_poster=parsed_poster,
                                parsed_group_name=parsed_group_name,
                                globally_filtered=globally_filtered,
                                global_filter_matches=global_filter_matches,
                            )
                        )

                    pipeline_result = await pipeline.run_for_feed(rss.id, feed_items, seen=seen)
                    logger.info(
                        "[rss_refresh] rss_id=%d name=%s pipeline=%s",
                        rss.id, rss.name, pipeline_result,
                    )

                    if pipeline_result.skipped_locked:
                        logger.info(
                            "[rss_refresh] rss_id=%d name=%s skipped status update because lock was held",
                            rss.id,
                            rss.name,
                        )
                        continue

                    async with serialized(session):
                        changed = not await still(session, seen)
                        if not changed:
                            await rss_repo.update_status(rss.id, "Success", None)
                        await session.commit()
                    if changed:
                        logger.info(
                            "[rss_refresh] rss_id=%d changed while it was refreshed; the next refresh reads it again",
                            rss.id,
                        )
                        continue

                    await _run_eps_completion(
                        session,
                        downloader,
                        rss_id=rss.id,
                    )
                    await session.commit()

                    if not ledger_enabled(settings):
                        await _trigger_downloads(session, downloader)
                        await session.commit()

                if ledger_enabled(settings):
                    await _trigger_downloads(session, downloader)
                    await session.commit()

            logger.info("[rss_refresh] job completed successfully")
            return RefreshRunResult(ok=True)

    except Exception as exc:
        logger.exception("[rss_refresh] job error: %s", exc)
        return RefreshRunResult(ok=False, error=str(exc))
