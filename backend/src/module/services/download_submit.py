"""The one path that hands torrents to the downloader.

``submit`` is the NETWORK phase: it sends one batch for one bangumi to its
save path (``Bangumi.save_path`` for a saved row). It never writes the
database.
``mark_submitted`` is the WRITE phase: callers run it after an accepted
submit, inside their own transaction, so no write lock is held while the
downloader answers and nothing is recorded for a rejected batch.
With PikPak (``ledger_runtime.ledger_enabled``) ``submit`` sends nothing:
the torrents wait, rows not downloaded, for the next refresh to send each to
its own inbox folder (``InboxService.submit``). It answers ok with nothing
submitted, so nothing is marked and nothing is rolled back.

A hash the downloader still has to delete (``downloader_removal``) is
deleted first; while that cannot be done the batch is refused.

``undo_submitted`` takes an accepted batch back when that WRITE fails. It
removes only ``SubmitResult.added``: hashes the downloader did not hold
before this submit. A hash it already held (the user's own task, an earlier
run) keeps its task and files and is not sent again. Only callers that may
roll back pass ``rollback=True``; that costs one more downloader call, so the
others (RSS refresh, re-download) skip it and get ``added=[]``.
"""

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import (
    downloader_lane,
    lane_held,
    mutation_held,
    outside_queue,
    serialized,
)
from module.conf import settings
from module.domain.models.torrent import Torrent
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import (
    finish_downloader_removals,
    finish_removal,
    remove_submitted,
)
from module.services.downloader.factory import path_downloader
from module.services.downloader.interface import (
    DownloaderProtocol,
    PathDownloaderProtocol,
)
from module.services.ledger_runtime import ledger_enabled

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubmitResult:
    ok: bool
    save_path: str
    submitted: list[str]
    added: list[str]


async def submit(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    save_path: str,
    torrents: Sequence[Torrent],
    *,
    rollback: bool = False,
) -> SubmitResult:
    if ledger_enabled(settings):
        logger.info(f"[Submit] {len(torrents)} torrents wait for the next refresh to go to the inbox")
        return SubmitResult(ok=True, save_path=save_path, submitted=[], added=[])
    paths = path_downloader(downloader)
    hashes = [t.hash for t in torrents if t.hash]
    # Adding a task is a downloader change: it runs in the lane, which a
    # delete of the same hash also holds, and hands the change queue back
    # while the downloader answers (concurrency/mutation.py). Callers that
    # read rows to decide what to submit and record it afterwards hold the
    # lane around all of it.
    if mutation_held() and not lane_held():
        raise RuntimeError("submit() runs in downloader_lane(); take it before mutation()")
    refused = SubmitResult(ok=False, save_path=save_path, submitted=[], added=[])
    async with downloader_lane():
        if not await finish_downloader_removals(session, paths, hashes, submitting=True):
            logger.warning("[Submit] nothing sent: the downloader still has to delete some of these torrents")
            return refused
        async with outside_queue(session):
            held = await _held_before_submit(paths, hashes) if rollback else None
            urls = [t.url for t in torrents if not (held and t.hash and t.hash.lower() in held)]
            ok = not urls or await paths.add_torrents(urls=urls, save_path=save_path)
    if not ok:
        return refused
    return SubmitResult(
        ok=True,
        save_path=save_path,
        submitted=hashes,
        added=[] if held is None else [h for h in hashes if h.lower() not in held],
    )


async def _held_before_submit(
    downloader: PathDownloaderProtocol, hashes: list[str]
) -> set[str] | None:
    """The hashes the downloader already holds, or None when it cannot tell.

    None makes a later rollback remove nothing: a leftover task is visible
    and harmless, deleting the user's own files is not.
    """
    if not hashes:
        return set()
    try:
        return {h.lower() for h in await downloader.held_hashes(hashes)}
    except Exception as e:
        logger.warning(
            f"[Submit] Could not read which torrents the downloader already "
            f"holds; a rollback will leave them in place: {e}"
        )
        return None


async def mark_submitted(
    session: AsyncSession, bangumi_id: int, result: SubmitResult
) -> None:
    """Record an accepted submit. The torrent rows must already exist."""
    torrent_repo = TorrentRepository(session)
    for torrent_hash in result.submitted:
        await torrent_repo.mark_downloaded_by_hash(
            torrent_hash, bangumi_id, result.save_path
        )


async def undo_submitted(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    submitted: Collection[str],
    owner_ids: set[int],
) -> None:
    """Roll back the failed transaction and take back what was submitted,
    files too: decided in one turn, then done, by a tick when not now
    (``services/download_removal.py``).

    Only ``submitted`` hashes are removed (pass ``SubmitResult.added``, the
    hashes the downloader did not hold before), and only those no bangumi
    outside ``owner_ids`` also owns: they share one downloader task. The
    owners' rows that stay wait for the downloader again. Every rollback of
    a submit goes through here (the refresh's callers, the recreate, the
    season collection).
    """
    await session.rollback()
    if not submitted:
        return
    # In the downloader lane, which every submit holds: a submit of one of
    # these hashes for another bangumi lands before this turn (and is seen
    # here as that bangumi's) or after the delete (and adds the task again).
    async with downloader_lane():
        try:
            async with serialized(session):
                owed = await remove_submitted(session, list(submitted), owner_ids)
                await session.commit()
        except Exception as e:
            await session.rollback()
            logger.error(f"[Submit] {len(submitted)} submitted torrents stay in the downloader: {e}")
            return
        logger.warning(f"[Submit] Rolling back - removing {len(owed.hashes)} torrents from downloader")
        await finish_removal(session, downloader, owed)
