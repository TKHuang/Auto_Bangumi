"""The file ledger: manifests, download attempts, cloud files, official-name
reservations, operations and their steps, legacy bind candidates.

Writes that race are conditional, as in ``episode_version.py``: a state moves
only from the state the caller read (and only along ``ledger_states``), a
claim takes only free rows, a reservation only a free name. A False or None
return means someone else got there first. Nothing here commits: the caller
writes inside its queue turn (``docs/agents/locks.md``) and commits, or rolls
back and leaves nothing (``_savepoint``).

``placement`` is written in four places only: when a file is first
recorded, when a step is verified (``verify_step``, the only way a step
becomes ``verified``), when a failed attempt's file is read out of its
inbox folder (``release_inbox_file``: ``inbox`` to ``gone``, as
``ledger_slot_release`` does for an official one), and when a PURGE ends
that left a file to the owner (``let_go_of_file``). Observations go through
``record_seen`` and never change it. A file or an op names an attempt of
its own account only.
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.collection import pack_videos
from module.domain.editions import EditionKind
from module.domain.file_classify import AttemptFile
from module.domain.ledger_plan import LedgerFile, OpPlan, Refused, plan_purge
from module.domain.ledger_states import (
    FINISHED_OP_STATES,
    LIVE_ATTEMPT_STATES,
    AttemptProblem,
    AttemptState,
    AuditState,
    CloudOrigin,
    FileKind,
    ManifestSource,
    MemberDisposition,
    OpKind,
    OpState,
    Placement,
    Seen,
    StepAction,
    StepState,
    TargetState,
    check_attempt_move,
    check_op_move,
    check_step_move,
)
from module.domain.legacy_binding import PurgeScope, SeasonScope
from module.domain.media_types import weak_mime
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import (
    CloudFile,
    DownloadAttempt,
    LedgerOp,
    LedgerStep,
    LegacyBindCandidate,
    ManifestEntry,
    OfficialTarget,
    TorrentManifest,
)
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.repositories.batching import in_chunks

_FINISHED_ATTEMPT_STATES = frozenset({AttemptState.COMPLETE, AttemptState.FAILED, AttemptState.ABANDONED})
_RESERVED_VALUES = frozenset({"id", "state", "op_id", "account_key", "created_at"})
"""Columns a move never sets through its ``values``: the row's identity and
the state the move itself sets."""

Position = tuple[Optional[str], Optional[str]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _check_values(values: dict) -> None:
    reserved = _RESERVED_VALUES.intersection(values)
    if reserved:
        raise ValueError(f"a move never sets {sorted(reserved)} through its values")


class _Lost(Exception):
    """Rolls back a savepoint whose conditional write found the row taken."""


class LedgerWriteLost(Exception):
    """An UPDATE of rows that are surely there changed fewer than it names,
    with no error (2026-12-25: a page read from a stale WAL index hid a
    file's row). The caller rolls its whole turn back: nothing after it may
    count on that write."""


def ledger_file(row: CloudFile, member: Optional[SlotMember] = None) -> LedgerFile:
    """A ledger row as the planners see it: its name as the cloud last
    showed it, its edition as its member's (else its own)."""
    edition_kind = member.edition_kind if member is not None and member.edition_kind else row.edition_kind
    edition_label = member.edition_label if member is not None and member.edition_label else row.edition_label
    return LedgerFile(
        row.id, FileKind(row.kind), Placement(row.placement),
        row.seen_name or posixpath.basename(row.source_rel_path or ""),
        slot_id=row.slot_id, attempt_id=row.attempt_id, mime_type=row.mime_type,
        edition_kind=EditionKind(edition_kind) if edition_kind else None, edition_label=edition_label,
        size=row.size,
    )


class LedgerRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    @asynccontextmanager
    async def _savepoint(self) -> AsyncIterator[None]:
        """A savepoint inside a real SQLite transaction. The driver begins
        one only before an INSERT, UPDATE or DELETE: a SAVEPOINT sent first
        begins its own, and releasing it commits, so the caller's rollback
        would leave the rows behind. ``BEGIN IMMEDIATE`` takes the write lock
        now; the caller holds its queue turn, and its commit or rollback ends
        the transaction."""
        connection = await self.session.connection()
        raw = await connection.get_raw_connection()
        if not raw.driver_connection.in_transaction:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
        async with self.session.begin_nested():
            yield

    async def _insert(self, row) -> bool:
        """Add ``row`` in a savepoint: False (and nothing written) when a
        unique key or a constraint refuses it."""
        try:
            async with self._savepoint():
                self.session.add(row)
                await self.session.flush()
        except IntegrityError:
            return False
        return True

    async def _cas(self, model, row_id: int, column, expected, new, *, unless=None, **values) -> bool:
        """Set ``column`` from ``expected`` to ``new``; ``unless``: a
        condition that, true at the write, refuses it."""
        conditions = [model.id == row_id, column == expected]
        if unless is not None:
            conditions.append(~unless)
        result = await self.session.execute(
            update(model)
            .where(*conditions)
            .values({column.key: new, **values})
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    # Manifests

    async def save_manifest(
        self, manifest: Manifest, source: ManifestSource = ManifestSource.TORRENT_FILE
    ) -> bool:
        """Record the files of an info-hash; False when it already has a
        manifest (a manifest never changes)."""
        source = ManifestSource(source)
        row = TorrentManifest(
            info_hash=manifest.info_hash,
            source=source,
            root_name=manifest.root_name,
            file_count=len(manifest.files),
            total_size=manifest.total_size,
        )
        try:
            async with self._savepoint():
                self.session.add(row)
                await self.session.flush()
                self.session.add_all(
                    ManifestEntry(info_hash=manifest.info_hash, file_index=f.index, rel_path=f.rel_path,
                                  size=f.size, kind=f.kind)
                    for f in manifest.files
                )
                await self.session.flush()
        except IntegrityError:
            return False
        return True

    async def manifest(self, info_hash: str) -> Optional[tuple[ManifestSource, Manifest]]:
        head = await self.session.get(TorrentManifest, info_hash)
        if head is None:
            return None
        entries = await self.session.execute(
            select(ManifestEntry).where(ManifestEntry.info_hash == info_hash).order_by(ManifestEntry.file_index)
        )
        files = tuple(
            ManifestFile(e.file_index, e.rel_path, e.size, FileKind(e.kind)) for e in entries.scalars()
        )
        return ManifestSource(head.source), Manifest(info_hash, head.root_name, files)

    async def pack_torrents(self, candidates: Mapping[int, tuple[str, str, Optional[int]]]) -> set[int]:
        """Of ``{torrent ID: (info-hash, title, season)}``, the collections
        (``domain/collection.py`` ``pack_videos``) by their manifest; one
        with no manifest known is none."""
        manifests: dict[str, list[AttemptFile]] = defaultdict(list)
        for chunk in in_chunks({info_hash for info_hash, _, _ in candidates.values()}):
            result = await self.session.execute(
                select(ManifestEntry).where(ManifestEntry.info_hash.in_(chunk))
                .order_by(ManifestEntry.info_hash, ManifestEntry.file_index))
            for e in result.scalars():
                manifests[e.info_hash].append(AttemptFile(e.file_index, e.rel_path, e.size, FileKind(e.kind)))
        return {torrent_id for torrent_id, (info_hash, title, season) in candidates.items()
                if info_hash in manifests and pack_videos(manifests[info_hash], title, season)}

    # Download attempts

    async def create_attempt(
        self, *, torrent_id: int, info_hash: str, account_key: str
    ) -> Optional[DownloadAttempt]:
        """A new ``submitting`` attempt; None while the torrent has a live one."""
        row = DownloadAttempt(
            torrent_id=torrent_id, info_hash=info_hash, account_key=account_key, state=AttemptState.SUBMITTING
        )
        return row if await self._insert(row) else None

    async def get_attempt(self, attempt_id: int) -> Optional[DownloadAttempt]:
        return await self.session.get(DownloadAttempt, attempt_id)

    async def attempt_by_task(self, account_key: str, task_id: str) -> Optional[DownloadAttempt]:
        result = await self.session.execute(
            select(DownloadAttempt).where(
                DownloadAttempt.account_key == account_key, DownloadAttempt.pikpak_task_id == task_id
            )
        )
        return result.scalar_one_or_none()

    async def live_attempt(self, torrent_id: int) -> Optional[DownloadAttempt]:
        result = await self.session.execute(
            select(DownloadAttempt).where(
                DownloadAttempt.torrent_id == torrent_id, DownloadAttempt.state.in_(LIVE_ATTEMPT_STATES)
            )
        )
        return result.scalar_one_or_none()

    async def live_attempts(self, torrent_ids: Collection[int]) -> list[DownloadAttempt]:
        """``live_attempt`` of many torrents, read again from the database."""
        rows: list[DownloadAttempt] = []
        for chunk in in_chunks(torrent_ids):
            result = await self.session.execute(
                select(DownloadAttempt)
                .where(DownloadAttempt.torrent_id.in_(chunk), DownloadAttempt.state.in_(LIVE_ATTEMPT_STATES))
                .order_by(DownloadAttempt.id).execution_options(populate_existing=True)
            )
            rows.extend(result.scalars())
        return rows

    async def unwant(self, attempt_id: int) -> None:
        """Take a live attempt off its torrent: nobody wants what it brings.
        It goes on until its task stopped writing; the turn that ends it
        opens the PURGE of what it recorded (``advance_attempt``)."""
        await self.session.execute(
            update(DownloadAttempt)
            .where(DownloadAttempt.id == attempt_id, DownloadAttempt.state.in_(LIVE_ATTEMPT_STATES))
            .values(torrent_id=None, unwanted=True)
            .execution_options(synchronize_session=False)
        )

    async def unwanted_live(self, account_key: str, *, info_hash: Optional[str] = None) -> list[int]:
        """The attempts of this account nobody wants that still go on;
        ``info_hash``: of that hash only."""
        conditions = [DownloadAttempt.account_key == account_key, DownloadAttempt.unwanted.is_(True),
                      DownloadAttempt.state.in_(LIVE_ATTEMPT_STATES)]
        if info_hash is not None:
            conditions.append(DownloadAttempt.info_hash == info_hash)
        return list((await self.session.execute(select(DownloadAttempt.id).where(*conditions))).scalars())

    async def newest_attempts(self, torrent_ids: Collection[int]) -> dict[int, DownloadAttempt]:
        """Each torrent's newest attempt (highest ID), of those that have one,
        read again from the database."""
        newest: dict[int, DownloadAttempt] = {}
        for chunk in in_chunks(torrent_ids):
            ids = (select(func.max(DownloadAttempt.id))
                   .where(DownloadAttempt.torrent_id.in_(chunk))
                   .group_by(DownloadAttempt.torrent_id))
            rows = await self.session.execute(
                select(DownloadAttempt).where(DownloadAttempt.id.in_(ids))
                .execution_options(populate_existing=True)
            )
            for row in rows.scalars():
                newest[row.torrent_id] = row
        return newest

    async def attempts_in(self, states: Collection[AttemptState], *,
                          account_key: Optional[str] = None) -> list[DownloadAttempt]:
        """Attempts in ``states``; ``account_key``: of that account only."""
        states = [AttemptState(s) for s in states]
        conditions = [DownloadAttempt.state.in_(states)]
        if account_key is not None:
            conditions.append(DownloadAttempt.account_key == account_key)
        result = await self.session.execute(
            select(DownloadAttempt).where(*conditions).order_by(DownloadAttempt.id)
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def finished_attempts_of_hash(self, account_key: str, info_hash: str, *,
                                        besides: int) -> list[DownloadAttempt]:
        """The finished attempts (``complete``, ``failed``, ``abandoned``;
        never ``legacy``) of this account and info-hash that hold a task,
        other than attempt ``besides``: the only attempts whose tasks a
        submit refused for its hash may forget, and only those of them the
        caller finds proven its own (an attempt that failed with a task it
        never proved its own let go of the task, so it holds none)."""
        result = await self.session.execute(
            select(DownloadAttempt).where(
                DownloadAttempt.account_key == account_key,
                DownloadAttempt.info_hash == info_hash,
                DownloadAttempt.id != besides,
                DownloadAttempt.state.in_(_FINISHED_ATTEMPT_STATES),
                DownloadAttempt.pikpak_task_id.is_not(None),
            ).order_by(DownloadAttempt.id).execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def _set_once(self, attempt_id: int, column, value: str, states: Collection[AttemptState]) -> bool:
        """Set an attempt's cloud id once: True when it is now ``value``
        (also when it already was); False when it holds another, the
        attempt is in none of ``states``, or another attempt holds the id."""
        try:
            async with self._savepoint():
                result = await self.session.execute(
                    update(DownloadAttempt)
                    .where(DownloadAttempt.id == attempt_id, DownloadAttempt.state.in_(list(states)),
                           (column.is_(None)) | (column == value))
                    .values({column.key: value})
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount != 1:
                    raise _Lost
        except (_Lost, IntegrityError):
            return False
        return True

    async def set_attempt_folder(self, attempt_id: int, folder_id: str) -> bool:
        """Record the inbox folder made for a ``submitting`` attempt, or for
        one given up while it was made (the cleanup then finds it)."""
        return await self._set_once(attempt_id, DownloadAttempt.inbox_folder_id, folder_id,
                                    (AttemptState.SUBMITTING, AttemptState.ABANDONED))

    async def set_attempt_root(self, attempt_id: int, root_file_id: str) -> bool:
        """Record the root file the attempt's task named, once it is known."""
        return await self._set_once(attempt_id, DownloadAttempt.root_file_id, root_file_id, LIVE_ATTEMPT_STATES)

    async def advance_attempt(
        self, attempt_id: int, expected: AttemptState, new: AttemptState, **values
    ) -> bool:
        """Move an attempt from ``expected`` to ``new`` with ``values``. One
        nobody wants (``unwanted``) that ends opens the PURGE of the files it
        recorded in the same turn."""
        expected, new = AttemptState(expected), AttemptState(new)
        check_attempt_move(expected, new)
        _check_values(values)
        if values.get("problem") is not None:
            values["problem"] = AttemptProblem(values["problem"])
        if new in _FINISHED_ATTEMPT_STATES:
            values.setdefault("finished_at", _now())
        moved = await self._cas(DownloadAttempt, attempt_id, DownloadAttempt.state, expected, new, **values)
        if moved and new in _FINISHED_ATTEMPT_STATES:
            await self._purge_unwanted(attempt_id)
        return moved

    async def _purge_unwanted(self, attempt_id: int) -> None:
        account_key = await self.session.scalar(select(DownloadAttempt.account_key).where(
            DownloadAttempt.id == attempt_id, DownloadAttempt.unwanted.is_(True)))
        if account_key is None:
            return
        rows = list((await self.session.execute(
            select(CloudFile).where(CloudFile.attempt_id == attempt_id, CloudFile.placement == Placement.INBOX,
                                    CloudFile.op_id.is_(None))
            .order_by(CloudFile.id).execution_options(populate_existing=True))).scalars())
        if rows:
            await self.open_purge(rows, account_key=account_key)

    async def set_attempt_problem(
        self,
        attempt_id: int,
        problem: Optional[AttemptProblem],
        detail: Optional[str] = None,
        next_check_at: Optional[datetime] = None,
    ) -> None:
        problem = None if problem is None else AttemptProblem(problem)
        await self.session.execute(
            update(DownloadAttempt)
            .where(DownloadAttempt.id == attempt_id)
            .values(problem=problem, problem_detail=detail, next_check_at=next_check_at)
            .execution_options(synchronize_session=False)
        )

    async def _check_attempt_account(self, attempt_id: Optional[int], account_key: str) -> None:
        if attempt_id is None:
            return
        attempt = await self.session.get(DownloadAttempt, attempt_id)
        if attempt is None or attempt.account_key != account_key:
            raise ValueError(f"attempt {attempt_id} is not an attempt of {account_key}")

    # Cloud files

    async def record_file(
        self,
        *,
        account_key: str,
        file_id: str,
        origin: CloudOrigin,
        kind: FileKind,
        placement: Placement = Placement.INBOX,
        attempt_id: Optional[int] = None,
        manifest_index: Optional[int] = None,
        source_rel_path: str = "",
        size: Optional[int] = None,
        mime_type: Optional[str] = None,
        slot_id: Optional[int] = None,
        edition_kind: Optional[EditionKind] = None,
        edition_label: Optional[str] = None,
        parent_id: Optional[str] = None,
        name: Optional[str] = None,
    ) -> Optional[CloudFile]:
        """Put a file in the ledger as it was first seen; None when its id,
        its path in the attempt or its manifest entry is already recorded.
        Raises ``ValueError`` for an attempt that is not of ``account_key``."""
        origin, kind, placement = CloudOrigin(origin), FileKind(kind), Placement(placement)
        edition_kind = None if edition_kind is None else EditionKind(edition_kind)
        await self._check_attempt_account(attempt_id, account_key)
        row = CloudFile(
            account_key=account_key, file_id=file_id, origin=origin, kind=kind, placement=placement,
            attempt_id=attempt_id, manifest_index=manifest_index, source_rel_path=source_rel_path,
            size=size, mime_type=mime_type, slot_id=slot_id, edition_kind=edition_kind,
            edition_label=edition_label, seen=Seen.LIVE, seen_parent_id=parent_id, seen_name=name,
            seen_at=_now(),
        )
        return row if await self._insert(row) else None

    async def file_by_cloud_id(self, account_key: str, file_id: str) -> Optional[CloudFile]:
        result = await self.session.execute(
            select(CloudFile).where(CloudFile.account_key == account_key, CloudFile.file_id == file_id)
        )
        return result.scalar_one_or_none()

    async def files(self, ids: Collection[int]) -> list[CloudFile]:
        rows: list[CloudFile] = []
        for chunk in in_chunks(ids):
            result = await self.session.execute(select(CloudFile).where(CloudFile.id.in_(chunk)))
            rows.extend(result.scalars())
        return sorted(rows, key=lambda row: row.id)

    async def files_of_attempt(self, attempt_id: int) -> list[CloudFile]:
        result = await self.session.execute(
            select(CloudFile).where(CloudFile.attempt_id == attempt_id).order_by(CloudFile.id)
        )
        return list(result.scalars())

    async def record_seen(
        self,
        file_ref: int,
        seen: Seen,
        *,
        parent_id: Optional[str] = None,
        name: Optional[str] = None,
        at: Optional[datetime] = None,
    ) -> None:
        """What the cloud showed of a file. Only the ``seen*`` columns change."""
        seen = Seen(seen)
        await self.session.execute(
            update(CloudFile)
            .where(CloudFile.id == file_ref)
            .values(seen=seen, seen_parent_id=parent_id, seen_name=name, seen_at=at or _now())
            .execution_options(synchronize_session=False)
        )

    async def settle_file_kind(self, file_ref: int, *, mime_type: str, kind: FileKind) -> bool:
        """A file whose kind is still open, now that the cloud gives a MIME
        type that is not weak (``weak_mime``: missing, malformed or
        ``application/octet-stream`` with any parameters): that type and the
        ``kind`` it gives replace the stored ones. Open is ``unknown`` or
        ``other`` with a weak stored type: it becomes a video, a subtitle or
        ``other`` (``text/plain``). An ``unknown`` file whose stored type is
        not weak (a manifest video the cloud first called ``text/plain``) may
        become a video only, never ``other``. One way only: a weak type never
        replaces anything, and a video, a subtitle or an ``other`` with a
        type that is not weak never changes."""
        kind = FileKind(kind)
        if kind is FileKind.UNKNOWN or weak_mime(mime_type):
            return False
        row = await self.session.get(CloudFile, file_ref, populate_existing=True)
        if row is None:
            return False
        current = FileKind(row.kind)
        if current is FileKind.UNKNOWN:
            if not weak_mime(row.mime_type) and kind is not FileKind.VIDEO:
                return False
        elif current is not FileKind.OTHER or not weak_mime(row.mime_type):
            return False
        stored = CloudFile.mime_type.is_(None) if row.mime_type is None else CloudFile.mime_type == row.mime_type
        result = await self.session.execute(
            update(CloudFile)
            .where(CloudFile.id == file_ref, CloudFile.kind == current, stored)
            .values(mime_type=mime_type, kind=kind)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def release_inbox_file(
        self,
        file_ref: int,
        seen: Seen,
        *,
        parent_id: Optional[str] = None,
        name: Optional[str] = None,
    ) -> bool:
        """A file of a failed attempt, or of a complete one the tidy has
        not placed yet, that a fresh read shows out of its inbox folder
        (moved out, trashed or gone; or its attempt's folder
        ``<inbox>/a/<id>`` moved out of ``<inbox>/a`` with it):
        AutoBangumi no longer holds it anywhere (``placement='gone'``),
        which says nothing of the file itself; ``seen`` and its position
        say what the read showed. Only an ``inbox`` file no op holds; False
        otherwise."""
        seen = Seen(seen)
        result = await self.session.execute(
            update(CloudFile)
            .where(CloudFile.id == file_ref, CloudFile.placement == Placement.INBOX, CloudFile.op_id.is_(None))
            .values(placement=Placement.GONE, seen=seen, seen_parent_id=parent_id, seen_name=name, seen_at=_now())
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def let_go_of_file(self, file_ref: int) -> None:
        """A file a PURGE left to the owner and no torrent holds any more:
        AutoBangumi's no longer (``gone``), and in no episode."""
        await self.session.execute(
            update(CloudFile).where(CloudFile.id == file_ref, CloudFile.op_id.is_(None))
            .values(placement=Placement.GONE, slot_id=None)
            .execution_options(synchronize_session=False)
        )

    async def note_waiting_slot(self, file_ref: int, slot_id: int) -> bool:
        """An inbox file the tidy left for the owner because its episode
        already holds an official video: which slot it is of. Only an
        ``inbox`` file no op holds, and never one bound to another slot;
        ``placement`` does not change. False otherwise."""
        result = await self.session.execute(
            update(CloudFile)
            .where(CloudFile.id == file_ref, CloudFile.placement == Placement.INBOX, CloudFile.op_id.is_(None),
                   (CloudFile.slot_id.is_(None)) | (CloudFile.slot_id == slot_id))
            .values(slot_id=slot_id)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    # Official names

    async def reserve_official_target(
        self, account_key: str, season_folder_id: str, stem_key: str, slot_id: int
    ) -> bool:
        """Reserve an official name in a Season folder for a slot. True when
        the slot holds or now reserves it; False when another slot does, or
        this slot already reserves another name."""
        held = await self.session.get(OfficialTarget, (account_key, season_folder_id, stem_key))
        if held is not None:
            return held.slot_id == slot_id
        return await self._insert(
            OfficialTarget(account_key=account_key, season_folder_id=season_folder_id, stem_key=stem_key,
                           slot_id=slot_id, state=TargetState.RESERVED)
        )

    async def settle_official_target(
        self, account_key: str, season_folder_id: str, stem_key: str, slot_id: int
    ) -> bool:
        """The slot's file now holds the name it reserved: that name becomes
        its current one, and the name it held before is freed, both or
        neither. False, with nothing changed, when the slot holds no such
        name or the database refuses the change."""
        name = (
            (OfficialTarget.account_key == account_key)
            & (OfficialTarget.season_folder_id == season_folder_id)
            & (OfficialTarget.stem_key == stem_key)
        )
        held = exists().where(name, OfficialTarget.slot_id == slot_id)
        try:
            async with self._savepoint():
                await self.session.execute(
                    delete(OfficialTarget)
                    .where(OfficialTarget.slot_id == slot_id, OfficialTarget.state == TargetState.CURRENT, ~name,
                           held)
                    .execution_options(synchronize_session=False)
                )
                result = await self.session.execute(
                    update(OfficialTarget)
                    .where(name, OfficialTarget.slot_id == slot_id)
                    .values(state=TargetState.CURRENT)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount != 1:
                    raise _Lost
        except (_Lost, IntegrityError):
            return False
        return True

    async def release_official_target(
        self, account_key: str, season_folder_id: str, stem_key: str, slot_id: int
    ) -> None:
        """Give back a reservation the slot did not use."""
        await self.session.execute(
            delete(OfficialTarget)
            .where(OfficialTarget.account_key == account_key, OfficialTarget.season_folder_id == season_folder_id,
                   OfficialTarget.stem_key == stem_key, OfficialTarget.slot_id == slot_id,
                   OfficialTarget.state == TargetState.RESERVED)
            .execution_options(synchronize_session=False)
        )

    # Operations

    async def open_op(
        self,
        plan: OpPlan,
        *,
        account_key: str,
        positions: Mapping[int, Position],
        shown_slot_version: Optional[int] = None,
        scopes: Mapping[int, PurgeScope] = {},
    ) -> Optional[LedgerOp]:
        """Write a planned op with all its steps and claim its slots and
        files, all or nothing. ``positions`` is where each file is now
        (parent id, name); a step's ``from`` is where the step before it left
        the file. ``scopes``: what the op may touch of a file, kept on its
        steps. None when a slot or file is claimed by another op. Raises
        ``ValueError`` for a file of another account or not in the ledger,
        and for an attempt of another account. The plan's kind, trigger,
        actions and placements are their enums (``OpPlan`` and ``StepPlan``
        convert values)."""
        await self._check_attempt_account(plan.attempt_id, account_key)
        own = 0
        for chunk in in_chunks(plan.file_refs):
            own += await self.session.scalar(
                select(func.count()).select_from(CloudFile)
                .where(CloudFile.id.in_(chunk), CloudFile.account_key == account_key)
            )
        if own != len(plan.file_refs):
            raise ValueError(f"an op of {account_key} names files of another account or none")
        op = LedgerOp(account_key=account_key, kind=plan.kind, trigger=plan.trigger,
                      attempt_id=plan.attempt_id, state=OpState.PLANNED, shown_slot_version=shown_slot_version)
        where = {ref: positions.get(ref, (None, None)) for ref in plan.file_refs}
        try:
            async with self._savepoint():
                self.session.add(op)
                await self.session.flush()
                for seq, step in enumerate(plan.steps, start=1):
                    from_parent, from_name = where[step.file_ref]
                    scope = scopes.get(step.file_ref)
                    self.session.add(LedgerStep(
                        op_id=op.id, seq=seq, file_ref=step.file_ref, action=step.action,
                        from_parent_id=from_parent, from_name=from_name, to_parent_id=step.to_parent,
                        to_name=step.to_name, to_placement=step.to_placement, required=step.required,
                        target_slot_id=step.target_slot_id, scope=None if scope is None else scope.text(),
                    ))
                    where[step.file_ref] = (step.to_parent, step.to_name)
                await self.session.flush()
                if not await self._claim(op.id, plan.slots, plan.file_refs):
                    raise _Lost
        except _Lost:
            return None
        return op

    async def open_purge(
        self, rows: Collection[CloudFile], *, account_key: str,
        approved: Mapping[int, tuple[Optional[SeasonScope], frozenset[str]]] = {},
    ) -> int:
        """Inside the turn that decides it: the PURGE of these files, with
        what it may touch frozen (``PurgeScope``); its ID. ``approved``: of
        each old video the owner bound, its confirm's scope and its season's
        rule paths now. The caller found every file and slot free."""
        plan = plan_purge([ledger_file(r) for r in rows])
        if isinstance(plan, Refused):
            raise ValueError(f"no purge of files {[r.id for r in rows]}: {plan.reason} {plan.detail}")
        op = await self.open_op(
            plan, account_key=account_key, positions={r.id: (r.seen_parent_id, r.seen_name) for r in rows},
            scopes={r.id: PurgeScope(Placement(r.placement), *approved.get(r.id, (None, frozenset())))
                    for r in rows})
        if op is None:
            raise LedgerWriteLost(f"another op took files {[r.id for r in rows]} or their episodes in the same turn")
        return op.id

    async def ops_holding(self, account_key: str, card_ids: Collection[int],
                          torrent_ids: Collection[int]) -> list[int]:
        """The unfinished ops of this account that hold a file of these
        torrents (of their attempts, or one a member of theirs names) or an
        episode one of them has a version of, or an episode of these cards'
        shows whose version has no torrent (a file the owner kept)."""
        shows = select(Bangumi.series_id).where(Bangumi.id.in_(list(card_ids)))
        held: set[int] = set((await self.session.execute(
            select(EpisodeSlot.op_id).join(SlotMember, SlotMember.slot_id == EpisodeSlot.id)
            .where(EpisodeSlot.op_id.is_not(None), SlotMember.torrent_id.is_(None),
                   EpisodeSlot.series_id.in_(shows)))).scalars())
        held.update(*(await self.ops_by_torrent(torrent_ids)).values())
        if not held:
            return []
        return sorted((await self.session.execute(
            select(LedgerOp.id).where(LedgerOp.id.in_(held), LedgerOp.account_key == account_key))).scalars())

    async def ops_by_torrent(self, torrent_ids: Collection[int]) -> dict[int, set[int]]:
        """By torrent, of any account: the unfinished ops that hold a file of
        it (of its attempts, or one a member of it names) or an episode it has
        a version of."""
        held: dict[int, set[int]] = {}
        for chunk in in_chunks(torrent_ids):
            for found in (
                select(SlotMember.torrent_id, EpisodeSlot.op_id).join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
                .where(EpisodeSlot.op_id.is_not(None), SlotMember.torrent_id.in_(chunk)),
                select(SlotMember.torrent_id, CloudFile.op_id).join(CloudFile, CloudFile.id == SlotMember.file_ref)
                .where(CloudFile.op_id.is_not(None), SlotMember.torrent_id.in_(chunk)),
                select(DownloadAttempt.torrent_id, CloudFile.op_id)
                .join(CloudFile, CloudFile.attempt_id == DownloadAttempt.id)
                .where(CloudFile.op_id.is_not(None), DownloadAttempt.torrent_id.in_(chunk)),
            ):
                for torrent_id, op_id in await self.session.execute(found.distinct()):
                    held.setdefault(torrent_id, set()).add(op_id)
        return held

    async def claim(self, op_id: int, *, slots: Collection[int], files: Collection[int]) -> bool:
        """Claim free slots and files for an op, all or none."""
        try:
            async with self._savepoint():
                if not await self._claim(op_id, slots, files):
                    raise _Lost
        except _Lost:
            return False
        return True

    async def _claim(self, op_id: int, slots: Collection[int], files: Collection[int]) -> bool:
        for model, ids in ((EpisodeSlot, slots), (CloudFile, files)):
            for chunk in in_chunks(ids):
                result = await self.session.execute(
                    update(model)
                    .where(model.id.in_(chunk), model.op_id.is_(None))
                    .values(op_id=op_id)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount != len(set(chunk)):
                    return False
        return True

    async def release_claims(self, op_id: int) -> None:
        """Free every slot and file the op holds. Raises ``LedgerWriteLost``
        when fewer rows were freed than it surely holds: each file of its
        steps (a step keeps its file's row), and each slot one of its
        official videos is in. A slot deleted meanwhile let go of its files,
        so it is not missed. Counted from ``ledger_step``, never from the
        claims: a read that misses a row misses its claim too."""
        files = await self.session.scalar(
            select(func.count(LedgerStep.file_ref.distinct())).where(LedgerStep.op_id == op_id))
        slots = await self.session.scalar(
            select(func.count(CloudFile.slot_id.distinct()))
            .join(LedgerStep, LedgerStep.file_ref == CloudFile.id)
            .where(LedgerStep.op_id == op_id, LedgerStep.compensates.is_(None),
                   LedgerStep.to_placement == Placement.OFFICIAL, LedgerStep.target_slot_id == CloudFile.slot_id,
                   CloudFile.kind == FileKind.VIDEO))
        for model, held in ((EpisodeSlot, slots), (CloudFile, files)):
            freed = (await self.session.execute(
                update(model).where(model.op_id == op_id).values(op_id=None)
                .execution_options(synchronize_session=False)
            )).rowcount
            if freed < held:
                raise LedgerWriteLost(f"op {op_id} freed {freed} of the {held} {model.__tablename__} rows it holds")

    async def get_op(self, op_id: int) -> Optional[LedgerOp]:
        return await self.session.get(LedgerOp, op_id, populate_existing=True)

    async def set_op_folder(self, op_id: int, placement: Placement, folder_id: str) -> bool:
        """Record the op's own ``prepared/`` or ``recovery/`` folder once:
        True when it is now ``folder_id`` (also when it already was)."""
        column = {Placement.PREPARED: LedgerOp.prepared_folder_id,
                  Placement.RECOVERY: LedgerOp.recovery_folder_id}[Placement(placement)]
        result = await self.session.execute(
            update(LedgerOp)
            .where(LedgerOp.id == op_id, (column.is_(None)) | (column == folder_id))
            .values({column.key: folder_id})
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def unfinished_ops(self) -> list[LedgerOp]:
        result = await self.session.execute(
            select(LedgerOp).where(LedgerOp.state.not_in(FINISHED_OP_STATES)).order_by(LedgerOp.id)
        )
        return list(result.scalars())

    async def placing_unfinished(self, attempt_id: int) -> bool:
        """Whether a PLACE or REPLACE of the attempt has not ended yet,
        stopped for the owner included."""
        return await self.session.scalar(select(exists().where(
            LedgerOp.attempt_id == attempt_id, LedgerOp.kind.in_([OpKind.PLACE, OpKind.REPLACE]),
            LedgerOp.state.not_in(FINISHED_OP_STATES))))

    async def inbox_rejections(self, refs: Iterable[Optional[int]]) -> dict[int, LedgerOp]:
        """The REJECT op of a release in the inbox that trashed each file, when
        it is the last op that trashed it; a file the owner later took back and
        then rejected from the shelf has none."""
        latest: dict[int, LedgerOp] = {}
        for chunk in in_chunks({r for r in refs if r is not None}):
            result = await self.session.execute(
                select(LedgerStep.file_ref, LedgerOp).join(LedgerOp, LedgerOp.id == LedgerStep.op_id)
                .where(LedgerStep.file_ref.in_(chunk), LedgerStep.action == StepAction.TRASH,
                       LedgerStep.state == StepState.VERIFIED)
                .order_by(LedgerStep.id))
            for ref, op in result.all():
                latest[ref] = op
        return {ref: op for ref, op in latest.items()
                if OpKind(op.kind) is OpKind.REJECT and op.attempt_id is not None}

    async def keeps_a_rejection(self, attempt_id: int) -> bool:
        """Whether a release of the attempt the owner rejected can still be
        taken back: its trashed files return to the folders they left."""
        refs = (await self.session.execute(
            select(CloudFile.id).join(SlotMember, SlotMember.file_ref == CloudFile.id)
            .where(CloudFile.attempt_id == attempt_id, CloudFile.placement == Placement.TRASH,
                   SlotMember.disposition == MemberDisposition.REJECTED))).scalars()
        return bool(await self.inbox_rejections(refs))

    async def advance(self, op_id: int, expected: OpState, new: OpState, **values) -> bool:
        """Move an op from ``expected`` to ``new``; a finished op frees its
        claims, or raises ``LedgerWriteLost`` (``release_claims``).
        ``committed`` only once the op has steps and every required
        one is verified or skipped (a PURGE skips a file the owner moved
        out of the library; no other op skips a step). ``expected`` and ``new`` are ``OpState`` or their
        values (``"committed"`` is ``OpState.COMMITTED`` and is checked as
        it); any other value raises ``ValueError``."""
        expected, new = OpState(expected), OpState(new)
        check_op_move(expected, new)
        _check_values(values)
        if new in FINISHED_OP_STATES:
            values.setdefault("finished_at", _now())
        unless = None
        if new is OpState.COMMITTED:
            unless = ~exists().where(LedgerStep.op_id == op_id) | exists().where(
                LedgerStep.op_id == op_id, LedgerStep.required.is_(True),
                LedgerStep.state.not_in([StepState.VERIFIED, StepState.SKIPPED]),
            )
        moved = await self._cas(LedgerOp, op_id, LedgerOp.state, expected, new, unless=unless, **values)
        if moved and new in FINISHED_OP_STATES:
            await self.release_claims(op_id)
        return moved

    async def steps(self, op_id: int) -> list[LedgerStep]:
        result = await self.session.execute(
            select(LedgerStep).where(LedgerStep.op_id == op_id).order_by(LedgerStep.seq)
        )
        return list(result.scalars())

    async def advance_step(
        self, step_id: int, expected: StepState, new: StepState, *, detail: Optional[str] = None
    ) -> bool:
        """Move a step from ``expected`` to ``new``. Raises ``ValueError``
        for ``verified`` (the enum or its value) and for a value that names
        no state: only ``verify_step`` verifies a step, together with what
        the cloud showed."""
        expected, new = StepState(expected), StepState(new)
        if new is StepState.VERIFIED:
            raise ValueError("a step is verified only by verify_step")
        return await self._advance_step(step_id, expected, new, detail=detail)

    async def set_sent_step_detail(self, step_id: int, detail: Optional[str]) -> bool:
        """Set a sent step's detail; False when the step is no longer sent."""
        return await self._cas(LedgerStep, step_id, LedgerStep.state, StepState.SENT, StepState.SENT,
                               detail=detail)

    async def _advance_step(
        self, step_id: int, expected: StepState, new: StepState, *, detail: Optional[str] = None
    ) -> bool:
        check_step_move(expected, new)
        return await self._cas(LedgerStep, step_id, LedgerStep.state, expected, new, detail=detail)

    async def _step_parent(self, step: LedgerStep) -> Optional[str]:
        """The folder a step puts its file in: its own, else its op's
        ``prepared/`` or ``recovery/`` folder."""
        if step.to_parent_id is not None:
            return step.to_parent_id
        column = {Placement.PREPARED: LedgerOp.prepared_folder_id,
                  Placement.RECOVERY: LedgerOp.recovery_folder_id}.get(Placement(step.to_placement))
        if column is None:
            return None
        return await self.session.scalar(select(column).where(LedgerOp.id == step.op_id))

    async def verify_step(self, step: LedgerStep, expected: StepState, *, parent_id: Optional[str],
                          name: Optional[str], seen: Seen = Seen.LIVE) -> bool:
        """The cloud showed the step's file as ``seen`` at ``(parent_id,
        name)``. When that is where the step puts it (``live`` there; for a
        trash step, ``trashed`` or ``confirmed_gone``), the step is verified
        and, in one savepoint, the file's placement, its slot
        (``target_slot_id``) and sighting follow it. False, with nothing
        written, when the step was not ``expected``, the file is somewhere
        else or still live after a trash step, or the database refuses the
        placement (another official video holds the slot). Raises
        ``LedgerWriteLost`` when the file's row was not changed: the step
        names it, so it is there."""
        expected, seen = StepState(expected), Seen(seen)
        placement = Placement(step.to_placement)
        if placement is Placement.TRASH:
            if seen not in (Seen.TRASHED, Seen.CONFIRMED_GONE):
                return False
        else:
            want = await self._step_parent(step)
            if (seen is not Seen.LIVE or want is None or parent_id != want
                    or (step.to_name is not None and name != step.to_name)):
                return False
        values = dict(placement=placement, seen=seen, seen_parent_id=parent_id, seen_name=name, seen_at=_now())
        if step.target_slot_id is not None:
            values["slot_id"] = step.target_slot_id
        try:
            async with self._savepoint():
                moved = await self.session.execute(
                    update(CloudFile).where(CloudFile.id == step.file_ref).values(**values)
                    .execution_options(synchronize_session=False)
                )
                if moved.rowcount != 1:
                    raise LedgerWriteLost(f"the {placement.value} place of file {step.file_ref} was not saved")
                if not await self._advance_step(step.id, expected, StepState.VERIFIED):
                    raise _Lost
        except (_Lost, IntegrityError):
            return False
        return True

    async def add_compensation(self, step: LedgerStep, *, to_placement: Placement) -> Optional[LedgerStep]:
        """A step that moves the file of ``step`` back where ``step`` found it.
        The database refuses it unless the file is already in the op."""
        to_placement = Placement(to_placement)
        seq = await self.session.scalar(select(func.max(LedgerStep.seq)).where(LedgerStep.op_id == step.op_id))
        action = StepAction.UNTRASH if StepAction(step.action) is StepAction.TRASH else StepAction.MOVE
        row = LedgerStep(
            op_id=step.op_id, seq=(seq or 0) + 1, file_ref=step.file_ref, action=action,
            from_parent_id=step.to_parent_id, from_name=step.to_name, to_parent_id=step.from_parent_id,
            to_name=step.from_name, to_placement=to_placement, required=step.required, compensates=step.id,
        )
        return row if await self._insert(row) else None

    # Legacy bind candidates

    async def save_candidate(
        self,
        slot_member_id: int,
        audit_state: AuditState,
        *,
        file_id: Optional[str] = None,
        name: Optional[str] = None,
        size: Optional[int] = None,
        parent_id: Optional[str] = None,
        evidence_note: Optional[str] = None,
    ) -> None:
        """What an audit found for a member with no file id: a candidate,
        never a binding."""
        audit_state = AuditState(audit_state)
        values = dict(
            slot_member_id=slot_member_id, audit_state=audit_state.value, candidate_file_id=file_id,
            candidate_name=name, candidate_size=size, candidate_parent_id=parent_id,
            evidence_note=evidence_note, audited_at=_now(),
        )
        statement = sqlite_insert(LegacyBindCandidate).values(values)
        await self.session.execute(statement.on_conflict_do_update(
            index_elements=["slot_member_id"],
            set_={key: statement.excluded[key] for key in values if key != "slot_member_id"},
        ))

    async def candidates(self, member_ids: Collection[int]) -> list[LegacyBindCandidate]:
        rows: list[LegacyBindCandidate] = []
        for chunk in in_chunks(member_ids):
            result = await self.session.execute(
                select(LegacyBindCandidate).where(LegacyBindCandidate.slot_member_id.in_(chunk))
            )
            rows.extend(result.scalars())
        return sorted(rows, key=lambda row: row.slot_member_id)
