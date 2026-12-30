"""The one path that hands torrents to qBittorrent.

Every way to download (the RSS refresh, subscribe, activate, collect,
backfill, re-download) writes its rows first, then calls ``send``:

1. **Decide.** One queue turn reads the rows that still wait (card on,
   through its filter or picked by the owner), marks those qBittorrent
   already holds as downloaded, and writes the others sent (state
   ``DOWNLOADING``, the folder) before anything is asked.
2. **Do.** The add, outside the queue. A refused add puts the rows back to
   wait; no answer leaves them sent.
3. **Confirm.** ``downloaded`` is written only once qBittorrent holds the
   torrent (``confirm_sent``): up to 5.1 it answers "Ok." before it fetched a
   ``.torrent``. One sent and still not held after ``FETCH_GRACE`` waits to
   be sent again. The refresh and every rename tick run it.

With PikPak the refresh's inbox dispatch sends the rows
(``scheduler/jobs/rss_refresh.py``) and ``send`` does nothing.
"""

import logging
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, outside_queue, serialized
from module.conf import settings
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import (
    FETCH_GRACE,
    Came,
    finish_downloader_removals,
)
from module.services.downloader.factory import path_downloader
from module.services.downloader.interface import (
    DownloaderProtocol,
    PathDownloaderProtocol,
)
from module.services.ledger_runtime import ledger_enabled

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Sent:
    waiting: frozenset[int] = frozenset()
    """Of the rows asked for, those that still wait: the downloader refused
    them, did not answer, or was not asked."""
    held: frozenset[int] = frozenset()
    """Those qBittorrent held before this send."""


@dataclass(frozen=True)
class _Row:
    id: int
    hash: Optional[str]
    url: str
    save_path: str


def waiting_words(count: int) -> tuple[str, str]:
    """What an answer says of the torrents that are stored and not taken yet,
    in English and Chinese."""
    if ledger_enabled(settings):
        return (f"{count} torrents wait for the next RSS refresh to send them to PikPak.",
                f"{count} 个种子等待下一次 RSS 刷新送往 PikPak。")
    return (f"The downloader has not confirmed {count} torrents yet; an RSS refresh sends what did not "
            "arrive, while the bangumi is enabled.",
            f"下载器还没有确认 {count} 个种子；只要番剧处于启用状态，之后的 RSS 刷新会送出没有到达的种子。")


async def send(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    torrent_ids: Sequence[int],
    *,
    unowned_path: Optional[str] = None,
) -> Sent:
    """Send the rows that still wait to the downloader. ``unowned_path``:
    where to send a row no bangumi owns (a collect of a show not saved), which
    nothing sends later.

    Enter it with nothing pending to write; in the downloader lane or outside
    the queue."""
    wanted = frozenset(torrent_ids)
    if ledger_enabled(settings) or not wanted:
        return Sent(waiting=wanted)
    paths = path_downloader(downloader)
    repo = TorrentRepository(session)
    async with downloader_lane(), serialized(session):
        rows: list[_Row] = []
        for torrent_id in dict.fromkeys(torrent_ids):
            if found := await repo.sendable_with_owner(torrent_id):
                torrent, bangumi = found
                rows.append(_Row(torrent.id, torrent.hash, torrent.url, bangumi.save_path))
            elif unowned_path is not None:
                torrent = await repo.get_by_id(torrent_id, fresh=True)
                if torrent is not None and torrent.bangumi_id is None and not torrent.downloaded and torrent.url:
                    rows.append(_Row(torrent.id, torrent.hash, torrent.url, unowned_path))
        await session.commit()
        hashes = [row.hash for row in rows if row.hash]
        held: Optional[set[str]] = set()
        removed = await finish_downloader_removals(session, paths, hashes, submitting=True) if hashes else {}
        if any(fate.came is Came.UNCONFIRMED for fate in removed.values()):
            logger.warning("[Submit] nothing sent: the downloader still has to delete some of these torrents")
            held = None
        elif hashes:
            held = await _held(session, paths, hashes)
        if not rows or held is None:
            return Sent(waiting=frozenset(await repo.waiting_among(wanted)))

        by_path: dict[str, list[_Row]] = defaultdict(list)
        already: set[int] = set()
        for row in rows:
            if row.hash in held:
                already.add(row.id)
                await repo.mark_held([row.id], row.save_path)
            else:
                by_path[row.save_path].append(row)
        for save_path, group in by_path.items():
            await repo.mark_sending([row.id for row in group], save_path)
        await session.commit()

        unknown: set[int] = set()
        refused: set[int] = set()
        for save_path, group in by_path.items():
            ids = {row.id for row in group}
            try:
                async with outside_queue(session):
                    taken = await paths.add_torrents(urls=[row.url for row in group], save_path=save_path)
            except Exception as e:
                logger.warning("[Submit] the add of %d torrents got no answer: %r", len(group), e)
                unknown |= ids
                continue
            if not taken:
                refused |= ids
            else:
                # Nothing can be read back for a torrent with no hash.
                await repo.mark_held([row.id for row in group if row.hash is None])
                await session.commit()
        await confirm_sent(session, paths, [row.id for group in by_path.values() for row in group], refused=refused)
        waiting = await repo.waiting_among(wanted)
        # Refused or unanswered, and still not seen there: not taken either.
        waiting |= {torrent.id for torrent in await repo.sent(unknown | refused)}
        await session.commit()
    return Sent(waiting=frozenset(waiting), held=frozenset(already))


async def confirm_sent(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    torrent_ids: Optional[Collection[int]] = None,
    *,
    refused: Collection[int] = (),
) -> None:
    """Mark downloaded the sent rows (of ``torrent_ids``, when given) whose
    torrent qBittorrent holds. A row it does not hold waits to be sent again
    once it was refused (``refused``), or ``FETCH_GRACE`` after it was sent.
    A downloader that does not answer leaves them all as they are. With
    PikPak every one waits again: it was sent to the qBittorrent used before."""
    repo = TorrentRepository(session)
    async with downloader_lane(), serialized(session):
        rows = [(t.id, t.hash, t.updated_at.replace(tzinfo=None)) for t in await repo.sent(torrent_ids)]
        if ledger_enabled(settings):
            await repo.mark_unsent([i for i, _, _ in rows])
            rows = []
        await session.commit()
        if not rows:
            return
        # Taken before the downloader is asked: a torrent that comes while it
        # answers is still on its way.
        sent_before = datetime.now(timezone.utc).replace(tzinfo=None) - FETCH_GRACE
        held = await _held(session, path_downloader(downloader), [h for _, h, _ in rows if h])
        if held is None:
            return
        await repo.mark_held([i for i, h, _ in rows if h in held])
        await repo.mark_unsent([i for i, h, at in rows if h not in held and (i in refused or at <= sent_before)])
        await session.commit()


async def _held(
    session: AsyncSession, downloader: PathDownloaderProtocol, hashes: list[str]
) -> Optional[set[str]]:
    """The hashes the downloader holds, or None when it cannot tell."""
    if not hashes:
        return set()
    try:
        async with outside_queue(session):
            return {h.lower() for h in await downloader.held_hashes(hashes)}
    except Exception as e:
        logger.warning("[Submit] could not read which torrents the downloader holds: %r", e)
        return None
