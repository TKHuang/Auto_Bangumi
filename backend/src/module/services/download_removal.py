"""Removing downloads with their files: decided in one turn, done after it.

Every path that takes downloads away with their files (a card or a feed
deleted, a rule disabled with its files, a card buried, a feed's cards
re-created) goes through here:

1. **Decide.** The queue turn (``removing``) that takes the rows away or
   turns the cards off also writes what has to go outside
   (``decide_removal``) and commits both. The episode slots lose the releases
   whose files go in the same turn, whichever downloader has them.
   ``refuse_held`` comes first: a card whose files a RELOCATE, another
   unfinished ledger op or a version swap past ``requested`` still changes is
   not taken away (409), files kept or not.
2. **Do.** ``finish_removal`` runs what the turn wrote, for ``FINISH_NOW``
   at most, and says what each of it came to (``Left``); the answer the owner
   reads is the turn's, with that added. A tick does the rest, whatever
   stopped it. The answers to a collection and to the inbox leftovers run
   their ops the same way (``finish_ops``).

With PikPak what has to go is one PURGE op of the ledger files of these
torrents (``LedgerOps.purge_in_turn``: by torrent and file ID, never by hash,
name or folder; a file the ledger does not hold stays). A download still
running is taken off its torrent (``unwanted``): it goes on until its task
stopped writing, and the turn that ends it opens the PURGE of what it
recorded (``services/inbox.py``). One surely never sent is ``abandoned`` at
once. The ledger tick runs both.

With qBittorrent it is one ``downloader_removal`` row per hash no other card
has. ``finish_downloader_removals`` takes only what AutoBangumi put there
(``HeldTorrent.ours``, by the folders the row names); a torrent of that hash
the owner has elsewhere stays. It writes the files of the torrent into the
row, then deletes it, and drops the row once torrent and files read gone and no
add can bring the torrent any more (``DownloaderAddRepository``). On a disk that
is away nothing reads gone: such a removal waits for it, and keeps back none of
another disk (``_reachable``). Files that stay on the disk after qBittorrent let
the torrent go wait for the owner (``left_files``). The rename tick runs it, and
so does every path that looks up or submits the same hash again, first.

A torrent another card has too, or waits to send, stays, and is that card's
from the turn on: its row says so (``TorrentRepository.hand_over``), and this
card's files went all the same.

A disable with files queues the torrents whose files go to be downloaded
again, for the day the card is enabled (``_wanted_back``).

A card or a release that goes and keeps its files (``files=False``) keeps what
was downloaded. A torrent sent to qBittorrent and not seen there yet is not:
it is removed too, or it would arrive with no card that has it.

"Keep the current one" in the version center puts one release of an episode
away the same way (``remove_put_away``).
"""

from __future__ import annotations

import asyncio
import enum
import logging
import posixpath
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import (
    DOWNLOADER_TIMEOUT,
    changing,
    downloader_lane,
    outside_queue,
    serialized,
)
from module.conf import settings
from module.domain.ledger_states import (
    LIVE_ATTEMPT_STATES,
    AttemptState,
    MemberDisposition,
    OpKind,
    OpState,
    StepState,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp, LedgerStep
from module.domain.models.torrent import (
    Torrent,
    TorrentState,
    normalize_hash,
)
from module.domain.value_objects import ResponseModel
from module.repositories.bangumi import BangumiRepository
from module.repositories.downloader_removal import (
    DownloaderAddRepository,
    DownloaderRemovalRepository,
    Removal,
    utc_now,
)
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.ledger import LedgerRepository
from module.repositories.torrent import TorrentRepository, folders_named
from module.services.attempt_note import surely_unsent, withdrawn_note
from module.services.downloader.factory import path_downloader
from module.services.downloader.interface import (
    Deleted,
    DownloaderProtocol,
    LibraryAway,
    PathDownloaderProtocol,
)
from module.services.episode_slots import questions_over
from module.services.ledger_executor import LedgerExecutor
from module.services.ledger_ops import LedgerOps, purgeable_files
from module.services.ledger_runtime import ledger_drive, ledger_enabled
from module.services.relocate import relocating_cards_of, relocating_refusal

logger = logging.getLogger(__name__)

FINISH_NOW = 30.0
"""Seconds a request goes on removing after its turn; a tick does the rest."""


# Refusals


class CardsHeld(Exception):
    """An unfinished operation still moves files of these cards; ``answer``
    is the 409."""

    def __init__(self, answer: ResponseModel):
        super().__init__(f"{answer.error_type}: {answer.msg_en}")
        self.answer = answer


async def held_answer(
    session: AsyncSession, card_ids: Collection[int], torrent_ids: Optional[Collection[int]] = None
) -> Optional[ResponseModel]:
    """Inside a queue turn: the 409 while something still changes files of
    these cards, whatever happens to their files: an unfinished RELOCATE of
    the show of one of them; with PikPak another unfinished ledger op that
    holds a file or an episode of them; with qBittorrent a version swap of
    their shows that may have removed or renamed files already.
    ``torrent_ids``: the torrents that go, when they are not just the
    cards'."""
    if moving := await relocating_cards_of(session, list(card_ids)):
        return relocating_refusal(moving)
    if not ledger_enabled(settings):
        shows = {card.series_id for card in (await BangumiRepository(session).get_by_ids(card_ids)).values()}
        if not await EpisodeVersionRepository(session).swap_changed_files(shows):
            return None
        return ResponseModel(
            status=False, status_code=409, error_type="swap_in_flight",
            msg_en="A version of an episode of this show is being switched right now, so nothing was changed. "
                   "Try again once it is done.",
            msg_zh="这部番有一集正在切换版本，所以没有改动任何东西。请等它完成后重试。")
    if torrent_ids is None:
        torrent_ids = [t.id for t in await _torrents_of(session, card_ids)]
    ops = await LedgerRepository(session).ops_holding(ledger_drive(settings).account_key, card_ids, torrent_ids)
    if not ops:
        return None
    logger.info("[removal] cards %s are held by ops %s", sorted(card_ids), ops)
    return ResponseModel(
        status=False, status_code=409, error_type="op_in_flight",
        msg_en="AutoBangumi is still moving or removing files of this show in PikPak, so its card stays as it is "
               "for now. Try again once that is done; if it waits for you, answer it under Needs you first.",
        msg_zh="AutoBangumi 还在 PikPak 中搬移或删除这部番的文件，所以卡片暂时保持原样。"
               "请等它完成后重试；如果它在「需要处理」中等你决定，请先处理。")


async def refuse_held(
    session: AsyncSession, card_ids: Collection[int], torrent_ids: Optional[Collection[int]] = None
) -> None:
    """``held_answer``, raised as ``CardsHeld``."""
    if answer := await held_answer(session, card_ids, torrent_ids):
        raise CardsHeld(answer)


# Decide


@dataclass(frozen=True)
class Owed:
    """What a committed turn left to do outside."""

    op_id: Optional[int] = None
    attempts: tuple[int, ...] = ()
    hashes: tuple[str, ...] = ()
    other_cards: int = 0
    """Torrents that stay because another card has them too."""


NOTHING = Owed()


def removing(session: AsyncSession, card_ids: Iterable[int], takes: bool = True):
    """The turn that takes ``card_ids`` or their files away. With qBittorrent
    it holds the downloader lane whenever it ``takes`` something a downloader
    change works on (files, torrents, episode slots, swaps): a submit, a move
    or a swap in flight records what it did before the turn reads what the
    cards have. A PikPak call in flight is seen in the ledger instead (a live
    attempt, an unfinished op), so that turn never waits for the cloud."""
    return changing(session, cards=card_ids, downloader=takes and not ledger_enabled(settings))


async def _torrents_of(session: AsyncSession, card_ids: Collection[int]) -> list[Torrent]:
    return list((await session.execute(
        select(Torrent).where(Torrent.bangumi_id.in_(list(card_ids))).order_by(Torrent.id))).scalars())


async def remove_cards_downloads(
    session: AsyncSession, card_ids: Collection[int], *, files: bool = True, queue_again: bool = False
) -> Owed:
    """``decide_removal`` of every torrent of these cards."""
    return await decide_removal(
        session, await _torrents_of(session, card_ids), card_ids, files=files, queue_again=queue_again)


async def decide_removal(
    session: AsyncSession, torrents: Sequence[Torrent], card_ids: Collection[int], *, files: bool = True,
    queue_again: bool = False,
) -> Owed:
    """Inside the turn that takes these rows away or turns their cards off,
    before it does: write what has to go outside; the caller commits and runs
    it with ``finish_removal``. ``card_ids``: the cards that go; a torrent
    another card has too stays with that card. ``files``: False keeps the
    files, so with qBittorrent only what is on its way goes, by the ticks.
    ``queue_again``: the rows stay and wait to be downloaded again."""
    shown = [t for t in torrents if not TorrentRepository.is_excluded(t)]
    if not files:
        versions = EpisodeVersionRepository(session)
        await versions.end_requested_swaps(await versions.member_ids([t.id for t in torrents]))
        if not ledger_enabled(settings):
            _, _, members = await _decide_downloader(
                session, [t for t in torrents if t.state is TorrentState.DOWNLOADING and not t.downloaded], card_ids)
            await _files_go(session, members)
        return NOTHING
    if ledger_enabled(settings):
        owed, taken, members = await _decide_ledger(session, [t.id for t in torrents], [t.id for t in shown])
    else:
        gone = await TorrentRepository(session).take_collected(await _there(session, shown))
        owed, taken, members = await _decide_downloader(session, [t for t in shown if t.id not in gone], card_ids)
    if queue_again:
        repo = TorrentRepository(session)
        await repo.unpick([t.id for t in shown])
        await repo.queue_again(await _wanted_back(session, taken))
    await _files_go(session, members)
    return owed


async def _files_go(session: AsyncSession, member_ids: Collection[int]) -> None:
    """The files of these versions go (``EpisodeVersionRepository.files_go``).
    With qBittorrent the settle looks again at what else fits an episode left
    without a release in use, and names it."""
    versions = EpisodeVersionRepository(session)
    if not ledger_enabled(settings):
        await questions_over(session, member_ids)
    emptied = await versions.files_go(member_ids)
    if not ledger_enabled(settings):
        await TorrentRepository(session).settle_again([
            m.torrent_id for members in (await versions.members_of_slots(emptied)).values() for m in members
            if m.torrent_id is not None and m.hold_reason is None and not m.file_gone])


async def count_cards_downloads(session: AsyncSession, card_ids: Collection[int]) -> int:
    """``count_removal`` of every torrent of these cards."""
    return await count_removal(session, await _torrents_of(session, card_ids), card_ids)


async def count_removal(session: AsyncSession, torrents: Sequence[Torrent], card_ids: Collection[int]) -> int:
    """How many downloads ``decide_removal`` of the same would take away now:
    the number the owner sees before they decide. A download given up before
    PikPak heard of it, and a release that was put away, have no files and are
    not counted."""
    shown = [t for t in torrents if not TorrentRepository.is_excluded(t)]
    if not ledger_enabled(settings):
        mine, _ = await _downloader_share(session, shown, card_ids)
        gone = await TorrentRepository(session).put_away_among([t.id for t in mine])
        return len({t.hash for t in mine if t.id not in gone})
    live, _, of, _ = await _ledger_share(session, [t.id for t in torrents], [t.id for t in shown])
    return len({a.torrent_id for a in live if not surely_unsent(a)} | (of & {t.id for t in shown}))


async def _decide_ledger(
    session: AsyncSession, torrent_ids: Sequence[int], shown: Sequence[int]
) -> tuple[Owed, set[int], list[int]]:
    """What is owed, the torrents whose files go and the versions they are.
    ``shown``: those the owner sees; the kept files of a deselected one stay,
    only a download of it that still runs is given up."""
    repo = LedgerRepository(session)
    running: list[int] = []
    live, files, taken, members = await _ledger_share(session, torrent_ids, shown)
    for attempt in live:
        taken.add(attempt.torrent_id)
        if surely_unsent(attempt):
            await repo.advance_attempt(
                attempt.id, AttemptState.SUBMITTING, AttemptState.ABANDONED, problem=None,
                problem_detail=withdrawn_note("its card went or was disabled with its files").text(),
                next_check_at=None)
        else:
            await repo.unwant(attempt.id)
            running.append(attempt.id)
    op_id = await _ledger_ops(session).purge_in_turn(files)
    return Owed(op_id=op_id, attempts=tuple(running)), {t for t in shown if t in taken}, members


async def _ledger_share(
    session: AsyncSession, torrent_ids: Sequence[int], shown: Sequence[int]
) -> tuple[list[DownloadAttempt], list[CloudFile], set[Optional[int]], list[int]]:
    """What goes of these torrents with PikPak: their live downloads, the
    ledger's files of the ``shown`` ones, and the torrents and versions those
    files are of."""
    live = await LedgerRepository(session).live_attempts(torrent_ids)
    files = await purgeable_files(session, ledger_drive(settings).account_key, shown)
    of = set((await session.execute(
        select(DownloadAttempt.torrent_id).where(DownloadAttempt.id.in_({f.attempt_id for f in files})))).scalars())
    bound = (await session.execute(
        select(SlotMember.id, SlotMember.torrent_id).where(SlotMember.file_ref.in_({f.id for f in files})))).all()
    return live, files, of | {torrent_id for _, torrent_id in bound}, [member_id for member_id, _ in bound]


def _ledger_ops(session: AsyncSession) -> LedgerOps:
    return LedgerOps(session, ledger_drive(settings), library_path=settings.downloader.path,
                     inbox=settings.downloader.inbox_path)


async def _decide_downloader(
    session: AsyncSession, torrents: Sequence[Torrent], card_ids: Collection[int]
) -> tuple[Owed, set[int], list[int]]:
    """What is owed, the torrents that were sent and whose files these cards
    have no more, and the versions they are. A torrent that stays for another
    card is that card's from now on, and one that stays for a collect of a
    show not saved is the collect's alone."""
    repo = TorrentRepository(session)
    mine, shared = await _downloader_share(session, torrents, card_ids)
    given = [t for t in torrents if t.hash and _was_sent(t) and t not in mine]
    await repo.hand_over(given, set(card_ids))
    taken = {t.id for t in (*mine, *given) if _was_sent(t)}
    await _owe(session, mine)
    await repo.put_away(taken)
    members = await EpisodeVersionRepository(session).member_ids([t.id for t in (*mine, *given)])
    return Owed(hashes=tuple(dict.fromkeys(t.hash for t in mine)), other_cards=len(shared)), taken, members


async def _there(session: AsyncSession, torrents: Sequence[Torrent]) -> set[int]:
    """With qBittorrent: of these rows those that have their torrent there. One
    on its way may never come, and one whose release was put away only says
    that nothing sends it again."""
    return {t.id for t in torrents if t.downloaded} - await TorrentRepository(session).put_away_among(
        [t.id for t in torrents])


def _was_sent(torrent: Torrent) -> bool:
    """With qBittorrent: it is there or on its way, for this row."""
    return torrent.downloaded or torrent.state is TorrentState.DOWNLOADING


async def _downloader_share(
    session: AsyncSession, torrents: Sequence[Torrent], card_ids: Collection[int]
) -> tuple[list[Torrent], set[str]]:
    """Of these torrents those that go with qBittorrent, and the hashes that
    stay because a card outside ``card_ids`` has them too. One that is not
    there for its card, and that a collect of a show not saved sent or has, is
    not the card's to take."""
    repo = TorrentRepository(session)
    known = [t for t in torrents if t.hash]
    shared = await repo.get_hashes_owned_elsewhere([t.hash for t in known], set(card_ids))
    there = await _there(session, known)
    collected = await repo.get_hashes_collected([t.hash for t in known if t.id not in there], [t.id for t in known])
    return [t for t in known if t.hash not in shared and (t.id in there or t.hash not in collected)], shared


async def _owe(session: AsyncSession, torrents: Sequence[Torrent]) -> None:
    """Inside a turn: qBittorrent has to delete these torrents, those an add
    may still bring too (``DownloaderAddRepository``)."""
    cards: dict[int, Bangumi] = await BangumiRepository(session).get_by_ids(
        {t.bangumi_id for t in torrents if t.bangumi_id is not None})
    await DownloaderRemovalRepository(session).decide([
        Removal(t.hash, t.name or t.hash, folders_named(t, cards.get(t.bangumi_id))) for t in torrents])


async def _wanted_back(session: AsyncSession, torrent_ids: Collection[int]) -> set[int]:
    """Of the torrents whose files go, those the card had in use or had not
    decided yet. A release the owner rejected or kept waiting, or that
    another one replaced, stays as it is."""
    rows = (await session.execute(
        select(SlotMember, EpisodeSlot.active_member_id).join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
        .where(SlotMember.torrent_id.in_(list(torrent_ids))))).all()
    versions: dict[int, list[bool]] = defaultdict(list)
    for member, active_id in rows:
        undecided = member.kept_current_at is None and MemberDisposition(member.disposition) not in (
            MemberDisposition.REJECTED, MemberDisposition.RETIRED)
        versions[member.torrent_id].append(member.id == active_id or (active_id is None and undecided))
    return {t for t in torrent_ids if t not in versions or any(versions[t])}


async def remove_to_download_again(session: AsyncSession, torrent: Torrent) -> None:
    """Inside a turn, with qBittorrent: the owner downloads this torrent
    again. Its old task and files go before ``send`` sends it. A version of
    it keeps its place in its episode, in use or not, and one that was put
    away can be picked again. The caller queues the row after this: until
    then the row names the folder its torrent is in."""
    if torrent.hash:
        await TorrentRepository(session).take_collected([torrent.id])
        await _owe(session, [torrent])
    versions = EpisodeVersionRepository(session)
    members = await versions.member_ids([torrent.id])
    await versions.end_requested_swaps(members)
    for member_id in members:
        await versions.set_file_state(member_id, MemberFileState.PENDING)


async def remove_put_away(session: AsyncSession, torrent: Torrent) -> Owed:
    """Inside a turn that holds the downloader lane, with qBittorrent: the
    owner keeps the file in use over this release, which goes with its files;
    no settle and no swap takes it up any more. It stays when another card
    has the torrent too (``other_cards``)."""
    repo = TorrentRepository(session)
    await repo.take_collected([torrent.id])
    owed, _, members = await _decide_downloader(session, [torrent], [torrent.bangumi_id])
    await _files_go(session, members)
    await repo.put_away([torrent.id])
    return owed


async def leave_out(
    session: AsyncSession, hashes: Collection[str], card_id: int, *, rss_id: Optional[int]
) -> None:
    """Inside a turn: the owner leaves these releases out of the card. What
    was downloaded of them stays (``files=False``)."""
    left_out = set(_normalized(hashes))
    if not left_out:
        return
    rows = [t for t in await _torrents_of(session, [card_id]) if t.hash in left_out]
    await decide_removal(session, rows, [card_id], files=False)
    await TorrentRepository(session).exclude_hashes(list(left_out), card_id, rss_id=rss_id)


def _normalized(hashes: Iterable[str]) -> list[str]:
    return [h for h in dict.fromkeys(map(normalize_hash, hashes)) if h is not None]


# Do


class Came(enum.Enum):
    """What the removal of one torrent came to."""

    GONE = "gone"
    UNCONFIRMED = "unconfirmed"
    """The downloader still has it, or gave no answer: a tick goes on."""
    ARRIVING = "arriving"
    """Not there, or not any more, and an add may still bring it: then it goes
    too."""
    OWNERS = "owners"
    """The torrent of this hash is the owner's own: it stays."""
    SHARED = "shared"
    """It went without its files: another torrent has one of them."""
    STAYED = "stayed"
    """It went and files of it stayed on the disk (``Fate.files``)."""


@dataclass(frozen=True)
class Fate:
    came: Came
    files: tuple[str, ...] = ()
    away: bool = False
    """``UNCONFIRMED`` because its folder cannot be seen: nothing was
    deleted, and a tick goes on once it can."""


@dataclass(frozen=True)
class Left:
    """What a removal left outside, and why."""

    files: int = 0
    downloads: int = 0
    refused: int = 0
    moved: int = 0
    torrents: int = 0
    away: int = 0
    arriving: int = 0
    owners: int = 0
    shared: int = 0
    other_cards: int = 0
    stayed: tuple[str, ...] = ()
    unseen: int = 0
    """Finished by another run meanwhile: nothing is known of how."""

    @classmethod
    def of(cls, owed: Owed, fates: Mapping[str, Fate]) -> "Left":
        came = [fates[h].came for h in owed.hashes if h in fates]
        away = sum(fates[h].away for h in owed.hashes if h in fates)
        return cls(
            torrents=came.count(Came.UNCONFIRMED) - away, away=away, arriving=came.count(Came.ARRIVING),
            owners=came.count(Came.OWNERS), shared=came.count(Came.SHARED), other_cards=owed.other_cards,
            stayed=tuple(sorted(f for h in owed.hashes if h in fates for f in fates[h].files)),
            unseen=len(owed.hashes) - len(came))

    @property
    def goes_on(self) -> bool:
        """AutoBangumi still has something to delete here."""
        return bool(self.torrents or self.away or self.arriving)

    def told(self, answer: ResponseModel) -> ResponseModel:
        """``answer`` of a removal, with how far it got added to its message."""
        if self == Left():
            answer.msg_en += " The downloads are removed."
            answer.msg_zh += "下载的文件已清除。"
        return self.added_to(answer)

    def added_to(self, answer: ResponseModel) -> ResponseModel:
        """``answer`` with what is left, if anything, added to its message."""
        en, zh = self.words()
        if en:
            answer.msg_en += f" {en}"
            answer.msg_zh += zh
        return answer

    def data(self) -> dict[str, dict[str, str]]:
        """What is left as a key of an answer with no message of its own;
        no key when nothing is."""
        en, zh = self.words()
        return {"left": {"msg_en": en, "msg_zh": zh}} if en else {}

    def words(self) -> tuple[str, str]:
        """What is left in English and in Simplified Chinese."""
        names = [posixpath.basename(path) for path in self.stayed[:_NAMED]]
        more = len(self.stayed) - len(names)
        listed_en = ", ".join(names) + (f" and {more} more" if more else "")
        listed_zh = "、".join(names) + (f" 等 {len(self.stayed)} 个" if more else "")
        said = [
            (self.files,
             "1 file is still on its way out; AutoBangumi goes on until it is gone.",
             "{n} files are still on their way out; AutoBangumi goes on until they are gone.",
             "还有 {n} 个文件正在删除，AutoBangumi 会继续删完。"),
            (self.torrents,
             "qBittorrent has not confirmed yet that 1 torrent and its files are gone; AutoBangumi goes on until it has.",
             "qBittorrent has not confirmed yet that {n} torrents and their files are gone; "
             "AutoBangumi goes on until it has.",
             "qBittorrent 还没有确认 {n} 个种子及其文件已删除，AutoBangumi 会继续删到确认为止。"),
            (self.away,
             "1 torrent is not deleted yet: qBittorrent sees no files in its folder, so the disk may not be "
             "connected. AutoBangumi deletes it once the folder is seen again. If you emptied that folder "
             "yourself, remove the torrent in qBittorrent.",
             "{n} torrents are not deleted yet: qBittorrent sees no files in their folder, so the disk may not be "
             "connected. AutoBangumi deletes them once the folder is seen again. If you emptied that folder "
             "yourself, remove the torrents in qBittorrent.",
             "还没有删除 {n} 个种子：qBittorrent 在它们的文件夹里看不到任何文件，硬盘可能没有连接。"
             "等能看到那个文件夹后，AutoBangumi 会删除它们。如果是你自己清空了文件夹，请在 qBittorrent 里移除这些种子。"),
            (self.arriving,
             "1 torrent may still arrive in qBittorrent in the next minutes; it is deleted with its files then.",
             "{n} torrents may still arrive in qBittorrent in the next minutes; they are deleted with their files "
             "then.",
             "有 {n} 个种子几分钟内可能还会到达 qBittorrent；到达后会连同文件一起删除。"),
            (self.downloads,
             "1 download is still running; its files go once it ends.",
             "{n} downloads are still running; their files go once they end.",
             "还有 {n} 个下载仍在进行，结束后会删除它们的文件。"),
            (self.refused,
             "1 file could not be removed; decide about it under Needs you.",
             "{n} files could not be removed; decide about them under Needs you.",
             "有 {n} 个文件没能删除，请到「需要处理」决定怎么办。"),
            (len(self.stayed),
             f"qBittorrent let the torrent go, but 1 file is still on the disk: {listed_en}. AutoBangumi cannot "
             "delete it; please delete it yourself. The version center lists it until it is gone.",
             f"qBittorrent let the torrents go, but {{n}} files are still on the disk: {listed_en}. AutoBangumi "
             "cannot delete them; please delete them yourself. The version center lists them until they are gone.",
             f"qBittorrent 已没有这些种子，但还有 {{n}} 个文件留在磁盘上：{listed_zh}。AutoBangumi 无法删除它们，"
             "请自行删除；版本中心会一直列出，直到文件消失。"),
            (self.moved,
             "1 file stays, because you moved it.",
             "{n} files stay, because you moved them.",
             "有 {n} 个文件保留，因为你移动过它们。"),
            (self.owners,
             "1 torrent stays with its files: in qBittorrent it is in neither AutoBangumi's category nor its folder.",
             "{n} torrents stay with their files: in qBittorrent they are in neither AutoBangumi's category nor "
             "its folders.",
             "有 {n} 个种子连同文件保留：它们在 qBittorrent 里不属于 AutoBangumi 的分类，也不在它的文件夹中。"),
            (self.shared,
             "1 torrent went, but another torrent in qBittorrent has a file of it too, so that file stays.",
             "{n} torrents went, but other torrents in qBittorrent have files of them too, so those files stay.",
             "已删除 {n} 个种子，但 qBittorrent 里的另一个种子也有其中的文件，所以那些文件保留。"),
            (self.other_cards,
             "1 torrent stays with its files: another card has it too.",
             "{n} torrents stay with their files: another card has them too.",
             "有 {n} 个种子连同文件保留：另一张卡片也有它们。"),
        ]
        return (" ".join((one if n == 1 else many).replace("{n}", str(n)) for n, one, many, _ in said if n),
                "".join(zh.replace("{n}", str(n)) for n, _, _, zh in said if n))


_NAMED = 3
"""How many of the files that stayed an answer names."""


async def finish_removal(session: AsyncSession, downloader: DownloaderProtocol, owed: Owed) -> Left:
    """Run what a committed turn decided, after that turn and for
    ``FINISH_NOW`` at most, and say what is left of it. What fails here is
    logged and left to a tick: the decision stands."""
    if owed == NOTHING:
        return Left()
    if owed.hashes or owed.other_cards:
        fates = await finish_downloader_removals(
            session, downloader, owed.hashes, timeout=FINISH_NOW) if owed.hashes else {}
        return Left.of(owed, fates)
    if owed.op_id is not None:
        await finish_ops(session, _ledger_ops(session).executor, [owed.op_id])
    return await _left(session, owed)


async def finish_ops(session: AsyncSession, executor: LedgerExecutor, op_ids: Sequence[int]) -> None:
    """Run ledger ops a committed turn opened, for ``FINISH_NOW`` at most in
    all. What fails here is logged and left to a tick, with the ops after it:
    the decision stands."""
    deadline = time.monotonic() + FINISH_NOW
    try:
        async with asyncio.timeout(FINISH_NOW) as limit, downloader_lane():
            # Only the wait for the lane is cut short: a trash that was
            # sent and then cancelled would be one nobody read back.
            limit.reschedule(None)
            for op_id in op_ids:
                await executor.run(op_id, deadline=deadline)
    except Exception as exc:
        await session.rollback()
        logger.warning("[removal] ops %s go on with the next tick: %r", list(op_ids), exc)


async def _left(session: AsyncSession, owed: Owed) -> Left:
    """What the PURGE of the turn, and those the downloads it gave up ended
    with, still have to trash."""
    async with serialized(session):
        repo = LedgerRepository(session)
        files = refused = moved = 0
        ended = (await session.execute(
            select(LedgerOp.id).join(LedgerStep, LedgerStep.op_id == LedgerOp.id)
            .join(CloudFile, CloudFile.id == LedgerStep.file_ref)
            .where(LedgerOp.kind == OpKind.PURGE, CloudFile.attempt_id.in_(owed.attempts)))).scalars()
        for op_id in sorted({*ended, *([] if owed.op_id is None else [owed.op_id])}):
            op = await repo.get_op(op_id)
            steps = [StepState(step.state) for step in await repo.steps(op_id)]
            moved += steps.count(StepState.SKIPPED)
            waiting = sum(state not in (StepState.VERIFIED, StepState.SKIPPED) for state in steps)
            if OpState(op.state) is OpState.NEEDS_OWNER:
                refused += waiting
            else:
                files += waiting
        downloads = await session.scalar(
            select(func.count()).select_from(DownloadAttempt).where(
                DownloadAttempt.id.in_(owed.attempts), DownloadAttempt.state.in_(LIVE_ATTEMPT_STATES)))
        await session.commit()
    return Left(files=files, downloads=downloads or 0, refused=refused, moved=moved)


async def finish_downloader_removals(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    hashes: Optional[Collection[str]] = None,
    *,
    timeout: float = DOWNLOADER_TIMEOUT,
) -> dict[str, Fate]:
    """Delete the torrents qBittorrent still has to (of ``hashes`` only, when
    given) with their files, and say what each came to. While one is
    ``UNCONFIRMED`` nothing may look up or submit it. The row of a torrent
    qBittorrent does not hold stays until no add can bring it any more, or
    until it came for a row that wants it again.
    Without ``hashes`` the files that stayed earlier are looked at again
    too."""
    if ledger_enabled(settings):
        return {}
    deadline = time.monotonic() + timeout
    asked = None if hashes is None else _normalized(hashes)
    repo = DownloaderRemovalRepository(session)
    try:
        async with asyncio.timeout(timeout) as limit, downloader_lane():
            limit.reschedule(None)
            async with serialized(session):
                owed = await repo.owed(asked)
                stayed = await repo.left() if asked is None else []
                if asked is None:
                    await DownloaderAddRepository(session).forget(utc_now())
                await session.commit()
            qb = path_downloader(downloader)
            fates: dict[str, Fate] = {}

            async def delete(rows: Sequence[Removal]) -> None:
                fates.update(await _delete_owed(session, qb, rows, deadline))

            for row in await _reachable(session, qb, owed, delete, deadline):
                fates[row.info_hash] = Fate(Came.UNCONFIRMED, away=True)
            await _reachable(session, qb, stayed, lambda rows: _look_again(session, qb, rows, deadline), deadline)
            return fates
    except Exception as exc:
        await session.rollback()
        logger.warning("[removal] deleting from the downloader goes on with the next tick: %r", exc)
        async with serialized(session):
            still = await repo.owed(asked)
            await session.commit()
        return {row.info_hash: Fate(Came.UNCONFIRMED) for row in still}


def _asking(session: AsyncSession, deadline: float):
    return outside_queue(session, timeout=max(0.0, deadline - time.monotonic()))


async def _reachable(
    session: AsyncSession, downloader: PathDownloaderProtocol, rows: Sequence[Removal],
    run: Callable[[Sequence[Removal]], Awaitable[None]], deadline: float,
) -> list[Removal]:
    """``run`` for ``rows`` in one go; when a disk of one of them is away, for
    those of each place alone, so that one keeps back nothing of another. The
    place is what was read, never the folders a row names: the one qBittorrent
    has the torrent in, and those of the files it had. Returns the rows that
    wait for their disk."""
    if not rows:
        return []
    try:
        await run(rows)
        return []
    except LibraryAway as e:
        await session.rollback()
        logger.warning("[removal] %s; what waits there goes on once it is seen", e)
    async with _asking(session, deadline):
        folder_of = {torrent.hash.lower(): torrent.save_path for torrent in await downloader.torrents_info([])}
    by_place: dict[tuple[Optional[str], frozenset[str]], list[Removal]] = defaultdict(list)
    for row in rows:
        by_place[folder_of.get(row.info_hash), frozenset(map(posixpath.dirname, row.files or ()))].append(row)
    if len(by_place) == 1:
        return list(rows)
    waiting: list[Removal] = []
    for part in by_place.values():
        try:
            await run(part)
        except LibraryAway:
            await session.rollback()
            waiting += part
    return waiting


async def _delete_owed(
    session: AsyncSession, downloader: PathDownloaderProtocol, owed: Sequence[Removal], deadline: float,
) -> dict[str, Fate]:
    """One pass over the rows, in the lane: look, write down which files go,
    delete, look again, and end the rows that are done."""
    repo, adds = DownloaderRemovalRepository(session), DownloaderAddRepository(session)
    # Taken before the downloader is asked: a torrent that comes while it
    # answers is still owed.
    asked_at = utc_now()
    rows = {row.info_hash: row for row in owed}
    async with _asking(session, deadline):
        held = await downloader.held(list(rows), {h: row.folders for h, row in rows.items()})
    # The files of one on its way to another folder are between the two.
    moving = {h for h, torrent in held.items() if torrent.moving}
    ours = [h for h in rows if h in held and h not in moving and held[h].ours]
    rows |= {h: rows[h].with_files(held[h].paths) for h in ours}
    async with serialized(session):
        await repo.save([rows[h] for h in ours])
        await adds.over([h for h, torrent in held.items() if torrent.ours])
        coming = await adds.coming(list(rows), asked_at)
        await session.commit()
    earlier = {path for h, row in rows.items() if h not in ours for path in row.files or ()}
    async with _asking(session, deadline):
        done = await downloader.torrents_delete(
            {h: rows[h].files or () for h in ours}, {h: rows[h].folders for h in ours}) if ours else Deleted()
        there = set(done.there)
        if earlier:
            # An earlier delete whose answer was lost took their torrents.
            there |= await downloader.files_left(earlier, going=True) or set()

    def fate(row: Removal) -> Fate:
        h, files = row.info_hash, set(row.files or ())
        if h in done.held or h in moving:
            return Fate(Came.UNCONFIRMED)
        owners = h in held and h not in ours
        if h in coming and not owners:
            return Fate(Came.ARRIVING)
        if there & files:
            return Fate(Came.STAYED, tuple(sorted(there & files)))
        if owners:
            return Fate(Came.OWNERS)
        return Fate(Came.SHARED if h in ours and files & done.shared else Came.GONE)

    fates = {h: fate(row) for h, row in rows.items()}
    async with serialized(session):
        await repo.save([replace(rows[h], files=found.files, left_at=asked_at)
                         for h, found in fates.items() if found.came is Came.STAYED])
        await repo.close([h for h, found in fates.items() if found.came in (Came.GONE, Came.OWNERS, Came.SHARED)])
        await session.commit()
    for h, found in fates.items():
        if found.came is not Came.GONE:
            logger.info("[removal] %s (%s): %s %s", rows[h].name, h[:12], found.came.value, list(found.files))
    return fates


# Files that stayed


async def _look_again(
    session: AsyncSession, downloader: PathDownloaderProtocol, stayed: Sequence[Removal], deadline: float
) -> None:
    """Drop the files that stayed and are gone by now, or are another
    torrent's."""
    async with _asking(session, deadline):
        there = await downloader.files_left({path for row in stayed for path in row.files or ()}, going=False)
    if there is None:
        return
    now = {row.info_hash: tuple(path for path in row.files or () if path in there) for row in stayed}
    repo = DownloaderRemovalRepository(session)
    async with serialized(session):
        listed = {row.info_hash for row in await repo.left()}
        await repo.save([replace(row, files=now[row.info_hash]) for row in stayed
                         if now[row.info_hash] and row.info_hash in listed])
        await repo.close([h for h, files in now.items() if not files])
        await session.commit()


async def left_files(session: AsyncSession) -> list[dict[str, object]]:
    """The torrents qBittorrent let go whose files stayed on the disk, for
    the version center."""
    return [
        {"info_hash": row.info_hash, "name": row.name, "files": list(row.files or ()),
         "left_at": row.left_at.isoformat() if row.left_at else None}
        for row in await DownloaderRemovalRepository(session).left()
    ]


async def dismiss_left_files(session: AsyncSession, info_hash: str) -> ResponseModel:
    """The owner needs no more word of these files. Nothing is deleted."""
    async with serialized(session):
        ended = await DownloaderRemovalRepository(session).dismiss(info_hash.lower())
        await session.commit()
    if not ended:
        return ResponseModel(
            status=False, status_code=404, error_type="not_found",
            msg_en="These files are not listed any more.", msg_zh="这些文件已不在列表中。")
    return ResponseModel(
        status=True, status_code=200,
        msg_en="Taken off the list. The files were not touched.", msg_zh="已从列表移除，文件没有改动。")
