"""Scheduled job: scan the downloader for the homepage cards.

Registered with the ``rename_time`` interval; the scheduler runs it as soon
as it is added, which warms the snapshot at startup. The database is read
and its session closed before the downloader is asked, so no session waits
on the network (``docs/agents/locks.md``). ``services/card_status.py``
``CLOUD_STATUS`` runs one scan at a time and keeps the last one on failure.
"""

from __future__ import annotations

from module.conf import settings
from module.database.engine import AsyncSessionLocal
from module.repositories.torrent import TorrentRepository
from module.services import card_status
from module.services.downloader import create_downloader


async def cloud_status_job() -> None:
    """Scan the downloader for the done episodes of the cards. With none,
    the downloader is not asked, and every hash keeps what an earlier scan
    saw of it."""
    async with AsyncSessionLocal() as session:
        hashes = await card_status.done_hashes(session)
        tracked = await TorrentRepository(session).tracked_by_hashes(hashes)
    if not hashes:
        return
    downloader = create_downloader(settings)
    await card_status.CLOUD_STATUS.refresh(hashes, lambda: downloader.get_hash_status_map(tracked))
