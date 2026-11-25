"""The one path that hands torrents to the downloader.

``submit`` is the NETWORK phase: it sends one batch for one bangumi to its
save path (``Bangumi.save_path`` for a saved row). It only reads the database (where earlier
downloads of these torrents were saved, for the downloader's redownload
check) and never writes.
``mark_submitted`` is the WRITE phase: callers run it after an accepted
submit, inside their own transaction, so no write lock is held while the
downloader answers and nothing is recorded for a rejected batch.
``undo_submitted`` removes an accepted batch again when that WRITE fails.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.torrent import Torrent
from module.domain.value_objects import OwnedTorrents, TrackedTorrent
from module.repositories.torrent import TorrentRepository
from module.services.downloader.interface import DownloaderProtocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubmitResult:
    ok: bool
    save_path: str
    submitted: list[str]


async def submit(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    save_path: str,
    torrents: Sequence[Torrent],
) -> SubmitResult:
    torrent_repo = TorrentRepository(session)
    ok = await downloader.add_torrents(
        urls=[t.url for t in torrents],
        save_path=save_path,
        torrent_files=None,
        tracked=await torrent_repo.tracked_by_hashes([t.hash for t in torrents if t.hash]),
    )
    if not ok:
        return SubmitResult(ok=False, save_path=save_path, submitted=[])
    return SubmitResult(
        ok=True,
        save_path=save_path,
        submitted=[t.hash for t in torrents if t.hash],
    )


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
    torrent_repo: TorrentRepository, hashes: list[str]
) -> OwnedTorrents:
    """Where the torrents being rolled back were saved.

    The failed transaction can refuse reads. The torrents are still removed
    from the downloader then, only without the folder cleanup.
    """
    try:
        return await torrent_repo.tracked_with_ownership(hashes)
    except Exception as e:
        logger.warning(f"[Submit] Could not read save paths for rollback: {e}")
        return OwnedTorrents(torrents=[], owns_folder=_owns_no_folder)


async def _owns_no_folder(_torrent: TrackedTorrent) -> bool:
    return False


async def undo_submitted(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    submitted: list[str],
    owner_ids: set[int],
) -> None:
    """Roll back the failed transaction and remove what was submitted.

    Only ``submitted`` hashes are removed, and only those no bangumi outside
    ``owner_ids`` also owns: they share one downloader task. If that cannot
    be read, nothing is removed.
    """
    await session.rollback()
    if not submitted:
        return
    torrent_repo = TorrentRepository(session)
    try:
        shared = await torrent_repo.get_hashes_owned_elsewhere(submitted, owner_ids)
    except Exception as e:
        logger.error(
            f"[Submit] Could not read torrent owners, leaving "
            f"{len(submitted)} submitted torrents in the downloader: {e}"
        )
        return
    owned = [h for h in submitted if TorrentRepository._norm(h) not in shared]
    if not owned:
        return
    logger.warning(
        f"[Submit] Rolling back - removing {len(owned)} torrents from downloader"
    )
    try:
        await downloader.torrents_delete(
            owned,
            await tracked_for_rollback(torrent_repo, owned),
            delete_files=True,
        )
    except Exception as cleanup_error:
        logger.error(f"[Submit] Failed to cleanup downloader: {cleanup_error}")
