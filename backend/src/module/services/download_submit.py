"""The one path that hands torrents to qBittorrent.

Every way to download (the RSS refresh, subscribe, activate, collect,
backfill, re-download) writes its rows first, then calls ``send``:

0. **Name.** A row whose link spells out no info-hash gets the one of the
   ``.torrent`` behind it (``identify``). Without one it is not sent: nothing
   could tell afterwards whether it arrived.
1. **Look.** The old downloads of these torrents that still have to go are
   deleted, and qBittorrent is asked which it holds.
2. **Decide.** One torrent after the other, each in a queue turn that reads
   its row again: the owner may have changed their mind while qBittorrent
   answered. One still wanted (card on, through its filter or picked by the
   owner) is downloaded when qBittorrent holds it, else written sent (state
   ``DOWNLOADING``, the folder) before anything is asked.
3. **Do.** Its add, outside the queue; one per torrent, for of several
   qBittorrent does not say which it refused. One with no answer stays sent,
   and the send stops there: those after it still wait. A card deleted
   meanwhile, or a release left out, owes the removal of what was on its way,
   its files kept or not (``services/download_removal.py``); a card disabled
   meanwhile keeps it.
4. **Confirm.** ``downloaded`` is written only once qBittorrent holds the
   torrent (``confirm_sent``): up to 5.1 it answers "Ok." before it fetched a
   ``.torrent``. A refused one that is not there waits again at once: a
   torrent qBittorrent has is refused too. One sent and still not held waits
   to be sent again once no add can bring it any more
   (``DownloaderAddRepository``). The refresh and every rename tick run it.

So a torrent waits, is sent or is held, and only the rows say which:
``Stand`` reads them, and is all an answer may tell. A row no bangumi owns (a
collect of a show not saved) names the folder it goes to and waits like any
other; when a card has its torrent already, the card's row stands for it.

With PikPak the refresh's inbox dispatch sends the rows
(``scheduler/jobs/rss_refresh.py``) and ``send`` only names them.
"""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, outside_queue, serialized
from module.conf import settings
from module.domain.models.torrent import TorrentState
from module.repositories.downloader_removal import DownloaderAddRepository, utc_now
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import (
    FINISH_NOW,
    Came,
    finish_downloader_removals,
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
    a_cards: frozenset[int] = frozenset()
    """Rows of cards that had a torrent already which was asked for without
    one."""
    silent: bool = False
    """The downloader gave no answer, so this send asked it no more."""

    def __add__(self, other: "Stand") -> "Stand":
        return Stand(self.held | other.held, self.sent | other.sent, self.waiting | other.waiting,
                     self.nameless | other.nameless, self.already | other.already, self.a_cards | other.a_cards,
                     self.silent or other.silent)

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
    card: Optional[int]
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
        sent = await _send(session, path_downloader(downloader), ids)
        ids = list(dict.fromkeys(sent.a_cards.get(i, i) for i in ids))
        stand = await _stand(repo, ids, already=sent.already, unanswered=sent.unanswered)
        await session.commit()
    return replace(stand, a_cards=frozenset(sent.a_cards.values()), silent=sent.silent)


@dataclass(frozen=True)
class _Sent:
    already: frozenset[int] = frozenset()
    """The rows whose torrent was held before."""
    unanswered: frozenset[int] = frozenset()
    """The row whose add got no answer."""
    a_cards: Mapping[int, int] = field(default_factory=dict)
    """By the row of a collect without a card that went, the card's row that
    has its torrent."""
    silent: bool = False


async def _send(session: AsyncSession, downloader: PathDownloaderProtocol, ids: Sequence[int]) -> _Sent:
    """In the lane and the queue."""
    repo = TorrentRepository(session)
    hashes = {torrent_id: row.hash for torrent_id in ids if (row := await _to_send(repo, torrent_id))}
    # One that is there now was brought by an earlier add, not by the owner.
    ours = await DownloaderAddRepository(session).coming(list(hashes.values()), utc_now())
    await session.commit()
    if not hashes:
        return _Sent()
    removed = await finish_downloader_removals(session, downloader, hashes.values())
    held = await _held(session, downloader, list(hashes.values()))
    if held is None:
        return _Sent(silent=True)
    if any(fate.came is Came.UNCONFIRMED for fate in removed.values()):
        logger.warning("[Submit] nothing sent: the downloader still has to delete some of these torrents")
        return _Sent()

    already: set[int] = set()
    asked: list[int] = []
    refused: set[int] = set()
    unanswered: set[int] = set()
    a_cards: dict[int, int] = {}
    for torrent_id in hashes:
        # The owner may have turned the card off, left the release out or
        # moved the folder while the downloader answered: what is sent is
        # decided here, in the turn that writes it.
        row = await _to_send(repo, torrent_id)
        if row is None:
            await session.commit()
            continue
        there = row.hash in held
        if row.card is None and (kept := await repo.row_of_a_card(row.hash, there=there)) is not None:
            await (repo.mark_held if there else repo.take_collected)([kept])
            await session.commit()
            a_cards[row.id] = kept
            if there:
                already.add(kept)
            continue
        if there:
            if row.hash not in ours:
                already.add(row.id)
            await repo.mark_held([row.id], row.save_path)
            await session.commit()
            continue
        await repo.mark_sending([row.id], row.save_path)
        await session.commit()
        asked.append(row.id)
        try:
            async with outside_queue(session):
                taken = await downloader.add_torrent(url=row.url, save_path=row.save_path)
        except Exception as e:
            logger.warning("[Submit] the add of torrent %s got no answer: %r", row.id, e)
            unanswered.add(row.id)
            break
        if not taken:
            refused.add(row.id)
    if asked:
        await confirm_sent(session, downloader, asked, refused=refused)
    return _Sent(frozenset(already), frozenset(unanswered), a_cards, silent=bool(unanswered))


async def _to_send(repo: TorrentRepository, torrent_id: int) -> Optional[_Row]:
    """The row while a send takes it, as this turn reads it."""
    if (found := await repo.to_send(torrent_id)) is None:
        return None
    row, folder = found
    return _Row(row.id, row.bangumi_id, row.hash, row.url, folder)


async def _stand(
    repo: TorrentRepository, ids: Collection[int], *, already: Collection[int] = (), unanswered: Collection[int] = ()
) -> Stand:
    """``unanswered``: written sent, and not called taken."""
    where: dict[str, set[int]] = defaultdict(set)
    for row in await repo.shown_among(ids):
        if row.downloaded:
            where["held"].add(row.id)
        elif not row.hash:
            where["nameless"].add(row.id)
        elif row.state is TorrentState.DOWNLOADING and row.id not in unanswered:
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
) -> None:
    """Mark downloaded the sent rows (of ``torrent_ids``, when given) whose
    torrent qBittorrent holds. A row it does not hold waits to be sent again
    once no add can bring its torrent any more, or at once when its add was
    refused (``refused``). A downloader that does not answer leaves them all as
    they are, but for the refused ones: that was an answer.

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
        rows = {t.id: t.hash for t in await repo.sent(torrent_ids)}
        # Read before the downloader is asked: a torrent that comes while it
        # answers is still on its way.
        coming = await DownloaderAddRepository(session).coming([h for h in rows.values() if h], utc_now())
        await session.commit()
        if not rows:
            return
        held = await _held(session, path_downloader(downloader), [h for h in rows.values() if h])
        await repo.mark_held([i for i, h in rows.items() if h in (held or ())])
        not_there = {i: h for i, h in rows.items() if held is None or h not in held}
        await DownloaderAddRepository(session).over([h for i, h in not_there.items() if i in refused and h])
        await repo.mark_unsent([
            i for i, h in not_there.items() if i in refused or held is not None and h not in coming])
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
