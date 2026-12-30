"""The owner's answers to a pack (``services/pack_view.py``), each pack on its
own; ``api/v1/ledger.py`` sends them as ``/answers`` items of kind ``pack``.

An answer that trashes names the files its confirmation counted (``files``:
the ``id`` of ``Pack.inbox`` entries; None leaves every file where it is).
Only those go (``Pack.trashes``, which leaves out a held one), each by its own
cloud ID, never a download's folder: a folder may hold what no listing showed.
An empty folder may stay behind.

* ``pack_drop`` (keep what plays, not this pack) and ``pack_redownload`` (give
  it up and queue it again) are each decided in one turn, before anything goes:

  1. The folders of its unfinished downloads are read (``survey``), out of the
     queue. A task read as running refuses a drop (``still_downloading``). A
     drop that trashes waits, with nothing changed, while the task list leaves
     the task out (``task_unlisted``) or a counted file cannot be told
     (``file_unlisted``). An answer that trashes nothing waits for no read.
  2. One turn takes in what the reads showed (``take_in``: a file proven the
     download's own is recorded), reads the pack again, gives its downloads up
     (abandoned) and, for a drop, opens the REJECT of every release that waits
     under an episode, one PURGE of the other counted files, and excludes the
     torrent, so it is never fetched again and its card episode count drops
     it. A release that stays is set aside. An op that still moves a file of
     the pack refuses the whole answer (``op_in_flight``).
  3. The ops run, for ``FINISH_NOW`` at most, and on every tick after that.

  The answer says what the turn decided: how many files are in the trash, how
  many are on their way (``leaving``) and how many PikPak refused
  (``stopped``, ``trash_stopped``). A counted file that stays where it is is
  named (``not_trashed``), and so is what else the folder holds
  (``files_left``). Whatever stays is an inbox leftover
  (``services/inbox_leftovers.py``) once no episode shows it.

* ``pack_replace``: each picked episode's version is replaced by the pack's, its
  old file bound first where the ledger never confirmed it; each episode on
  its own, so one that fails changes nothing for the others. Of the episodes
  not picked, one an earlier download of the pack plays included, only the
  newest download's files the owner has not kept (``PackFile.spare``) may be
  trashed; their other videos are set aside. That too is one turn.

A second press finds the pack dropped or queued and says so. Every answer
names the pack's newest attempt as the page showed it; a newer one answers
``conflict`` ``changed``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.ledger_states import AttemptState, OpKind, Placement, Seen
from module.domain.models.bangumi import Bangumi
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerRepository, LedgerWriteLost
from module.services.bangumi_download import queue_for_owner
from module.services.download_removal import finish_ops
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox_leftovers import Outcome, outcome
from module.services.inbox_survey import Survey, Unsure, survey, take_in
from module.services.ledger_center import AttemptActions
from module.services.ledger_ops import Decision, LedgerOps, Result
from module.services.legacy_binding import LegacyBinding
from module.services.pack_view import (
    Pack,
    PackAction,
    PackEpisode,
    PackFile,
    packs,
    seen_files,
)

logger = logging.getLogger(__name__)

LOOK_FOR = 10.0
"""Seconds an answer that trashes nothing reads what its downloads left."""
_FINE = (Result.DONE, Result.KEPT)
_IN_USE = (Placement.OFFICIAL, Placement.SHELF, Placement.PREPARED, Placement.RECOVERY)
_TAKES_AWAY = (OpKind.REJECT, OpKind.PURGE)


@dataclass(frozen=True)
class Bind:
    """The old file the confirm dialog listed for an episode's unbound video."""

    member_id: int
    file_id: str
    fingerprint: str


@dataclass(frozen=True)
class EpisodePick:
    slot_id: int
    member_id: int
    shown_slot_version: int
    bind: Optional[Bind] = None


@dataclass(frozen=True)
class PackItem:
    torrent_id: int
    attempt_id: int
    action: PackAction
    files: Optional[frozenset[str]] = None
    """The ``PackFile.id`` of each file the confirmation counted for the
    trash (empty: it counted none); None: the owner keeps them all."""
    episodes: tuple[EpisodePick, ...] = ()


def _reply(item: PackItem, result: Result, code: Optional[str] = None, detail: str = "",
           episodes: Sequence[Decision] = (), told: Optional[Outcome] = None) -> Decision:
    """A pack's answer: each episode's own decision is a followup."""
    told = told or Outcome()
    return Decision(item.action.value, result, code=code, detail=detail,
                    followups=[d.json() for d in episodes], trashed=told.trashed, leaving=told.leaving,
                    stopped=told.stopped)


class _Refused(Exception):
    def __init__(self, result: Result, code: str, detail: str = ""):
        super().__init__(code)
        self.result, self.code, self.detail = result, code, detail


class PackActions:
    def __init__(self, session: AsyncSession, ops: LedgerOps, attempts: AttemptActions, binding: LegacyBinding):
        self.session = session
        self.ops = ops
        self.attempts = attempts
        self.binding = binding
        self.drive = ops.drive
        self.repo = LedgerRepository(session)

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        async with serialized(self.session):
            try:
                yield
            except BaseException:
                await self.session.rollback()
                raise
            await self.session.commit()

    async def run(self, item: PackItem) -> Decision:
        """One pack's answer; a drive error answers ``waiting``."""
        try:
            async with downloader_lane():
                return await self._answer(item)
        except _Refused as e:
            return _reply(item, e.result, e.code, e.detail)
        except Unsure as e:
            return _reply(item, Result.WAITING, e.code, e.detail)
        except DriveError as e:
            logger.warning("[pack] %s of torrent %s waits on the drive: %s", item.action.value, item.torrent_id, e)
            return _reply(item, Result.WAITING, "drive_error", str(e))

    async def _answer(self, item: PackItem) -> Decision:
        async with self._turn():
            pack = await self._pack(item)
        if item.action is PackAction.DROP:
            return await self._drop(item, pack)
        if item.action is PackAction.REPLACE:
            return await self._replace(item, pack)
        return await self._redownload(item, pack)

    async def _find(self, item: PackItem) -> Optional[Pack]:
        """Inside a turn: the pack as it is now."""
        return next((p for p in await packs(self.session) if p.torrent.id == item.torrent_id
                     and p.attempt.account_key == self.drive.account_key), None)

    async def _pack(self, item: PackItem) -> Pack:
        """Inside a turn: the pack as it is now, the one the page showed."""
        found = await self._find(item)
        if found is None:
            raise _Refused(Result.CONFLICT, "changed", "there is no such pack to decide any more")
        if found.attempt.id != item.attempt_id:
            raise _Refused(Result.CONFLICT, "changed", f"attempt {found.attempt.id} started since the page read it")
        return found

    # What its downloads left in the inbox

    async def _surveys(self, pack: Pack, counted: Optional[Collection[str]]) -> list[Survey]:
        """Out of the queue: what the folder of each unfinished download holds
        (``counted``: ``survey``)."""
        deadline = None if counted is not None else time.monotonic() + LOOK_FOR
        found = []
        for attempt in self._mine(pack):
            if AttemptState(attempt.state) is AttemptState.COMPLETE:
                continue
            async with self._turn():
                rows = list((await self.session.execute(
                    select(CloudFile).where(CloudFile.attempt_id == attempt.id)
                    .execution_options(populate_existing=True))).scalars())
            found.append(await survey(self.attempts.inbox, attempt, seen_files(attempt, rows),
                                      {r.file_id for r in rows}, counted=counted, deadline=deadline))
        return found

    def _mine(self, pack: Pack) -> list[DownloadAttempt]:
        return [a for a in pack.attempts if a.account_key == self.drive.account_key]

    async def _taken_in(self, item: PackItem, pack: Pack, surveys: Sequence[Survey]) -> Pack:
        """Inside the turn that decides: the pack as the reads just showed it."""
        for found in surveys:
            await take_in(self.session, found, pack.manifest)
        return await self._pack(item)

    async def _abandon(self, pack: Pack) -> None:
        """Inside a turn: every unfinished download of the pack is given up."""
        for attempt in self._mine(pack):
            current = await self.session.get(DownloadAttempt, attempt.id, populate_existing=True)
            if AttemptState(current.state) in (AttemptState.COMPLETE, AttemptState.ABANDONED, AttemptState.LEGACY):
                continue
            decision = await self.attempts.abandon_in_turn(attempt.id)
            if decision.result is not Result.DONE:
                raise _Refused(decision.result, decision.code or "changed", decision.detail)

    # Drop

    async def _drop(self, item: PackItem, pack: Pack) -> Decision:
        counted = item.files or frozenset()
        if pack.status == "unwanted":
            # Dropped before, in another tab: what that drop kept stays.
            async with self._turn():
                told = await self._outcome(counted, {f.id: f.path for f in pack.inbox})
            return _reply(item, *_result(told), _named(told), told=told)
        if PackAction.DROP not in pack.answers:
            raise _Refused(Result.REFUSED, "still_downloading")
        for attempt in self._mine(pack):
            live = AttemptState(attempt.state) in (AttemptState.DOWNLOADING, AttemptState.INVENTORYING)
            if pack.status != "waiting" and live and await self._runs(attempt, item):
                raise _Refused(Result.REFUSED, "still_downloading")
        surveys = await self._surveys(pack, None if item.files is None else counted)
        async with self._turn():
            pack = await self._taken_in(item, pack, surveys)
            if PackAction.DROP not in pack.answers:
                raise _Refused(Result.CONFLICT, "changed", f"the pack is {pack.status} now")
            await self._none_moving(pack)
            chosen = counted | _by_path(surveys, counted)
            untouchable = {s.attempt_id for s in surveys if s.untouchable}
            files = [f for f in pack.trashes(chosen) if f.attempt_id not in untouchable]
            await self._abandon(pack)
            decisions = await self._put_away(_by_slot(pack), files)
            if refused := next((d for d in decisions if d.op_id is None and d.result not in _FINE), None):
                raise _Refused(Result.CONFLICT, refused.code or "changed", refused.detail)
            op_ids = [d.op_id for d in decisions if d.op_id is not None]
            if (purge_id := await self._purge(files)) is not None:
                op_ids.append(purge_id)
            await self._exclude_unused(pack)
        logger.info("[pack] drop of torrent %s decided: ops %s", item.torrent_id, op_ids)
        await finish_ops(self.session, self.ops.executor, op_ids)
        async with self._turn():
            told = await self._outcome(chosen, {f.id: f.path for f in pack.inbox})
        # Trashed by the owner before the ledger ever held them.
        told.trashed += sum(read.seen is Seen.TRASHED and f.file_id in told.unknown
                            for s in surveys for f, read in s.left)
        left = [] if item.files is None else _left(surveys, {f.file_id for f in files})
        result, code = _result(told)
        if left and not told.stopped:
            result, code = Result.NEEDS_OWNER, "files_left"
        return _reply(item, result, code, "; ".join(filter(None, [*left, _named(told)])), told=told)

    async def _runs(self, attempt: DownloadAttempt, item: PackItem) -> bool:
        """Whether the task list shows the attempt's task still running. A
        list that cannot be read stops only a drop that trashes: one that
        keeps every file writes nothing to the cloud."""
        try:
            return bool(await self.attempts.inbox.task_writes(attempt.id))
        except DriveError as e:
            if item.files is not None:
                raise
            logger.info("[pack] drop of torrent %s keeps its files; its task is not read: %s", item.torrent_id, e)
            return False

    async def _none_moving(self, pack: Pack) -> None:
        """Inside a turn: refuse while an unfinished op moves a file of the
        pack or changes an episode it has a version of. One that takes a file
        away was decided before and is no reason to wait."""
        ops = [await self.repo.get_op(i) for i in await self.repo.ops_holding(
            self.drive.account_key, [], [pack.torrent.id])]
        moving = [op.id for op in ops if OpKind(op.kind) not in _TAKES_AWAY]
        if moving:
            raise _Refused(Result.CONFLICT, "op_in_flight", f"ops {moving} hold files or episodes of the pack")

    async def _put_away(self, episodes: Mapping[int, PackEpisode], files: Sequence[PackFile]) -> list[Decision]:
        """Inside a turn: of the waiting and kept videos of these episodes,
        the ones among ``files`` get their REJECT (to the trash with the
        subtitles in ``files``, taken back from the shelf tab), the others
        are set aside."""
        rejected, ids = {f.member_id for f in files if f.member_id}, {f.file_id for f in files}
        decisions = []
        for slot_id, episode in episodes.items():
            if episode.member_id is None:
                continue
            for member_id in (episode.member_id, *episode.others):
                decisions.append(await self.ops.reject_in_turn(slot_id, member_id, only=ids)
                                 if member_id in rejected else await self.ops.keep_in_turn(slot_id, member_id))
        return decisions

    async def _purge(self, files: Sequence[PackFile]) -> Optional[int]:
        """Inside a turn: one PURGE of those of ``files`` no REJECT took."""
        rows: list[CloudFile] = []
        for chunk in in_chunks({f.file_id for f in files}):
            rows += (await self.session.execute(
                select(CloudFile).where(
                    CloudFile.account_key == self.drive.account_key, CloudFile.file_id.in_(chunk),
                    CloudFile.placement == Placement.INBOX, CloudFile.op_id.is_(None))
                .order_by(CloudFile.id).execution_options(populate_existing=True))).scalars()
        try:
            return await self.ops.purge_in_turn(rows)
        except LedgerWriteLost as e:
            raise _Refused(Result.CONFLICT, "op_in_flight", str(e)) from e

    async def _outcome(self, counted: Collection[str], inbox: Mapping[str, str]) -> Outcome:
        """Inside a turn: what became of the files the confirmation counted;
        ``inbox``: the path of each file known there, by ``PackFile.id``."""
        told = await outcome(self.session, self.drive.account_key, counted)
        told.stays |= {i: inbox[i] for i in told.unknown if i in inbox}
        return told

    async def _exclude_unused(self, pack: Pack) -> None:
        """Inside a turn: exclude the torrent when none of its files is in the
        library; a used one is kept, and never fetched again anyway."""
        for attempt in pack.attempts:
            if any(Placement(f.placement) in _IN_USE for f in await self.repo.files_of_attempt(attempt.id)):
                return
        torrent = await self.session.get(Torrent, pack.torrent.id, populate_existing=True)
        if torrent is not None:
            torrent.state = TorrentState.EXCLUDED
            torrent.downloaded = True
            torrent.picked = False

    # Replace

    async def _replace(self, item: PackItem, pack: Pack) -> Decision:
        if PackAction.REPLACE not in pack.answers:
            raise _Refused(Result.CONFLICT, "changed", f"the pack is {pack.status} and takes no replace now")
        picks = {p.slot_id: p for p in item.episodes}
        if not picks:
            raise _Refused(Result.REFUSED, "nothing_picked")
        episodes = _by_slot(pack)
        results = [await self._replace_one(e, picks[slot_id]) for slot_id, e in episodes.items() if slot_id in picks]
        async with self._turn():
            now = await self._find(item)
            others: list[Decision] = []
            if now is not None and now.attempt.id == item.attempt_id:
                others = await self._put_away(
                    {slot_id: e for slot_id, e in _by_slot(now).items() if slot_id not in picks},
                    now.trashes(item.files or (), picks))
        await finish_ops(self.session, self.ops.executor, [d.op_id for d in others if d.op_id is not None])
        async with self._turn():
            told = await self._outcome(item.files or (), {})
        results += [d for d in others if d.op_id is None and d.result not in _FINE]
        result, code = _summary(results)
        if result is Result.DONE:
            result, code = _result(told)
        return _reply(item, result, code, _named(told), results, told)

    async def _replace_one(self, episode: PackEpisode, pick: EpisodePick) -> Decision:
        slot_id = pick.slot_id

        def stopped(result: Result, code: Optional[str], detail: str) -> Decision:
            return Decision("replace", result, slot_id, pick.member_id, code=code, detail=detail)

        if pick.member_id not in (episode.member_id, *episode.others):
            return stopped(Result.CONFLICT, "changed", "the pack's video of this episode changed")
        current = episode.current
        try:
            if current is None:
                return await self.ops.place(slot_id, pick.member_id, pick.shown_slot_version)
            shown: Optional[int] = pick.shown_slot_version
            if not current["bound"] and not current["from_pack"]:
                if pick.bind is None:
                    return stopped(Result.REFUSED, "not_bound", episode.bind_skip or "")
                bound = await self.binding.confirm(slot_id, pick.bind.member_id, pick.bind.file_id,
                                                   pick.bind.fingerprint, pick.shown_slot_version)
                if bound.result is not Result.DONE:
                    return stopped(bound.result, bound.code, bound.detail)
                shown = None
            return await self.ops.replace(slot_id, pick.member_id, shown)
        except DriveError as e:
            logger.warning("[pack] replace of slot %s waits on the drive: %s", slot_id, e)
            return stopped(Result.WAITING, "drive_error", str(e))

    # Redownload

    async def _redownload(self, item: PackItem, pack: Pack) -> Decision:
        from module.scheduler.jobs.rss_refresh import wake_inbox_dispatch

        if _queued(pack):
            return _reply(item, Result.DONE, "already_queued")
        if PackAction.REDOWNLOAD not in pack.answers:
            raise _Refused(Result.REFUSED, "not_stopped", f"the pack is {pack.status}")
        surveys = await self._surveys(pack, None)
        async with self._turn():
            pack = await self._taken_in(item, pack, surveys)
            if PackAction.REDOWNLOAD not in pack.answers:
                raise _Refused(Result.CONFLICT, "changed", f"the pack is {pack.status} now")
            await self._abandon(pack)
            torrent = await self.session.get(Torrent, pack.torrent.id, populate_existing=True)
            bangumi = await self.session.get(Bangumi, pack.bangumi.id, populate_existing=True)
            if torrent is None or bangumi is None:
                raise _Refused(Result.CONFLICT, "changed")
            refused = await queue_for_owner(self.session, torrent, bangumi)
            if refused is not None:
                raise _Refused(Result.REFUSED, refused)
        wake_inbox_dispatch([item.torrent_id])
        return _reply(item, Result.DONE)


def _queued(pack: Pack) -> bool:
    """Downloaded again already, and not sent yet."""
    return pack.status == "downloading" and AttemptState(pack.attempt.state) is AttemptState.ABANDONED


def _by_slot(pack: Pack) -> dict[int, PackEpisode]:
    """The pack's episodes by slot ID, read before its first op: an op that
    stops may roll its turn back, which expires every row read so far."""
    return {e.slot.id: e for e in pack.episodes if e.slot is not None}


def _by_path(surveys: Sequence[Survey], counted: Collection[str]) -> set[str]:
    """The cloud ID of each file the confirmation counted by its path alone,
    as a note from before IDs were kept has it."""
    return {file_id for s in surveys for file_id, (path, entry) in s.files.items()
            if PackFile(s.attempt_id, path, entry.size, None).id in counted}


def _left(surveys: Sequence[Survey], going: Collection[Optional[str]]) -> list[str]:
    """Of each download's folder, in words, what stays there and why."""
    said = []
    for s in surveys:
        kept = sorted([path for file_id, (path, _) in s.files.items() if file_id not in going]
                      + [f.path for f in s.unread if f.file_id not in going])
        if s.untouchable:
            said.append(f"a/{s.attempt_id}: {s.untouchable}")
        elif kept:
            said.append(f"a/{s.attempt_id}: kept {', '.join(kept)}: not counted in the confirmation, of an episode "
                        "whose old video is not found, or not proven to be part of the download")
    return said


def _named(told: Outcome) -> str:
    """In words, each counted file that stays; "" when none does."""
    named = ", ".join(sorted(told.stays.values()))
    return f"counted in the confirmation but not trashed: {named}" if named else ""


def _result(told: Outcome) -> tuple[Result, Optional[str]]:
    """The answer of a pack with nothing else to say."""
    if told.stopped:
        return Result.NEEDS_OWNER, "trash_stopped"
    return (Result.NEEDS_OWNER, "not_trashed") if told.stays else (Result.DONE, None)


def _summary(decisions: Sequence[Decision]) -> tuple[Result, Optional[str]]:
    """Done when every episode went through; ``needs_owner`` ``partial`` when
    only some did; else what stopped the first."""
    stopped = [d for d in decisions if d.result not in _FINE]
    if not stopped:
        return Result.DONE, None
    if len(stopped) < len(decisions):
        return Result.NEEDS_OWNER, "partial"
    return stopped[0].result, stopped[0].code
