"""A file that held an episode's official name, which the owner kept.

A tidy's PLACE stops ``name_taken`` when a file the ledger does not know
already holds the episode's official name in its Season folder. The owner's
discard (Needs you: keep the existing file, ``LedgerOps.discard``) rolls the
PLACE back and one REJECT trashes the download. The kept file still played
under the official name, but the episode had no official video in the
ledger: the card counted the episode missing (prod series 105: E02-E10 of 10
episodes kept so, the card showed 1/10) and the next release of it stopped
``name_taken`` again.

``NameHolders`` takes that file as the episode's official video, only once a
read of it by its ID proves it: live, a complete file and a video, in the
Season folder the PLACE stopped in, under the name the stop read, and that
folder still at the Season folder path of the episode's rules (``save_path``,
inside the library). In one queue turn, with the episode read
again (no official video, no active member, no op, the discard's REJECT
committed), the file is recorded ``official`` in the slot (a new
``legacy_known`` row, or the ``gone`` row the ledger kept of it), the slot
holds the name (``official_target`` current), and a member of no torrent
(``torrent_id`` NULL, migration 0024) is the slot's active member. The
discarded download keeps its own member, ``rejected``, and can still be
taken back.

Where the holder comes from: the stop's step detail (``name_taken: 'name'
(file ID) holds the name in folder``, the name a Python ``repr`` read back
with ``ast.literal_eval``); the op's own error is cleared when it rolls
back. Nothing is guessed: a slot with an official video, an active member,
an op, a member of no torrent already, a name another slot holds or
reserves, no Season folder path of its rules, or a holder the ledger holds
elsewhere or a member names, is left alone without a read.

The discard takes the file at once (``adopt``). The ledger tick
(``run_once``) takes the ones a discard from before this left, a few per
pass (``ADOPT_PER_PASS``), each pass starting after the slot the one before
it read last, so holders that cannot be read never keep the others waiting.
A read that cannot tell (not visible, a file still downloading, a folder
chain that cannot be read) waits for the next pass; one that shows the file
trashed, gone, moved, renamed, not a video or the folder no longer at the
Season folder path is written to the holder's row (``seen`` and ``seen_at``
after the discard's REJECT finished, ``placement`` gone), and that holder
is never read again.
"""

from __future__ import annotations

import ast
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.episode_versions import SINGLE_SHAPE
from module.domain.ledger_states import (
    CloudOrigin,
    FileKind,
    MemberBinding,
    MemberDisposition,
    OpKind,
    OpState,
    OpTrigger,
    Placement,
    Seen,
    StepState,
    TargetState,
)
from module.domain.media_types import file_kind, stem_key
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import CloudFile, LedgerOp, LedgerStep, OfficialTarget
from module.repositories.ledger import LedgerRepository
from module.services.downloader.cloud_drive import (
    CloudDrive,
    CloudEntry,
    DriveError,
    FileStat,
)
from module.services.ledger_executor import NAME_TAKEN
from module.services.legacy_scope import folder_chain, season_rule_paths

logger = logging.getLogger(__name__)

ADOPT_PER_PASS = 20
"""Holders one ledger tick reads at most."""

_read_after: dict[str, int] = {}
"""Per account, the slot the last pass of ``run_once`` read last."""

_STOP = re.compile(
    rf"^{NAME_TAKEN}: ('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\") \(([^()\s]+)\) holds the name in (\S+?)(?: \(|$)")
"""A required step's ``name_taken`` stop: the name read, its file ID and the
folder (``LedgerExecutor._check_name``, then ``_stop``'s ``(writes)``)."""


def _literal(quoted: str) -> Optional[str]:
    """The Python ``repr`` of a str back to the str; None for anything else."""
    try:
        value = ast.literal_eval(quoted)
    except (ValueError, SyntaxError):
        return None
    return value if isinstance(value, str) else None


def holder_of(detail: Optional[str]) -> Optional[tuple[str, str, str]]:
    """``(name, file ID, folder ID)`` of the file a ``name_taken`` step read
    under its name; None for any other detail."""
    found = _STOP.match(detail or "")
    if found is None:
        return None
    name = _literal(found.group(1))
    if name is None:
        return None
    return name, found.group(2), found.group(3)


class Outcome(str, Enum):
    ADOPTED = "adopted"
    WAITING = "waiting"
    NOT_ADOPTED = "not_adopted"
    NONE = "none"
    """Nothing to take: no discarded stop of the slot is left to read."""


@dataclass(frozen=True)
class Holder:
    """The file one discarded PLACE stopped on, and the slot it was for."""

    slot_id: int
    place_op_id: int
    reject_op_id: int
    reject_finished_at: datetime
    file_id: str
    name: str
    season_id: str
    official_name: str
    """The step's name (official stem and the download's extension)."""
    season_paths: tuple[str, ...]
    """The Season folder paths of the episode's rules inside the library."""


class _Changed(Exception):
    """The episode or the holder changed between the read and the turn."""


def _naive(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is None or moment.tzinfo is None:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


class NameHolders:
    """Takes the files the owner kept over a discarded download as their
    episodes' official videos, for one drive's account."""

    def __init__(self, session: AsyncSession, drive: CloudDrive, *, library_path: str):
        self.session = session
        self.drive = drive
        self.library = library_path.rstrip("/") or "/"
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

    async def run_once(self, limit: int = ADOPT_PER_PASS) -> dict[Outcome, int]:
        """The ledger tick: read up to ``limit`` holders and take each one a
        read proves, starting after the slot the pass before read last."""
        counts = {outcome: 0 for outcome in Outcome}
        account = self.drive.account_key
        async with downloader_lane():
            async with self._turn():
                holders = await self._holders()
            after = _read_after.get(account, 0)
            holders.sort(key=lambda h: (h.slot_id <= after, h.slot_id))
            for holder in holders[:limit]:
                _read_after[account] = holder.slot_id
                try:
                    outcome = await self._take(holder)
                except DriveError as e:
                    logger.warning("[name-holder] slot %s waits: %s", holder.slot_id, e)
                    outcome = Outcome.WAITING
                counts[outcome] += 1
        return counts

    async def adopt(self, slot_id: int) -> Outcome:
        """Right after the owner's discard of a PLACE of ``slot_id``."""
        async with downloader_lane():
            async with self._turn():
                holders = await self._holders(slot_id)
            if not holders:
                return Outcome.NONE
            return await self._take(holders[0])

    async def _take(self, holder: Holder) -> Outcome:
        """Out of the queue, in the lane: read the holder, then record what
        the read proves in one turn with the episode read again."""
        found = await self.drive.stat(holder.file_id)
        if found.seen is Seen.NOT_VISIBLE:
            logger.info("[name-holder] slot %s: file %s cannot be read now", holder.slot_id, holder.file_id)
            return Outcome.WAITING
        why = self._why_not(holder, found)
        if why is None and not found.entry.complete:
            logger.info("[name-holder] slot %s: file %s is still downloading", holder.slot_id, holder.file_id)
            return Outcome.WAITING
        if why is None:
            chain = await folder_chain(self.drive, holder.season_id)
            if chain is None:
                logger.info("[name-holder] slot %s: folder %s cannot be read now", holder.slot_id, holder.season_id)
                return Outcome.WAITING
            if chain.broken:
                why = f"its folder {holder.season_id} is gone"
            elif not any(chain.is_at(path) for path in holder.season_paths):
                why = f"its folder {holder.season_id} reads at {chain.path!r}, not at {list(holder.season_paths)}"
        try:
            async with self._turn():
                if holder not in await self._holders(holder.slot_id):
                    raise _Changed
                if why is not None:
                    await self._note(holder, found)
                else:
                    await self._bind(holder, found.entry)
        except _Changed:
            logger.info("[name-holder] slot %s changed while file %s was read; read again later",
                        holder.slot_id, holder.file_id)
            return Outcome.WAITING
        if why is not None:
            logger.warning("[name-holder] slot %s: file %s is not taken: %s", holder.slot_id, holder.file_id, why)
            return Outcome.NOT_ADOPTED
        logger.info("[name-holder] slot %s: file %s (%r) is its official video now", holder.slot_id,
                    holder.file_id, holder.name)
        return Outcome.ADOPTED

    @staticmethod
    def _why_not(holder: Holder, found: FileStat) -> Optional[str]:
        """Why the read shows the holder unfit for good; None when it does
        not (a file still downloading is left to the caller)."""
        entry = found.entry
        if found.seen is not Seen.LIVE or entry is None:
            return f"it reads {found.seen.value}"
        if entry.file_id != holder.file_id or entry.is_folder:
            return "it is not a file"
        if entry.parent_id != holder.season_id:
            return f"it moved to {entry.parent_id}"
        if entry.name != holder.name or stem_key(entry.name) != stem_key(holder.official_name):
            return f"it is named {entry.name!r} now"
        if file_kind(entry.name, entry.mime_type) is not FileKind.VIDEO:
            return "it is not a video"
        return None

    # Inside a turn

    async def _holders(self, slot_id: Optional[int] = None) -> list[Holder]:
        """The holders still to read: per episode with no official video, no
        active member and no op, its newest PLACE that stopped
        ``name_taken`` on its official video and that the owner discarded
        (rolled back, then a REJECT of its files committed), whose holder
        nothing in the ledger holds or names and no read since the discard
        showed unfit."""
        account = self.drive.account_key
        stmt = (
            select(LedgerStep, LedgerOp.id)
            .join(LedgerOp, LedgerOp.id == LedgerStep.op_id)
            .join(EpisodeSlot, EpisodeSlot.id == LedgerStep.target_slot_id)
            .where(LedgerOp.account_key == account, LedgerOp.kind == OpKind.PLACE,
                   LedgerOp.state == OpState.ROLLED_BACK, LedgerStep.to_placement == Placement.OFFICIAL,
                   LedgerStep.state == StepState.FAILED, LedgerStep.compensates.is_(None),
                   LedgerStep.detail.startswith(f"{NAME_TAKEN}: ", autoescape=True),
                   EpisodeSlot.active_member_id.is_(None), EpisodeSlot.op_id.is_(None))
            .order_by(LedgerStep.target_slot_id, LedgerOp.id.desc())
        )
        if slot_id is not None:
            stmt = stmt.where(LedgerStep.target_slot_id == slot_id)
        newest: dict[int, tuple[LedgerStep, int]] = {}
        for step, op_id in (await self.session.execute(stmt)).all():
            newest.setdefault(step.target_slot_id, (step, op_id))
        holders = []
        for step, op_id in newest.values():
            holder = await self._holder(step, op_id)
            if holder is not None:
                holders.append(holder)
        return holders

    async def _holder(self, step: LedgerStep, op_id: int) -> Optional[Holder]:
        account, slot_id = self.drive.account_key, step.target_slot_id
        read = holder_of(step.detail)
        if read is None or read[2] != step.to_parent_id or not step.to_name:
            return None
        name, file_id, season_id = read
        video = await self.session.get(CloudFile, step.file_ref, populate_existing=True)
        if video is None or FileKind(video.kind) is not FileKind.VIDEO:
            return None
        mine = aliased(LedgerStep)
        reject = await self.session.scalar(
            select(LedgerOp)
            .where(LedgerOp.account_key == account, LedgerOp.kind == OpKind.REJECT,
                   LedgerOp.trigger == OpTrigger.OWNER, LedgerOp.state == OpState.COMMITTED, LedgerOp.id > op_id,
                   exists().where(mine.op_id == LedgerOp.id, mine.file_ref == step.file_ref))
            .order_by(LedgerOp.id).limit(1))
        if reject is None or reject.finished_at is None:
            return None
        official = await self.session.scalar(select(CloudFile.id).where(
            CloudFile.slot_id == slot_id, CloudFile.kind == FileKind.VIDEO,
            CloudFile.placement == Placement.OFFICIAL).limit(1))
        if official is not None:
            return None
        if await self._kept_member(slot_id):
            return None
        slot = await self.session.get(EpisodeSlot, slot_id, populate_existing=True)
        if slot is None:
            return None
        paths = tuple(sorted(await season_rule_paths(self.session, slot.series_id, slot.season, self.library)))
        if not paths:
            return None
        key = stem_key(step.to_name)
        target = await self.session.get(OfficialTarget, (account, season_id, key), populate_existing=True)
        if target is not None and target.slot_id != slot_id:
            return None
        reserved = await self.session.scalar(select(OfficialTarget.stem_key).where(
            OfficialTarget.slot_id == slot_id, OfficialTarget.state == TargetState.RESERVED,
            ~((OfficialTarget.account_key == account) & (OfficialTarget.season_folder_id == season_id)
              & (OfficialTarget.stem_key == key))).limit(1))
        if reserved is not None:
            return None
        if await self.session.scalar(select(SlotMember.id).where(SlotMember.cloud_file_id == file_id).limit(1)):
            return None
        row = await self.repo.file_by_cloud_id(account, file_id)
        if row is not None:
            if (Placement(row.placement) is not Placement.GONE or row.op_id is not None
                    or row.slot_id is not None):
                return None
            if await self.session.scalar(select(SlotMember.id).where(SlotMember.file_ref == row.id).limit(1)):
                return None
            seen_at, finished = _naive(row.seen_at), _naive(reject.finished_at)
            if seen_at is not None and finished is not None and seen_at >= finished:
                return None
        return Holder(slot_id, op_id, reject.id, reject.finished_at, file_id, name, season_id, step.to_name, paths)

    async def _kept_member(self, slot_id: int) -> bool:
        """Whether the slot has a member of no torrent already: the unique
        ``(slot_id, torrent_id, file_path)`` lets NULL torrents repeat."""
        return await self.session.scalar(select(SlotMember.id).where(
            SlotMember.slot_id == slot_id, SlotMember.torrent_id.is_(None)).limit(1)) is not None

    async def _note(self, holder: Holder, found: FileStat) -> None:
        """What a read showed of a holder that is not taken, so it is never
        read again for this discard: on its ``gone`` row, or on a new one."""
        account = self.drive.account_key
        parent, name = found.position
        row = await self.repo.file_by_cloud_id(account, holder.file_id)
        if row is None:
            entry = found.entry
            row = await self.repo.record_file(
                account_key=account, file_id=holder.file_id, origin=CloudOrigin.LEGACY_KNOWN,
                kind=file_kind(name or holder.name, entry.mime_type if entry else None), placement=Placement.GONE,
                size=entry.size if entry else None, mime_type=entry.mime_type if entry else None,
                parent_id=parent, name=name)
            if row is None:
                raise _Changed
        await self.repo.record_seen(row.id, found.seen, parent_id=parent, name=name)

    async def _bind(self, holder: Holder, entry: CloudEntry) -> None:
        """The holder is the slot's official video: its name, its ledger row
        and a member of no torrent, active; all or nothing."""
        account, slot_id = self.drive.account_key, holder.slot_id
        slot = await self.session.get(EpisodeSlot, slot_id, populate_existing=True)
        if (slot is None or slot.active_member_id is not None or slot.op_id is not None
                or await self._kept_member(slot_id)):
            raise _Changed
        key = stem_key(holder.official_name)
        if not (await self.repo.reserve_official_target(account, holder.season_id, key, slot_id)
                and await self.repo.settle_official_target(account, holder.season_id, key, slot_id)):
            raise _Changed
        now = datetime.now(timezone.utc)
        row = await self.repo.file_by_cloud_id(account, holder.file_id)
        if row is None:
            row = await self.repo.record_file(
                account_key=account, file_id=holder.file_id, origin=CloudOrigin.LEGACY_KNOWN, kind=FileKind.VIDEO,
                placement=Placement.OFFICIAL, slot_id=slot_id, size=entry.size, mime_type=entry.mime_type,
                parent_id=holder.season_id, name=entry.name)
            if row is None:
                raise _Changed
            file_ref = row.id
        else:
            file_ref = row.id
            moved = await self.session.execute(
                update(CloudFile)
                .where(CloudFile.id == file_ref, CloudFile.placement == Placement.GONE, CloudFile.op_id.is_(None),
                       CloudFile.slot_id.is_(None))
                .values(placement=Placement.OFFICIAL, slot_id=slot_id, kind=FileKind.VIDEO, size=entry.size,
                        mime_type=entry.mime_type, seen=Seen.LIVE, seen_parent_id=holder.season_id,
                        seen_name=entry.name, seen_at=now)
                .execution_options(synchronize_session=False))
            if moved.rowcount != 1:
                raise _Changed
        if await self.session.scalar(select(SlotMember.id).where(SlotMember.file_ref == file_ref).limit(1)):
            raise _Changed
        title_key = await self.session.scalar(select(SlotMember.title_key).where(
            SlotMember.slot_id == slot_id).order_by(SlotMember.id).limit(1))
        member = SlotMember(
            slot_id=slot_id, torrent_id=None, file_path="", release_version=1, version_marked=False,
            title_key=title_key or slot.official_name, episode_token=None, group_key="", shape=SINGLE_SHAPE,
            file_size=entry.size, file_state=MemberFileState.READY, cloud_file_id=holder.file_id,
            first_seen_at=now, file_ref=file_ref, binding=MemberBinding.VERIFIED,
            disposition=MemberDisposition.KEPT)
        self.session.add(member)
        await self.session.flush()
        active = await self.session.execute(
            update(EpisodeSlot)
            .where(EpisodeSlot.id == slot_id, EpisodeSlot.active_member_id.is_(None), EpisodeSlot.op_id.is_(None))
            .values(active_member_id=member.id,
                    lineage_member_id=func.coalesce(EpisodeSlot.lineage_member_id, member.id),
                    version=EpisodeSlot.version + 1, updated_at=now)
            .execution_options(synchronize_session=False))
        if active.rowcount != 1:
            raise _Changed
