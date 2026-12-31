"""The settle's view of episode slots: which release the file of a torrent
is, and what to do with it before anything is renamed.

``SlotPlanner.plan`` turns each torrent of one episode into a plan:

* ``PLACE``   the slot is empty: rename to the official name, then record it
              active with its file's id (``record_named``);
* ``ACTIVE``  it already is the slot's active release: it gets the name the
              slot has now;
* ``SWAP``    a newer release of the active one: a ``version_swap`` was
              started; the rename job runs it once the settle let go of the
              lane, and the swap marks the torrent renamed;
* ``STANDBY`` it fits but does not replace (older, pinned, paused, a swap in
              flight, or no switch can run, ``SwitchRules``): leave the file
              as it is, and decide again only when something asks or the
              episode has no file in use (``TorrentRepository.to_settle``);
* ``DEFER``   another new release of an empty slot got its ``PLACE`` this
              tick: leave the file; next tick it is compared with that one;
* ``HOLD``    held for the owner (``hold_reason``): no rename, no removal;
              the torrent is marked as a rename conflict so it stops retrying.

Only the versions ``SwitchRules.unmanaged`` lets through are managed, and of
those a torrent with one video that is no batch.
"""

from __future__ import annotations

import enum
import logging
import posixpath
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.episode_naming import read_episode, slot_key_of
from module.domain.episode_versions import (
    MOVIE_KEY,
    EpisodeKey,
    Hold,
    HoldKind,
    HoldReason,
    Place,
    ReleaseFacts,
    Replace,
    Standby,
    SwitchBlock,
    SwitchRules,
    decide,
    hold_kind,
    release_group_key,
    release_shape,
)
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapTrigger,
)
from module.domain.models.torrent import RenameError, Torrent
from module.domain.parser.analyser.bangumi_parser import BangumiParser
from module.domain.release_seats import seat_releases
from module.domain.relocate import shift_key
from module.domain.show_layout import name_after_edit
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.repositories.torrent import TorrentRepository

if TYPE_CHECKING:
    from module.domain.models.bangumi import Bangumi
    from module.domain.models.series import Series

logger = logging.getLogger(__name__)


class PlanKind(str, enum.Enum):
    PLACE = "place"
    ACTIVE = "active"
    SWAP = "swap"
    STANDBY = "standby"
    DEFER = "defer"
    HOLD = "hold"


@dataclass(frozen=True)
class Candidate:
    """A complete torrent of one video the settle is about to name ``official_path``."""

    torrent_id: int
    key: EpisodeKey
    official_path: str
    facts: ReleaseFacts
    title: str
    file_id: Optional[str] = None

    @property
    def official_stem(self) -> str:
        return posixpath.splitext(posixpath.basename(self.official_path))[0]


@dataclass(frozen=True)
class GoneRelease:
    """A release in use whose file nobody finds any more."""

    member_id: int
    torrent_id: int
    error: RenameError


@dataclass
class VersionPlan:
    kind: PlanKind
    slot_id: int
    member_id: int
    official_path: str
    swap_id: Optional[int] = None
    detail: str = ""
    file_id: Optional[str] = None


@dataclass
class PlanResult:
    plans: dict[int, VersionPlan] = field(default_factory=dict)
    holds: list[tuple[str, str]] = field(default_factory=list)


def release_facts_of(
    torrent: Torrent,
    bangumi: Bangumi,
    file_name: Optional[str],
    file_size: Optional[int] = None,
    *,
    torrent_name: Optional[str] = None,
    parser: Optional[BangumiParser] = None,
) -> Optional[ReleaseFacts]:
    """What the torrent and file names say about a release; None for a batch.

    ``torrent_episode`` and ``file_episode`` are what each name reads as on
    its own, so ``decide`` holds a release whose two names disagree (P3);
    with no ``file_name`` only the torrent name is read.
    """
    parser = parser or BangumiParser()
    parsed = parser.parse(torrent_name or torrent.name)
    if parsed.episode_end is not None:
        return None
    file_episode = None
    if file_name is not None:
        from_file = parser.parse(posixpath.splitext(posixpath.basename(file_name))[0])
        file_episode = from_file.episode if from_file.episode_end is None else None
    return ReleaseFacts(
        member_id=0,
        group_key=release_group_key(
            torrent.mikan_subgroup_id, parsed.group, bangumi.group_name, bangumi.id
        ),
        title_key=parsed.title_key,
        episode_token=parsed.episode_token,
        shape=release_shape(parsed.episode, parsed.episode_end),
        release_version=parsed.version or 1,
        version_marked=parsed.version is not None,
        first_seen_at=torrent.created_at,
        file_size=file_size or None,
        torrent_episode=parsed.episode,
        file_episode=file_episode,
    )


async def _reader(
    repo: EpisodeVersionRepository, series: Series, torrents: Collection[int]
) -> Callable[[int], Optional[str]]:
    """The slot key each of these releases is of: the one the owner put it
    in, else the one its name reads as with the offset of its card. None for
    a name that does not tell."""
    said = await repo.assigned_keys(torrents)
    names = await repo.names_and_offsets(torrents)
    reads: dict[int, Optional[str]] = {}

    def read(torrent_id: int) -> Optional[str]:
        if torrent_id in said:
            return said[torrent_id]
        if torrent_id not in reads:
            name, offset = names.get(torrent_id, (None, 0))
            episode = read_episode(f"{name}.mkv", (None, name), series.season, offset) if name else None
            reads[torrent_id] = slot_key_of(episode) if episode is not None else None
        return reads[torrent_id]

    return read


async def misnumbered(session: AsyncSession, series: Series) -> Optional[str]:
    """A release with a file in an episode its name and the offset of its
    card contradict, in words; None when there is none. Which of the two is
    right no row tells, and the next version would go by the name. Not one
    whose number the owner is asked about already."""
    repo = EpisodeVersionRepository(session)
    slots = await repo.seated_slots(series.id)
    torrents = {seat.torrent_id for slot in slots for seat in slot.seats}
    read = await _reader(repo, series, torrents)
    for slot in slots:
        for seat in slot.seats:
            if seat.gone or (seat.hold is not None and hold_kind(seat.hold) is HoldKind.PARSE):
                continue
            key = read(seat.torrent_id)
            if key not in (None, MOVIE_KEY, slot.key):
                name, offset = (await repo.names_and_offsets([seat.torrent_id]))[seat.torrent_id]
                return f"{name} is in {slot.key}, and reads as {key} with the offset {offset} of its card"
    return None


async def seat_show(session: AsyncSession, series: Series, method: str, *, by_offset: bool = False) -> bool:
    """Inside a turn: put each release of the show in the one slot of its
    episode (``domain/release_seats.py``, also for ``by_offset``), as its card
    says now. Whether anything changed. No commit."""
    repo = EpisodeVersionRepository(session)
    before = await repo.seated_slots(series.id)
    read = await _reader(repo, series, {seat.torrent_id for slot in before for seat in slot.seats})
    old = {slot.slot_id: slot for slot in before}
    after = [
        slot if slot.place == old[slot.slot_id].place else replace(slot, name=name_after_edit(
            slot.name, old[slot.slot_id].place, series.canonical_title, slot.place, method))
        for slot in seat_releases(before, series.season, read, by_offset=by_offset)
    ]
    if {slot.slot_id: slot for slot in after} == old:
        return False
    await repo.reseat(series.id, before, after)
    logger.info("[Versions] Show %s: its releases were put in the episode each is of", series.id)
    return True


async def move_releases(session: AsyncSession, torrents: Collection[int], old: Bangumi, new: Bangumi,
                        method: str) -> None:
    """Inside a turn: these releases went from card ``old`` to ``new``, of
    another show or with another offset. The settle gives one that has a file
    its episode there. It never does for one that has none, so what is known
    of that one goes along. Of one an older program left in two episodes, to
    the one its name reads as."""
    repo = EpisodeVersionRepository(session)
    read = await _reader(repo, new.series, torrents)
    await repo.leave_slots(torrents, {
        member.id: await _slot_there(repo, slot, key, new, method)
        for member, slot, key in _one_each(await repo.gone_versions(torrents), old, new, lambda _, key: key, read)})


async def copy_gone_versions(session: AsyncSession, rows: Mapping[int, int], old: Bangumi, new: Bangumi,
                             method: str) -> None:
    """Inside a turn: rows (by ID) of card ``old`` and the ones of card
    ``new`` for the same torrents. One without a file has none for the other
    card either, and its episode there says so."""
    repo = EpisodeVersionRepository(session)
    read = await _reader(repo, old.series, rows)
    for member, slot, key in _one_each(await repo.gone_versions(rows), old, new, lambda slot, _: slot.episode_key, read):
        await repo.add_member(await _slot_there(repo, slot, key, new, method), rows[member.torrent_id],
                              member.file_path, release_facts(member), member.file_state)


def _one_each(
    versions: Iterable[tuple[SlotMember, EpisodeSlot]], old: Bangumi, new: Bangumi,
    known: Callable[[EpisodeSlot, str], str], read: Callable[[int], Optional[str]],
) -> Collection[tuple[SlotMember, EpisodeSlot, str]]:
    """Of each torrent of card ``old`` one version, with the number its
    episode has with the offset of ``new``: from the one it is known by, for
    its names were read when it had a file. Not one that offset leaves no
    number. Of one an older program left in two episodes, the one its name
    reads as (``read``), of the numbers ``known`` tells it by."""
    found: dict[int, tuple[SlotMember, EpisodeSlot, str]] = {}
    for member, slot in versions:
        key = shift_key(slot.episode_key, (new.offset or 0) - (old.offset or 0))
        if key is not None and (
                member.torrent_id not in found or known(slot, key) == read(member.torrent_id)):
            found[member.torrent_id] = (member, slot, key)
    return found.values()


async def _slot_there(repo: EpisodeVersionRepository, slot: EpisodeSlot, key: str, new: Bangumi, method: str) -> int:
    """The episode ``key`` in the show of ``new``, named as ``slot`` is if it
    is not there yet."""
    place = (new.series.season, key)
    there, _ = await repo.get_or_create_slot(EpisodeKey(new.series_id, *place), name_after_edit(
        slot.official_name, (slot.season, slot.episode_key), new.series.canonical_title, place, method))
    return there.id


async def lose_release(
    session: AsyncSession, member_id: int, state: MemberFileState = MemberFileState.MISSING
) -> set[int]:
    """Inside a turn: the file of this release was looked for and is gone.
    The episode goes on without it. Returns ``questions_over``. No commit."""
    over = await questions_over(session, [member_id])
    await EpisodeVersionRepository(session).lose_file(member_id, state)
    return over


async def questions_over(session: AsyncSession, member_ids: Collection[int]) -> set[int]:
    """Inside the turn in which these releases lose their files, before that
    is written: what waited for the owner's answer because of them is decided
    again (``EpisodeVersionRepository.end_questions``). The torrents that is
    decided about. No commit."""
    over = await EpisodeVersionRepository(session).end_questions(member_ids)
    await TorrentRepository(session).stand_by(over)
    return over


def _held_parse(slot: EpisodeSlot, members: Collection[SlotMember]) -> list[ReleaseFacts]:
    """The releases whose number the owner is asked about."""
    return [
        release_facts(m) for m in members
        if m.hold_reason is not None and hold_kind(m.hold_reason) is HoldKind.PARSE and m.id != slot.active_member_id
    ]


class SlotPlanner:
    def __init__(self, session: AsyncSession, rules: SwitchRules):
        self.session = session
        self.rules = rules
        self.repo = EpisodeVersionRepository(session)

    async def plan(
        self, candidates: list[Candidate], sizes: Mapping[str, int], gone: Mapping[int, GoneRelease] = MappingProxyType({})
    ) -> PlanResult:
        """Decide every candidate and write members, holds and swaps; commits.

        ``sizes`` is the size of the video of each torrent (by info-hash) in
        the show's folder, and ``gone`` the releases in use (by slot) that are
        not there, as read from the downloader before this write.
        """
        result = PlanResult()
        groups: dict[EpisodeKey, list[Candidate]] = defaultdict(list)
        for candidate in sorted(candidates, key=lambda c: (c.facts.first_seen_at, c.torrent_id)):
            groups[candidate.key].append(candidate)
        # Each key touches only its own slot and members, so the slots that
        # exist already and their members are read for every key at once.
        existing = await self.repo.slots_by_keys(groups)
        members = await self.repo.members_of_slots([slot.id for slot in existing.values()])
        for key, group in groups.items():
            slot = existing.get(key)
            slot_members = members[slot.id] if slot is not None else None
            if slot is not None and await self._lose_in_use(slot, slot_members, group, gone.get(slot.id)):
                slot, slot_members = await self.repo.get_slot(slot.id, fresh=True), None
            await self._plan_slot(key, group, sizes, result, slot, slot_members)
        await self.session.commit()
        return result

    async def _lose_in_use(
        self, slot: EpisodeSlot, members: list[SlotMember], group: list[Candidate], gone: Optional[GoneRelease]
    ) -> bool:
        """Whether the episode lost its release in use, so that the first one
        that fits takes it. Not when a switch from it runs or starts now:
        that takes away what is left of it, as of any it replaces, and says
        itself what became of the two."""
        if gone is None or gone.member_id != slot.active_member_id:
            return False
        if await self.repo.inflight_swap(slot.id) is not None or await self._replaced_by(slot, members, group):
            return False
        await lose_release(self.session, gone.member_id)
        await TorrentRepository(self.session).lost(gone.torrent_id, gone.error)
        return True

    async def _replaced_by(self, slot: EpisodeSlot, members: list[SlotMember], group: list[Candidate]) -> bool:
        """One of these new releases is switched to by itself."""
        known = {member.torrent_id for member in members}
        # No member yet, so no id of one.
        new = {c.torrent_id: replace(c.facts, member_id=-c.torrent_id) for c in group if c.torrent_id not in known}
        view, waiting = await self.repo.slot_view(slot), _held_parse(slot, members)
        for candidate in group:
            facts = new.get(candidate.torrent_id)
            if facts is None:
                continue
            decision = decide(view, facts, [f for f in new.values() if f is not facts] + waiting, self.rules.policy)
            if isinstance(decision, Replace) and await self._switch_block(candidate, decision) is None:
                return True
        return False

    async def _plan_slot(
        self,
        key: EpisodeKey,
        group: list[Candidate],
        sizes: Mapping[str, int],
        result: PlanResult,
        slot: Optional[EpisodeSlot] = None,
        slot_members: Optional[list[SlotMember]] = None,
    ) -> None:
        if slot is None or slot_members is None:
            slot, _ = await self.repo.get_or_create_slot(key, group[0].official_stem)
            slot_members = await self.repo.members_of(slot.id)
        known: dict[int, SlotMember] = {}
        for member in slot_members:
            known.setdefault(member.torrent_id, member)
        undecided: list[Candidate] = []
        for candidate in group:
            member = known.get(candidate.torrent_id)
            if member is None or (
                slot.active_member_id is None and member.hold_reason is None
            ):
                undecided.append(candidate)
                continue
            await self._plan_known(slot, member, candidate, result)
        if not undecided:
            return
        if slot.active_member_id is None:
            await self._fill_empty(slot, undecided, result)
        else:
            in_use = next((m.torrent_id for m in slot_members if m.id == slot.active_member_id), None)
            torrent = await self.session.get(Torrent, in_use) if in_use is not None else None
            if torrent is not None and (size := sizes.get(torrent.hash or "")):
                await self.repo.set_file_state(slot.active_member_id, MemberFileState.READY, size)
            await self._decide_against_active(slot, undecided, result)

    async def _plan_known(self, slot, member: SlotMember, candidate: Candidate, result: PlanResult) -> None:
        if member.file_state is not MemberFileState.READY:
            # Seen here complete: it was downloaded again, or the rows an
            # older program left did not agree.
            await self.repo.set_file_state(member.id, MemberFileState.READY, candidate.facts.file_size)
        if member.id == slot.active_member_id:
            kind = PlanKind.ACTIVE
        elif member.hold_reason is not None:
            kind = PlanKind.HOLD
        else:
            kind = PlanKind.STANDBY
        result.plans[candidate.torrent_id] = VersionPlan(
            kind, slot.id, member.id, candidate.official_path,
            detail=member.hold_detail or "", file_id=candidate.file_id,
        )

    async def _member(self, slot_id: int, candidate: Candidate) -> SlotMember:
        member, _ = await self.repo.add_member(
            slot_id, candidate.torrent_id, "", candidate.facts, MemberFileState.READY
        )
        if member.file_gone:
            # Its file went, and it was downloaded again.
            await self.repo.set_file_state(member.id, MemberFileState.READY, candidate.facts.file_size)
        await self.session.refresh(member)
        return member

    async def _fill_empty(self, slot, undecided: list[Candidate], result: PlanResult) -> None:
        view = await self.repo.slot_view(slot)
        placed: Optional[VersionPlan] = None
        for candidate in undecided:
            if placed is not None:
                result.plans[candidate.torrent_id] = VersionPlan(
                    PlanKind.DEFER, slot.id, 0, candidate.official_path
                )
                continue
            member = await self._member(slot.id, candidate)
            facts = replace(candidate.facts, member_id=member.id)
            decision = decide(view, facts, [], self.rules.policy)
            if isinstance(decision, Place):
                placed = VersionPlan(
                    PlanKind.PLACE, slot.id, member.id, candidate.official_path, file_id=candidate.file_id
                )
                result.plans[candidate.torrent_id] = placed
                if slot.pinned_member_id not in (None, member.id):
                    # The pinned release is gone and this one takes its place.
                    await self.repo.set_pinned(slot.id, None, slot.version)
                continue
            await self._apply(slot.id, candidate, member, decision, result)

    async def _decide_against_active(
        self, slot, undecided: list[Candidate], result: PlanResult
    ) -> None:
        members = {c.torrent_id: await self._member(slot.id, c) for c in undecided}
        # Adding the members took SQLite's write lock: read the slot again so
        # a pin committed after ``plan`` read it decides, and no other pin
        # can commit before this plan does.
        slot = await self.repo.get_slot(slot.id, fresh=True)
        new_facts = {
            c.torrent_id: replace(c.facts, member_id=members[c.torrent_id].id) for c in undecided
        }
        held_parse = _held_parse(slot, await self.repo.members_of(slot.id))
        view = await self.repo.slot_view(slot)
        decided: set[int] = set()
        for candidate in undecided:
            member = await self.repo.get_member(members[candidate.torrent_id].id, fresh=True)
            if member.hold_reason is not None:
                await self._plan_known(slot, member, candidate, result)
                continue
            facts = new_facts[candidate.torrent_id]
            pending = [
                f for tid, f in new_facts.items()
                if tid != candidate.torrent_id and f.member_id not in decided
            ] + [f for f in held_parse if f.member_id != facts.member_id]
            decision = decide(view, facts, pending, self.rules.policy)
            decided.add(facts.member_id)
            await self._apply(slot.id, candidate, member, decision, result)
            view = await self.repo.slot_view(slot)

    async def _apply(self, slot_id, candidate: Candidate, member: SlotMember, decision, result) -> None:
        plan = VersionPlan(PlanKind.STANDBY, slot_id, member.id, candidate.official_path)
        if isinstance(decision, Hold):
            for member_id in decision.member_ids:
                held = await self.repo.get_member(member_id, fresh=True)
                if held is not None:
                    await self.repo.hold_member(held.id, decision.reason, decision.detail, held.version)
            plan = replace(plan, kind=PlanKind.HOLD, detail=decision.detail)
            result.holds.append((candidate.title, f"{decision.reason.value}：{decision.detail}"))
        elif isinstance(decision, Replace) and (block := await self._switch_block(candidate, decision)):
            logger.info(f"[Versions] Torrent {candidate.torrent_id} stands by: no switch can run ({block.value})")
        elif isinstance(decision, Replace):
            swap = await self.repo.create_swap(
                slot_id, decision.to_member_id, SwapTrigger.AUTO_UPGRADE,
                from_member_id=decision.from_member_id, honor_pin=True,
            )
            if swap is not None:
                await self.session.flush()
                plan = replace(plan, kind=PlanKind.SWAP, swap_id=swap.id)
        elif isinstance(decision, Standby):
            logger.info(f"[Versions] Torrent {candidate.torrent_id} stands by ({decision.reason.value})")
        result.plans[candidate.torrent_id] = plan

    async def _switch_block(self, candidate: Candidate, decision: Replace) -> Optional[SwitchBlock]:
        active = await self.repo.get_member(decision.from_member_id, fresh=True)
        active_torrent = active.torrent_id if active is not None else None
        states = await self.repo.rule_states([t for t in (candidate.torrent_id, active_torrent) if t is not None])
        return self.rules.block(states.get(candidate.torrent_id), states.get(active_torrent), replaces=True)

    async def record_named(self, plan: VersionPlan) -> None:
        """The file of ``plan`` now holds the official name: make it active,
        remember the name and the file's id (the file stays this member's
        once its download task is gone). No commit."""
        slot = await self.repo.get_slot(plan.slot_id, fresh=True)
        if slot is None:
            return
        if plan.file_id:
            await self.repo.set_file_state(plan.member_id, MemberFileState.READY, cloud_file_id=plan.file_id)
        stem = posixpath.splitext(posixpath.basename(plan.official_path))[0]
        if slot.active_member_id == plan.member_id and slot.official_name == stem:
            return
        if not await self.repo.place(slot.id, plan.member_id, slot.version, official_name=stem):
            await self.repo.set_active(slot.id, plan.member_id)

    async def record_unmanaged(self, plan: VersionPlan, target: str) -> None:
        """A file AutoBangumi does not know holds the official name. No commit."""
        member = await self.repo.get_member(plan.member_id, fresh=True)
        if member is not None:
            await self.repo.hold_member(
                member.id, HoldReason.UNMANAGED_NAME,
                f"正式檔名 {posixpath.basename(target)} 被不認得的檔案佔用", member.version,
            )
