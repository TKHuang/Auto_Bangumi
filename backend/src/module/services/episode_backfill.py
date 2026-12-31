"""Fill episode slots from torrents already renamed, without touching the downloader.

Each renamed (``done``) or blocked (``conflict``) torrent of a managed
bangumi becomes a member of the slot its name reads as. In a new slot the
torrent that took the official name first becomes active and the lineage.
Every other member goes through ``decide`` against the active one on its
own, whatever the settings say: a newer release of the active one is held as
``pre_existing`` (the owner approves those first, decision D1; v2 and v3 side
by side are both offered), anything else unlike it keeps the reason
``decide`` gives. Members and slots that already exist are left as they are,
so running it again changes nothing. A torrent whose name reads as no
episode is skipped (``unreadable``) and logged; the rest still fill.

An episode whose torrents are all blocked has no release with the official
name, so no slot is made for it: those torrents stay listed by
``GET /bangumi/rename-conflicts``, and its retry hands them to the renamer.
A blocked release that only stands by for the one in use waits for nobody any
more, so it becomes ``standby``.

Not managed: excluded rows, deleted bangumi, bangumi with ``path_override``
(their folder is not ``<root>/Season N``), and batch torrents (one member per
file needs the file listing, which this pass does not read).

The app runs it at startup through ``backfill_on_first_start`` only while no
slot exists: once slots exist the renamer keeps them filled, and a run then
would add back a release the owner took out of its slot (``dismiss``).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from module.domain.episode_naming import official_stem, read_episode, slot_key_of
from module.domain.episode_versions import (
    EpisodeKey,
    Hold,
    HoldReason,
    Place,
    ReleaseFacts,
    Replace,
    SlotView,
    Standby,
    VersionPolicy,
    decide,
    unmanaged,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.domain.parser.analyser.bangumi_parser import BangumiParser
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.repositories.torrent import TorrentRepository
from module.services.episode_slots import release_facts_of

_PROBE_SUFFIX = ".mp4"


@dataclass
class BackfillReport:
    torrents_read: int = 0
    slots_created: int = 0
    members_created: int = 0
    members_existing: int = 0
    placed: int = 0
    skipped: Counter = field(default_factory=Counter)
    holds: Counter = field(default_factory=Counter)
    standby: Counter = field(default_factory=Counter)
    pre_existing: list[int] = field(default_factory=list)
    awaiting_place: list[int] = field(default_factory=list)
    legacy_version_names: list[int] = field(default_factory=list)
    unplaced_conflicts: list[int] = field(default_factory=list)


@dataclass
class _Entry:
    torrent: Torrent
    facts: ReleaseFacts
    official_name: str
    renamed: bool
    regular_episode: bool


def _entry(
    parser: BangumiParser, torrent: Torrent, bangumi: Bangumi, method: str
) -> tuple[Optional[EpisodeKey], Optional[_Entry], Optional[str]]:
    facts = release_facts_of(torrent, bangumi, None, parser=parser)
    if facts is None:
        return None, None, "batch"
    episode = read_episode(
        f"{torrent.name}{_PROBE_SUFFIX}", (torrent.name,), bangumi.season, bangumi.offset or 0
    )
    if episode is None:
        return None, None, "unreadable"
    key = EpisodeKey(bangumi.series_id, bangumi.season, slot_key_of(episode))
    return (
        key,
        _Entry(
            torrent=torrent,
            facts=facts,
            official_name=official_stem(episode, bangumi.title, method),
            renamed=torrent.rename_status == RenameStatus.DONE,
            regular_episode=not episode.is_movie and episode.episode is not None,
        ),
        None,
    )


def _first_named(entries: list[_Entry]) -> Optional[_Entry]:
    renamed = sorted(
        (entry for entry in entries if entry.renamed),
        key=lambda entry: (entry.torrent.renamed_at or datetime.max, entry.torrent.id),
    )
    unmarked = [entry for entry in renamed if not entry.facts.version_marked]
    return (unmarked or renamed or [None])[0]


async def backfill_episode_slots(
    session: AsyncSession, policy: VersionPolicy, rename_method: str
) -> BackfillReport:
    """Create the slots and members for every renamed or blocked torrent; flushes, does not commit."""
    report = BackfillReport()
    if unmanaged(rename_method, own_folder=False):
        report.skipped["rename_method"] += 1
        return report

    repo = EpisodeVersionRepository(session)
    parser = BangumiParser()
    rows = await session.execute(
        select(Torrent, Bangumi)
        .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
        .options(joinedload(Bangumi.series, innerjoin=True))
        .where(Torrent.rename_status.in_([RenameStatus.DONE, RenameStatus.CONFLICT]))
        .order_by(Torrent.id)
    )
    groups: dict[EpisodeKey, list[_Entry]] = defaultdict(list)
    for torrent, bangumi in rows.all():
        report.torrents_read += 1
        if torrent.state == TorrentState.EXCLUDED:
            report.skipped["excluded"] += 1
        elif bangumi.deleted:
            report.skipped["deleted_bangumi"] += 1
        elif unmanaged(rename_method, own_folder=bool(bangumi.path_override)):
            report.skipped["path_override"] += 1
        elif not torrent.name:
            report.skipped["no_name"] += 1
        elif torrent.was_put_away:
            report.skipped["put_away"] += 1
        else:
            key, entry, skip = _entry(parser, torrent, bangumi, rename_method)
            if skip:
                report.skipped[skip] += 1
            else:
                groups[key].append(entry)

    existing = await repo.slots_by_keys(groups)
    to_fill: dict[EpisodeKey, list[_Entry]] = {}
    for key, entries in groups.items():
        slot = existing.get(key)
        has_active = slot is not None and slot.active_member_id is not None
        if _first_named(entries) is None and not has_active:
            report.skipped["unplaced_conflict"] += len(entries)
            report.unplaced_conflicts.extend(entry.torrent.id for entry in entries)
            continue
        to_fill[key] = entries
    await _fill_slots(repo, to_fill, existing, policy, report)
    await session.flush()
    return report


async def backfill_on_first_start(
    session: AsyncSession, policy: VersionPolicy, rename_method: str
) -> Optional[BackfillReport]:
    """Fill the slots and commit when there are none yet; None when there are."""
    if await EpisodeVersionRepository(session).has_slots():
        return None
    report = await backfill_episode_slots(session, policy, rename_method)
    await session.commit()
    return report


def describe(report: BackfillReport) -> str:
    return (
        f"{report.slots_created} slots, {report.members_created} versions, "
        f"{report.placed} placed, {len(report.pre_existing)} pre-existing for approval, "
        f"{len(report.unplaced_conflicts)} conflicts left for rename-conflicts, holds {dict(report.holds)}, "
        f"skipped {dict(report.skipped)}"
    )


async def _fill_slots(
    repo: EpisodeVersionRepository,
    to_fill: dict[EpisodeKey, list[_Entry]],
    existing: dict[EpisodeKey, EpisodeSlot],
    policy: VersionPolicy,
    report: BackfillReport,
) -> None:
    """Create the missing slots and members, place the first named release
    of each empty slot, then decide every new member against its slot.

    Each key's slot and members are its own, so the keys are handled in
    phases, each a few statements for all keys, instead of one after the
    other. It runs before the app serves, with no other writer, so a row
    read as missing is the row this call inserts."""
    if not to_fill:
        return
    missing = {key: entries[0].official_name for key, entries in to_fill.items() if key not in existing}
    await repo.create_slots(missing)
    report.slots_created += len(missing)
    slots = await repo.slots_by_keys(to_fill)

    before = await repo.members_of_slots([slot.id for slot in slots.values()])
    known = {
        (m.slot_id, m.torrent_id) for members in before.values() for m in members if m.file_path == ""
    }
    new_rows = []
    for key, entries in to_fill.items():
        slot = slots[key]
        for entry in entries:
            if (slot.id, entry.torrent.id) in known:
                report.members_existing += 1
            else:
                new_rows.append((slot.id, entry.torrent.id, "", entry.facts, MemberFileState.READY))
    await repo.add_members(new_rows)
    report.members_created += len(new_rows)
    members_by_slot = await repo.members_of_slots([slot.id for slot in slots.values()])
    member_of = {
        (m.slot_id, m.torrent_id): m
        for members in members_by_slot.values()
        for m in members
        if m.file_path == ""
    }

    new_members: dict[EpisodeKey, dict[int, tuple[_Entry, SlotMember]]] = {}
    places: list[tuple[EpisodeSlot, int, str]] = []
    for key, entries in to_fill.items():
        slot = slots[key]
        new_members[key] = {
            entry.torrent.id: (entry, member_of[(slot.id, entry.torrent.id)])
            for entry in entries
            if (slot.id, entry.torrent.id) not in known
        }
        if slot.active_member_id is None:
            first = _first_named([entry for entry, _ in new_members[key].values()])
            if first is not None:
                _, member = new_members[key].pop(first.torrent.id)
                places.append((slot, member.id, first.official_name))
                report.placed += 1
                if first.facts.version_marked and first.regular_episode:
                    report.legacy_version_names.append(first.torrent.id)
    await repo.place_many(places)
    if places:
        slots = await repo.slots_by_keys(to_fill)

    every_rule = replace(policy, auto_upgrade_release=True, auto_upgrade_silent_repost=True)
    standing_by: list[int] = []
    holds: list[tuple[int, HoldReason, str, int]] = []
    for key in to_fill:
        slot = slots[key]
        view = SlotView.of(
            slot,
            {member.id: release_facts(member) for member in members_by_slot[slot.id]},
            swap_in_flight=False,
            auto_paused=False,
        )
        for entry, member in new_members[key].values():
            decision = decide(view, release_facts(member), [], every_rule)
            if isinstance(decision, Replace):
                holds.append(
                    (member.id, HoldReason.PRE_EXISTING, "上線前就存在的新版本，等你批准後才換", member.version))
                report.pre_existing.append(entry.torrent.id)
                report.holds[HoldReason.PRE_EXISTING.value] += 1
            elif isinstance(decision, Hold):
                holds.append((member.id, decision.reason, decision.detail, member.version))
                report.holds[decision.reason.value] += 1
            elif isinstance(decision, Standby):
                report.standby[decision.reason.value] += 1
                standing_by.append(entry.torrent.id)
            elif isinstance(decision, Place):
                report.awaiting_place.append(entry.torrent.id)
    await repo.hold_members(holds)
    await TorrentRepository(repo.session).stand_by(standing_by)
