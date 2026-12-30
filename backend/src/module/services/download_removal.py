"""Removing downloads with their files: decided in one turn, done after it.

Every path that takes downloads away with their files (a card or a feed
deleted, a rule disabled with its files, a card buried, a feed's cards
re-created, a submit rolled back) goes through here:

1. **Decide.** The queue turn (``removing``) that takes the rows away or
   turns the cards off also writes what has to go outside
   (``decide_removal``) and commits both. ``refuse_held`` comes first: a card
   whose files a RELOCATE or another unfinished ledger op still moves is not
   taken away (409), files kept or not.
2. **Do.** ``finish_removal`` runs what the turn wrote, for ``FINISH_NOW``
   at most, and says what is left (``Left``); the answer the owner reads is
   the turn's, with that added. A tick does the rest, whatever stopped it.

With PikPak what has to go is one PURGE op of the ledger files of these
torrents (``LedgerOps.purge_in_turn``: by torrent and file ID, never by hash,
name or folder; a file the ledger does not hold stays). A download still
running is taken off its torrent (``unwanted``): it goes on until its task
stopped writing, and the turn that ends it opens the PURGE of what it
recorded (``services/inbox.py``). One surely never sent is ``abandoned`` at
once. The ledger tick runs both.

With qBittorrent it is one ``downloader_removal`` row per hash no other card
has. ``finish_downloader_removals`` deletes the torrent and its files and
drops the row once the downloader reads both gone; the rename tick runs it,
and so does every path that looks up or submits the same hash again, first.

A disable with files queues the torrents whose files go to be downloaded
again, for the day the card is enabled (``_wanted_back``).

"Keep the current one" in the version center puts one release of an episode
away the same way (``remove_put_away``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert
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
    OpState,
    StepState,
)
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import DownloadAttempt
from module.domain.models.owed import DownloaderRemoval
from module.domain.models.torrent import RenameStatus, Torrent, normalize_hash
from module.domain.value_objects import ResponseModel
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.ledger import LedgerRepository
from module.repositories.torrent import TorrentRepository
from module.services.attempt_note import surely_unsent, withdrawn_note
from module.services.downloader.factory import path_downloader
from module.services.downloader.interface import (
    DownloaderProtocol,
    PathDownloaderProtocol,
)
from module.services.ledger_ops import LedgerOps, purgeable_files
from module.services.ledger_runtime import ledger_drive, ledger_enabled
from module.services.relocate import relocating_cards_of, relocating_refusal

logger = logging.getLogger(__name__)

FINISH_NOW = 30.0
"""Seconds a request goes on removing after its turn; a tick does the rest."""
FETCH_GRACE = timedelta(minutes=5)
"""How long after a torrent was sent qBittorrent may still be fetching its
URL (up to 5.1 it answers before the fetch): until then a torrent it does not
hold may still come."""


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
    """Inside a queue turn: the 409 while an unfinished RELOCATE moves the
    show of one of the cards, or another unfinished ledger op holds a file or
    an episode of them. ``torrent_ids``: the torrents that go, when they are
    not just the cards'."""
    if moving := await relocating_cards_of(session, list(card_ids)):
        return relocating_refusal(moving)
    if not ledger_enabled(settings):
        return None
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


NOTHING = Owed()


def removing(session: AsyncSession, card_ids: Iterable[int], files: bool = True):
    """The turn that takes ``card_ids`` away (with their ``files``). With
    qBittorrent a change that takes files also holds the downloader lane: a
    submit, a move or a swap in flight records what it did before the turn
    reads which torrents the cards have. A PikPak call in flight is seen in
    the ledger instead (a live attempt, an unfinished op), so that turn never
    waits for the cloud."""
    return changing(session, cards=card_ids, downloader=files and not ledger_enabled(settings))


async def _torrents_of(session: AsyncSession, card_ids: Collection[int]) -> list[Torrent]:
    return list((await session.execute(
        select(Torrent).where(Torrent.bangumi_id.in_(list(card_ids))).order_by(Torrent.id))).scalars())


async def remove_cards_downloads(
    session: AsyncSession, card_ids: Collection[int], *, queue_again: bool = False
) -> Owed:
    """``decide_removal`` of every torrent of these cards."""
    return await decide_removal(session, await _torrents_of(session, card_ids), card_ids, queue_again=queue_again)


async def decide_removal(
    session: AsyncSession, torrents: Sequence[Torrent], card_ids: Collection[int], *, queue_again: bool = False
) -> Owed:
    """Inside the turn that takes these rows away or turns their cards off,
    before it does: write what has to go outside; the caller commits and runs
    it with ``finish_removal``. ``card_ids``: the cards that go; a torrent
    another card has too stays with that card. ``queue_again``: the rows stay
    and wait to be downloaded again."""
    shown = [t for t in torrents if not TorrentRepository.is_excluded(t)]
    if ledger_enabled(settings):
        owed, taken = await _decide_ledger(session, [t.id for t in torrents], [t.id for t in shown])
    else:
        owed, taken = await _decide_downloader(session, shown, card_ids)
    if queue_again:
        await TorrentRepository(session).queue_again(await _wanted_back(session, taken))
    return owed


async def _decide_ledger(
    session: AsyncSession, torrent_ids: Sequence[int], shown: Sequence[int]
) -> tuple[Owed, set[int]]:
    """``shown``: those the owner sees; the kept files of a deselected one
    stay, only a download of it that still runs is given up."""
    repo = LedgerRepository(session)
    running: list[int] = []
    taken: set[Optional[int]] = set()
    for attempt in await repo.live_attempts(torrent_ids):
        taken.add(attempt.torrent_id)
        if surely_unsent(attempt):
            await repo.advance_attempt(
                attempt.id, AttemptState.SUBMITTING, AttemptState.ABANDONED, problem=None,
                problem_detail=withdrawn_note("its card went or was disabled with its files").text(),
                next_check_at=None)
        else:
            await repo.unwant(attempt.id)
            running.append(attempt.id)
    ops = _ledger_ops(session)
    files = await purgeable_files(session, ops.drive.account_key, shown)
    taken |= set((await session.execute(
        select(DownloadAttempt.torrent_id).where(DownloadAttempt.id.in_({f.attempt_id for f in files})))).scalars())
    taken |= set((await session.execute(
        select(SlotMember.torrent_id).where(SlotMember.file_ref.in_({f.id for f in files})))).scalars())
    op_id = await ops.purge_in_turn(files)
    return Owed(op_id=op_id, attempts=tuple(running)), {t for t in shown if t in taken}


def _ledger_ops(session: AsyncSession) -> LedgerOps:
    return LedgerOps(session, ledger_drive(settings), library_path=settings.downloader.path,
                     inbox=settings.downloader.inbox_path)


async def _decide_downloader(
    session: AsyncSession, torrents: Sequence[Torrent], card_ids: Collection[int], *, arrived: bool = False
) -> tuple[Owed, set[int]]:
    """``arrived``: none of them is still being fetched."""
    hashes = {t.id: t.hash for t in torrents if t.hash}
    shared = await TorrentRepository(session).get_hashes_owned_elsewhere(list(hashes.values()), set(card_ids))
    mine = [t for t in torrents if t.id in hashes and hashes[t.id] not in shared]
    # A row's last change is never before its torrent was sent.
    sent: dict[str, datetime] = {}
    for t in mine:
        changed_at = _now() - FETCH_GRACE if arrived else t.updated_at.replace(tzinfo=None)
        sent[hashes[t.id]] = max(changed_at, sent.get(hashes[t.id], changed_at))
    await _owe(session, sent)
    return Owed(hashes=tuple(sent)), {t.id for t in mine if t.downloaded}


async def _owe(session: AsyncSession, sent: dict[str, datetime]) -> None:
    """Inside a turn: qBittorrent has to delete these hashes, each sent at
    the time given or before."""
    if not sent:
        return
    row = insert(DownloaderRemoval).values(
        [{"info_hash": info_hash, "created_at": at} for info_hash, at in sent.items()])
    await session.execute(row.on_conflict_do_update(
        index_elements=["info_hash"],
        set_={"created_at": func.max(DownloaderRemoval.created_at, row.excluded.created_at)}))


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


async def remove_submitted(session: AsyncSession, hashes: Sequence[str], card_ids: Collection[int]) -> Owed:
    """Inside a turn, with qBittorrent: what was sent of these hashes for
    ``card_ids`` is taken back. A hash another card has too stays; the cards'
    own rows of the others wait for the downloader again."""
    repo = TorrentRepository(session)
    shared = await repo.get_hashes_owned_elsewhere(list(hashes), set(card_ids))
    mine = [h for h in _normalized(hashes) if h not in shared]
    await _owe(session, dict.fromkeys(mine, _now()))
    await repo.queue_again((await session.execute(
        select(Torrent.id).where(Torrent.hash.in_(mine), Torrent.bangumi_id.in_(list(card_ids)),
                                 Torrent.downloaded.is_(True)))).scalars().all())
    return Owed(hashes=tuple(mine))


async def remove_to_download_again(session: AsyncSession, torrent: Torrent) -> None:
    """Inside a turn, with qBittorrent: the owner downloads this torrent
    again. Its old task and files go before ``submit`` sends it, and a
    version of it that was put away can be picked again."""
    if torrent.hash:
        await _owe(session, {torrent.hash: _now()})
    await TorrentRepository(session).queue_again([torrent.id])
    versions = EpisodeVersionRepository(session)
    for member in (await session.execute(
            select(SlotMember).where(SlotMember.torrent_id == torrent.id))).scalars().all():
        if member.file_gone:
            await versions.set_file_state(member.id, MemberFileState.PENDING)


async def remove_put_away(session: AsyncSession, member: SlotMember, torrent: Torrent, *, held: bool) -> Owed:
    """Inside a turn that holds the downloader lane, with qBittorrent: the
    owner keeps the file in use over ``member``, whose ``torrent`` goes with
    its files; no settle and no swap takes it up any more. ``NOTHING``, and
    nothing written, when another card has the torrent too. ``held``:
    qBittorrent was seen holding it in this lane, so no fetch can still bring
    it."""
    owed, _ = await _decide_downloader(session, [torrent], [torrent.bangumi_id], arrived=held)
    if owed == NOTHING:
        return owed
    await EpisodeVersionRepository(session).set_file_state(member.id, MemberFileState.TRASHED)
    torrent.rename_status = RenameStatus.DONE
    torrent.rename_conflict_target = torrent.rename_error = None
    await session.flush()
    return owed


def _normalized(hashes: Iterable[str]) -> list[str]:
    return [h for h in dict.fromkeys(map(normalize_hash, hashes)) if h is not None]


def _now() -> datetime:
    """UTC, naive as SQLite gives it back."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Do


@dataclass(frozen=True)
class Left:
    """What of a removal is still to be done outside."""

    files: int = 0
    downloads: int = 0
    torrents: int = 0
    refused: int = 0

    def __add__(self, other: "Left") -> "Left":
        return Left(self.files + other.files, self.downloads + other.downloads,
                    self.torrents + other.torrents, self.refused + other.refused)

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
            (self.downloads,
             "1 download is still running; its files go once it ends.",
             "{n} downloads are still running; their files go once they end.",
             "还有 {n} 个下载仍在进行，结束后会删除它们的文件。"),
            (self.refused,
             "1 file could not be removed; decide about it under Needs you.",
             "{n} files could not be removed; decide about them under Needs you.",
             "有 {n} 个文件没能删除，请到「需要处理」决定怎么办。"),
        ]
        return (" ".join(one if n == 1 else many.format(n=n) for n, one, many, _ in said if n),
                "".join(zh.format(n=n) for n, _, _, zh in said if n))


async def finish_removal(session: AsyncSession, downloader: DownloaderProtocol, owed: Owed) -> Left:
    """Run what a committed turn decided, after that turn and for
    ``FINISH_NOW`` at most, and say what is left of it. What fails here is
    logged and left to a tick: the decision stands."""
    if owed == NOTHING:
        return Left()
    if owed.hashes:
        done = await finish_downloader_removals(session, downloader, owed.hashes, timeout=FINISH_NOW)
        return Left(torrents=0 if done else await _still_owed(session, owed.hashes))
    if owed.op_id is not None:
        deadline = time.monotonic() + FINISH_NOW
        try:
            async with asyncio.timeout(FINISH_NOW) as limit, downloader_lane():
                # Only the wait for the lane is cut short: a trash that was
                # sent and then cancelled would be one nobody read back.
                limit.reschedule(None)
                await _ledger_ops(session).executor.run(owed.op_id, deadline=deadline)
        except Exception as exc:
            await session.rollback()
            logger.warning("[removal] op %s goes on with the next tick: %r", owed.op_id, exc)
    return await _left(session, owed)


async def _left(session: AsyncSession, owed: Owed) -> Left:
    async with serialized(session):
        repo = LedgerRepository(session)
        files = refused = 0
        op = None if owed.op_id is None else await repo.get_op(owed.op_id)
        if op is not None:
            waiting = sum(StepState(s.state) not in (StepState.VERIFIED, StepState.SKIPPED)
                          for s in await repo.steps(op.id))
            if OpState(op.state) is OpState.NEEDS_OWNER:
                refused = waiting
            else:
                files = waiting
        downloads = await session.scalar(
            select(func.count()).select_from(DownloadAttempt).where(
                DownloadAttempt.id.in_(owed.attempts), DownloadAttempt.state.in_(LIVE_ATTEMPT_STATES)))
        await session.commit()
    return Left(files=files, downloads=downloads or 0, refused=refused)


async def _still_owed(session: AsyncSession, hashes: Sequence[str]) -> int:
    async with serialized(session):
        count = len(await still_owed(session, hashes))
        await session.commit()
    return count


async def still_owed(session: AsyncSession, hashes: Collection[str]) -> set[str]:
    """Those of ``hashes`` qBittorrent still has to delete."""
    return set((await session.execute(
        select(DownloaderRemoval.info_hash).where(DownloaderRemoval.info_hash.in_(hashes)))).scalars())


async def finish_downloader_removals(
    session: AsyncSession,
    downloader: DownloaderProtocol,
    hashes: Optional[Collection[str]] = None,
    *,
    submitting: bool = False,
    timeout: float = DOWNLOADER_TIMEOUT,
) -> bool:
    """Delete the torrents qBittorrent still has to (of ``hashes`` only, when
    given) with their files, and drop the rows of those it reads gone. False
    while one of them could not be deleted: nothing may look up or submit
    those hashes then. ``submitting``: these hashes are about to be sent
    again, so a fetch that brings one late brings what is wanted; otherwise
    the row of a torrent qBittorrent does not hold stays until a fetch can no
    longer bring it (``FETCH_GRACE``)."""
    if ledger_enabled(settings):
        return True
    rows = select(DownloaderRemoval)
    if hashes is not None:
        rows = rows.where(DownloaderRemoval.info_hash.in_(_normalized(hashes)))
    try:
        async with asyncio.timeout(timeout) as limit, downloader_lane():
            limit.reschedule(None)
            async with serialized(session):
                owed = {row.info_hash: row.created_at for row in (await session.execute(rows)).scalars()}
                await session.commit()
            if not owed:
                return True
            # Taken before the downloader is asked: a torrent that comes while
            # it answers is still owed.
            fetched_by = _now() - FETCH_GRACE
            held = await _delete_with_files(session, path_downloader(downloader), list(owed), timeout)
            if held is None:
                return False
            done = [h for h, sent_at in owed.items() if submitting or h in held or sent_at <= fetched_by]
            async with serialized(session):
                await session.execute(delete(DownloaderRemoval).where(DownloaderRemoval.info_hash.in_(done)))
                await session.commit()
            return True
    except Exception as exc:
        await session.rollback()
        logger.warning("[removal] deleting from the downloader goes on with the next tick: %r", exc)
        return False


async def _delete_with_files(
    session: AsyncSession, downloader: PathDownloaderProtocol, hashes: list[str], timeout: float
) -> Optional[set[str]]:
    """Those of ``hashes`` the downloader held, once it reads all of them
    gone with their files; None while it does not."""
    try:
        async with outside_queue(session, timeout=timeout):
            held = {h.lower() for h in await downloader.held_hashes(hashes)}
            gone = await downloader.torrents_delete(hashes, delete_files=True)
    except Exception as exc:
        logger.warning("[removal] deleting %d torrents was not confirmed: %r", len(hashes), exc)
        return None
    if not gone:
        logger.warning("[removal] some of %d torrents or their files are still there", len(hashes))
        return None
    return held
