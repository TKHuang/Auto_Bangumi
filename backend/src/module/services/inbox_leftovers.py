"""What stays in the inbox after its download was given up, and the owner's
answer to it.

An **inbox leftover** is a file the ledger holds in the inbox that nothing else
on the page shows any more: its download attempt is abandoned (its collection
was dropped or downloaded again, or the owner gave the download up), or it is
complete and its card was deleted. ``leftovers`` lists every one of the
account, from the database alone, so each is as it was last seen
(``seen_at``): also after a newer download came, the torrent was excluded or
the card went. A release that still waits under its episode is shown there. The
files in such a download's folder that are not the download's
(``attempt_note.unrecorded_own``) are listed as the owner's (``yours``), and so
is a file whose PURGE or REJECT the owner gave up while it was in the inbox
(``given_up``, ``LedgerExecutor.give_up``), until the folder is gone:
AutoBangumi trashes none of them. A folder the owner renamed or moved out of the
inbox is theirs, and none of its files is listed
(``InventoryNote.folder_is_owners``).

``InboxLeftovers.trash`` puts chosen leftovers of one download in the trash. The
download's folder is read first (``services/inbox_survey.py``), by the same
rules a collection's answers go by; then one turn takes in what that showed and
opens the PURGE of what is there and the download's, by file ID, and the op runs
now and on every tick (``services/download_removal.py``).

``InboxLeftovers.look_over`` is the tick's. An answer that trashes nothing waits
for no read, and a download may write on after it was given up. So each download
given up is looked at, again and again, until one look read its whole folder
after its task stopped, or found the folder gone or the owner's: then nothing it
left behind is on no page.

``outcome`` says, of chosen files, what the ledger decided and how far it got.
Every answer that trashes chosen files is worded from it (``Outcome.told``):
each thing that happened is counted there and the page words every count, so
no fact hides another. One that was not trashed is named, never counted as done.
"""

from __future__ import annotations

import logging
import posixpath
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.episode_versions import episode_slot_key
from module.domain.file_classify import AttemptFile, counted, named_episodes
from module.domain.ledger_states import (
    AttemptState,
    FileKind,
    MemberDisposition,
    OpState,
    Placement,
    Seen,
    StepState,
)
from module.domain.legacy_binding import PurgeScope
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import (
    CloudFile,
    DownloadAttempt,
    LedgerOp,
    LedgerStep,
    ManifestEntry,
    TorrentManifest,
)
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.domain.op_kinds import rules_of
from module.domain.stop_record import detail_says_given_up
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerRepository, LedgerWriteLost
from module.services.attempt_note import (
    InventoryNote,
    inbox_foreign,
    moment,
    name_in_folder,
    unrecorded_own,
    utc,
)
from module.services.download_removal import finish_ops
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import InboxService
from module.services.inbox_survey import Survey, Unsure, survey, take_in
from module.services.ledger_ops import Decision, LedgerOps, Result
from module.services.pack_view import (
    PackFile,
    seen_files,
    torrent_entries,
    torrent_manifest,
)
from module.services.version_center import episode_label

logger = logging.getLogger(__name__)

ACTION = "trash"
LOOKS_PER_TICK = 5
LOOK_AGAIN = timedelta(minutes=10)
"""How long after a look that did not show everything the next one is due."""

_GIVEN_UP = or_(
    DownloadAttempt.state == AttemptState.ABANDONED,
    # Its card was deleted and its files were kept.
    and_(DownloadAttempt.state == AttemptState.COMPLETE, DownloadAttempt.torrent_id.is_(None),
         DownloadAttempt.problem.is_(None)),
)
_SHOWN_WITH_ITS_EPISODE = exists().where(
    and_(SlotMember.file_ref == CloudFile.id, SlotMember.disposition == MemberDisposition.AWAITING_OWNER,
         EpisodeSlot.id == SlotMember.slot_id, Bangumi.series_id == EpisodeSlot.series_id,
         Bangumi.deleted.is_(False)))
_A_LEFTOVER = and_(_GIVEN_UP, CloudFile.placement == Placement.INBOX, CloudFile.op_id.is_(None),
                   ~_SHOWN_WITH_ITS_EPISODE)


async def _by_id(session: AsyncSession, model, ids: Iterable[Optional[int]]) -> dict[int, Any]:
    found = {}
    for chunk in in_chunks({i for i in ids if i is not None}):
        for row in (await session.execute(select(model).where(model.id.in_(chunk)))).scalars():
            found[row.id] = row
    return found


async def _manifests(session: AsyncSession, hashes: Iterable[str]) -> dict[str, Manifest]:
    entries: dict[str, list[ManifestEntry]] = defaultdict(list)
    roots: dict[str, str] = {}
    for chunk in in_chunks(set(hashes)):
        for entry, root_name in await session.execute(
                select(ManifestEntry, TorrentManifest.root_name)
                .join(TorrentManifest, TorrentManifest.info_hash == ManifestEntry.info_hash)
                .where(ManifestEntry.info_hash.in_(chunk))
                .order_by(ManifestEntry.info_hash, ManifestEntry.file_index)):
            entries[entry.info_hash].append(entry)
            roots[entry.info_hash] = root_name
    return {info_hash: torrent_manifest(info_hash, rows, roots[info_hash]) for info_hash, rows in entries.items()}


async def _recorded(session: AsyncSession, attempt_ids: Iterable[int]) -> dict[int, list[CloudFile]]:
    """Every file the ledger ever recorded of each attempt."""
    found: dict[int, list[CloudFile]] = defaultdict(list)
    for chunk in in_chunks(set(attempt_ids)):
        for row in (await session.execute(select(CloudFile).where(CloudFile.attempt_id.in_(chunk)))).scalars():
            found[row.attempt_id].append(row)
    return found


async def leftovers(session: AsyncSession, *, account_key: Optional[str], inbox_path: Optional[str],
                    held: Collection[str] = frozenset()) -> list[dict[str, Any]]:
    """Every inbox leftover of the account (None: of every account), the
    newest download first. ``held``: the cloud IDs of the files that may be
    the only copy of their episode (``PackFile.held``)."""
    mine = [] if account_key is None else [DownloadAttempt.account_key == account_key]
    rows = (await session.execute(
        select(CloudFile, DownloadAttempt).join(DownloadAttempt, DownloadAttempt.id == CloudFile.attempt_id)
        .where(_A_LEFTOVER, *mine).execution_options(populate_existing=True))).all()
    given_up = list((await session.execute(
        select(DownloadAttempt).where(DownloadAttempt.state == AttemptState.ABANDONED, *mine)
        .execution_options(populate_existing=True))).scalars())
    unrecorded = [(attempt, file) for attempt in given_up for file in _unrecorded(attempt)]
    known = set()
    for chunk in in_chunks({f.file_id for _, f in unrecorded if f.file_id is not None}):
        known |= set((await session.execute(select(CloudFile.file_id).where(CloudFile.file_id.in_(chunk)))).scalars())
    unrecorded = [(attempt, file) for attempt, file in unrecorded if file.file_id not in known]
    # A release taken back into a folder the owner had taken before.
    rows = [(row, attempt) for row, attempt in rows
            if not InventoryNote.read(attempt.problem_detail).folder_is_owners()]
    let_go = await _given_up(session, *mine)
    if not rows and not unrecorded and not let_go:
        return []
    attempts = {a.id: a for a in [*(a for _, a in [*rows, *let_go]), *(a for a, _ in unrecorded)]}
    manifests = await _manifests(session, (a.info_hash for a in attempts.values()))
    recorded = await _recorded(session, attempts)
    own, entries = {}, {}
    for attempt in attempts.values():
        manifest = manifests.get(attempt.info_hash)
        own[attempt.id] = unrecorded_own(attempt, recorded[attempt.id], manifest)
        entries[attempt.id] = torrent_entries(attempt, recorded[attempt.id], own[attempt.id], manifest)
    torrents = await _by_id(session, Torrent, (a.torrent_id for a in attempts.values()))
    cards = await _by_id(session, Bangumi, (t.bangumi_id for t in torrents.values()))
    shows = await _by_id(session, Series, (c.series_id for c in cards.values()))
    slots = await _by_id(session, EpisodeSlot, (f.slot_id for f, _ in rows))

    def item(attempt: DownloadAttempt, file: PackFile, *, mine: bool,
             slot: Optional[EpisodeSlot] = None, seen_at=None, given_up: bool = False) -> dict[str, Any]:
        torrent = torrents.get(attempt.torrent_id)
        card = cards.get(torrent.bangumi_id) if torrent is not None else None
        show = shows.get(card.series_id) if card is not None else None
        manifest, index = manifests.get(attempt.info_hash), entries[attempt.id].get(file.file_id)
        entry = next((m for m in manifest.files if m.index == index), None) if manifest is not None else None
        # With its card gone, the release's name is what is left to tell the show by.
        release = (torrent.name if torrent is not None
                   else (manifest.root_name if manifest is not None else "") or name_in_folder(attempt))
        return {
            "attempt_id": attempt.id, "file_id": file.file_id, "name": posixpath.basename(file.path),
            "size": file.size,
            "folder": posixpath.join(inbox_path or "", "a", str(attempt.id), posixpath.dirname(file.path)).rstrip("/"),
            "show": (show.canonical_title if show is not None else None) or release,
            "season": card.season if card is not None else None, "release": release,
            "episode": episode_label(slot.episode_key) if slot is not None
            else _episode(entry, release, (card.offset or 0) if card is not None else 0),
            "seen_at": seen_at.isoformat() if seen_at else None,
            "held": file.file_id in held, "yours": not mine or given_up, "given_up": given_up,
            "can_trash": mine and not given_up,
        }

    found = []
    ended = {row.id for row, _ in let_go}
    for row, attempt in [*rows, *let_go]:
        file = PackFile(attempt.id, row.source_rel_path or row.seen_name or "", row.size, row.file_id)
        found.append(item(attempt, file, mine=True, slot=slots.get(row.slot_id), seen_at=row.seen_at,
                          given_up=row.id in ended))
    found += [item(attempt, file, mine=file.file_id in own[attempt.id]) for attempt, file in unrecorded]
    return sorted(found, key=lambda f: (-f["attempt_id"], f["yours"], f["folder"], f["name"]))


async def _given_up(session: AsyncSession, *where: ColumnElement[bool]) -> list[tuple[CloudFile, DownloadAttempt]]:
    """The inbox files whose PURGE or REJECT the owner gave up, each with its
    attempt: those last read in the folder the op found them in, not where the
    owner took them since; none once the attempt's folder is gone or theirs."""
    rows = await session.execute(
        select(CloudFile, DownloadAttempt, LedgerOp, LedgerStep.scope)
        .join(DownloadAttempt, DownloadAttempt.id == CloudFile.attempt_id)
        .join(LedgerStep, LedgerStep.file_ref == CloudFile.id)
        .join(LedgerOp, LedgerOp.id == LedgerStep.op_id)
        .where(LedgerStep.state == StepState.SKIPPED, detail_says_given_up(),
               LedgerStep.from_parent_id == CloudFile.seen_parent_id,
               CloudFile.placement == Placement.GONE,
               CloudFile.seen.in_([Seen.LIVE, Seen.NOT_VISIBLE]), *where)
        .execution_options(populate_existing=True))
    return [(row, attempt) for row, attempt, op, scope in rows.all()
            if rules_of(op).trashed_from(op, PurgeScope.read(scope)) is Placement.INBOX
            and not _folder_left(attempt)]


def _unrecorded(attempt: DownloadAttempt) -> list[PackFile]:
    """The files of a given-up download's folder the ledger does not hold;
    none once its folder is gone or the owner's."""
    return [] if _folder_left(attempt) else seen_files(attempt, ())


def _folder_left(attempt: DownloadAttempt) -> bool:
    note = InventoryNote.read(attempt.problem_detail)
    return note.folder_gone() or note.folder_is_owners()


def _episode(entry: Optional[ManifestFile], release: str, offset: int) -> Optional[str]:
    """The one episode the file's name in the torrent says; None for none or
    several."""
    if entry is None:
        return None
    named = named_episodes(AttemptFile(entry.index, entry.rel_path, entry.size, entry.kind), release)
    if len(named) != 1:
        return None
    (episode,) = named
    number, kind = counted(episode, offset)
    return None if number is None else episode_label(episode_slot_key(number, kind))


@dataclass
class Outcome:
    """Of chosen files, what the ledger decided and how far it got."""

    trashed: int = 0
    leaving: int = 0
    stopped: int = 0
    stays: dict[str, str] = field(default_factory=dict)
    """By cloud ID: the path of each one nothing takes away."""
    taken: dict[str, str] = field(default_factory=dict)
    """By cloud ID: the path of each one that is the owner's: they moved it, or
    gave its trash up."""
    unknown: set[str] = field(default_factory=set)
    """Those the ledger does not hold."""
    uncounted: list[str] = field(default_factory=list)
    """Besides the chosen files: the path of each other one a look found in
    the folders, which nothing takes away either (``saw``)."""
    folders: list[str] = field(default_factory=list)
    """Each folder nothing may be trashed in, and why (``saw``)."""

    def saw(self, surveys: Iterable[Survey], chosen: Collection[str]) -> None:
        """What the looks at the folders found besides the ``chosen`` files."""
        for s in surveys:
            if s.untouchable:
                self.folders.append(f"a/{s.attempt_id}: {s.untouchable}")
            else:
                self.uncounted += [path for file_id, (path, _) in s.files.items() if file_id not in chosen]
                self.uncounted += [f.path for f in s.unread if f.file_id not in chosen]

    @property
    def result(self) -> tuple[Result, Optional[str]]:
        """``done`` only when every one is trashed, gone or on its way and
        nothing else stays. Else ``needs_owner`` with the code of what matters
        most: ``trash_stopped`` when an op of theirs waits for the owner,
        ``not_trashed`` when one stays or is the owner's, ``files_left`` when
        only something besides them stays."""
        for code, some in (("trash_stopped", self.stopped), ("not_trashed", self.stays or self.taken),
                           ("files_left", self.uncounted or self.folders)):
            if some:
                return Result.NEEDS_OWNER, code
        return Result.DONE, None

    @property
    def named(self) -> str:
        """In words, each one not trashed and what else stays; "" when none does."""
        return "; ".join([*(f"{why}: {', '.join(sorted(files))}" for why, files in (
            ("not trashed", self.stays.values()), ("moved or kept by you, not trashed", self.taken.values()),
            ("not counted, left alone", self.uncounted)) if files), *self.folders])

    def told(self, decision: Decision) -> Decision:
        """``decision`` with how many files each fact is about."""
        decision.trashed, decision.leaving, decision.stopped = self.trashed, self.leaving, self.stopped
        decision.not_trashed = len(self.stays) + len(self.taken)
        decision.uncounted, decision.folders_left = len(self.uncounted), len(self.folders)
        return decision

    def answer(self, action: str, op_id: Optional[int] = None) -> Decision:
        """The answer of an action that did nothing but trash them."""
        result, code = self.result
        return self.told(Decision(action, result, code=code, detail=self.named, op_id=op_id))


async def outcome(session: AsyncSession, account_key: str, file_ids: Collection[str]) -> Outcome:
    """Inside a turn."""
    found = Outcome(unknown=set(file_ids))
    for chunk in in_chunks(file_ids):
        rows = await session.execute(
            select(CloudFile, LedgerOp.state).outerjoin(LedgerOp, LedgerOp.id == CloudFile.op_id)
            .where(CloudFile.account_key == account_key, CloudFile.file_id.in_(chunk))
            .execution_options(populate_existing=True))
        for row, state in rows:
            found.unknown.discard(row.file_id)
            placement = Placement(row.placement)
            if placement is Placement.TRASH or (placement is Placement.GONE and Seen(row.seen) is Seen.TRASHED):
                found.trashed += 1
            elif state is not None and OpState(state) is OpState.NEEDS_OWNER:
                found.stopped += 1
            elif state is not None:
                found.leaving += 1
            elif placement is not Placement.GONE or Seen(row.seen) is not Seen.CONFIRMED_GONE:
                kept = found.taken if placement is Placement.GONE else found.stays
                kept[row.file_id] = row.source_rel_path or row.seen_name or row.file_id
    return found


def in_folder(attempts: Iterable[DownloadAttempt]) -> dict[str, str]:
    """By cloud ID: the path of each file last known in the folders of these
    downloads that the ledger does not hold."""
    return {file_id: path for attempt in attempts for path, _, file_id in inbox_foreign(attempt) if file_id}


def _not_ours() -> Decision:
    return Decision(ACTION, Result.REFUSED, code="not_ours",
                    detail="only a file the download itself brought is trashed from here")


def _changed() -> Decision:
    return Decision(ACTION, Result.CONFLICT, code="changed",
                    detail="a file is no longer left over: it plays, waits or its download goes on")


class InboxLeftovers:
    """The owner's answer to the leftovers, on one drive's account."""

    def __init__(self, session: AsyncSession, ops: LedgerOps, inbox: InboxService):
        self.session = session
        self.ops = ops
        self.inbox = inbox
        self.account_key = ops.drive.account_key

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        async with serialized(self.session):
            try:
                yield
            except BaseException:
                await self.session.rollback()
                raise
            await self.session.commit()

    async def trash(self, attempt_id: int, file_ids: Collection[str]) -> Decision:
        """Put these leftovers of one download in the trash. One already
        trashed, gone or on its way out is no error: the answer counts it."""
        async with downloader_lane():
            try:
                op_id = await self._decide(attempt_id, set(file_ids))
            except Unsure as e:
                return Decision(ACTION, Result.WAITING, code=e.code, detail=e.detail)
            except DriveError as e:
                return Decision(ACTION, Result.WAITING, code="drive_error", detail=str(e))
            except LedgerWriteLost as e:
                return Decision(ACTION, Result.CONFLICT, code="op_in_flight", detail=str(e))
            if isinstance(op_id, Decision):
                return op_id
            if op_id is not None:
                await finish_ops(self.session, self.ops.executor, [op_id])
            async with self._turn():
                told = await outcome(self.session, self.account_key, file_ids)
        return told.answer(ACTION, op_id)

    async def _chosen(self, attempt_id: int, file_ids: Collection[str]) -> list[CloudFile]:
        """Inside a turn: the recorded leftovers among the chosen files."""
        found = []
        for chunk in in_chunks(file_ids):
            found += (await self.session.execute(
                select(CloudFile).join(DownloadAttempt, DownloadAttempt.id == CloudFile.attempt_id)
                .where(_A_LEFTOVER, DownloadAttempt.id == attempt_id, CloudFile.file_id.in_(chunk))
                .execution_options(populate_existing=True))).scalars()
        return found

    async def _decide(self, attempt_id: int, file_ids: set[str]) -> Union[Decision, Optional[int]]:
        """The PURGE of the chosen files still there, None when none is; or
        the refusal."""
        repo = LedgerRepository(self.session)
        async with self._turn():
            attempt = await self.session.get(DownloadAttempt, attempt_id, populate_existing=True)
            if attempt is None or attempt.account_key != self.account_key:
                return Decision(ACTION, Result.REFUSED, code="not_found")
            theirs = {row.file_id for row, _ in await _given_up(self.session, DownloadAttempt.id == attempt_id)}
            told = await outcome(self.session, self.account_key, file_ids)
            recorded = await repo.files_of_attempt(attempt_id)
            manifest = await repo.manifest(attempt.info_hash)
            own = unrecorded_own(attempt, recorded, None if manifest is None else manifest[1])
            left = {row.file_id for row in await self._chosen(attempt_id, file_ids)}
        if theirs & file_ids or told.unknown - own.keys():
            return _not_ours()
        if told.stays.keys() - left or (told.unknown and AttemptState(attempt.state) is not AttemptState.ABANDONED):
            return _changed()
        there = left | told.unknown
        if not there:
            return None
        known = [f for f in seen_files(attempt, recorded) if f.file_id in there]
        seen = await survey(self.inbox, attempt, known, {f.file_id for f in recorded}, counted=there)
        async with self._turn():
            await take_in(self.session, seen)
            told = await outcome(self.session, self.account_key, file_ids)
            if seen.untouchable:
                return Decision(ACTION, Result.REFUSED, code="folder_untouchable",
                                detail=f"a/{attempt_id}: {seen.untouchable}")
            if told.unknown:
                return _not_ours()
            rows = await self._chosen(attempt_id, file_ids)
            if told.stays.keys() - {row.file_id for row in rows}:
                return _changed()
            return await self.ops.purge_in_turn(rows)

    # The tick

    async def look_over(self, limit: int = LOOKS_PER_TICK) -> None:
        """Look at the folders of a few downloads given up, the longest due
        first, until each was read in full (``InventoryNote.looked_over``)."""
        now = utc(self.inbox.now_fn())
        due = []
        async with self._turn():
            for attempt in await LedgerRepository(self.session).attempts_in(
                    [AttemptState.ABANDONED], account_key=self.account_key):
                note = InventoryNote.read(attempt.problem_detail)
                at = moment(note.look_at)
                if attempt.inbox_folder_id and not note.looked_over and not _folder_left(attempt) and (
                        at is None or at <= now):
                    due.append((at is not None, at or now, attempt.id))
        for _, _, attempt_id in sorted(due)[:limit]:
            async with downloader_lane():
                await self._look(attempt_id)

    async def _look(self, attempt_id: int) -> None:
        try:
            stopped = await self.inbox.task_writes(attempt_id) is False
        except DriveError as e:
            logger.info("[inbox] attempt %s: its task is not read: %s", attempt_id, e)
            stopped = False
        async with self._turn():
            attempt = await self.session.get(DownloadAttempt, attempt_id, populate_existing=True)
            recorded = await LedgerRepository(self.session).files_of_attempt(attempt_id)
        seen = await survey(self.inbox, attempt, seen_files(attempt, recorded), {f.file_id for f in recorded})
        async with self._turn():
            note = await take_in(self.session, seen)
            # Read after its task stopped: what the folder holds is all there will be.
            note.looked_over = seen.full and (stopped or seen.theirs)
            note.look_at = None if note.looked_over else (utc(self.inbox.now_fn()) + LOOK_AGAIN).isoformat()
            attempt.problem_detail = note.text()
