"""What stays in the inbox after its download was given up, and the owner's
answer to it.

An **inbox leftover** is a file the ledger holds in the inbox that nothing else
on the page shows any more: its download attempt is abandoned (its collection
was dropped or downloaded again, or the owner gave the download up), or it is
complete and its card was deleted. ``leftovers`` lists every one of the
account, from the database alone, so each is as it was last seen
(``seen_at``): also after a newer download came, the torrent was excluded or
the card went. A release that still waits under its episode is shown there. The
files in such a download's folder that are not the download's are listed as the
owner's (``yours``), and so is a file whose PURGE the owner gave up while it was
in the inbox (``given_up``, ``LedgerExecutor.give_up``), until the folder is
gone: AutoBangumi trashes none of them.

``InboxLeftovers.trash`` puts chosen leftovers of one download in the trash: one
turn opens their PURGE, by file ID, and the op runs now and on every tick
(``services/download_removal.py``). A file proven the download's own but never
recorded is read and recorded first (``services/inbox_survey.py``).

``outcome`` says, of chosen files, what the ledger decided and how far it got.
The answers to a collection use it too (``services/pack_actions.py``).
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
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
from module.domain.stop_record import detail_says_given_up
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerWriteLost
from module.services.attempt_note import InventoryNote, name_in_folder
from module.services.download_removal import finish_ops
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import InboxService, folder_gone
from module.services.inbox_survey import Unsure, survey, take_in
from module.services.ledger_ops import Decision, LedgerOps, Result
from module.services.pack_view import PackFile, proven_by_hash, seen_files
from module.services.version_center import episode_label

ACTION = "trash"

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


async def _manifests(session: AsyncSession, hashes: Iterable[str]) -> dict[str, list[ManifestEntry]]:
    found: dict[str, list[ManifestEntry]] = defaultdict(list)
    for chunk in in_chunks(set(hashes)):
        for entry in (await session.execute(
                select(ManifestEntry).where(ManifestEntry.info_hash.in_(chunk))
                .order_by(ManifestEntry.info_hash, ManifestEntry.file_index))).scalars():
            found[entry.info_hash].append(entry)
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
    let_go = await _given_up(session, *mine)
    if not rows and not unrecorded and not let_go:
        return []
    attempts = {a.id: a for a in [*(a for _, a in [*rows, *let_go]), *(a for a, _ in unrecorded)]}
    hashes = {a.info_hash for a in attempts.values()}
    manifests = await _manifests(session, hashes)
    names: dict[str, str] = {}
    for chunk in in_chunks(hashes):
        names |= dict((await session.execute(
            select(TorrentManifest.info_hash, TorrentManifest.root_name)
            .where(TorrentManifest.info_hash.in_(chunk)))).all())
    torrents = await _by_id(session, Torrent, (a.torrent_id for a in attempts.values()))
    cards = await _by_id(session, Bangumi, (t.bangumi_id for t in torrents.values()))
    shows = await _by_id(session, Series, (c.series_id for c in cards.values()))
    slots = await _by_id(session, EpisodeSlot, (f.slot_id for f, _ in rows))

    def item(attempt: DownloadAttempt, file: PackFile, *, own: bool, entry: Optional[ManifestEntry],
             slot: Optional[EpisodeSlot] = None, seen_at=None, given_up: bool = False) -> dict[str, Any]:
        torrent = torrents.get(attempt.torrent_id)
        card = cards.get(torrent.bangumi_id) if torrent is not None else None
        show = shows.get(card.series_id) if card is not None else None
        # With its card gone, the release's name is what is left to tell the show by.
        release = torrent.name if torrent is not None else names.get(attempt.info_hash) or name_in_folder(attempt)
        return {
            "attempt_id": attempt.id, "file_id": file.file_id, "name": posixpath.basename(file.path),
            "size": file.size,
            "folder": posixpath.join(inbox_path or "", "a", str(attempt.id), posixpath.dirname(file.path)).rstrip("/"),
            "show": (show.canonical_title if show is not None else None) or release,
            "season": card.season if card is not None else None, "release": release,
            "episode": episode_label(slot.episode_key) if slot is not None
            else _episode(entry, release, (card.offset or 0) if card is not None else 0),
            "seen_at": seen_at.isoformat() if seen_at else None,
            "held": file.file_id in held, "yours": not own or given_up, "given_up": given_up,
            "can_trash": own and not given_up and file.file_id is not None,
        }

    found = []
    ended = {row.id for row, _ in let_go}
    for row, attempt in [*rows, *let_go]:
        entries = manifests[attempt.info_hash]
        file = PackFile(attempt.id, row.source_rel_path or row.seen_name or "", row.size, row.file_id)
        entry = (next((e for e in entries if e.file_index == row.manifest_index), None)
                 or proven_by_hash(attempt, file, entries))
        found.append(item(attempt, file, own=True, entry=entry, slot=slots.get(row.slot_id), seen_at=row.seen_at,
                          given_up=row.id in ended))
    for attempt, file in unrecorded:
        entry = proven_by_hash(attempt, file, manifests[attempt.info_hash])
        found.append(item(attempt, file, own=entry is not None, entry=entry))
    return sorted(found, key=lambda f: (-f["attempt_id"], f["yours"], f["folder"], f["name"]))


async def _given_up(session: AsyncSession, *where: ColumnElement[bool]) -> list[tuple[CloudFile, DownloadAttempt]]:
    """The inbox files whose PURGE the owner gave up, each with its attempt:
    those last read in the folder the PURGE found them in, not where the owner
    took them since; none once the attempt's folder is gone."""
    rows = await session.execute(
        select(CloudFile, DownloadAttempt, LedgerStep.scope)
        .join(DownloadAttempt, DownloadAttempt.id == CloudFile.attempt_id)
        .join(LedgerStep, LedgerStep.file_ref == CloudFile.id)
        .where(LedgerStep.state == StepState.SKIPPED, detail_says_given_up(),
               LedgerStep.from_parent_id == CloudFile.seen_parent_id,
               CloudFile.seen.in_([Seen.LIVE, Seen.NOT_VISIBLE]), *where)
        .execution_options(populate_existing=True))
    return [(row, attempt) for row, attempt, scope in rows.all()
            if (frozen := PurgeScope.read(scope)) is not None and frozen.placement is Placement.INBOX
            and not folder_gone(InventoryNote.read(attempt.problem_detail))]


def _unrecorded(attempt: DownloadAttempt) -> list[PackFile]:
    """The files of a given-up download's folder the ledger does not hold;
    none once its folder is gone."""
    return [] if folder_gone(InventoryNote.read(attempt.problem_detail)) else seen_files(attempt, ())


def _episode(entry: Optional[ManifestEntry], release: str, offset: int) -> Optional[str]:
    """The one episode the file's name in the torrent says; None for none or
    several."""
    if entry is None:
        return None
    named = named_episodes(AttemptFile(entry.file_index, entry.rel_path, entry.size, FileKind(entry.kind)), release)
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
    unknown: set[str] = field(default_factory=set)
    """Those the ledger does not hold."""

    def answer(self, action: str, op_id: Optional[int] = None) -> Decision:
        """``done`` once all are decided; ``needs_owner`` (``trash_stopped``)
        when an op of theirs waits for the owner."""
        result, code = (Result.NEEDS_OWNER, "trash_stopped") if self.stopped else (Result.DONE, None)
        return Decision(action, result, code=code, op_id=op_id, trashed=self.trashed, leaving=self.leaving,
                        stopped=self.stopped)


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
            elif placement is not Placement.GONE:
                found.stays[row.file_id] = row.source_rel_path or row.seen_name or row.file_id
    return found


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
                op_id = await self._decide(attempt_id, file_ids)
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

    async def _decide(self, attempt_id: int, file_ids: Collection[str]) -> Union[Decision, Optional[int]]:
        """The PURGE of the chosen files still there, None when none is; or
        the refusal."""
        async with self._turn():
            attempt = await self.session.get(DownloadAttempt, attempt_id, populate_existing=True)
            if attempt is None or attempt.account_key != self.account_key:
                return Decision(ACTION, Result.REFUSED, code="not_found")
            theirs = {row.file_id for row, _ in await _given_up(self.session, DownloadAttempt.id == attempt_id)}
            missing = (await outcome(self.session, self.account_key, file_ids)).unknown
            known = [f for f in _unrecorded(attempt) if f.file_id in missing]
            manifest = (await _manifests(self.session, [attempt.info_hash]))[attempt.info_hash]
        if theirs & set(file_ids) or missing - {
                f.file_id for f in known if proven_by_hash(attempt, f, manifest) is not None}:
            return Decision(ACTION, Result.REFUSED, code="not_ours",
                            detail="only a file the download itself brought is trashed from here")
        if missing and AttemptState(attempt.state) is not AttemptState.ABANDONED:
            return _changed()
        seen = await survey(self.inbox, attempt, known, (), counted=missing) if missing else None
        if seen is not None and seen.untouchable:
            return Decision(ACTION, Result.REFUSED, code="folder_untouchable",
                            detail=f"a/{attempt_id}: {seen.untouchable}")
        async with self._turn():
            if seen is not None:
                await take_in(self.session, seen, manifest)
            rows = list((await self.session.execute(
                select(CloudFile).join(DownloadAttempt, DownloadAttempt.id == CloudFile.attempt_id)
                .where(_A_LEFTOVER, DownloadAttempt.id == attempt_id, CloudFile.file_id.in_(list(file_ids)))
                .execution_options(populate_existing=True))).scalars())
            told = await outcome(self.session, self.account_key, file_ids)
            if told.stays.keys() - {r.file_id for r in rows}:
                return _changed()
            return await self.ops.purge_in_turn(rows)
