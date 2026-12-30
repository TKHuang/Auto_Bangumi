"""The settle: puts the files of each show in the folder its rule names, under
their names, with a downloader that moves and renames by torrent
(qBittorrent). Nothing else moves or names them, but a version swap the video
of its episode: once that is in use, the other files of its torrent are due
here.

An edit only writes what is wanted and marks the show's rows ``pending``
(``services/bangumi_rules.py``). One settle step of a show then

1. reads what is wanted in one queue turn, with the versions of the series
   and its cards;
2. observes the torrents, moves those in another folder and waits up to
   ``MOVE_WAIT`` for them to land; one that takes longer is left to the next
   step;
3. plans the names of the whole folder, subtitles and packs in it
   (``domain/show_layout.py``), after the episode slots said which release has
   each official name (``services/episode_slots.py``), and renames in that
   order;
4. observes again and writes what it read, in a turn that finds the versions
   as in 1. After an edit in between nothing is written: its rows are
   ``pending`` and the next step settles them.

What is there is what the disk shows (``Presence``): a video that is gone from
it is told as ``file_gone``, whatever its torrent says. Its release is missing
and not in use from that turn on, so another one takes the episode; the other
files of a pack are settled as usual.

So a step may stop anywhere: what a lost answer did is what the next one
observes. What is left to do is told by ``rename_status``
(``TorrentRepository.to_settle``); ``renamed_at`` is when the episode was first
there to watch and is never cleared. A release another one has the episode of
is written down as ``standby``, so a tick with nothing to do asks the
downloader nothing.

A subtitle never stands in the way of its video: with the video in place the
episode is, and ``subtitle`` only says what is left beside it.

A release is of the episode whose slot it is in, whatever an edit, the owner
or an older program put it there for; one in no slot yet is read from the
names in the ``.torrent``. A torrent still downloading is moved, and named once
it is complete.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import (
    downloader_lane,
    outside_queue,
    serialized,
    yielding,
)
from module.domain.episode_naming import slot_key_of
from module.domain.episode_versions import EpisodeKey, SwitchRules
from module.domain.models.torrent import RenameError, RenameStatus, Torrent
from module.domain.show_layout import (
    FileRef,
    NamePlan,
    NamingRule,
    TorrentNames,
    is_video,
    name_files,
    name_unseen,
    plan_names,
    same_folder,
)
from module.domain.torrent_manifest import ManifestError
from module.repositories.bangumi import BangumiRepository
from module.repositories.downloader_removal import DownloaderRemovalRepository, Removal
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.torrent import TorrentRepository
from module.services.downloader.interface import (
    FileIdentity,
    HeldTorrent,
    Presence,
    RenameOutcome,
    TorrentInfo,
)
from module.services.episode_slots import (
    Candidate,
    PlanKind,
    PlanResult,
    SlotPlanner,
    VersionPlan,
    release_facts_of,
)

if TYPE_CHECKING:
    from module.services.downloader.interface import PathDownloaderProtocol

logger = logging.getLogger(__name__)

MOVE_WAIT = 5.0
"""Seconds one step waits for the moves it asked for."""
_LOOK_EVERY = 0.25

_original_names: dict[str, dict[int, str]] = {}
"""What the ``.torrent`` of each complete torrent still to settle lists; an
info-hash names one list of files for ever."""


@dataclass(frozen=True)
class _Card:
    id: int
    folder: str
    rule: NamingRule
    own_folder: bool

    def like(self, other: _Card) -> bool:
        return (self.folder, self.rule) == (other.folder, other.rule)


@dataclass(frozen=True)
class _Row:
    """A torrent row to settle, as the step read it."""

    id: int
    card: int
    hash: str
    name: str
    named_before: bool
    status: RenameStatus
    error: Optional[str]
    folder: Optional[str]


@dataclass(frozen=True)
class _Unit:
    """One torrent of the show with the card that says where its files go."""

    hash: str
    card: _Card
    release: int
    """The torrent row the episode slots know it by."""
    rows: tuple[_Row, ...]
    """The rows that wait for it: more than one when cards of the show that
    want the same have the same torrent."""
    episode: Optional[str]
    """The key of the episode slot it is in; its names tell while it is in
    none."""
    official_name: Optional[str]

    @property
    def name(self) -> str:
        return self.rows[0].name


@dataclass(frozen=True)
class _Wanted:
    """What the database said of a show in one turn."""

    series_id: int
    versions: tuple[int, dict[int, int]]
    units: tuple[_Unit, ...]
    shared: tuple[_Row, ...]
    """Rows whose torrent a card that wants something else settles."""
    blocked: Mapping[str, str]
    """The torrents that wait for the owner to clear a name, with the folder
    they go to: their files are still to land there."""
    going: tuple[Removal, ...]
    """The torrents qBittorrent still has to delete: the names of their files
    come free."""


@dataclass(frozen=True)
class _Result:
    status: RenameStatus
    target: Optional[str] = None
    error: Optional[RenameError] = None
    count: int = 0
    """How many videos have their name, for one in place."""
    in_place: bool = False
    """Its videos are where the rule says, under their names."""


_STANDS_BY = _Result(RenameStatus.STANDBY)


def _done(count: int) -> _Result:
    return _Result(RenameStatus.DONE, count=count, in_place=True)


def _conflict(target: str) -> _Result:
    return _Result(RenameStatus.CONFLICT, target=target)


def _told(error: RenameError) -> _Result:
    """Nothing more to try by itself: the page says why."""
    return _Result(RenameStatus.CONFLICT, error=error)


def _failed(error: RenameError) -> _Result:
    return _Result(RenameStatus.ERROR, error=error)


@dataclass
class _Step:
    """What one step found out about a show."""

    results: dict[str, _Result] = field(default_factory=dict)
    """By info-hash; a torrent without one stays as it is, ``pending``."""
    there: set[str] = field(default_factory=set)
    plans: dict[int, VersionPlan] = field(default_factory=dict)


@dataclass
class _Folder:
    """One folder of the show: what is there and what is still to land."""

    files: list[FileIdentity]
    there: list[tuple[_Unit, HeldTorrent]] = field(default_factory=list)
    refused: list[tuple[_Unit, HeldTorrent]] = field(default_factory=list)
    landing: set[str] = field(default_factory=set)


class RenamerService:
    def __init__(self, session: AsyncSession, rules: SwitchRules):
        self.session = session
        self.rules = rules
        self.planner = SlotPlanner(session, rules)
        self.torrents = TorrentRepository(session)
        self.slots = EpisodeVersionRepository(session)

    async def settle_due(self, downloader: PathDownloaderProtocol) -> None:
        """One step of every show that has something to settle. Raises when
        the downloader does not answer at all; one show that fails leaves the
        others to go on."""
        async with serialized(self.session):
            await self.torrents.release_shared()
            due = await self.torrents.to_settle()
            await self.session.commit()
        for info_hash in _original_names.keys() - {row.torrent.hash for row in due}:
            del _original_names[info_hash]
        if not due:
            return
        held = await downloader.held_hashes(sorted({row.torrent.hash for row in due}))
        shows = {
            row.series_id for row in due
            if row.torrent.hash in held or row.torrent.renamed_at is not None
        }
        for series_id in sorted(shows):
            try:
                await self.settle_series(downloader, series_id)
            except Exception as e:
                await self.session.rollback()
                logger.exception("[Settle] Show %s stopped halfway, the next tick goes on: %s", series_id, e)

    async def settle_series(self, downloader: PathDownloaderProtocol, series_id: int) -> None:
        """One step of one show, in the downloader lane; the queue is handed
        back while the downloader answers."""
        planned = PlanResult()
        try:
            async with downloader_lane(), serialized(self.session):
                wanted = await self._read(series_id)
                await self.session.commit()
                if wanted is not None:
                    await self._settle(yielding(downloader, self.session), wanted, planned)
        finally:
            await self._notify_holds(planned)

    # What is wanted

    async def _read(self, series_id: int) -> Optional[_Wanted]:
        due = [row.torrent for row in await self.torrents.to_settle(series_id)]
        if not due:
            return None
        cards = await BangumiRepository(self.session).list_by_series(series_id, fresh=True, include_deleted=True)
        by_id = {
            card.id: _Card(card.id, card.save_path,
                           NamingRule(card.title, card.season, card.offset or 0, self.rules.method),
                           bool(card.path_override))
            for card in cards
        }
        settlers = await self.torrents.settlers({t.hash for t in due})
        releases = [row.torrent.id for row in settlers.values()]
        known = await self.slots.slot_keys(releases, series_id, cards[0].season) if cards else {}
        officials = await self.slots.official_names(releases)
        rows: dict[str, list[_Row]] = defaultdict(list)
        shared: list[_Row] = []
        for t in due:
            row = _Row(t.id, t.bangumi_id, t.hash, t.name or "", t.renamed_at is not None,
                       RenameStatus(t.rename_status), t.rename_error, t.pikpak_cloud_path)
            settler = settlers[t.hash]
            own = settler.series_id == series_id and by_id[settler.torrent.bangumi_id].like(by_id[t.bangumi_id])
            if own:
                rows[t.hash].append(row)
            else:
                shared.append(row)
        units = tuple(
            _Unit(info_hash, by_id[settlers[info_hash].torrent.bangumi_id], settlers[info_hash].torrent.id,
                  tuple(waiting), known.get(settlers[info_hash].torrent.id),
                  officials.get(settlers[info_hash].torrent.id))
            for info_hash, waiting in rows.items()
        )
        blocked = {t.hash: by_id[t.bangumi_id].folder for t in await self.torrents.blocked_on_a_name(series_id)}
        going = tuple(await DownloaderRemovalRepository(self.session).owed())
        return _Wanted(series_id, _versions(cards), units, tuple(shared), blocked, going)

    async def _unchanged(self, wanted: _Wanted) -> bool:
        """Inside a turn: the show and its cards are as the step read them."""
        cards = await BangumiRepository(self.session).list_by_series(
            wanted.series_id, fresh=True, include_deleted=True)
        if cards:
            series, versions = _versions(cards)
            before, known = wanted.versions
            if series == before and all(versions.get(card) == version for card, version in known.items()):
                return True
        logger.info("[Settle] Show %s was changed meanwhile, the next step settles it", wanted.series_id)
        return False

    # What is there

    async def _settle(self, downloader: Any, wanted: _Wanted, planned: PlanResult) -> None:
        held = await downloader.held(list(dict.fromkeys([
            *(unit.hash for unit in wanted.units), *wanted.blocked, *(row.info_hash for row in wanted.going)])))
        held |= await self._move(downloader, wanted.units, held)
        step = _Step()
        folders = await self._survey(downloader, wanted, held)
        for unit in wanted.units:
            if unit.hash not in held:
                _judge_gone(unit, folders, step)
        names = await self._names(downloader, folders)
        if any(names.values()):
            found = await self._plan_versions(wanted, folders, names)
            if found is None:
                return
            planned.plans, planned.holds = found.plans, found.holds
            step.plans = found.plans
        for path, folder in folders.items():
            await self._name_folder(downloader, path, folder, names, step)
        await self._record(wanted, step)

    async def _move(
        self, downloader: Any, units: Iterable[_Unit], held: Mapping[str, HeldTorrent]
    ) -> dict[str, HeldTorrent]:
        """Send each torrent that is in another folder to its own, and wait a
        little for them to land. Returns those observed again."""
        def away(unit: _Unit, now: Mapping[str, HeldTorrent]) -> bool:
            torrent = now.get(unit.hash)
            return torrent is not None and not same_folder(torrent.folder, unit.card.folder)

        batches: dict[str, list[str]] = defaultdict(list)
        for unit in units:
            if away(unit, held) and not held[unit.hash].moving:
                batches[unit.card.folder].append(unit.hash)
        sent: set[str] = set()
        for folder, hashes in batches.items():
            logger.info("[Settle] Moving %s torrent(s) to %s", len(hashes), folder)
            try:
                if await downloader.move_torrent(hashes, folder):
                    sent.update(hashes)
            except Exception as e:
                logger.warning("[Settle] The move to %s got no answer: %s", folder, e)
        moving = [unit for unit in units if unit.hash in held and (held[unit.hash].moving or away(unit, held))]
        if not moving:
            return {}
        deadline = time.monotonic() + MOVE_WAIT
        while True:
            now = await downloader.held([unit.hash for unit in moving])
            landing = any(
                unit.hash in now and (now[unit.hash].moving or (unit.hash in sent and away(unit, now)))
                for unit in moving
            )
            if not landing or time.monotonic() >= deadline:
                return now
            async with outside_queue(self.session, timeout=None):
                await asyncio.sleep(_LOOK_EVERY)

    async def _survey(
        self, downloader: Any, wanted: _Wanted, held: Mapping[str, HeldTorrent]
    ) -> dict[str, _Folder]:
        """The folders of the show that have something to do, listed after
        the moves."""
        needed = {
            unit.card.folder for unit in wanted.units
            if unit.hash in held or any(row.named_before for row in unit.rows)
        }
        folders = {path: _Folder(await downloader.list_folder(path)) for path in sorted(needed)}
        for unit in wanted.units:
            torrent = held.get(unit.hash)
            if torrent is None:
                continue
            folder = folders[unit.card.folder]
            if same_folder(torrent.folder, unit.card.folder) and not torrent.moving:
                folder.there.append((unit, torrent))
                if not torrent.complete:
                    folder.landing.update(_to_land(torrent))
                continue
            folder.landing.update(_to_land(torrent))
            if not torrent.moving:
                folder.refused.append((unit, torrent))
        for info_hash, path in wanted.blocked.items():
            torrent = held.get(info_hash)
            if torrent is not None and path in folders and not same_folder(torrent.folder, path):
                folders[path].landing.update(_to_land(torrent))
        for row in wanted.going:
            files = {*(row.files or ()), *(held[row.info_hash].paths if row.info_hash in held else ())}
            for where, name in map(posixpath.split, files):
                for path, folder in folders.items():
                    if same_folder(where, path):
                        folder.landing.add(name)
        return folders

    async def _names(self, downloader: Any, folders: Mapping[str, _Folder]) -> dict[str, Optional[TorrentNames]]:
        """The names the files of each complete torrent get; None for one
        that has to wait."""
        names: dict[str, Optional[TorrentNames]] = {}
        for folder in folders.values():
            for unit, torrent in folder.there:
                if not torrent.complete or not torrent.files:
                    names[unit.hash] = None
                    continue
                if unit.hash not in _original_names:
                    try:
                        _original_names[unit.hash] = await downloader.original_names(unit.hash)
                    except ManifestError as e:
                        logger.warning("[Settle] The names in the torrent of %s cannot be read: %s", unit.name, e)
                        names[unit.hash] = TorrentNames(error=RenameError.UNPARSED)
                        continue
                names[unit.hash] = name_files(_original_names[unit.hash], unit.name, unit.card.rule, unit.episode)
        return names

    async def _plan_versions(
        self, wanted: _Wanted, folders: Mapping[str, _Folder], names: Mapping[str, Optional[TorrentNames]],
    ) -> Optional[PlanResult]:
        """In one turn: which release of each episode has its official name.
        None when the show was changed meanwhile."""
        if not await self._unchanged(wanted):
            await self.session.commit()
            return None
        cards = BangumiRepository(self.session)
        candidates: list[Candidate] = []
        sizes: dict[str, int] = {}
        for folder in folders.values():
            sizes |= _video_sizes(folder.files)
            for unit, torrent in folder.there:
                got = names[unit.hash]
                if got is None or got.episode is None or self.rules.unmanaged(unit.card.own_folder):
                    continue
                row = await self.session.get(Torrent, unit.release)
                card = await cards.get_by_id(unit.card.id)
                if row is None or card is None:
                    continue
                [index] = got.videos
                now = next(f for f in torrent.files if f.index == index)
                if now.presence is Presence.GONE:
                    continue
                facts = release_facts_of(row, card, _original_names[unit.hash][index], now.size,
                                         torrent_name=row.name or posixpath.splitext(now.name)[0])
                if facts is None:
                    continue
                key = EpisodeKey(wanted.series_id, unit.card.rule.season, slot_key_of(got.episode))
                own = next((f.file_id for f in folder.files if f.owner_hash == unit.hash and f.name == now.name), None)
                candidates.append(Candidate(row.id, key, got.names[index], facts, unit.card.rule.title, own))
        return await self.planner.plan(candidates, sizes)

    # What is done about it

    async def _name_folder(
        self, downloader: Any, path: str, folder: _Folder, names: Mapping[str, Optional[TorrentNames]], step: _Step,
    ) -> None:
        """Rename the files of one folder and say what each torrent there is."""
        to_name: dict[str, tuple[_Unit, HeldTorrent, TorrentNames]] = {}
        for unit, torrent in folder.there:
            step.there.add(unit.hash)
            got = names[unit.hash]
            if got is None:
                continue
            plan = step.plans.get(unit.release)
            if got.clash is not None:
                step.results[unit.hash] = _conflict(got.clash)
            elif plan is not None and plan.kind is PlanKind.HOLD:
                step.results[unit.hash] = _conflict(plan.official_path)
            elif plan is not None and plan.kind in (PlanKind.STANDBY, PlanKind.SWAP):
                step.results[unit.hash] = _STANDS_BY
            elif plan is None or plan.kind in (PlanKind.PLACE, PlanKind.ACTIVE):
                to_name[unit.hash] = (unit, torrent, got)
        current: dict[FileRef, str] = {}
        wanted: dict[FileRef, str] = {}
        videos: set[FileRef] = set()
        for unit, torrent, got in to_name.values():
            for file in torrent.files:
                if file.presence is Presence.GONE:
                    continue
                if file.index in got.names:
                    current[(unit.hash, file.index)] = file.name
                    wanted[(unit.hash, file.index)] = got.names[file.index]
                if file.index in got.videos:
                    videos.add((unit.hash, file.index))
        ours = {(ref[0], name) for ref, name in current.items()}
        kept = {f.name for f in folder.files if (f.owner_hash, f.name) not in ours} - folder.landing
        plan = plan_names(current, wanted, videos=videos, kept=kept, later=folder.landing)
        failed = await self._rename(downloader, path, plan, videos)
        now = {info_hash: torrent for info_hash, (_, torrent, _) in to_name.items()}
        if plan.renames:
            now = await downloader.held(list(to_name))
        for info_hash, (_, _, got) in to_name.items():
            result = _judge_named(info_hash, path, now.get(info_hash), got, plan.conflicts, failed)
            if result is not None:
                step.results[info_hash] = result
        leaving = {rename.old for rename in plan.renames}
        for unit, torrent in folder.refused:
            result = _judge_refused(unit, torrent, folder.files, leaving)
            if result is not None:
                step.results[unit.hash] = result

    async def _rename(
        self, downloader: Any, path: str, plan: NamePlan, videos: set[FileRef]
    ) -> dict[FileRef, _Result]:
        """Do the renames in order; returns those that did not work. What
        needed the name such a file still has is left for the next step."""
        failed: dict[FileRef, _Result] = {}
        left: set[FileRef] = set()
        still_held: set[str] = set()
        for rename in plan.renames:
            info_hash = rename.file[0]
            behind_video = rename.file not in videos and any(
                ref[0] == info_hash and ref in videos for ref in (*failed, *left))
            if rename.file in left or rename.file in failed or rename.new in still_held or behind_video:
                left.add(rename.file)
                still_held.add(rename.old)
                continue
            logger.info("[Settle] %s -> %s", rename.old, rename.new)
            torrent = TorrentInfo(hash=info_hash, name="", state="", progress=1.0, save_path=path, size=0, files=[])
            try:
                outcome = await downloader.torrents_rename_file(torrent, rename.old, rename.new)
            except Exception as e:
                logger.warning("[Settle] The rename to %s got no answer, stopping here: %s", rename.new, e)
                return failed
            if outcome is RenameOutcome.OK:
                continue
            still_held.add(rename.old)
            if outcome is RenameOutcome.CONFLICT:
                failed[rename.file] = _conflict(rename.new)
            else:
                failed[rename.file] = _failed(
                    RenameError.DOWNLOADER if rename.file in videos else RenameError.SUBTITLE)
        return failed

    async def _record(self, wanted: _Wanted, step: _Step) -> None:
        """Write what the step read back, if the show is still as it was when
        the step read what is wanted."""
        if not await self._unchanged(wanted):
            await self.session.commit()
            return
        for unit in wanted.units:
            result = step.results.get(unit.hash)
            for row in unit.rows:
                values = _values(row, result, unit.card.folder if unit.hash in step.there else None)
                if values and not await self.torrents.record_settled(row.id, row.card, row.hash, **values):
                    result = None
            if result is None:
                continue
            if result.error is RenameError.FILE_GONE and not result.in_place:
                for member in await self.slots.members_of_torrent(unit.release):
                    await self.slots.lose_file(member.id)
            plan = step.plans.get(unit.release)
            if plan is None:
                continue
            if result.in_place:
                await self.planner.record_named(plan)
            elif result.target is not None and plan.kind is PlanKind.PLACE:
                await self.planner.record_unmanaged(plan, result.target)
        for row in wanted.shared:
            await self.torrents.record_settled(
                row.id, row.card, row.hash, **_values(row, _told(RenameError.SHARED), None))
        await self.session.commit()

    async def _notify_holds(self, planned: PlanResult) -> None:
        if not planned.holds:
            return
        from module.conf import settings
        from module.services.version_swap import notify_version_hold

        for title, detail in planned.holds:
            await notify_version_hold(settings, title, detail)


def _versions(cards: list) -> tuple[int, dict[int, int]]:
    return (cards[0].series.version if cards else 0, {card.id: card.version for card in cards})


def _video_sizes(files: Iterable[FileIdentity]) -> dict[str, int]:
    """The size of the video of each torrent that has one there."""
    found: dict[str, list[int]] = defaultdict(list)
    for file in files:
        if file.owner_hash and file.size and is_video(file.name):
            found[file.owner_hash].append(file.size)
    return {info_hash: sizes[0] for info_hash, sizes in found.items() if len(sizes) == 1}


def _to_land(torrent: HeldTorrent) -> set[str]:
    """The names its files still bring along; one that is gone brings none."""
    return {file.name for file in torrent.files if file.presence is not Presence.GONE}


def _judge_gone(unit: _Unit, folders: Mapping[str, _Folder], step: _Step) -> None:
    """The downloader does not have the torrent. One never named may still be
    on its way there. The file of one named before is where it was: under
    the wanted name, or the downloader can neither move nor name it."""
    if not any(row.named_before for row in unit.rows):
        return
    name = unit.official_name or name_unseen(unit.name, unit.card.rule)
    in_place = any(
        is_video(file.name) and posixpath.splitext(file.name)[0] == name
        for file in folders[unit.card.folder].files if file.owner_hash in (None, unit.hash)
    )
    if in_place:
        step.there.add(unit.hash)
    step.results[unit.hash] = _done(1) if in_place else _told(RenameError.NOT_HELD)


def _judge_refused(
    unit: _Unit, torrent: HeldTorrent, files: Iterable[FileIdentity], leaving: set[str]
) -> Optional[_Result]:
    """Why a torrent is neither moving nor in its folder: its video is gone,
    another file has one of its names there, or the downloader did not move
    it. None when that file has just got another name."""
    if torrent.videos and all(file.presence is Presence.GONE for file in torrent.videos):
        return _told(RenameError.FILE_GONE)
    taken = {file.name for file in files if file.owner_hash != unit.hash}
    in_the_way = next((file.name for file in torrent.files if file.name in taken), None)
    if in_the_way is None:
        return _failed(RenameError.MOVE)
    return None if in_the_way in leaving else _conflict(in_the_way)


def _judge_named(
    info_hash: str, path: str, torrent: Optional[HeldTorrent], names: TorrentNames,
    conflicts: Mapping[FileRef, str], failed: Mapping[FileRef, _Result],
) -> Optional[_Result]:
    """What a torrent in place is after the renames; None when it is not
    settled yet. A downloader that cannot see the disk (``UNSEEN``) is taken
    at its torrent's word: nothing is deleted because of it."""
    settled = (torrent is not None and torrent.complete and not torrent.moving
               and same_folder(torrent.folder, path))
    now = {f.index: f.name for f in torrent.files if f.presence is not Presence.GONE} if settled else {}
    there = [index for index in names.videos if index in now]
    if settled and names.videos and not there:
        return _told(RenameError.FILE_GONE)
    stopped = {ref[1]: _conflict(name) for ref, name in conflicts.items() if ref[0] == info_hash}
    stopped |= {ref[1]: result for ref, result in failed.items() if ref[0] == info_hash}
    for index in names.videos:
        if index in stopped:
            return stopped[index]
    if not settled:
        return None
    left = {index for index, name in names.names.items() if index in now and now[index] != name}
    if left & set(names.videos):
        return None
    if names.error not in (None, RenameError.SUBTITLE):
        return _failed(names.error)
    if left - stopped.keys():
        return None
    if len(there) < len(names.videos):
        named = sum(index in names.names for index in there) or len(there)
        return _Result(RenameStatus.CONFLICT, error=RenameError.FILE_GONE, count=named, in_place=True)
    subtitles = [stopped[index] for index in sorted(left)]
    if any(result.status is RenameStatus.ERROR for result in subtitles):
        return _Result(RenameStatus.ERROR, error=RenameError.SUBTITLE, count=names.count, in_place=True)
    if subtitles or names.error is not None:
        # Its language cannot be told, or its name is taken: trying again
        # changes neither.
        taken = subtitles[0].target if subtitles else None
        return _Result(RenameStatus.CONFLICT, taken, RenameError.SUBTITLE, names.count, in_place=True)
    return _done(names.count)


def _values(row: _Row, result: Optional[_Result], folder: Optional[str]) -> dict[str, Any]:
    """The columns of ``row`` the step changes; none when it says the same."""
    values: dict[str, Any] = {}
    if folder is not None and folder != row.folder:
        values["pikpak_cloud_path"] = folder
    if result is None:
        return values
    error = result.error.value if result.error is not None else None
    if (result.status, error) != (row.status, row.error):
        values |= {
            "rename_status": result.status, "rename_conflict_target": result.target, "rename_error": error}
    if result.in_place:
        values |= {
            "downloaded": True, "renamed_file_count": result.count,
            "renamed_at": func.coalesce(Torrent.renamed_at, datetime.now(timezone.utc)),
        }
    return values
