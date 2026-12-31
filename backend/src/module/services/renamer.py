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
   step. Before a move is asked for, a turn writes where the torrent is and
   where it goes (``moves_to``);
3. plans the names of the whole folder, subtitles and packs in it
   (``domain/show_layout.py``), after the episode slots said which release has
   each official name (``services/episode_slots.py``), and renames in that
   order;
4. observes again and writes what it read, in a turn that finds the versions
   as in 1. After an edit in between nothing is written: its rows are
   ``pending`` and the next step settles them.

What is there is what the disk shows (``Presence``): a video that is gone from
it is told as ``file_gone``, whatever its torrent says. One turn writes all
that follows: its release is missing and not in use, what waited for the
owner's answer because of it is decided again (``lose_release``), and its row
counts nothing to watch. The other files of a pack are settled as usual. The
row of a release in use asks for nothing, so a step that decides about its
episode looks for it first (``_in_use_gone``): the new one takes the episode
of one that is gone, by a switch when it is a newer version of that. A disk
that is away shows nothing: the step stops there (``LibraryAway``), writes
nothing, and a later tick goes on.

A torrent of the owner's own (``HeldTorrent.ours``) is never touched, though it
has the hash of a release: it is told as ``owners``, and for the episode it is
not there. A file two torrents may have written is touched for neither
(``same_file``) until one of them is gone from the downloader.

So a step may stop anywhere: what a lost answer did is what the next one
observes. What is left to do is told by ``rename_status``
(``TorrentRepository.to_settle``); ``renamed_at`` is since when an episode of
the torrent is there to watch, and stays until all of it is gone. A release
another one has the episode of is written down as ``standby``, so a tick with
nothing to do asks the downloader nothing.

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
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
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
from module.domain.models.episode_version import EpisodeSlot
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
    title_in,
)
from module.domain.torrent_manifest import ManifestError
from module.repositories.bangumi import BangumiRepository
from module.repositories.downloader_removal import DownloaderRemovalRepository, Removal
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.torrent import TorrentRepository
from module.services.downloader.interface import (
    FileIdentity,
    HeldFile,
    HeldTorrent,
    LibraryAway,
    Moved,
    Presence,
    PutIn,
    RenameOutcome,
    TorrentInfo,
)
from module.services.episode_slots import (
    Candidate,
    GoneRelease,
    PlanKind,
    PlanResult,
    SlotPlanner,
    VersionPlan,
    lose_release,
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
    was_there: bool
    unseen: bool
    """It says downloaded, and nobody looked for it."""
    deleted: bool
    """An older program deleted its file (``deleted_before``)."""
    status: RenameStatus
    error: Optional[str]
    folder: Optional[str]
    moving_to: Optional[str]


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
    title: Optional[str]
    """The title of that name, when a switch put the release under it: the
    name is the episode's, and no other release's title changes it."""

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
    put_in: PutIn
    """The folders named for each torrent of the show, and of ``going``."""


@dataclass(frozen=True)
class _Result:
    status: RenameStatus
    target: Optional[str] = None
    error: Optional[RenameError] = None
    count: int = 0
    """How many videos have their name, for one in place."""
    in_place: bool = False
    """Its videos are where the rule says, under their names."""
    held: bool = True
    """``Torrent.held``, once the downloader was asked for it."""

    @property
    def lost(self) -> bool:
        """For its episode it is not there any more."""
        return self.error in (RenameError.FILE_GONE, RenameError.OWNERS) and not self.in_place


_STANDS_BY = _Result(RenameStatus.STANDBY)
_PUT_AWAY = _Result(RenameStatus.DONE, held=False)
"""An older program deleted it, and it did not come back."""
_COMES = _Result(RenameStatus.PENDING)
"""It downloads, or again: what was said of it before may be over."""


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
    absent: set[str] = field(default_factory=set)
    """The torrents the downloader does not have, or has as the owner's own."""
    plans: dict[int, VersionPlan] = field(default_factory=dict)

    def lost(self, unit: _Unit) -> bool:
        result = self.results.get(unit.hash)
        return result is not None and result.lost


@dataclass
class _Folder:
    """One folder of the show: what is there and what is still to land."""

    files: list[FileIdentity]
    there: list[tuple[_Unit, HeldTorrent]] = field(default_factory=list)
    refused: list[tuple[_Unit, HeldTorrent]] = field(default_factory=list)
    landing: set[str] = field(default_factory=set)

    @property
    def shared(self) -> set[str]:
        """The torrents with a file there another one may have written too."""
        return {file.owner_hash for file in self.files if file.shared and file.owner_hash}

    def has_video(self, official_name: str, of: Iterable[Optional[str]] | None = None) -> bool:
        """A video has the name there (one of these torrents, or None: of no
        torrent)."""
        return any(
            is_video(file.name) and posixpath.splitext(file.name)[0] == official_name
            for file in self.files if of is None or file.owner_hash in of)


@dataclass(frozen=True)
class _New:
    """A video that is there and the one episode of its torrent."""

    unit: _Unit
    folder: _Folder
    video: HeldFile
    names: TorrentNames
    key: EpisodeKey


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
            await self.torrents.on_again()
            due = await self.torrents.to_settle()
            deleted = await self.torrents.deleted_before([row.torrent.id for row in due])
            await self.session.commit()
        for info_hash in _original_names.keys() - {row.torrent.hash for row in due}:
            del _original_names[info_hash]
        if not due:
            return
        held = await downloader.held_hashes(sorted({row.torrent.hash for row in due}))
        shows = {row.series_id for row in due
                 if row.torrent.hash in held or row.torrent.id in deleted or _was_there(row.torrent)}
        for series_id in sorted(shows):
            try:
                await self.settle_series(downloader, series_id)
            except LibraryAway as e:
                await self.session.rollback()
                logger.warning("[Settle] Show %s waits: %s", series_id, e)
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
        titles = {
            release: title_in(name, (cards[0].season, known[release]))
            for release, name in (await self.slots.names_taken_over(releases)).items() if release in known
        }
        deleted = await self.torrents.deleted_before([t.id for t in due])
        rows: dict[str, list[_Row]] = defaultdict(list)
        shared: list[_Row] = []
        for t in due:
            row = _Row(t.id, t.bangumi_id, t.hash, t.name or "", t.was_named and t.id not in deleted, _was_there(t),
                       t.downloaded and t.held is None, t.id in deleted,
                       RenameStatus(t.rename_status), t.rename_error, t.pikpak_cloud_path, t.moving_to)
            settler = settlers[t.hash]
            own = settler.series_id == series_id and by_id[settler.torrent.bangumi_id].like(by_id[t.bangumi_id])
            if own:
                rows[t.hash].append(row)
            else:
                shared.append(row)
        units = tuple(
            _Unit(info_hash, by_id[settlers[info_hash].torrent.bangumi_id], settlers[info_hash].torrent.id,
                  tuple(waiting), known.get(settlers[info_hash].torrent.id),
                  officials.get(settlers[info_hash].torrent.id), titles.get(settlers[info_hash].torrent.id))
            for info_hash, waiting in rows.items()
        )
        blocked = {t.hash: by_id[t.bangumi_id].folder for t in await self.torrents.blocked_on_a_name(series_id)}
        going = tuple(await DownloaderRemovalRepository(self.session).owed())
        put_in = await self.torrents.put_in(series_id)
        for row in going:
            put_in[row.info_hash] = put_in.get(row.info_hash, set()).union(row.folders)
        return _Wanted(series_id, _versions(cards), units, tuple(shared), blocked, going, put_in)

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
        wanted = await _whole(downloader, wanted)
        held = await downloader.held(list(dict.fromkeys([
            *(unit.hash for unit in wanted.units), *wanted.blocked, *(row.info_hash for row in wanted.going)])),
            wanted.put_in)
        moved = await self._move(downloader, wanted, held)
        if moved is None:
            return
        wanted, landed, answers = moved
        held |= landed
        step = _Step()
        folders = await self._survey(downloader, wanted, held)
        for unit in wanted.units:
            if unit.hash not in held or not held[unit.hash].ours:
                step.absent.add(unit.hash)
                _judge_absent(unit, folders, step, owners=unit.hash in held)
        names = await self._names(downloader, folders)
        if any(names.values()):
            new = list(self._new_videos(wanted, folders, names))
            gone = await self._in_use_gone(downloader, wanted, new)
            found = await self._plan_versions(wanted, folders, new, gone)
            if found is None:
                return
            planned.plans, planned.holds = found.plans, found.holds
            step.plans = found.plans
        for path, folder in folders.items():
            await self._name_folder(downloader, wanted.put_in, path, folder, names, answers, step)
        await self._record(wanted, step)

    async def _move(
        self, downloader: Any, wanted: _Wanted, held: Mapping[str, HeldTorrent]
    ) -> Optional[tuple[_Wanted, dict[str, HeldTorrent], dict[str, Moved]]]:
        """Send each torrent that is in another folder to its own, and wait a
        little for them to land. Returns the rows as they are then, those
        observed again and what the downloader answered for each; None, with
        nothing sent, when the show was changed meanwhile."""
        def away(unit: _Unit, now: Mapping[str, HeldTorrent]) -> bool:
            torrent = now.get(unit.hash)
            return torrent is not None and torrent.ours and not same_folder(torrent.folder, unit.card.folder)

        batches: dict[str, list[str]] = defaultdict(list)
        for unit in wanted.units:
            if away(unit, held) and not held[unit.hash].moving:
                batches[unit.card.folder].append(unit.hash)
        if batches:
            unchanged = await self._unchanged(wanted)
            if unchanged:
                wanted = await self._name_moves(wanted, held, {h for hashes in batches.values() for h in hashes})
            await self.session.commit()
            if not unchanged:
                return None
        answers: dict[str, Moved] = {}
        for folder, hashes in batches.items():
            logger.info("[Settle] Moving %s torrent(s) to %s", len(hashes), folder)
            try:
                answers |= await downloader.move_torrent(hashes, folder, wanted.put_in)
            except LibraryAway:
                raise
            except Exception as e:
                logger.warning("[Settle] The move to %s got no answer: %s", folder, e)
        moving = [unit for unit in wanted.units if away(unit, held) or unit.hash in held and held[unit.hash].moving]
        if not moving:
            return wanted, {}, answers
        deadline = time.monotonic() + MOVE_WAIT
        while True:
            now = await downloader.held([unit.hash for unit in moving], wanted.put_in)
            landing = any(
                unit.hash in now and (now[unit.hash].moving or (
                    answers.get(unit.hash) == Moved(RenameOutcome.OK) and away(unit, now)))
                for unit in moving
            )
            if not landing or time.monotonic() >= deadline:
                return wanted, now, answers
            async with outside_queue(self.session, timeout=None):
                await asyncio.sleep(_LOOK_EVERY)

    async def _name_moves(self, wanted: _Wanted, held: Mapping[str, HeldTorrent], hashes: set[str]) -> _Wanted:
        """Inside a turn: the rows of these torrents name the folder each is
        to move to, and the one it is in when AutoBangumi named that before;
        a folder of the owner's never becomes one AutoBangumi named."""
        units = []
        for unit in wanted.units:
            if unit.hash in hashes:
                there = held[unit.hash].folder
                named = any(same_folder(there, folder) for folder in wanted.put_in.get(unit.hash, ()))
                rows = tuple(replace(row, folder=there if named else row.folder, moving_to=unit.card.folder)
                             for row in unit.rows)
                for row, before in zip(rows, unit.rows):
                    if row != before:
                        await self.torrents.moves_to(row.id, row.folder, row.moving_to)
                unit = replace(unit, rows=rows)
            units.append(unit)
        return replace(wanted, units=tuple(units))

    async def _survey(
        self, downloader: Any, wanted: _Wanted, held: Mapping[str, HeldTorrent]
    ) -> dict[str, _Folder]:
        """The folders of the show that have something to do, listed after
        the moves."""
        held = {info_hash: torrent for info_hash, torrent in held.items() if torrent.ours}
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
            shared = folder.shared
            for unit, torrent in folder.there:
                if not torrent.complete or not torrent.files or unit.hash in shared:
                    names[unit.hash] = None
                    continue
                if unit.hash not in _original_names:
                    try:
                        _original_names[unit.hash] = await downloader.original_names(unit.hash)
                    except ManifestError as e:
                        logger.warning("[Settle] The names in the torrent of %s cannot be read: %s", unit.name, e)
                        names[unit.hash] = TorrentNames(error=RenameError.UNPARSED)
                        continue
                names[unit.hash] = name_files(
                    _original_names[unit.hash], unit.name, unit.card.rule, unit.episode, unit.title)
        return names

    def _new_videos(
        self, wanted: _Wanted, folders: Mapping[str, _Folder], names: Mapping[str, Optional[TorrentNames]],
    ) -> Iterator[_New]:
        for folder in folders.values():
            for unit, torrent in folder.there:
                got = names[unit.hash]
                if got is None or got.episode is None or self.rules.unmanaged(unit.card.own_folder):
                    continue
                [index] = got.videos
                video = next(f for f in torrent.files if f.index == index)
                if video.presence is not Presence.GONE:
                    key = EpisodeKey(wanted.series_id, unit.card.rule.season, slot_key_of(got.episode))
                    yield _New(unit, folder, video, got, key)

    async def _in_use_gone(
        self, downloader: Any, wanted: _Wanted, new: Iterable[_New]
    ) -> dict[int, GoneRelease]:
        """By slot, of the episodes to decide about, the releases in use whose
        file nobody finds: it is not in the folder, and qBittorrent says that
        it is gone, or has no such torrent of AutoBangumi's while the disk is
        seen. One it cannot look for, or that is still to come, is not."""
        by_key: dict[EpisodeKey, list[_New]] = defaultdict(list)
        for one in new:
            by_key[one.key].append(one)
        missing: list[tuple[EpisodeSlot, Torrent, bool]] = []
        for key, slot in (await self.slots.slots_by_keys(by_key)).items():
            if slot.active_member_id is None or any(one.folder.has_video(slot.official_name) for one in by_key[key]):
                continue
            torrent = await self.slots.torrent_of_member(slot.active_member_id)
            if torrent is not None and torrent.hash and all(one.unit.hash != torrent.hash for one in by_key[key]):
                seen = any(one.video.presence is Presence.THERE for one in by_key[key])
                missing.append((slot, torrent, seen))
        await self.session.commit()
        if not missing:
            return {}
        held = await downloader.held(sorted({torrent.hash for _, torrent, _ in missing}), wanted.put_in)
        gone: dict[int, GoneRelease] = {}
        for slot, torrent, seen in missing:
            now = held.get(torrent.hash)
            if now is None or not now.ours:
                error = (RenameError.OWNERS if now else RenameError.NOT_HELD) if seen else None
            else:
                videos = now.videos_of(slot.official_name)
                error = RenameError.FILE_GONE if videos and all(
                    file.presence is Presence.GONE for file in videos) else None
            if error is not None:
                gone[slot.id] = GoneRelease(slot.active_member_id, torrent.id, error)
        return gone

    async def _plan_versions(
        self, wanted: _Wanted, folders: Mapping[str, _Folder], new: Iterable[_New], gone: Mapping[int, GoneRelease],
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
        for one in new:
            unit, video = one.unit, one.video
            row = await self.session.get(Torrent, unit.release)
            card = await cards.get_by_id(unit.card.id)
            if row is None or card is None:
                continue
            facts = release_facts_of(row, card, _original_names[unit.hash][video.index], video.size,
                                     torrent_name=row.name or posixpath.splitext(video.name)[0])
            if facts is None:
                continue
            own = next(
                (f.file_id for f in one.folder.files if f.owner_hash == unit.hash and f.name == video.name), None)
            candidates.append(
                Candidate(row.id, one.key, one.names.names[video.index], facts, unit.card.rule.title, own))
        return await self.planner.plan(candidates, sizes, gone)

    # What is done about it

    async def _name_folder(
        self, downloader: Any, put_in: PutIn, path: str, folder: _Folder,
        names: Mapping[str, Optional[TorrentNames]], answers: Mapping[str, Moved], step: _Step,
    ) -> None:
        """Rename the files of one folder and say what each torrent there is."""
        to_name: dict[str, tuple[_Unit, HeldTorrent, TorrentNames]] = {}
        for unit, torrent in folder.there:
            step.there.add(unit.hash)
            got = names[unit.hash]
            if got is None:
                step.results[unit.hash] = _failed(RenameError.SAME_FILE) if torrent.complete and torrent.files else _COMES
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
        failed = await self._rename(downloader, put_in, path, plan, videos)
        now = {info_hash: torrent for info_hash, (_, torrent, _) in to_name.items()}
        if plan.renames:
            now = await downloader.held(list(to_name), put_in)
        for info_hash, (_, _, got) in to_name.items():
            result = _judge_named(info_hash, path, now.get(info_hash), got, plan.conflicts, failed)
            if result is not None:
                step.results[info_hash] = result
        leaving = {rename.old for rename in plan.renames}
        for unit, torrent in folder.refused:
            result = _judge_refused(torrent, answers.get(unit.hash), leaving)
            if result is not None:
                step.results[unit.hash] = result

    async def _rename(
        self, downloader: Any, put_in: PutIn, path: str, plan: NamePlan, videos: set[FileRef]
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
                outcome = await downloader.torrents_rename_file(torrent, rename.old, rename.new, put_in)
            except LibraryAway:
                raise
            except Exception as e:
                logger.warning("[Settle] The rename to %s got no answer, stopping here: %s", rename.new, e)
                return failed
            if outcome is RenameOutcome.OK:
                continue
            still_held.add(rename.old)
            if outcome is RenameOutcome.CONFLICT:
                failed[rename.file] = _conflict(rename.new)
            elif outcome is RenameOutcome.SHARED:
                failed[rename.file] = _failed(RenameError.SAME_FILE)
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
        # What waited for the owner because of a release that is gone is decided
        # again by the next step: what this one found of it says nothing now.
        over: set[int] = set()
        for unit in sorted(wanted.units, key=lambda unit: not step.lost(unit)):
            if unit.release in over:
                continue
            result = step.results.get(unit.hash)
            for row in unit.rows:
                values = _values(row, _PUT_AWAY if row.deleted and unit.hash in step.absent else result,
                                 unit.card.folder if unit.hash in step.there else None)
                if values and not await self.torrents.record_settled(row.id, row.card, row.hash, **values):
                    result = None
            if result is None:
                continue
            if result.lost:
                for member in await self.slots.members_of_torrent(unit.release):
                    over |= await lose_release(self.session, member.id)
            plan = step.plans.get(unit.release)
            if plan is None:
                continue
            if result.in_place:
                await self.planner.record_named(plan)
            elif result.target is not None and plan.kind is PlanKind.PLACE:
                await self.planner.record_unmanaged(plan, result.target)
        for row in wanted.shared:
            await self.torrents.record_settled(
                row.id, row.card, row.hash,
                **_values(row, _PUT_AWAY if row.deleted else _told(RenameError.SHARED), None))
        await self.session.commit()

    async def _notify_holds(self, planned: PlanResult) -> None:
        if not planned.holds:
            return
        from module.conf import settings
        from module.services.version_swap import notify_version_hold

        for title, detail in planned.holds:
            await notify_version_hold(settings, title, detail)


async def _whole(downloader: Any, wanted: _Wanted) -> _Wanted:
    """The folders as the downloader names them, and of the torrents that are
    to be deleted those that have a file in one of them. Where they are is what
    the downloader says and the files written down, never the folders their
    rows name: one on a disk that is away keeps nothing back of a show that has
    no file there."""
    ours = {unit.card.folder for unit in wanted.units} | set(wanted.blocked.values())
    whole = await downloader.whole_folders(ours.union(*wanted.put_in.values()))
    folder_of = {
        torrent.hash.lower(): torrent.save_path for torrent in await downloader.torrents_info([])
    } if wanted.going else {}

    def here(row: Removal) -> bool:
        folders = {posixpath.dirname(path) for path in row.files or ()}
        if row.info_hash in folder_of:
            folders.add(folder_of[row.info_hash])
        return any(same_folder(one, whole[other]) for one in folders for other in ours)

    return replace(
        wanted, units=tuple(replace(unit, card=replace(unit.card, folder=whole[unit.card.folder]))
                            for unit in wanted.units),
        blocked={info_hash: whole[folder] for info_hash, folder in wanted.blocked.items()},
        going=tuple(filter(here, wanted.going)),
        put_in={info_hash: {whole[folder] for folder in folders} for info_hash, folders in wanted.put_in.items()})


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


def _was_there(torrent: Torrent) -> bool:
    """The downloader had it once: it was seen there, its files got their
    names, or something was in their way."""
    return torrent.was_named or bool(torrent.held) or torrent.rename_status is RenameStatus.ERROR


def _judge_absent(unit: _Unit, folders: Mapping[str, _Folder], step: _Step, *, owners: bool) -> None:
    """The downloader does not have the torrent, or has it as the owner's own
    (``owners``). One it never had may still be on its way there. The file of
    one named before is where it was: under the wanted name, or the downloader
    can neither move nor name it."""
    rows = [row for row in unit.rows if not row.deleted]
    named_before = any(row.named_before for row in rows)
    if not (named_before or rows and owners or any(row.was_there for row in rows)):
        return
    name = unit.official_name or name_unseen(unit.name, unit.card.rule)
    in_place = named_before and folders[unit.card.folder].has_video(name, (None, unit.hash))
    if in_place:
        step.there.add(unit.hash)
    step.results[unit.hash] = _done(1) if in_place else _told(
        RenameError.OWNERS if owners else RenameError.NOT_HELD)


def _judge_refused(torrent: HeldTorrent, answer: Optional[Moved], leaving: set[str]) -> Optional[_Result]:
    """Why a torrent is neither moving nor in its folder: its video is gone,
    one of its files may be another torrent's too (one that has nothing yet
    goes once that one left), another file has one of its names there, or the
    downloader did not move it. None when that file has just got another
    name."""
    if torrent.videos and all(file.presence is Presence.GONE for file in torrent.videos):
        return _told(RenameError.FILE_GONE)
    if answer is not None and answer.outcome is RenameOutcome.SHARED:
        return _failed(RenameError.SAME_FILE) if torrent.complete else _COMES
    if answer is None or answer.taken is None:
        return _failed(RenameError.MOVE)
    return None if answer.taken in leaving else _conflict(answer.taken)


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
    if folder is not None and (row.folder, row.moving_to) != (folder, None):
        values |= {"pikpak_cloud_path": folder, "moving_to": None}
    if result is None:
        return values
    if row.unseen or result.in_place:
        # A look found its download there, or gone from there.
        values["held"] = result.held
    error = result.error.value if result.error is not None else None
    if (result.status, error) != (row.status, row.error):
        values |= {
            "rename_status": result.status, "rename_conflict_target": result.target, "rename_error": error}
    if result.in_place:
        values |= {
            "downloaded": True, "renamed_file_count": result.count,
            "renamed_at": func.coalesce(Torrent.renamed_at, datetime.now(timezone.utc)),
        }
    elif result.lost and row.named_before:
        values |= TorrentRepository.NOT_THERE
    return values
