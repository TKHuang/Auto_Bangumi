"""The one path that hands torrents to the downloader.

``submit`` sends one batch for one bangumi to ``resolve_save_path(bangumi)``
and marks the torrents downloaded only when the downloader accepts it. It
never commits: callers own their transaction boundaries.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from module.conf import settings
from module.domain.bangumi_view import (
    effective_save_path,
    effective_season,
    effective_title,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import Torrent
from module.domain.value_objects import gen_save_path
from module.repositories.torrent import TorrentRepository
from module.services.downloader.interface import DownloaderProtocol


@dataclass(frozen=True)
class SubmitResult:
    ok: bool
    save_path: str
    submitted: list[str]


def resolve_save_path(bangumi: Bangumi) -> str:
    return effective_save_path(bangumi) or gen_save_path(
        settings.downloader.path,
        effective_title(bangumi),
        effective_season(bangumi),
    )


async def submit(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    bangumi: Bangumi,
    torrents: Sequence[Torrent],
) -> SubmitResult:
    save_path = resolve_save_path(bangumi)
    ok = await downloader.add_torrents(
        urls=[t.url for t in torrents],
        save_path=save_path,
        torrent_files=None,
    )
    if not ok:
        return SubmitResult(ok=False, save_path=save_path, submitted=[])

    torrent_repo = TorrentRepository(session)
    submitted = [t.hash for t in torrents if t.hash]
    for torrent_hash in submitted:
        await torrent_repo.mark_downloaded_by_hash(torrent_hash, bangumi.id, save_path)
    return SubmitResult(ok=True, save_path=save_path, submitted=submitted)
