"""Episode slots, their members and version swaps.

Writes that race with another writer are conditional: a slot's pointers
change only at the slot version the caller read, and a swap moves only from
the step the caller saw. A False return means someone else changed it first.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from typing import NamedTuple, Optional

from sqlalchemy import Select, bindparam, delete, desc, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload

from module.domain.episode_versions import (
    EpisodeKey,
    HoldKind,
    HoldReason,
    ReleaseFacts,
    RuleState,
    SlotView,
    hold_kind,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    GONE_FILE_STATES,
    WITHDRAWN,
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.torrent import Torrent, TorrentState
from module.domain.release_seats import PINNED_BEFORE_DETAIL, Seat, SeatedSlot
from module.repositories.batching import in_chunks

_INSERT_CHUNK = 500


class _PinnedElsewhere(Exception):
    """Rolls back the savepoint of a swap whose slot is pinned to another member."""


class MarkedRelease(NamedTuple):
    """A release in use whose own name has a vN mark."""

    official_name: str
    folder: str
    torrent_id: int
    info_hash: str


def _chunks(rows: list[dict]) -> list[list[dict]]:
    """Rows in groups small enough for one multi-row INSERT's bound parameters."""
    return [rows[i : i + _INSERT_CHUNK] for i in range(0, len(rows), _INSERT_CHUNK)]


def release_facts(member: SlotMember) -> ReleaseFacts:
    return ReleaseFacts(
        member_id=member.id,
        group_key=member.group_key,
        title_key=member.title_key,
        episode_token=member.episode_token,
        shape=member.shape,
        release_version=member.release_version,
        version_marked=member.version_marked,
        first_seen_at=member.first_seen_at,
        file_size=member.file_size,
        hold_reason=member.hold_reason,
    )


class EpisodeVersionRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_slot(self, slot_id: int, fresh: bool = False) -> Optional[EpisodeSlot]:
        return await self.session.get(EpisodeSlot, slot_id, populate_existing=fresh)

    async def get_slots(self, slot_ids: Collection[int]) -> dict[int, EpisodeSlot]:
        """``get_slot`` for many ids in one query; a missing id is absent."""
        found: dict[int, EpisodeSlot] = {}
        for chunk in in_chunks(slot_ids):
            result = await self.session.execute(
                select(EpisodeSlot).where(EpisodeSlot.id.in_(chunk))
            )
            found.update((slot.id, slot) for slot in result.scalars())
        return found

    async def get_slot_by_key(self, key: EpisodeKey) -> Optional[EpisodeSlot]:
        result = await self.session.execute(
            select(EpisodeSlot).where(
                EpisodeSlot.series_id == key.series_id,
                EpisodeSlot.season == key.season,
                EpisodeSlot.episode_key == key.key,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def slots_by_keys(self, keys: Collection[EpisodeKey]) -> dict[EpisodeKey, EpisodeSlot]:
        """``get_slot_by_key`` for many keys in one query, read fresh; a key
        with no slot is absent."""
        wanted = set(keys)
        found: dict[EpisodeKey, EpisodeSlot] = {}
        for chunk in in_chunks(sorted({key.series_id for key in wanted})):
            result = await self.session.execute(
                select(EpisodeSlot)
                .where(EpisodeSlot.series_id.in_(chunk))
                .execution_options(populate_existing=True)
            )
            for slot in result.scalars():
                key = EpisodeKey(slot.series_id, slot.season, slot.episode_key)
                if key in wanted:
                    found[key] = slot
        return found

    async def create_slots(self, names: dict[EpisodeKey, str]) -> None:
        """``get_or_create_slot`` without the read, for many keys: insert each
        missing slot with its official name; an existing one is left as it is."""
        rows = [
            {
                "series_id": key.series_id,
                "season": key.season,
                "episode_key": key.key,
                "official_name": name,
            }
            for key, name in names.items()
        ]
        for chunk in _chunks(rows):
            await self.session.execute(
                sqlite_insert(EpisodeSlot)
                .values(chunk)
                .on_conflict_do_nothing(index_elements=["series_id", "season", "episode_key"])
            )

    async def get_or_create_slot(
        self, key: EpisodeKey, official_name: str
    ) -> tuple[EpisodeSlot, bool]:
        """The slot for ``key``, created with ``official_name`` if it did not exist."""
        stmt = (
            sqlite_insert(EpisodeSlot)
            .values(
                series_id=key.series_id,
                season=key.season,
                episode_key=key.key,
                official_name=official_name,
            )
            .on_conflict_do_nothing(index_elements=["series_id", "season", "episode_key"])
        )
        created = (await self.session.execute(stmt)).rowcount == 1
        slot = await self.get_slot_by_key(key)
        assert slot is not None
        return slot, created

    async def list_slots(
        self, series_id: int, season: Optional[int] = None
    ) -> list[EpisodeSlot]:
        stmt = select(EpisodeSlot).where(EpisodeSlot.series_id == series_id)
        if season is not None:
            stmt = stmt.where(EpisodeSlot.season == season)
        result = await self.session.execute(
            stmt.order_by(EpisodeSlot.season, EpisodeSlot.episode_key)
        )
        return list(result.scalars().all())

    async def get_member(self, member_id: int, fresh: bool = False) -> Optional[SlotMember]:
        return await self.session.get(SlotMember, member_id, populate_existing=fresh)

    async def add_member(
        self,
        slot_id: int,
        torrent_id: int,
        file_path: str,
        facts: ReleaseFacts,
        file_state: MemberFileState = MemberFileState.PENDING,
    ) -> tuple[SlotMember, bool]:
        """The member for this file of this torrent in the slot, added from ``facts`` if new.

        ``facts.member_id`` is ignored; an existing member is returned unchanged.
        """
        stmt = (
            sqlite_insert(SlotMember)
            .values(
                slot_id=slot_id,
                torrent_id=torrent_id,
                file_path=file_path,
                release_version=facts.release_version,
                version_marked=facts.version_marked,
                title_key=facts.title_key,
                episode_token=facts.episode_token,
                group_key=facts.group_key,
                shape=facts.shape,
                file_size=facts.file_size,
                file_state=file_state,
                hold_reason=facts.hold_reason,
                first_seen_at=facts.first_seen_at,
            )
            .on_conflict_do_nothing(index_elements=["slot_id", "torrent_id", "file_path"])
        )
        created = (await self.session.execute(stmt)).rowcount == 1
        result = await self.session.execute(
            select(SlotMember).where(
                SlotMember.slot_id == slot_id,
                SlotMember.torrent_id == torrent_id,
                SlotMember.file_path == file_path,
            )
        )
        return result.scalar_one(), created

    async def add_members(
        self, rows: list[tuple[int, int, str, ReleaseFacts, MemberFileState]]
    ) -> None:
        """``add_member`` without the read, for many
        ``(slot_id, torrent_id, file_path, facts, file_state)``; an existing
        member is left as it is."""
        values = [
            {
                "slot_id": slot_id,
                "torrent_id": torrent_id,
                "file_path": file_path,
                "release_version": facts.release_version,
                "version_marked": facts.version_marked,
                "title_key": facts.title_key,
                "episode_token": facts.episode_token,
                "group_key": facts.group_key,
                "shape": facts.shape,
                "file_size": facts.file_size,
                "file_state": file_state,
                "hold_reason": facts.hold_reason,
                "first_seen_at": facts.first_seen_at,
            }
            for slot_id, torrent_id, file_path, facts, file_state in rows
        ]
        for chunk in _chunks(values):
            await self.session.execute(
                sqlite_insert(SlotMember)
                .values(chunk)
                .on_conflict_do_nothing(index_elements=["slot_id", "torrent_id", "file_path"])
            )

    async def members_of(self, slot_id: int) -> list[SlotMember]:
        result = await self.session.execute(
            select(SlotMember)
            .where(SlotMember.slot_id == slot_id)
            .order_by(SlotMember.first_seen_at, SlotMember.id)
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def members_of_slots(self, slot_ids: Collection[int]) -> dict[int, list[SlotMember]]:
        """``members_of`` for many slots in one query; every id is a key."""
        grouped: dict[int, list[SlotMember]] = {slot_id: [] for slot_id in slot_ids}
        for chunk in in_chunks(grouped):
            result = await self.session.execute(
                select(SlotMember)
                .where(SlotMember.slot_id.in_(chunk))
                .order_by(SlotMember.slot_id, SlotMember.first_seen_at, SlotMember.id)
                .execution_options(populate_existing=True)
            )
            for member in result.scalars():
                grouped[member.slot_id].append(member)
        return grouped

    async def members_of_torrent(self, torrent_id: int) -> list[SlotMember]:
        result = await self.session.execute(
            select(SlotMember).where(SlotMember.torrent_id == torrent_id).order_by(SlotMember.id)
        )
        return list(result.scalars().all())

    async def slot_view(self, slot: EpisodeSlot) -> SlotView:
        """``slot`` as ``decide`` sees it, reading its members and swaps now.
        A pin on a release whose file is gone keeps nothing out."""
        members = await self.members_of(slot.id)
        view = SlotView.of(
            slot,
            {member.id: release_facts(member) for member in members},
            swap_in_flight=await self.inflight_swap(slot.id) is not None,
            auto_paused=await self.series_has_multi_candidates(slot.series_id),
        )
        if any(member.id == slot.pinned_member_id and member.file_gone for member in members):
            return replace(view, pinned_member_id=None)
        return view

    async def _update_slot(self, slot_id: int, expected_version: int, **values) -> bool:
        result = await self.session.execute(
            update(EpisodeSlot)
            .where(EpisodeSlot.id == slot_id, EpisodeSlot.version == expected_version)
            .values(
                **values,
                version=EpisodeSlot.version + 1,
                updated_at=datetime.now(timezone.utc),
            )
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def place(
        self,
        slot_id: int,
        member_id: int,
        expected_version: int,
        official_name: Optional[str] = None,
    ) -> bool:
        """Make ``member_id`` active, and start the line of the episode with
        it when none was in use (``line_with``)."""
        slot = await self.get_slot(slot_id, fresh=True)
        if slot is None or slot.version != expected_version:
            return False
        values: dict = {"active_member_id": member_id, "lineage_member_id": self.line_with(slot, member_id)}
        if official_name is not None:
            values["official_name"] = official_name
        return await self._update_slot(slot_id, expected_version, **values)

    async def place_many(self, places: list[tuple[EpisodeSlot, int, str]]) -> None:
        """``place`` for many ``(slot, member_id, official_name)`` whose slot
        the caller has just read, in one executemany. A slot whose version
        moved since is left as it is, like ``place`` returning False."""
        if not places:
            return
        table = EpisodeSlot.__table__
        stmt = (
            update(table)
            .where(table.c.id == bindparam("b_id"), table.c.version == bindparam("b_version"))
            .values(
                active_member_id=bindparam("b_member"),
                lineage_member_id=bindparam("b_lineage"),
                official_name=bindparam("b_name"),
                version=table.c.version + 1,
                updated_at=datetime.now(timezone.utc),
            )
        )
        await self.session.execute(
            stmt,
            [
                {
                    "b_id": slot.id,
                    "b_version": slot.version,
                    "b_member": member_id,
                    "b_lineage": self.line_with(slot, member_id),
                    "b_name": official_name,
                }
                for slot, member_id, official_name in places
            ],
        )

    @staticmethod
    def line_with(slot: EpisodeSlot, member_id: int) -> int:
        """The release whose line the episode follows once ``member_id`` is in
        use: the first one placed, and again the first one placed after the
        episode had none. Of one that is gone nothing is followed: its next
        version, or itself put back, would replace what took its place."""
        in_use = slot.active_member_id is not None and slot.lineage_member_id is not None
        return slot.lineage_member_id if in_use else member_id

    async def follow_in_use(self, slot_id: int) -> None:
        """The episode follows the line of the release in use from now on."""
        await self.session.execute(
            update(EpisodeSlot).where(EpisodeSlot.id == slot_id, EpisodeSlot.active_member_id.is_not(None))
            .values(lineage_member_id=EpisodeSlot.active_member_id, version=EpisodeSlot.version + 1,
                    updated_at=datetime.now(timezone.utc)).execution_options(synchronize_session=False))

    async def set_pinned(
        self, slot_id: int, member_id: Optional[int], expected_version: int
    ) -> bool:
        """Pin ``member_id``, or follow the latest again when it is None."""
        return await self._update_slot(slot_id, expected_version, pinned_member_id=member_id)

    async def set_active(self, slot_id: int, member_id: int) -> bool:
        """Make ``member_id`` active whatever the slot's version: only the
        swap that just put its file in place writes it, and starts the line
        with it when none was in use. False when no slot was changed."""
        slot = await self.get_slot(slot_id, fresh=True)
        if slot is None:
            return False
        values: dict = {"active_member_id": member_id, "lineage_member_id": self.line_with(slot, member_id)}
        return await self._update_slot(slot_id, slot.version, **values)

    async def clear_active(self, slot_id: int) -> None:
        """The slot's official file left the library (a card deleted with
        its files): no member is active until a new file is placed."""
        slot = await self.get_slot(slot_id, fresh=True)
        if slot is None:
            return
        await self._update_slot(slot_id, slot.version, active_member_id=None)

    async def set_file_state(
        self,
        member_id: int,
        state: MemberFileState,
        file_size: Optional[int] = None,
        cloud_file_id: Optional[str] = None,
    ) -> None:
        """Record the member's file state. ``cloud_file_id`` records the file
        now under the official name for it; a trashed or missing file has no
        id any more, and the owner is asked nothing about it."""
        values: dict = {"file_state": state}
        if file_size is not None:
            values["file_size"] = file_size
        if state in GONE_FILE_STATES:
            values |= {"cloud_file_id": None, "hold_reason": None, "hold_detail": None}
        elif cloud_file_id is not None:
            values["cloud_file_id"] = cloud_file_id
        await self.session.execute(
            update(SlotMember)
            .where(SlotMember.id == member_id)
            .values(
                **values,
                version=SlotMember.version + 1,
                updated_at=datetime.now(timezone.utc),
            )
            .execution_options(synchronize_session=False)
        )

    async def lose_file(self, member_id: int, state: MemberFileState = MemberFileState.MISSING) -> None:
        """This release was looked for and has no file any more. So it is not
        in use and no pin waits for it: the next complete release takes the
        episode."""
        await self.set_file_state(member_id, state)
        for column in ("active_member_id", "pinned_member_id"):
            await self.session.execute(
                update(EpisodeSlot).where(getattr(EpisodeSlot, column) == member_id)
                .values(**{column: None}, version=EpisodeSlot.version + 1, updated_at=datetime.now(timezone.utc))
                .execution_options(synchronize_session=False))

    async def end_questions(self, lost: Collection[int]) -> set[int]:
        """Inside the turn in which these versions lose their files, before
        that is written (``lose_file``, ``files_go``; it clears what the owner
        was asked about them): the questions about others that were asked
        because of them are over. Those are whether another replaces the one
        in use, once none is, and which of several names was misread, once
        only one of those is left. Returns the torrents of the others. They
        leave the episode, so that the planner decides about them as about
        new ones, but for one the owner put there."""
        over: dict[int, SlotMember] = {}
        slots = {slot_id: await self.get_slot(slot_id, fresh=True) for slot_id in await self._slots_of(lost)}
        for slot_id, members in (await self.members_of_slots(slots)).items():
            misread = [m for m in members if m.hold_reason is HoldReason.MULTI_CANDIDATES]
            left = [m for m in misread if m.id not in lost]
            ended = left if len(left) == 1 < len(misread) else []
            if slots[slot_id].active_member_id in {None, *lost}:
                ended += [m for m in members if m.id not in lost and m.hold_reason is not None
                          and hold_kind(m.hold_reason) in (HoldKind.SAME_LINE, HoldKind.OTHER_LINE)]
            over |= {member.id: member for member in ended}
        torrents = {member.torrent_id for member in over.values() if member.torrent_id is not None}
        assigned = await self.assigned_keys(torrents)
        for member in over.values():
            if member.torrent_id in assigned:
                await self.clear_hold(member.id, member.version)
        await self.delete_members([m.id for m in over.values() if m.torrent_id not in assigned])
        return torrents

    async def _slots_of(self, member_ids: Collection[int]) -> set[int]:
        found: set[int] = set()
        for chunk in in_chunks(member_ids):
            found.update(await self.session.scalars(select(SlotMember.slot_id).where(SlotMember.id.in_(chunk))))
        return found

    async def _update_member(self, member_id: int, expected_version: int, **values) -> bool:
        result = await self.session.execute(
            update(SlotMember)
            .where(SlotMember.id == member_id, SlotMember.version == expected_version)
            .values(
                **values,
                version=SlotMember.version + 1,
                updated_at=datetime.now(timezone.utc),
            )
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def hold_member(
        self, member_id: int, reason: HoldReason, detail: str, expected_version: int
    ) -> bool:
        """Ask the owner about this release; False when it changed since."""
        return await self.hold_members([(member_id, reason, detail, expected_version)]) == [member_id]

    async def hold_members(self, holds: Sequence[tuple[int, HoldReason, str, int]]) -> list[int]:
        """Ask the owner about these releases (member, reason, detail,
        expected version), and end what the questions stop
        (``_withdraw_held_back``) in the same turn. The members held."""
        held = [
            member_id for member_id, reason, detail, version in holds
            if await self._update_member(member_id, version, hold_reason=reason, hold_detail=detail)
        ]
        asked = aliased(EpisodeSlot)
        for chunk in in_chunks(held):
            await self._withdraw_held_back(
                select(asked.series_id).join(SlotMember, SlotMember.slot_id == asked.id)
                .where(SlotMember.id.in_(chunk)))
        return held

    async def _withdraw_held_back(self, shows: Select[tuple[int]] | list[int]) -> None:
        """Holds were written for these shows: the automatic switches they
        keep from starting do not run either, while they changed no file yet.
        A switch the owner asked for stays."""
        asked = (await self.session.execute(
            select(VersionSwap.id, VersionSwap.to_member_id, EpisodeSlot)
            .join(EpisodeSlot, EpisodeSlot.id == VersionSwap.slot_id)
            .where(EpisodeSlot.series_id.in_(shows), VersionSwap.step == SwapStep.REQUESTED,
                   VersionSwap.trigger == SwapTrigger.AUTO_UPGRADE))).all()
        for swap_id, to_member_id, slot in asked:
            target = await self.get_member(to_member_id, fresh=True)
            if target.hold_reason is not None or (await self.slot_view(slot)).auto_paused:
                await self._withdraw(swap_id, "a version of the show waits for the owner's answer")

    async def _withdraw(self, swap_id: int, why: str) -> None:
        await self.session.execute(
            update(VersionSwap).where(VersionSwap.id == swap_id)
            .values(step=SwapStep.CANCELLED, error_code=WITHDRAWN, error_detail=why,
                    finished_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False))

    async def clear_hold(self, member_id: int, expected_version: int) -> bool:
        return await self._update_member(
            member_id, expected_version, hold_reason=None, hold_detail=None
        )

    async def held_members(
        self, bangumi_id: Optional[int] = None
    ) -> list[tuple[EpisodeSlot, SlotMember]]:
        """Every held member with its slot, for the version center."""
        stmt = (
            select(EpisodeSlot, SlotMember)
            .join(SlotMember, SlotMember.slot_id == EpisodeSlot.id)
            .where(SlotMember.hold_reason.is_not(None))
        )
        if bangumi_id is not None:
            stmt = stmt.join(Torrent, Torrent.id == SlotMember.torrent_id).where(
                Torrent.bangumi_id == bangumi_id
            )
        result = await self.session.execute(
            stmt.order_by(EpisodeSlot.series_id, EpisodeSlot.season, EpisodeSlot.episode_key, SlotMember.id)
        )
        return [(slot, member) for slot, member in result.all()]

    async def series_has_multi_candidates(self, series_id: int) -> bool:
        result = await self.session.execute(
            select(SlotMember.id)
            .join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
            .where(
                EpisodeSlot.series_id == series_id,
                SlotMember.hold_reason == HoldReason.MULTI_CANDIDATES,
            )
            .limit(1)
        )
        return result.first() is not None

    async def create_swap(
        self,
        slot_id: int,
        to_member_id: int,
        trigger: SwapTrigger,
        from_member_id: Optional[int] = None,
        deadline_at: Optional[datetime] = None,
        honor_pin: bool = False,
    ) -> Optional[VersionSwap]:
        """A new requested swap, or None while the slot already has one in flight.

        ``honor_pin`` (a swap nobody asked for): also None when the slot is
        pinned to another member. The slot is read after the insert, so this
        session holds SQLite's write lock: a pin committed after the caller
        read the slot is seen, and none can commit before this transaction.
        """
        swap = VersionSwap(
            slot_id=slot_id,
            from_member_id=from_member_id,
            to_member_id=to_member_id,
            trigger=trigger,
            step=SwapStep.REQUESTED,
            deadline_at=deadline_at,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(swap)
                if honor_pin:
                    await self.session.flush()
                    if await self.pinned_elsewhere(slot_id, to_member_id):
                        raise _PinnedElsewhere
        except IntegrityError:
            return None
        except _PinnedElsewhere:
            return None
        return swap

    async def pinned_elsewhere(self, slot_id: int, member_id: int) -> bool:
        """The slot, read now, is gone or pinned to a member other than ``member_id``."""
        slot = await self.get_slot(slot_id, fresh=True)
        return slot is None or slot.pinned_member_id not in (None, member_id)

    async def inflight_swap(self, slot_id: int) -> Optional[VersionSwap]:
        result = await self.session.execute(
            select(VersionSwap).where(
                VersionSwap.slot_id == slot_id,
                VersionSwap.step.not_in(FINISHED_SWAP_STEPS),
            )
        )
        return result.scalar_one_or_none()

    async def inflight_slot_ids(self, slot_ids: Collection[int]) -> set[int]:
        """The ids among ``slot_ids`` with an unfinished swap (``inflight_swap``)."""
        found: set[int] = set()
        for chunk in in_chunks(slot_ids):
            result = await self.session.execute(
                select(VersionSwap.slot_id).where(
                    VersionSwap.slot_id.in_(chunk),
                    VersionSwap.step.not_in(FINISHED_SWAP_STEPS),
                )
            )
            found.update(result.scalars())
        return found

    async def inflight_swaps(self) -> list[VersionSwap]:
        result = await self.session.execute(
            select(VersionSwap)
            .where(VersionSwap.step.not_in(FINISHED_SWAP_STEPS))
            .order_by(VersionSwap.id)
        )
        return list(result.scalars().all())

    async def get_swap(self, swap_id: int, fresh: bool = False) -> Optional[VersionSwap]:
        return await self.session.get(VersionSwap, swap_id, populate_existing=fresh)

    async def latest_swaps(self) -> dict[int, VersionSwap]:
        """The newest swap of every slot that has one."""
        newest = (
            select(VersionSwap.slot_id, func.max(VersionSwap.id).label("swap_id"))
            .group_by(VersionSwap.slot_id)
            .subquery()
        )
        result = await self.session.execute(
            select(VersionSwap)
            .join(newest, VersionSwap.id == newest.c.swap_id)
            .execution_options(populate_existing=True)
        )
        return {swap.slot_id: swap for swap in result.scalars().all()}

    async def all_slots_with_members(self) -> list[tuple[EpisodeSlot, list[SlotMember]]]:
        fresh = {"populate_existing": True}
        slots = list(
            (await self.session.execute(
                select(EpisodeSlot).order_by(EpisodeSlot.id).execution_options(**fresh)
            )).scalars()
        )
        members = (await self.session.execute(
            select(SlotMember).order_by(SlotMember.id).execution_options(**fresh)
        )).scalars()
        by_slot: dict[int, list[SlotMember]] = {}
        for member in members:
            by_slot.setdefault(member.slot_id, []).append(member)
        return [(slot, by_slot.get(slot.id, [])) for slot in slots]

    async def has_slots(self) -> bool:
        return (await self.session.execute(select(EpisodeSlot.id).limit(1))).first() is not None

    async def series_with_multi_candidates(self) -> set[int]:
        result = await self.session.execute(
            select(EpisodeSlot.series_id)
            .join(SlotMember, SlotMember.slot_id == EpisodeSlot.id)
            .where(SlotMember.hold_reason == HoldReason.MULTI_CANDIDATES)
            .distinct()
        )
        return set(result.scalars().all())

    async def marked_in_use(self) -> list[MarkedRelease]:
        """The releases in use with a vN mark: whose file can have a legacy
        ``S01E06v2`` name. Rules with ``path_override`` are left out."""
        result = await self.session.execute(
            select(EpisodeSlot.official_name, Torrent.id, Torrent.hash, Bangumi)
            .join(SlotMember, SlotMember.id == EpisodeSlot.active_member_id)
            .join(Torrent, Torrent.id == SlotMember.torrent_id)
            .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .options(joinedload(Bangumi.series, innerjoin=True))
            .where(SlotMember.version_marked.is_(True), Bangumi.path_override.is_(None))
        )
        return [MarkedRelease(official_name, bangumi.save_path, torrent_id, info_hash or "")
                for official_name, torrent_id, info_hash, bangumi in result.all()]

    async def rule_states(self, torrent_ids: Collection[int]) -> dict[int, RuleState]:
        """What the rule of each torrent says of its versions; a torrent with
        no rule any more is absent."""
        found: dict[int, RuleState] = {}
        for chunk in in_chunks(torrent_ids):
            result = await self.session.execute(
                select(Torrent.id, Bangumi.deleted, Bangumi.path_override)
                .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
                .where(Torrent.id.in_(chunk))
            )
            found.update((torrent_id, RuleState(deleted, bool(own))) for torrent_id, deleted, own in result.all())
        return found

    async def torrent_of_member(self, member_id: int) -> Optional[Torrent]:
        result = await self.session.execute(
            select(Torrent).join(SlotMember, SlotMember.torrent_id == Torrent.id)
            .where(SlotMember.id == member_id).execution_options(populate_existing=True))
        return result.scalar_one_or_none()

    async def slot_keys(self, torrent_ids: Collection[int], series_id: int, season: int) -> dict[int, str]:
        """The episode of each torrent that is a release of one of this
        season. One in several, as older programs left some, is absent."""
        found: dict[int, set[str]] = {}
        for chunk in in_chunks(torrent_ids):
            result = await self.session.execute(
                select(SlotMember.torrent_id, EpisodeSlot.episode_key)
                .join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
                .where(SlotMember.torrent_id.in_(chunk), EpisodeSlot.series_id == series_id,
                       EpisodeSlot.season == season))
            for torrent_id, key in result.all():
                found.setdefault(torrent_id, set()).add(key)
        return {torrent_id: next(iter(keys)) for torrent_id, keys in found.items() if len(keys) == 1}

    async def assigned_keys(self, torrent_ids: Collection[int]) -> dict[int, str]:
        """The episode the owner said each torrent is, for those they put in
        its slot themselves: its names read as another one."""
        found: dict[int, str] = {}
        for chunk in in_chunks(torrent_ids):
            result = await self.session.execute(
                select(SlotMember.torrent_id, EpisodeSlot.episode_key)
                .join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
                .join(VersionSwap, VersionSwap.to_member_id == SlotMember.id)
                .where(SlotMember.torrent_id.in_(chunk), VersionSwap.trigger == SwapTrigger.MANUAL_ASSIGN)
            )
            found.update((torrent_id, key) for torrent_id, key in result.all())
        return found

    async def names_and_offsets(self, torrent_ids: Collection[int]) -> dict[int, tuple[str, int]]:
        """The name of each torrent that has a card, with the card's offset."""
        found: dict[int, tuple[str, int]] = {}
        for chunk in in_chunks(torrent_ids):
            result = await self.session.execute(
                select(Torrent.id, Torrent.name, Bangumi.offset)
                .join(Bangumi, Bangumi.id == Torrent.bangumi_id).where(Torrent.id.in_(chunk)))
            found.update((torrent_id, (name, offset or 0)) for torrent_id, name, offset in result.all())
        return found

    async def official_names(self, torrent_ids: Collection[int]) -> dict[int, str]:
        """The official name (no extension) each torrent's file has or gets,
        for those that are the active release of their episode."""
        found: dict[int, str] = {}
        for chunk in in_chunks(torrent_ids):
            result = await self.session.execute(
                select(SlotMember.torrent_id, EpisodeSlot.official_name)
                .join(EpisodeSlot, EpisodeSlot.active_member_id == SlotMember.id)
                .where(SlotMember.torrent_id.in_(chunk))
            )
            found.update((torrent_id, name) for torrent_id, name in result.all())
        return found

    async def names_taken_over(self, torrent_ids: Collection[int]) -> dict[int, str]:
        """The official name of the episode of each of these torrents that is
        in use since a switch: it has the name of the release before it."""
        found: dict[int, str] = {}
        for chunk in in_chunks(torrent_ids):
            result = await self.session.execute(
                select(SlotMember.torrent_id, EpisodeSlot.official_name)
                .join(EpisodeSlot, EpisodeSlot.active_member_id == SlotMember.id)
                .join(VersionSwap, VersionSwap.to_member_id == SlotMember.id)
                .where(SlotMember.torrent_id.in_(chunk), VersionSwap.step == SwapStep.DONE)
            )
            found.update((torrent_id, name) for torrent_id, name in result.all())
        return found

    async def swap_changed_files(self, series_ids: Collection[int]) -> bool:
        """A version swap of these shows is past ``requested``: it may have
        removed or renamed files by the names and keys of now."""
        result = await self.session.execute(
            select(VersionSwap.id)
            .join(EpisodeSlot, EpisodeSlot.id == VersionSwap.slot_id)
            .where(EpisodeSlot.series_id.in_(list(series_ids)),
                   VersionSwap.step.not_in([SwapStep.REQUESTED, *FINISHED_SWAP_STEPS]))
            .limit(1)
        )
        return result.first() is not None

    async def member_ids(self, torrent_ids: Collection[int]) -> list[int]:
        """The versions of episodes these torrents are."""
        found: list[int] = []
        for chunk in in_chunks(torrent_ids):
            found += (await self.session.execute(
                select(SlotMember.id).where(SlotMember.torrent_id.in_(chunk)))).scalars()
        return found

    async def end_requested_swaps(self, member_ids: Collection[int]) -> None:
        """A switch to or from one of these versions that changed no file yet
        does not run."""
        for chunk in in_chunks(member_ids):
            await self.session.execute(
                update(VersionSwap)
                .where(VersionSwap.step == SwapStep.REQUESTED,
                       VersionSwap.to_member_id.in_(chunk) | VersionSwap.from_member_id.in_(chunk))
                .values(step=SwapStep.CANCELLED, error_code=WITHDRAWN, error_detail="the files of a version go",
                        finished_at=datetime.now(timezone.utc))
                .execution_options(synchronize_session=False))

    async def files_go(self, member_ids: Collection[int]) -> set[int]:
        """The files of these versions go. None of them waits for the owner,
        is in use or what the episode's line starts from any more, so the
        next release that fits takes the episode. A pin stays for the day the
        pinned one is downloaded again; until then it counts for nothing
        (``slot_view``). Returns the slots left without a version in use."""
        await self.end_requested_swaps(member_ids)
        emptied: set[int] = set()
        now = datetime.now(timezone.utc)
        for chunk in in_chunks(member_ids):
            await self.session.execute(
                update(SlotMember).where(SlotMember.id.in_(chunk))
                .values(file_state=MemberFileState.TRASHED, cloud_file_id=None, hold_reason=None, hold_detail=None,
                        version=SlotMember.version + 1, updated_at=now)
                .execution_options(synchronize_session=False))
            emptied |= set((await self.session.execute(
                select(EpisodeSlot.id).where(EpisodeSlot.active_member_id.in_(chunk)))).scalars())
            for column in ("active_member_id", "lineage_member_id"):
                await self.session.execute(
                    update(EpisodeSlot).where(getattr(EpisodeSlot, column).in_(chunk))
                    .values(**{column: None}, version=EpisodeSlot.version + 1, updated_at=now)
                    .execution_options(synchronize_session=False))
        return emptied

    async def member_cards(self, slot_ids: Collection[int]) -> dict[int, set[int]]:
        """The cards whose releases each slot has; a slot with none is absent."""
        found: dict[int, set[int]] = {}
        for chunk in in_chunks(slot_ids):
            result = await self.session.execute(
                select(SlotMember.slot_id, Torrent.bangumi_id)
                .join(Torrent, Torrent.id == SlotMember.torrent_id)
                .where(SlotMember.slot_id.in_(chunk), Torrent.bangumi_id.is_not(None),
                       Torrent.state != TorrentState.EXCLUDED)
                .distinct()
            )
            for slot_id, card in result.all():
                found.setdefault(slot_id, set()).add(card)
        return found

    async def rekey(self, moves: Collection[tuple[int, int, str, str]]) -> None:
        """Give each slot of ``(slot_id, season, episode_key, official_name)``
        its new key and name; its members stay what they are in it. In two
        writes, so a shift never meets a key another slot still has."""
        for slot_id, *_ in moves:
            await self.session.execute(
                update(EpisodeSlot).where(EpisodeSlot.id == slot_id).values(episode_key=f"~{slot_id}")
                .execution_options(synchronize_session=False))
        for slot_id, season, key, name in moves:
            await self.session.execute(
                update(EpisodeSlot).where(EpisodeSlot.id == slot_id)
                .values(season=season, episode_key=key, official_name=name, version=EpisodeSlot.version + 1,
                        updated_at=datetime.now(timezone.utc))
                .execution_options(synchronize_session=False))

    async def gone_versions(self, torrent_ids: Collection[int]) -> list[tuple[SlotMember, EpisodeSlot]]:
        """The versions of those of these torrents that have no file in any
        episode, with the episode each is of. Where an older program left one
        in two and they disagree, only a look can tell."""
        found: list[tuple[SlotMember, EpisodeSlot]] = []
        other = aliased(SlotMember)
        there = select(other.id).where(
            other.torrent_id == SlotMember.torrent_id, other.file_state.not_in(GONE_FILE_STATES)).exists()
        for chunk in in_chunks(torrent_ids):
            rows = await self.session.execute(
                select(SlotMember, EpisodeSlot).join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
                .where(SlotMember.torrent_id.in_(chunk), ~there)
                .order_by(SlotMember.id).execution_options(populate_existing=True))
            found.extend((member, slot) for member, slot in rows)
        return found

    async def leave_slots(self, torrent_ids: Collection[int], into: Optional[Mapping[int, int]] = None) -> None:
        """These torrents are of another show, or count their episodes
        another way: they leave the episodes they were releases of. ``into``:
        by its ID the slot a version goes to instead."""
        for chunk in in_chunks(torrent_ids):
            await self._take_out(list((await self.session.execute(
                select(SlotMember.id).where(SlotMember.torrent_id.in_(chunk)))).scalars()), into)

    async def seated_slots(self, series_id: int) -> list[SeatedSlot]:
        """The slots of a show with the releases in each; none for a show
        with files of the ledger, which seats its own."""
        slots = (await self.session.execute(
            select(EpisodeSlot.id, EpisodeSlot.season, EpisodeSlot.episode_key, EpisodeSlot.active_member_id,
                   EpisodeSlot.pinned_member_id, EpisodeSlot.lineage_member_id, EpisodeSlot.official_name)
            .where(EpisodeSlot.series_id == series_id).order_by(EpisodeSlot.id))).all()
        members = (await self.session.execute(
            select(SlotMember.id, SlotMember.slot_id, SlotMember.torrent_id, SlotMember.hold_reason,
                   SlotMember.file_state, SlotMember.file_path)
            .join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
            .where(EpisodeSlot.series_id == series_id).order_by(SlotMember.id))).all()
        if any(member.torrent_id is None or member.file_path for member in members):
            return []
        seats: dict[int, list[Seat]] = {}
        for member in members:
            seats.setdefault(member.slot_id, []).append(Seat(
                member.id, member.torrent_id, member.hold_reason, member.file_state in GONE_FILE_STATES))
        return [SeatedSlot(*slot, seats=tuple(seats.get(slot.id, ()))) for slot in slots]

    async def reseat(self, series_id: int, before: list[SeatedSlot], after: list[SeatedSlot]) -> None:
        """Turn the slots ``before`` of a show into ``after``
        (``seat_releases``). A slot of ``before`` that is not in ``after``
        goes, and its switches go with its releases: those of the past, and
        the one that did not begin, when it is still a switch from the file
        in use and no pin or new question says otherwise."""
        plain = {"synchronize_session": False}
        was = {seat.member_id: slot.slot_id for slot in before for seat in slot.seats}
        kept = {seat.member_id: (slot.slot_id, seat) for slot in after for seat in slot.seats}
        old = {slot.slot_id: slot for slot in before}
        sat = {seat.member_id: seat for slot in before for seat in slot.seats}
        joins = {was[member]: slot for member, (slot, _) in kept.items() if was[member] != slot}
        now = {slot.slot_id: slot for slot in after}
        # Nothing was touched yet: a switch past that refuses the edit.
        going_on: set[int] = set()
        waiting = (await self.session.execute(
            select(VersionSwap.id, VersionSwap.slot_id, VersionSwap.from_member_id, VersionSwap.to_member_id)
            .where(VersionSwap.slot_id.in_(old), VersionSwap.step.not_in(FINISHED_SWAP_STEPS)))).all()
        for swap in sorted(waiting, key=lambda s: (s.slot_id in joins, s.id)):
            slot = now.get(joins.get(swap.slot_id, swap.slot_id))
            if (slot is not None and slot.slot_id not in going_on and swap.from_member_id == slot.active
                    and slot.pinned in (None, swap.to_member_id)
                    and any(seat.member_id == swap.to_member_id for seat in slot.seats)):
                going_on.add(slot.slot_id)
            else:
                await self._withdraw(swap.id, "the releases of the episode were put together anew")
        for slot_id, into in joins.items():
            await self.session.execute(
                update(VersionSwap).where(VersionSwap.slot_id == slot_id).values(slot_id=into)
                .execution_options(**plain))
        # A slot may be empty until the release that belongs in it moved there:
        # slots go last, and only those that take none.
        await self._drop([member for member in was if member not in kept])
        for member, (slot_id, seat) in kept.items():
            if (was[member], sat[member]) == (slot_id, seat):
                continue
            values: dict = {"slot_id": slot_id, "version": SlotMember.version + 1}
            if seat.hold != sat[member].hold:
                values |= {"hold_reason": seat.hold, "hold_detail": seat.hold and PINNED_BEFORE_DETAIL}
            if seat.gone is None:
                values["file_state"] = MemberFileState.PENDING
            await self.session.execute(
                update(SlotMember).where(SlotMember.id == member).values(**values).execution_options(**plain))
        gone = [slot_id for slot_id in old if all(slot.slot_id != slot_id for slot in after)]
        await self.session.execute(delete(VersionSwap).where(VersionSwap.slot_id.in_(gone)).execution_options(**plain))
        await self.session.execute(delete(EpisodeSlot).where(EpisodeSlot.id.in_(gone)).execution_options(**plain))
        for slot in after:
            if slot != old[slot.slot_id]:
                await self.session.execute(
                    update(EpisodeSlot).where(EpisodeSlot.id == slot.slot_id)
                    .values(active_member_id=slot.active, pinned_member_id=slot.pinned,
                            lineage_member_id=slot.lineage, version=EpisodeSlot.version + 1)
                    .execution_options(**plain))
        await self.rekey([
            (slot.slot_id, slot.season, slot.key, slot.name)
            for slot in after if slot.place != old[slot.slot_id].place])
        await self._withdraw_held_back([series_id])

    async def _take_out(self, member_ids: list[int], into: Optional[Mapping[int, int]] = None) -> None:
        """``_drop`` those that go to no other slot (``into``), and each slot
        left without any member."""
        plain = {"synchronize_session": False}
        into = into or {}
        for leaving in in_chunks(member_ids):
            slot_ids = set((await self.session.execute(
                select(SlotMember.slot_id).where(SlotMember.id.in_(leaving)))).scalars())
            await self._unseat(leaving)
            await self.delete_members([member for member in leaving if member not in into])
            for member in filter(into.__contains__, leaving):
                await self.session.execute(
                    update(SlotMember).where(SlotMember.id == member)
                    .values(slot_id=into[member], version=SlotMember.version + 1)
                    .execution_options(synchronize_session="fetch"))
            has_release = select(SlotMember.id).where(SlotMember.slot_id == EpisodeSlot.id).exists()
            empty = list((await self.session.execute(
                select(EpisodeSlot.id).where(EpisodeSlot.id.in_(slot_ids), ~has_release))).scalars())
            await self.session.execute(
                delete(VersionSwap).where(VersionSwap.slot_id.in_(empty)).execution_options(**plain))
            await self.session.execute(
                delete(EpisodeSlot).where(EpisodeSlot.id.in_(empty)).execution_options(**plain))

    async def _drop(self, member_ids: Collection[int]) -> None:
        """Delete members with the swaps to them; their slots stay."""
        for leaving in in_chunks(member_ids):
            await self._unseat(leaving)
            await self.delete_members(leaving)

    async def _unseat(self, member_ids: Collection[int]) -> None:
        """No slot and no swap goes by these members any more."""
        plain = {"synchronize_session": False}
        for column in ("active_member_id", "lineage_member_id", "pinned_member_id"):
            await self.session.execute(
                update(EpisodeSlot).where(getattr(EpisodeSlot, column).in_(member_ids))
                .values(**{column: None}, version=EpisodeSlot.version + 1).execution_options(**plain))
        await self.session.execute(
            delete(VersionSwap).where(VersionSwap.to_member_id.in_(member_ids)).execution_options(**plain))
        await self.session.execute(
            update(VersionSwap).where(VersionSwap.from_member_id.in_(member_ids)).values(from_member_id=None)
            .execution_options(**plain))

    async def advance_swap(
        self, swap_id: int, expected_step: SwapStep, new_step: SwapStep, **values
    ) -> bool:
        """Move a swap from ``expected_step`` to ``new_step``, writing ``values`` with it."""
        if new_step in FINISHED_SWAP_STEPS:
            values.setdefault("finished_at", datetime.now(timezone.utc))
        result = await self.session.execute(
            update(VersionSwap)
            .where(VersionSwap.id == swap_id, VersionSwap.step == expected_step)
            .values(step=new_step, updated_at=datetime.now(timezone.utc), **values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def swaps_of_slot(self, slot_id: int, limit: int = 5) -> list[VersionSwap]:
        result = await self.session.execute(
            select(VersionSwap)
            .where(VersionSwap.slot_id == slot_id)
            .order_by(desc(VersionSwap.id))
            .limit(limit)
        )
        return list(result.scalars().all())

    async def delete_members(self, member_ids: Collection[int]) -> None:
        """Take members out of their slot; their torrents and files stay."""
        for chunk in in_chunks(member_ids):
            await self.session.execute(
                delete(SlotMember)
                .where(SlotMember.id.in_(chunk))
                .execution_options(synchronize_session=False)
            )

    async def find_swaps(
        self,
        limit: int,
        trigger: Optional[SwapTrigger] = None,
        slot_ids: Optional[Collection[int]] = None,
    ) -> list[VersionSwap]:
        stmt = select(VersionSwap)
        if trigger is not None:
            stmt = stmt.where(VersionSwap.trigger == trigger)
        if slot_ids is not None:
            stmt = stmt.where(VersionSwap.slot_id.in_(list(slot_ids)))
        result = await self.session.execute(
            stmt.order_by(desc(VersionSwap.id)).limit(limit).execution_options(populate_existing=True)
        )
        return list(result.scalars().all())
