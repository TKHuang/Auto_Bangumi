"""The homepage card's X/Y: the database's count overlaid with the last
downloader scan.

The card exists so the owner sees at a glance, the moment the page opens,
that PikPak lost or failed an episode. The database decides an episode done
(``domain/card_completion.py``); ``CLOUD_STATUS`` holds what the last scan
that read each hash saw, which may only take a done episode away. Reading the cards never
waits for the downloader: the ``cloud_status`` schedule scans it
(``scheduler/jobs/cloud_status.py``). Never import the downloader here
(``tests/test_architecture.py``). See ``docs/agents/card-status.md``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import datetime, timezone
from types import MappingProxyType

from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.card_completion import CloudSnapshot, after_scan, shows_done
from module.models.bangumi import BangumiRead
from module.repositories.bangumi import BangumiRepository
from module.repositories.torrent import TorrentRepository
from module.services.relocate import relocating_cards

logger = logging.getLogger(__name__)

CLOUD_SCAN_TIMEOUT = 300
"""Seconds one scan may take; PikPak's whole-account scan takes 10-17 s."""


def utc_naive_now() -> datetime:
    """Now, as the naive UTC value SQLite stores for renamed_at and finished_at."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class CloudStatus:
    """The one owner of the downloader snapshot the cards read."""

    def __init__(self, clock: Callable[[], datetime] = utc_naive_now) -> None:
        self.snapshot: CloudSnapshot = MappingProxyType({})
        self.last_error: str | None = None
        self._scanning = False
        self._clock = clock

    async def refresh(
        self,
        hashes: Collection[str],
        scan: Callable[[], Awaitable[Mapping[str, str]]],
    ) -> bool:
        """Run one scan of ``hashes`` unless one runs (then return False),
        and publish what it saw of them (``after_scan``): every other hash
        keeps what an earlier scan saw, with that scan's time.

        A scan that raises or times out keeps the snapshot and records the
        error; a cancelled one keeps it and the cancel propagates. Two scans
        never run at once: the one that read first could publish last and
        hide a break the other saw (``.claude/skills/card-status``)."""
        if self._scanning:
            return False
        self._scanning = True
        started_at = self._clock()
        try:
            async with asyncio.timeout(CLOUD_SCAN_TIMEOUT):
                states = await scan()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("[card_status] downloader scan failed, keeping the last one: %s", self.last_error)
            return False
        finally:
            self._scanning = False
        self.snapshot = after_scan(self.snapshot, hashes, states, started_at)
        self.last_error = None
        return True


CLOUD_STATUS = CloudStatus()


async def list_cards(session: AsyncSession) -> list[BangumiRead]:
    """The homepage list with each card's counts, from the database and the
    snapshot only: never the downloader. A disabled card has no completed
    count."""
    listed = await BangumiRepository(session).get_listed()
    cards = await TorrentRepository(session).card_episodes([row.id for row in listed])
    snapshot = CLOUD_STATUS.snapshot
    moving = await relocating_cards(session)
    result = []
    for row in listed:
        card = BangumiRead.from_row(row)
        card.relocating = moving.get(row.id)
        torrents, episodes = cards[row.id]
        card.torrent_count = torrents
        card.episode_count = len(episodes)
        if not row.deleted:
            card.completed_count = sum(shows_done(episode, snapshot) for episode in episodes)
        result.append(card)
    return result


async def done_hashes(session: AsyncSession) -> list[str]:
    """Hashes of the episodes the database says are done, of the listed cards
    that are not disabled: the only ones a scan can take away, so the only
    ones it resolves files for. Done by the database alone, never by the last
    scan, so an episode a scan took away is read again and comes back once
    the cloud is fixed. A hash left out keeps what an earlier scan saw
    (``after_scan``)."""
    ids = [b.id for b in await BangumiRepository(session).get_listed() if b.id and not b.deleted]
    cards = await TorrentRepository(session).card_episodes(ids)
    return list(dict.fromkeys(
        episode.hash
        for card in cards.values()
        for episode in card.episodes
        if episode.hash is not None and episode.done_since is not None
    ))
