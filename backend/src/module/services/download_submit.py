"""The one path that hands torrents to the downloader.

``submit`` is the NETWORK phase: it sends one batch for one bangumi to its
save path (``Bangumi.save_path`` for a saved row). It only reads the database (where earlier
downloads of these torrents were saved, for the downloader's redownload
check) and never writes.
``mark_submitted`` is the WRITE phase: callers run it after an accepted
submit, inside their own transaction, so no write lock is held while the
downloader answers and nothing is recorded for a rejected batch.
With PikPak (``ledger_runtime.ledger_enabled``) ``submit`` sends nothing:
the torrents wait, rows not downloaded, for the next refresh to send each to
its own inbox folder (``InboxService.submit``). It answers ok with nothing
submitted, so nothing is marked and nothing is rolled back.

``undo_submitted`` removes an accepted batch and its files again when that
WRITE fails. It removes only ``SubmitResult.added``: hashes the downloader
did not hold before this submit. A hash it already held (the user's own
task, an earlier run) keeps its task and files. Only callers that may roll
back pass ``rollback=True``; that costs one more downloader call, so the
others (RSS refresh, re-download) skip it and get ``added=[]``.
"""

import logging
from collections.abc import Sequence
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
from module.domain.value_objects import OwnedTorrents, TrackedTorrent
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import remove_downloads
from module.services.downloader.interface import DownloaderProtocol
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
    torrent_repo = TorrentRepository(session)
    hashes = [t.hash for t in torrents if t.hash]
    urls = [t.url for t in torrents]
    tracked = await torrent_repo.tracked_by_hashes(hashes)
    # Adding a task is a downloader change: it runs in the lane, which a
    # delete of the same hash also holds, and hands the change queue back
    # while the downloader answers (concurrency/mutation.py). Callers that
    # read rows to decide what to submit and record it afterwards hold the
    # lane around all of it.
    if mutation_held() and not lane_held():
        raise RuntimeError("submit() runs in downloader_lane(); take it before mutation()")
    async with downloader_lane(), outside_queue(session):
        held = await _held_before_submit(downloader, hashes) if rollback else None
        ok = await downloader.add_torrents(
            urls=urls,
            save_path=save_path,
            torrent_files=None,
            tracked=tracked,
        )
    if not ok:
        return SubmitResult(ok=False, save_path=save_path, submitted=[], added=[])
    return SubmitResult(
        ok=True,
        save_path=save_path,
        submitted=hashes,
        added=[] if held is None else [h for h in hashes if h.lower() not in held],
    )


async def _held_before_submit(
    downloader: DownloaderProtocol, hashes: list[str]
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


async def tracked_for_rollback(
    torrent_repo: TorrentRepository, submitted: dict[str, str]
) -> OwnedTorrents:
    """Where the torrents being rolled back were submitted, ``{hash: save_path}``.

    The folder comes from the submit, not from stored rows: a row may still
    name an older folder, and the downloader deletes only tasks in the
    tracked folder. The failed transaction can refuse reads; the torrents
    are still removed then, only without the whole-folder cleanup.
    """
    torrents = [
        TrackedTorrent(hash=TorrentRepository._norm(h), save_path=path)
        for h, path in submitted.items()
    ]
    try:
        owns_folder = (
            await torrent_repo.tracked_with_ownership(list(submitted))
        ).owns_folder
    except Exception as e:
        logger.warning(f"[Submit] Could not read folder owners for rollback: {e}")
        owns_folder = _owns_no_folder
    return OwnedTorrents(torrents=torrents, owns_folder=owns_folder)


async def _owns_no_folder(_torrent: TrackedTorrent) -> bool:
    return False


async def undo_submitted(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    submitted: dict[str, str],
    owner_ids: set[int],
) -> None:
    """Roll back the failed transaction and remove what was submitted, files too.

    Only ``submitted`` hashes are removed (pass ``SubmitResult.added``, the
    hashes the downloader did not hold before), and only those no bangumi outside
    ``owner_ids`` also owns: they share one downloader task. If that cannot
    be read, nothing is removed. Every rollback of a submit goes through
    here (the refresh's callers, the recreate, the season collection).
    """
    await session.rollback()
    if not submitted:
        return
    torrent_repo = TorrentRepository(session)
    # In the downloader lane, which every submit holds: a submit of one of
    # these hashes for another bangumi lands before this delete (and is
    # seen here as that bangumi's) or after it (and adds the task again).
    async with downloader_lane(), serialized(session):
        try:
            shared = await torrent_repo.get_hashes_owned_elsewhere(list(submitted), owner_ids)
        except Exception as e:
            logger.error(
                f"[Submit] Could not read torrent owners, leaving "
                f"{len(submitted)} submitted torrents in the downloader: {e}"
            )
            return
        owned = {
            h: path for h, path in submitted.items()
            if TorrentRepository._norm(h) not in shared
        }
        if not owned:
            return
        logger.warning(
            f"[Submit] Rolling back - removing {len(owned)} torrents from downloader"
        )
        tracked = await tracked_for_rollback(torrent_repo, owned)
        try:
            removed = await remove_downloads(session, downloader, list(owned), tracked, delete_files=True)
            if not removed:
                logger.error("[Submit] The downloader refused to remove the rolled-back torrents")
        except Exception as cleanup_error:
            logger.error(f"[Submit] Failed to cleanup downloader: {cleanup_error}")
