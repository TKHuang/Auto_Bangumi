"""The one path that hands torrents to qBittorrent.

Every way to download (the RSS refresh, subscribe, activate, collect,
backfill, re-download) writes its rows first, then calls ``send``:

0. **Name.** A row whose link spells out no info-hash gets the one of the
   ``.torrent`` behind it (``identify``). Without one it is not sent: nothing
   could tell afterwards whether it arrived.
1. **Decide.** The old downloads of these torrents that still have to go are
   deleted, and qBittorrent is asked which it holds. Then one queue turn reads
   the rows again: the owner may have changed their mind while it answered.
   Those still wanted (card on, through its filter or picked by the owner)
   are downloaded when it holds them, and the others are written sent (state
   ``DOWNLOADING``, the folder) before anything is asked.
2. **Do.** The add, outside the queue. A refused add puts the rows back to
   wait; no answer leaves them sent. A card deleted meanwhile, or a release
   left out, owes the removal of what was on its way, its files kept or not
   (``services/download_removal.py``); a card disabled meanwhile keeps it.
3. **Confirm.** ``downloaded`` is written only once qBittorrent holds the
   torrent (``confirm_sent``): up to 5.1 it answers "Ok." before it fetched a
   ``.torrent``. One sent and still not held after ``FETCH_GRACE`` waits to
   be sent again. The refresh and every rename tick run it.

So a torrent waits, is sent or is held, and only the rows say which:
``Stand`` reads them, and is all an answer may tell. A row no bangumi owns (a
collect of a show not saved) names the folder it goes to and waits like any
other.

With PikPak the refresh's inbox dispatch sends the rows
(``scheduler/jobs/rss_refresh.py``) and ``send`` only names them.
"""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, outside_queue, serialized
from module.conf import settings
from module.domain.models.torrent import TorrentState
from module.repositories.downloader_removal import Removal
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import (
    FETCH_GRACE,
    FINISH_NOW,
    Came,
    finish_downloader_removals,
    owed_again,
    wanted_again,
)
from module.services.downloader.factory import path_downloader
from module.services.downloader.interface import (
    DownloaderProtocol,
    PathDownloaderProtocol,
)
from module.services.ledger_runtime import ledger_enabled
from module.services.torrent_manifest import fetch_info_hash

logger = logging.getLogger(__name__)

FETCHES = 5
"""``.torrent`` files read at once to name rows."""


@dataclass(frozen=True)
class Stand:
    """Where the torrents a request is about are now, as their rows say: each
    is in one of these. One that is gone, or that the owner left out, is in
    none."""

    held: frozenset[int] = frozenset()
    """The downloader has it."""
    sent: frozenset[int] = frozenset()
    """The downloader took it and was not seen holding it yet."""
    waiting: frozenset[int] = frozenset()
    """To be sent: it was refused, not answered or not asked."""
    nameless: frozenset[int] = frozenset()
    """Its link did not tell which torrent it is."""
    already: frozenset[int] = frozenset()
    """Of ``held``, those the downloader had before this send."""

    def __add__(self, other: "Stand") -> "Stand":
        return Stand(self.held | other.held, self.sent | other.sent, self.waiting | other.waiting,
                     self.nameless | other.nameless, self.already | other.already)

    @property
    def open(self) -> int:
        """How many the downloader was not seen holding."""
        return len(self.sent) + len(self.waiting) + len(self.nameless)

    def words(self) -> tuple[str, str]:
        """What an answer says of the open ones, in English and Chinese."""
        said = []
        if count := len(self.sent) + len(self.waiting):
            said.append((
                f"{count} torrents wait for the next RSS refresh to send them to PikPak.",
                f"{count} 个种子等待下一次 RSS 刷新送往 PikPak。",
            ) if ledger_enabled(settings) else (
                f"The downloader has not confirmed {count} torrents yet; an RSS refresh sends what did not "
                "arrive, while the bangumi is enabled.",
                f"下载器还没有确认 {count} 个种子；只要番剧处于启用状态，之后的 RSS 刷新会送出没有到达的种子。",
            ))
        if count := len(self.nameless):
            said.append((
                f"AutoBangumi cannot tell which torrent {count} links give yet, so they were not sent; an RSS "
                "refresh tries again.",
                f"暂时无法确认 {count} 个链接对应的种子，所以没有送出；之后的 RSS 刷新会再试。",
            ))
        return " ".join(en for en, _ in said), "".join(zh for _, zh in said)


@dataclass(frozen=True)
class _Row:
    id: int
    hash: str
    url: str
    save_path: str


async def identify(session: AsyncSession, torrent_ids: Optional[Collection[int]] = None) -> list[int]:
    """Give the rows without an info-hash (of ``torrent_ids``, or all that
    wait) the one of the torrent behind their link: the ``.torrent`` files are
    read outside the queue, then one turn writes what they are. The rows that
    stand for ``torrent_ids`` now, in order: one that turns out to be a
    torrent its card has already is folded into that row
    (``TorrentRepository.name``). Never in the queue."""
    repo = TorrentRepository(session)
    rows = await repo.waiting_rows() if torrent_ids is None else await repo.shown_among(torrent_ids)
    links = {row.id: row.url for row in rows if not row.hash}
    await session.commit()
    now: dict[int, Optional[int]] = {i: i for i in torrent_ids or ()}
    if links:
        found: dict[int, str] = {}
        slots = asyncio.Semaphore(FETCHES)

        async def read(row_id: int, link: str) -> None:
            async with slots:
                if info_hash := await fetch_info_hash(link):
                    found[row_id] = info_hash

        with suppress(TimeoutError):
            async with asyncio.timeout(FINISH_NOW):
                await asyncio.gather(*(read(row_id, link) for row_id, link in links.items()))
        if found:
            async with serialized(session):
                for row_id, info_hash in found.items():
                    now[row_id] = await repo.name(row_id, info_hash)
                await session.commit()
    return list(dict.fromkeys(i for i in now.values() if i is not None))


async def send(session: AsyncSession, downloader: DownloaderProtocol, torrent_ids: Sequence[int]) -> Stand:
    """Send the rows that still wait to the downloader, and say where all of
    them are now.

    Enter it with nothing pending to write, outside the lane and the queue."""
    ids = await identify(session, torrent_ids) if torrent_ids else []
    if not ids:
        return Stand()
    repo = TorrentRepository(session)
    if ledger_enabled(settings):
        stand = await _stand(repo, ids)
        await session.commit()
        return stand
    async with downloader_lane(), serialized(session):
        already, untaken = await _send(session, path_downloader(downloader), ids)
        stand = await _stand(repo, ids, already=already, untaken=untaken)
        await session.commit()
    return stand


async def _send(
    session: AsyncSession, downloader: PathDownloaderProtocol, ids: Sequence[int]
) -> tuple[set[int], set[int]]:
    """In the lane and the queue: the rows whose torrent was held before, and
    those sent that the downloader refused or did not answer for."""
    repo = TorrentRepository(session)
    asked = await _to_send(repo, ids)
    await session.commit()
    if not asked:
        return set(), set()
    hashes = [row.hash for row in asked]
    removed = await finish_downloader_removals(session, downloader, hashes)
    if any(fate.came is Came.UNCONFIRMED for fate in removed.values()):
        logger.warning("[Submit] nothing sent: the downloader still has to delete some of these torrents")
        return set(), set()
    held = await _held(session, downloader, hashes)
    if held is None:
        return set(), set()

    # The owner may have turned a card off, left a release out or moved the
    # folder while the downloader answered: what is sent is decided here.
    by_path: dict[str, list[_Row]] = defaultdict(list)
    already: set[int] = set()
    wanted = await _to_send(repo, [row.id for row in asked])
    arriving = await wanted_again(session, [row.hash for row in wanted])
    for row in wanted:
        if row.hash in held:
            if row.hash not in arriving:
                already.add(row.id)
            await repo.mark_held([row.id], row.save_path)
        else:
            by_path[row.save_path].append(row)
    for save_path, group in by_path.items():
        await repo.mark_sending([row.id for row in group], save_path)
    await session.commit()

    unanswered: set[int] = set()
    refused: set[int] = set()
    for save_path, group in by_path.items():
        try:
            async with outside_queue(session):
                taken = await downloader.add_torrents(urls=[row.url for row in group], save_path=save_path)
        except Exception as e:
            logger.warning("[Submit] the add of %d torrents got no answer: %r", len(group), e)
            unanswered.update(row.id for row in group)
            continue
        if not taken:
            refused.update(row.id for row in group)
    await confirm_sent(session, downloader, [row.id for group in by_path.values() for row in group],
                       refused=refused, arriving=arriving)
    return already, unanswered | refused


async def _to_send(repo: TorrentRepository, ids: Sequence[int]) -> list[_Row]:
    """Of these rows the ones a send takes, as this turn reads them."""
    found = [await repo.to_send(torrent_id) for torrent_id in ids]
    return [_Row(row.id, row.hash, row.url, folder) for row, folder in filter(None, found)]


async def _stand(
    repo: TorrentRepository, ids: Collection[int], *, already: Collection[int] = (), untaken: Collection[int] = ()
) -> Stand:
    """``untaken``: refused or unanswered, so not called taken."""
    where: dict[str, set[int]] = defaultdict(set)
    for row in await repo.shown_among(ids):
        if row.downloaded:
            where["held"].add(row.id)
        elif not row.hash:
            where["nameless"].add(row.id)
        elif row.state is TorrentState.DOWNLOADING and row.id not in untaken:
            where["sent"].add(row.id)
        else:
            where["waiting"].add(row.id)
    return Stand(already=frozenset(already), **{part: frozenset(found) for part, found in where.items()})


async def confirm_sent(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    torrent_ids: Optional[Collection[int]] = None,
    *,
    refused: Collection[int] = (),
    arriving: Mapping[str, Removal] = MappingProxyType({}),
) -> None:
    """Mark downloaded the sent rows (of ``torrent_ids``, when given) whose
    torrent qBittorrent holds. A row it does not hold waits to be sent again
    once it was refused (``refused``; what an earlier add may still bring of
    those, ``arriving``, is to be removed again), or ``FETCH_GRACE`` after it
    was sent.
    A downloader that does not answer leaves them all as they are.

    With PikPak every one waits again: it was sent to the qBittorrent used
    before. That asks nobody, so it never waits for the lane: a refresh that
    did would list what waits only after a send in flight was refused, and
    send it once more."""
    repo = TorrentRepository(session)
    if ledger_enabled(settings):
        async with serialized(session):
            await repo.mark_unsent([t.id for t in await repo.sent(torrent_ids)])
            await session.commit()
        return
    async with downloader_lane(), serialized(session):
        rows = [(t.id, t.hash, t.updated_at.replace(tzinfo=None)) for t in await repo.sent(torrent_ids)]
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
        unsent = {i: h for i, h, at in rows if h not in held and (i in refused or at <= sent_before)}
        await repo.mark_unsent(unsent)
        await owed_again(session, [arriving[h] for i, h in unsent.items() if i in refused and h in arriving])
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
