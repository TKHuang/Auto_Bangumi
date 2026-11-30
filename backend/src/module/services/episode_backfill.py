"""Fill episode slots from torrents already renamed, without touching the downloader.

Each renamed (``done``) or blocked (``conflict``) torrent of a managed
bangumi becomes a member of the slot its name reads as. In a new slot the
torrent that took the official name first becomes active and the lineage.
Every other member goes through ``decide``: a newer release of the active one
is held as ``pre_existing`` (the owner approves those first, decision D1),
anything else unlike it keeps the reason ``decide`` gives. Members and slots
that already exist are left as they are, so running it again changes nothing.

An episode whose torrents are all blocked has no release with the official
name, so no slot is made for it: those torrents stay listed by
``GET /bangumi/rename-conflicts``, and its retry hands them to the renamer.
A member in an empty slot would be listed nowhere: the renamer skips a
``conflict`` torrent, and nothing in an empty slot is held for the version center.

Not managed: excluded rows, deleted bangumi, bangumi with ``path_override``
(their folder is not ``<root>/Season N``), and batch torrents (one member per
file needs the file listing, which this pass does not read).

The app runs it at startup through ``backfill_on_first_start`` only while no
slot exists: once slots exist the renamer keeps them filled, and a run then
would add back a release the owner took out of its slot (``dismiss``).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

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
    episode_slot_key,
    release_group_key,
    release_shape,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import MemberFileState, SlotMember
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.domain.parser.analyser.bangumi_parser import BangumiParser
from module.domain.parser.analyser.torrent_parser import torrent_parser
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.services.renamer import RenamerService

_NAMING_METHODS = ("advance", "pn")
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
    parsed = parser.parse(torrent.name)
    if parsed.episode_end is not None:
        return None, None, "batch"
    episode = torrent_parser(
        f"{torrent.name}{_PROBE_SUFFIX}", torrent_name=torrent.name, season=bangumi.season
    )
    episode = RenamerService._apply_offset(episode, bangumi.offset or 0)
    if episode is None:
        return None, None, "offset_out_of_range"
    official = RenamerService.generate_rename_path(episode, bangumi.title, method)
    key = EpisodeKey(
        bangumi.series_id,
        bangumi.season,
        episode_slot_key(episode.episode, episode.episode_type, episode.is_movie),
    )
    facts = ReleaseFacts(
        member_id=0,
        group_key=release_group_key(torrent.mikan_subgroup_id, parsed.group),
        title_key=parsed.title_key,
        episode_token=parsed.episode_token,
        shape=release_shape(parsed.episode, parsed.episode_end),
        release_version=parsed.version or 1,
        version_marked=parsed.version is not None,
        first_seen_at=torrent.created_at,
        file_size=None,
    )
    return (
        key,
        _Entry(
            torrent=torrent,
            facts=facts,
            official_name=official.removesuffix(_PROBE_SUFFIX),
            renamed=torrent.rename_status == RenameStatus.DONE,
            regular_episode=not episode.is_movie and episode.episode is not None,
        ),
        None,
    )


def _first_named(entries: list[_Entry]) -> Optional[_Entry]:
    """The renamed entry that took the official name: the first renamed without a vN, else the first renamed.

    Before official names dropped vN, only an unmarked release of a regular
    episode was renamed to the plain name; a v2 got ``S01E06v2``.
    """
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
    if rename_method not in _NAMING_METHODS:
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
        elif bangumi.path_override:
            report.skipped["path_override"] += 1
        elif not torrent.name:
            report.skipped["no_name"] += 1
        else:
            key, entry, skip = _entry(parser, torrent, bangumi, rename_method)
            if skip:
                report.skipped[skip] += 1
            else:
                groups[key].append(entry)

    for key, entries in groups.items():
        if _first_named(entries) is None and not await _has_active(repo, key):
            report.skipped["unplaced_conflict"] += len(entries)
            report.unplaced_conflicts.extend(entry.torrent.id for entry in entries)
            continue
        await _fill_slot(repo, key, entries, policy, report)
    await session.flush()
    return report


async def _has_active(repo: EpisodeVersionRepository, key: EpisodeKey) -> bool:
    slot = await repo.get_slot_by_key(key)
    return slot is not None and slot.active_member_id is not None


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


async def _fill_slot(
    repo: EpisodeVersionRepository,
    key: EpisodeKey,
    entries: list[_Entry],
    policy: VersionPolicy,
    report: BackfillReport,
) -> None:
    slot, created = await repo.get_or_create_slot(key, entries[0].official_name)
    report.slots_created += created

    new_members: dict[int, tuple[_Entry, SlotMember]] = {}
    for entry in entries:
        member, member_created = await repo.add_member(
            slot.id, entry.torrent.id, "", entry.facts, MemberFileState.READY
        )
        if member_created:
            await repo.session.refresh(member)
            report.members_created += 1
            new_members[entry.torrent.id] = (entry, member)
        else:
            report.members_existing += 1

    if slot.active_member_id is None:
        first = _first_named([entry for entry, _ in new_members.values()])
        if first is not None:
            _, member = new_members.pop(first.torrent.id)
            await repo.place(slot.id, member.id, slot.version, official_name=first.official_name)
            report.placed += 1
            if first.facts.version_marked and first.regular_episode:
                report.legacy_version_names.append(first.torrent.id)
        slot = await repo.get_slot(slot.id, fresh=True)

    members = {member.id: member for member in await repo.members_of(slot.id)}
    active = members.get(slot.active_member_id)
    lineage = members.get(slot.lineage_member_id)
    view = SlotView(
        slot_id=slot.id,
        active=release_facts(active) if active else None,
        lineage=release_facts(lineage) if lineage else None,
        pinned_member_id=slot.pinned_member_id,
        swap_in_flight=False,
    )
    waiting = [release_facts(member) for _, member in new_members.values()]
    for entry, member in new_members.values():
        candidate = release_facts(member)
        pending = [facts for facts in waiting if facts.member_id != member.id]
        decision = decide(view, candidate, pending, policy)
        if isinstance(decision, Replace):
            await repo.hold_member(
                member.id,
                HoldReason.PRE_EXISTING,
                "上線前就存在的新版本，等你批准後才換",
                member.version,
            )
            report.pre_existing.append(entry.torrent.id)
            report.holds[HoldReason.PRE_EXISTING.value] += 1
        elif isinstance(decision, Hold):
            await repo.hold_member(member.id, decision.reason, decision.detail, member.version)
            report.holds[decision.reason.value] += 1
        elif isinstance(decision, Standby):
            report.standby[decision.reason.value] += 1
        elif isinstance(decision, Place):
            report.awaiting_place.append(entry.torrent.id)

