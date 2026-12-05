"""Version swaps from before the file ledger: shown, probed, and put back
only when the owner asks.

``VersionSwapService`` never runs with PikPak, so a swap row of before the
ledger is never resumed. A failed one may still hold the file it retired
(``retired_file_id``: prod's ``version_swap.id=1`` failed ``name_taken``
after it trashed the old official video). The owner sees every row here,
read-only; for such a leftover:

* ``probe`` reads, and writes nothing: the retired file by its ID, the
  episode's Season folder listed in full, and what holds the official
  name's stem there. The Season folder is the one the ledger's official
  files of the same season sit in; while the ledger has none (a season
  only migration 0020 carried over), the one folder at the season's path
  of the episode's rules, found by ``find_folder`` (read, never made). A
  retired file in the trash is safe to take back only when the drive
  shows it trashed from that folder, under a name with a media
  extension. It says whether a restore is safe now and why not.
* ``restore`` is the owner's one click: only when a probe right before it
  is safe, the retired file goes back from the trash into the Season
  folder under the official name by a RESTORE op (``plan_legacy_restore``,
  ``ledger_op.legacy_swap_id``) that believes only ``stat``; once verified
  it is the slot's official video again, and the commit of that op notes
  the restore on the swap row in the same turn, whichever run finishes it
  (this request or a later tick). Nothing here runs by itself.
* ``dismiss`` is the owner's other click: "leave it". It writes
  ``error_code='dismissed_by_owner'`` on the swap row and nothing else; the
  retired file stays wherever PikPak keeps it, and no restore is offered
  any more.

A failed swap is settled, and listed in History only, once a later swap of
the same episode finished (``done``) or the episode's official version is
already the one it switched to (prod's ``version_swap.id=1``, failed
``name_taken`` and followed three minutes later by ``id=4`` to the same
release): its retired file is an old version the episode no longer needs.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.inbox_paths import clean_cloud_path
from module.domain.ledger_plan import Refused, SlotTarget, plan_legacy_restore
from module.domain.ledger_states import (
    CloudOrigin,
    FileKind,
    MemberBinding,
    OpState,
    Placement,
    Seen,
)
from module.domain.media_types import file_kind, known_extension
from module.domain.models.episode_version import (
    EpisodeSlot,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.ledger import CloudFile, LedgerOp
from module.domain.models.torrent import Torrent
from module.repositories.ledger import LedgerRepository
from module.services.downloader.cloud_drive import CloudDrive, DriveError
from module.services.ledger_executor import (
    RESTORED_BY_OWNER,
    LedgerExecutor,
    OpRefused,
    Reservation,
    folder_under_root,
    stem_key,
)
from module.services.ledger_ops import Decision, Result, ledger_file
from module.services.legacy_scope import season_rule_paths

logger = logging.getLogger(__name__)

RESTORED = RESTORED_BY_OWNER
DISMISSED = "dismissed_by_owner"
SETTLED_BY_OWNER = (RESTORED, DISMISSED)


def is_leftover(swap: VersionSwap) -> bool:
    """A failed swap that still holds the file it retired."""
    return SwapStep(swap.step) is SwapStep.FAILED and bool(swap.retired_file_id)


def superseded_by(swap: VersionSwap, swaps: Iterable[VersionSwap], slot: Optional[EpisodeSlot]) -> Optional[str]:
    """Why a failed swap no longer needs the owner: ``later_swap_done:<id>``
    when a later swap of its episode finished, ``target_in_place`` when the
    episode's official version is the one it switched to; else None."""
    if SwapStep(swap.step) is not SwapStep.FAILED:
        return None
    for later in swaps:
        if later.slot_id == swap.slot_id and later.id > swap.id and SwapStep(later.step) is SwapStep.DONE:
            return f"later_swap_done:{later.id}"
    if slot is not None and swap.to_member_id is not None and slot.active_member_id == swap.to_member_id:
        return "target_in_place"
    return None


def unsettled_swap_clauses() -> tuple:
    """``superseded_by`` and the owner's restore or dismiss as SQL over
    ``VersionSwap``: a swap row none of them settled."""
    later = aliased(VersionSwap)
    return (
        VersionSwap.error_code.is_distinct_from(RESTORED),
        VersionSwap.error_code.is_distinct_from(DISMISSED),
        ~exists().where(later.slot_id == VersionSwap.slot_id, later.id > VersionSwap.id,
                        later.step == SwapStep.DONE),
        ~exists().where(EpisodeSlot.id == VersionSwap.slot_id, VersionSwap.to_member_id.is_not(None),
                        EpisodeSlot.active_member_id == VersionSwap.to_member_id),
    )


def open_leftover(swap: VersionSwap, swaps: Iterable[VersionSwap], slot: Optional[EpisodeSlot]) -> bool:
    """A leftover the owner still has to settle: not restored or dismissed,
    and not superseded."""
    return (is_leftover(swap) and swap.error_code not in SETTLED_BY_OWNER
            and superseded_by(swap, swaps, slot) is None)


def _iso(value) -> Optional[str]:
    return value.isoformat() if value else None


def swap_json(swap: VersionSwap, slot: Optional[EpisodeSlot], swaps: Iterable[VersionSwap] = ()) -> dict[str, Any]:
    swaps = list(swaps)
    leftover = open_leftover(swap, swaps, slot)
    return {
        "swap_id": swap.id, "slot_id": swap.slot_id,
        "episode_key": slot.episode_key if slot else None,
        "official_name": slot.official_name if slot else None,
        "from_member_id": swap.from_member_id, "to_member_id": swap.to_member_id,
        "trigger": SwapTrigger(swap.trigger).value, "step": SwapStep(swap.step).value,
        "error_code": swap.error_code, "error_detail": swap.error_detail,
        "retired_file_id": swap.retired_file_id, "retired_action": swap.retired_action,
        "leftover": leftover,
        "superseded_by": superseded_by(swap, swaps, slot) if is_leftover(swap) else None,
        "created_at": _iso(swap.created_at), "finished_at": _iso(swap.finished_at),
        "actions": ["probe", "restore", "dismiss"] if leftover else [],
    }


async def list_swaps(session: AsyncSession) -> list[dict[str, Any]]:
    """Every version swap row, newest first; reads only the database."""
    swaps = list((await session.execute(select(VersionSwap).order_by(VersionSwap.id.desc()))).scalars())
    slots = {s.id: s for s in (await session.execute(
        select(EpisodeSlot).where(EpisodeSlot.id.in_({w.slot_id for w in swaps})))).scalars()} if swaps else {}
    return [swap_json(w, slots.get(w.slot_id), swaps) for w in swaps]


@dataclass
class Probe:
    swap_id: int
    safe: bool
    reason: str
    retired_file_id: Optional[str] = None
    retired_seen: Optional[str] = None
    retired_parent_id: Optional[str] = None
    retired_name: Optional[str] = None
    season_folder_id: Optional[str] = None
    official_name: Optional[str] = None
    restore_name: Optional[str] = None
    holders: list[dict[str, Any]] = field(default_factory=list)

    def json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class _Swap:
    id: int
    slot_id: int
    retired_file_id: str
    from_member_id: Optional[int]
    official_name: str
    series_id: int
    season: int
    extension: Optional[str]
    season_path: Optional[str] = None
    """The one Season folder path the episode's rules name inside the library, if one."""


class LegacySwaps:
    def __init__(self, session: AsyncSession, drive: CloudDrive, *, library_path: str,
                 inbox: Optional[str] = None, executor: Optional[LedgerExecutor] = None):
        self.session = session
        self.drive = drive
        self.repo = LedgerRepository(session)
        self.library = clean_cloud_path(library_path)
        self.executor = executor or LedgerExecutor(session, drive, library_path=library_path, inbox=inbox)

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        async with serialized(self.session):
            try:
                yield
            except BaseException:
                await self.session.rollback()
                raise
            await self.session.commit()

    async def _read(self, swap_id: int) -> tuple[Optional[_Swap], list[str], str]:
        """The leftover swap, the ledger's known folders of its season (by
        file ID) and its rules' Season folder path, or why there is nothing
        to probe."""
        swap = await self.session.get(VersionSwap, swap_id, populate_existing=True)
        if swap is None:
            return None, [], "not_found"
        if not is_leftover(swap) or swap.error_code in SETTLED_BY_OWNER:
            return None, [], "nothing_to_restore"
        slot = await self.session.get(EpisodeSlot, swap.slot_id, populate_existing=True)
        if slot is None:
            return None, [], "episode_gone"
        others = list((await self.session.execute(
            select(VersionSwap).where(VersionSwap.slot_id == swap.slot_id))).scalars())
        if superseded_by(swap, others, slot) is not None:
            return None, [], "superseded"
        extension = None
        if swap.from_member_id is not None:
            member = await self.session.get(SlotMember, swap.from_member_id, populate_existing=True)
            torrent = None if member is None else await self.session.get(Torrent, member.torrent_id)
            for name in (member.file_path if member else None, torrent.name if torrent else None):
                extension = extension or (known_extension(name) if name else None)
        season_slots = select(EpisodeSlot.id).where(EpisodeSlot.series_id == slot.series_id,
                                                    EpisodeSlot.season == slot.season)
        parents = list((await self.session.execute(
            select(CloudFile.seen_parent_id).where(
                CloudFile.account_key == self.drive.account_key, CloudFile.slot_id.in_(season_slots),
                CloudFile.placement == Placement.OFFICIAL, CloudFile.seen_parent_id.is_not(None))
            .distinct())).scalars())
        return (_Swap(swap.id, slot.id, swap.retired_file_id, swap.from_member_id, slot.official_name,
                      slot.series_id, slot.season, extension, await self._season_path(slot)), parents, "")

    async def _season_path(self, slot: EpisodeSlot) -> Optional[str]:
        """The Season folder path of the episode's rules (``save_path``),
        when the rules of its series and season name exactly one inside the
        library."""
        paths = await season_rule_paths(self.session, slot.series_id, slot.season, self.library)
        return paths.pop() if len(paths) == 1 else None

    async def probe(self, swap_id: int) -> Probe:
        """Read the leftover's retired file and its Season folder; write nothing."""
        async with self._turn():
            swap, parents, why = await self._read(swap_id)
        if swap is None:
            return Probe(swap_id, False, why)
        return await self._probe(swap, parents)

    async def _probe(self, swap: _Swap, parents: list[str]) -> Probe:
        found = await self.drive.stat(swap.retired_file_id)
        probe = Probe(swap.id, False, "", swap.retired_file_id, found.seen.value, *found.position,
                      official_name=swap.official_name)
        if len(set(parents)) > 1:
            probe.reason = "season_folders_disagree"
            return probe
        season = parents[0] if parents else await self._season_by_path(swap)
        if season is None:
            probe.reason = "season_folder_unknown"
            return probe
        probe.season_folder_id = season
        inside = await folder_under_root(self.drive, season, self.library)
        if inside is None:
            probe.reason = "season_folder_not_visible"
            return probe
        if not inside:
            probe.reason = "season_folder_outside_library"
            return probe
        extension = known_extension(found.entry.name) if found.entry is not None else swap.extension
        if not extension:
            probe.reason = "extension_unknown"
            return probe
        if file_kind(extension) is not FileKind.VIDEO:
            probe.reason = "not_a_video"
            return probe
        probe.restore_name = f"{swap.official_name}{extension}"
        listing = await self.drive.children(season)
        if not listing.exhaustive:
            probe.reason = "season_folder_not_listed_in_full"
            return probe
        key = stem_key(probe.restore_name)
        probe.holders = [
            {"file_id": e.file_id, "name": e.name} for _, e in listing.entries
            if not e.is_folder and e.file_id != swap.retired_file_id and (
                e.name == probe.restore_name or (
                    stem_key(e.name) == key
                    and file_kind(e.name, e.mime_type) in (FileKind.VIDEO, FileKind.UNKNOWN)))
        ]
        if found.seen is Seen.NOT_VISIBLE:
            probe.reason = "retired_file_not_visible"
        elif found.seen is Seen.CONFIRMED_GONE:
            probe.reason = "retired_file_gone"
        elif found.seen is Seen.LIVE and found.entry is not None and found.entry.parent_id != season:
            probe.reason = "retired_file_live_elsewhere"
        elif found.seen is Seen.TRASHED and (found.entry is None or not found.entry.parent_id):
            probe.reason = "retired_file_parent_unknown"
        elif found.seen is Seen.TRASHED and found.entry.parent_id != season:
            probe.reason = "retired_file_trashed_elsewhere"
        elif probe.holders:
            probe.reason = "official_name_taken"
        else:
            probe.safe, probe.reason = True, ("retired_file_in_trash" if found.seen is Seen.TRASHED
                                              else "retired_file_already_back")
        return probe

    async def _season_by_path(self, swap: _Swap) -> Optional[str]:
        """The ID of the one folder at the rules' Season folder path, read
        level by level and never made; None when there is no such path or
        folder, or a level cannot be read in full."""
        if swap.season_path is None:
            return None
        try:
            return await self.drive.find_folder(swap.season_path)
        except DriveError as e:
            logger.info("[legacy-swap] swap %s: %s cannot be read: %s", swap.id, swap.season_path, e)
            return None

    async def dismiss(self, swap_id: int) -> Decision:
        """The owner leaves a leftover as it is: only the swap row is noted
        (``dismissed_by_owner``), in one queue turn. Nothing in the cloud is
        read or written; a restore op of the swap still open refuses it."""
        action = "dismiss_legacy_swap"
        async with self._turn():
            swap = await self.session.get(VersionSwap, swap_id, populate_existing=True)
            if swap is None:
                return Decision(action, Result.REFUSED, code="not_found")
            if not is_leftover(swap) or swap.error_code in SETTLED_BY_OWNER:
                return Decision(action, Result.REFUSED, swap.slot_id, code="nothing_to_dismiss")
            open_op = await self.session.scalar(
                select(LedgerOp.id).where(LedgerOp.legacy_swap_id == swap_id,
                                          LedgerOp.state.not_in([OpState.COMMITTED, OpState.ROLLED_BACK])).limit(1))
            if open_op is not None:
                return Decision(action, Result.CONFLICT, swap.slot_id, op_id=open_op, code="op_in_flight",
                                detail=f"op {open_op} is restoring this swap's file")
            noted = await self.session.execute(
                update(VersionSwap).where(VersionSwap.id == swap_id, VersionSwap.step == SwapStep.FAILED,
                                          VersionSwap.error_code.is_distinct_from(RESTORED),
                                          VersionSwap.error_code.is_distinct_from(DISMISSED))
                .values(error_code=DISMISSED).execution_options(synchronize_session=False))
            if noted.rowcount != 1:
                return Decision(action, Result.CONFLICT, swap.slot_id, code="changed")
            slot_id, member_id = swap.slot_id, swap.from_member_id
        logger.info("[legacy-swap] swap %s dismissed by the owner", swap_id)
        return Decision(action, Result.DONE, slot_id, member_id)

    async def restore(self, swap_id: int) -> tuple[Decision, Probe]:
        """The owner's one click: a fresh probe, then, only when it is safe,
        one RESTORE op that takes the retired file back by its ID."""
        action = "restore_legacy_swap"
        async with downloader_lane():
            async with self._turn():
                swap, parents, why = await self._read(swap_id)
            if swap is None:
                return Decision(action, Result.REFUSED, code=why), Probe(swap_id, False, why)
            probe = await self._probe(swap, parents)
            if not probe.safe:
                return Decision(action, Result.REFUSED, swap.slot_id, swap.from_member_id, code=probe.reason), probe
            async with self._turn():
                opened = await self._open(swap, probe)
            if isinstance(opened, Decision):
                return opened, probe
            state = await self.executor.run(opened)
        result = {OpState.COMMITTED: Result.DONE, OpState.NEEDS_OWNER: Result.NEEDS_OWNER}.get(state, Result.WAITING)
        logger.info("[legacy-swap] swap %s restored by op %s: %s", swap.id, opened, state)
        return Decision(action, result, swap.slot_id, swap.from_member_id, op_id=opened,
                        op_state=state.value if state else None), probe

    async def _open(self, swap: _Swap, probe: Probe):
        action = "restore_legacy_swap"
        again, _, why = await self._read(swap.id)
        if again is None:
            return Decision(action, Result.CONFLICT, code=why)
        slot = await self.session.get(EpisodeSlot, swap.slot_id, populate_existing=True)
        if slot.op_id is not None:
            return Decision(action, Result.CONFLICT, slot.id, code="op_in_flight")
        member = None if swap.from_member_id is None else await self.session.get(
            SlotMember, swap.from_member_id, populate_existing=True)
        if member is None or member.slot_id != slot.id:
            return Decision(action, Result.REFUSED, slot.id, code="replaced_version_gone")
        if slot.active_member_id not in (None, member.id):
            return Decision(action, Result.REFUSED, slot.id, member.id, code="episode_has_another_version")
        row = await self.repo.file_by_cloud_id(self.drive.account_key, swap.retired_file_id)
        if row is None:
            row = await self.repo.record_file(
                account_key=self.drive.account_key, file_id=swap.retired_file_id, origin=CloudOrigin.LEGACY_KNOWN,
                kind=FileKind.VIDEO, placement=Placement.TRASH, slot_id=slot.id, parent_id=probe.retired_parent_id,
                name=probe.retired_name)
        if row is None or Placement(row.placement) is not Placement.TRASH or row.slot_id != slot.id \
                or row.op_id is not None:
            return Decision(action, Result.REFUSED, slot.id, member.id, code="ledger_disagrees")
        target = SlotTarget(slot.id, slot.official_name, probe.season_folder_id, "")
        plan = plan_legacy_restore(target, ledger_file(row), probe.restore_name)
        if isinstance(plan, Refused):
            return Decision(action, Result.REFUSED, slot.id, member.id, code=plan.reason, detail=plan.detail)
        row_id, member_id = row.id, member.id

        async def bind(repo: LedgerRepository, op_id: int) -> bool:
            await self.session.execute(update(LedgerOp).where(LedgerOp.id == op_id)
                                       .values(legacy_swap_id=swap.id).execution_options(synchronize_session=False))
            bound = await self.session.get(SlotMember, member_id, populate_existing=True)
            bound.file_ref = row_id
            bound.binding = MemberBinding.VERIFIED
            await self.session.flush()
            return True

        try:
            return await self.executor.open_op_in_turn(
                plan, positions={row_id: (probe.retired_parent_id, probe.retired_name)},
                reservations=[Reservation(probe.season_folder_id, slot.official_name, slot.id)], prepare=bind)
        except OpRefused as refused:
            await self.session.rollback()
            return Decision(action, Result.CONFLICT, slot.id, member_id, code="op_in_flight", detail=str(refused))
