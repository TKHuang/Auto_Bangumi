"""The one path that hands torrents to the downloader.

``submit`` is the NETWORK phase: it sends one batch for one bangumi to its
save path (``Bangumi.save_path`` for a saved row). It only reads the database (where earlier
downloads of these torrents were saved, for the downloader's redownload
check) and never writes.
``mark_submitted`` is the WRITE phase: callers run it after an accepted
submit, inside their own transaction, so no write lock is held while the
downloader answers and nothing is recorded for a rejected batch.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.torrent import Torrent
from module.repositories.torrent import TorrentRepository
from module.services.downloader.interface import DownloaderProtocol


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
