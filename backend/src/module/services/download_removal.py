"""Removing downloads: the downloader's tasks and files, or the ledger's.

Every path that deletes torrents with their files (a card or a feed
deleted, a rule disabled with its files, a recreate of a feed's cards, a
submit rolled back) calls ``remove_downloads`` in the downloader lane and
in the change queue, with nothing pending to write. With qBittorrent it is
the downloader's ``torrents_delete``, out of the queue. With PikPak (the
file ledger) the cloud is never asked to find a file by a torrent's hash,
name or folder (#2, #4, #7): the ledger files of those torrents go to the
trash by one PURGE op (``LedgerOps.purge``, by file ID, the frozen set of
its steps), and nothing else; a file the ledger does not hold (the
owner's, a legacy one with no ID) stays where it is. Their tasks are the
inbox's to forget.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import outside_queue
from module.domain.models.torrent import Torrent
from module.domain.value_objects import OwnedTorrents
from module.services.downloader.factory import path_downloader
from module.services.downloader.interface import DownloaderProtocol
from module.services.ledger_runtime import ledger_drive, ledger_enabled

logger = logging.getLogger(__name__)

PURGE_TIMEOUT = 900.0
"""Seconds a purge may take before the change gives up waiting; the op is
recorded and the next rename tick finishes it."""


async def remove_downloads(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    hashes: Sequence[str],
    tracked: OwnedTorrents,
    *,
    delete_files: bool,
    timeout: Optional[float] = None,
) -> bool:
    """Remove ``hashes``' downloads; True once they are gone (with their
    files when ``delete_files``). Raises ``TimeoutError`` past the timeout.
    With PikPak, True only when the PURGE committed: every ledger file of
    them is in the trash."""
    from module.conf import settings

    hashes = list(hashes)
    if not hashes:
        return True
    if not ledger_enabled(settings):
        async with outside_queue(session, **({} if timeout is None else {"timeout": timeout})):
            return await path_downloader(downloader).torrents_delete(hashes, tracked, delete_files=delete_files)
    if not delete_files:
        return True
    ids = list((await session.execute(select(Torrent.id).where(Torrent.hash.in_(hashes)))).scalars())
    await session.commit()
    async with outside_queue(session, timeout=timeout or PURGE_TIMEOUT):
        decision = await purge_torrents(session, ids)
    logger.info("[removal] purge of %d torrents: %s %s", len(ids), decision.result.value, decision.code or "")
    from module.services.ledger_ops import Result

    return decision.result is Result.DONE


async def purge_torrents(session: AsyncSession, torrent_ids: Sequence[int]):
    """``LedgerOps.purge`` on the configured PikPak account."""
    from module.conf import settings
    from module.services.ledger_ops import LedgerOps

    ops = LedgerOps(session, ledger_drive(settings), library_path=settings.downloader.path,
                    inbox=settings.downloader.inbox_path)
    return await ops.purge(torrent_ids)
