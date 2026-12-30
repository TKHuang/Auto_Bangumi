"""The owner's answers to a pack (``services/pack_view.py``), each pack on its
own; ``api/v1/ledger.py`` sends them as ``/answers`` items of kind ``pack``.

An answer that trashes names the files its confirmation counted (``files``:
the ``id`` of ``Pack.inbox`` entries; None leaves every file where it is).
Only those go (``Pack.trashes``, which leaves out a held one), each by its own
cloud ID, never a download's folder: a folder may hold what no listing showed.
An empty folder may stay behind. A counted file the answer left where it is is
named (``not_trashed``), never ``done``; one the owner had already taken out of
the inbox is neither.

* ``pack_drop`` (keep what plays, not this pack): its waiting videos are rejected
  or set aside; a pack that stopped short has its downloads given up
  (abandoned) and the confirmed files of each trashed in the inbox. A task read
  as running refuses it (``still_downloading``); one that cannot be read stops
  only a drop that trashes. A file goes only in a folder still
  ``<inbox>/a/<attempt id>`` whose task no longer runs, and only when proven
  the download's: recorded in the ledger, or under the task's root and named by
  the info-hash with the size of one manifest entry. The answer names what else
  the folder holds (``files_left``).

  Not listed never means gone. A file the ledger recorded or an inventory
  once saw, and the task's root, are read by ID when the listing leaves them
  out: while one may still be there, or has no ID to read, nothing changes
  (``file_unlisted``); trashed, gone or moved out, the ledger lets it go. A
  task its list leaves out may still write (``task_unlisted``,
  ``InboxService.task_writes``). A trash that does not read back leaves the
  pack as it was, to be asked again; the next answer finds what did go. A
  pack none of whose files is in the library is then excluded, so it is never
  fetched again and its card episode count drops it.
* ``pack_replace``: each picked episode's version is replaced by the pack's, its
  old file bound first where the ledger never confirmed it; each episode on
  its own, so one that fails changes nothing for the others. Of the episodes
  not picked, one an earlier download of the pack plays included, only the
  newest download's files the owner has not kept (``PackFile.spare``) may be
  trashed; their other videos are set aside.
* ``pack_redownload``: in one turn the unfinished downloads are given up, the
  exclusion lifted and the torrent queued for a new download; a second press
  finds it queued.

Every answer names the pack's newest attempt as the page showed it; a newer
one answers ``conflict`` ``changed``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.ledger_states import AttemptState, Placement, Seen
from module.domain.models.bangumi import Bangumi
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerRepository
from module.services.attempt_note import InventoryNote
from module.services.bangumi_download import wait_for_inbox
from module.services.downloader.cloud_drive import (
    CONFIRMED_GONE,
    NOT_VISIBLE,
    CloudEntry,
    DriveError,
    FileStat,
)
from module.services.inbox import (
    FOLDER_GONE,
    IN_INBOX,
    PLACE_UNKNOWN,
    folder_place,
)
from module.services.ledger_center import AttemptActions
from module.services.ledger_executor import SETTLE_DELAYS
from module.services.ledger_ops import Decision, LedgerOps, Result
from module.services.legacy_binding import LegacyBinding
from module.services.pack_view import (
    ANSWERS,
    Pack,
    PackAction,
    PackEpisode,
    PackFile,
    packs,
    proven_by_hash,
    seen_files,
)

logger = logging.getLogger(__name__)

_FINE = (Result.DONE, Result.KEPT)
_IN_USE = (Placement.OFFICIAL, Placement.SHELF, Placement.PREPARED, Placement.RECOVERY)
_GONE = (Seen.TRASHED, Seen.CONFIRMED_GONE)


@dataclass(frozen=True)
class Bind:
    """The old file the confirm dialog listed for an episode's unbound video."""

    member_id: int
    file_id: str
    fingerprint: str


@dataclass(frozen=True)
class EpisodePick:
    slot_id: int
    member_id: int
    shown_slot_version: int
    bind: Optional[Bind] = None


@dataclass(frozen=True)
class PackItem:
    torrent_id: int
    attempt_id: int
    action: PackAction
    files: Optional[frozenset[str]] = None
    """The ``PackFile.id`` of each file the confirmation counted for the
    trash (empty: it counted none); None: the owner keeps them all."""
    episodes: tuple[EpisodePick, ...] = ()


def _reply(item: PackItem, result: Result, code: Optional[str] = None, detail: str = "",
           episodes: Sequence[Decision] = (), trashed: int = 0) -> Decision:
    """A pack's answer: each episode's own decision is a followup."""
    return Decision(item.action.value, result, code=code, detail=detail,
                    followups=[d.json() for d in episodes], trashed=trashed)


class _Refused(Exception):
    def __init__(self, result: Result, code: str, detail: str = ""):
        super().__init__(code)
        self.result, self.code, self.detail = result, code, detail


@dataclass
class _Download:
    """What a drop found in one unfinished download's folder."""

    attempt: DownloadAttempt
    trash: list[str] = field(default_factory=list)
    """Cloud file IDs to trash: confirmed, and proven the download's."""
    rows: list[CloudFile] = field(default_factory=list)
    """Recorded files the trash takes."""
    gone: list[tuple[CloudFile, FileStat]] = field(default_factory=list)
    """Recorded files a read shows no longer in the download's folder."""
    trashed: int = 0
    """Confirmed files a read already shows in the trash."""
    settled: set[str] = field(default_factory=set)
    """The ``PackFile.id`` of each file trashed here, read out of the folder
    or named in ``left``."""
    left_inbox: list[str] = field(default_factory=list)
    """Paths of files the ledger has no row of, trashed or read out of the
    folder (``InventoryNote.let_go_foreign``)."""
    left: list[str] = field(default_factory=list)
    """Why something stays."""


class PackActions:
    def __init__(self, session: AsyncSession, ops: LedgerOps, attempts: AttemptActions, binding: LegacyBinding,
                 *, inbox: str, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 settle_delays: Sequence[float] = SETTLE_DELAYS):
        self.session = session
        self.ops = ops
        self.attempts = attempts
        self.binding = binding
        self.drive = ops.drive
        self.inbox = inbox
        self.sleep = sleep
        self.settle_delays = settle_delays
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

    async def run(self, item: PackItem) -> Decision:
        """One pack's answer; a drive error answers ``waiting``."""
        try:
            return await self._answer(item)
        except _Refused as e:
            return _reply(item, e.result, e.code, e.detail)
        except DriveError as e:
            logger.warning("[pack] %s of torrent %s waits on the drive: %s", item.action.value, item.torrent_id, e)
            return _reply(item, Result.WAITING, "drive_error", str(e))

    async def _answer(self, item: PackItem) -> Decision:
        async with downloader_lane():
            async with self._turn():
                pack = await self._pack(item)
            if item.action is PackAction.DROP:
                return await self._drop(item, pack)
            if item.action is PackAction.REPLACE:
                return await self._replace(item, pack)
            return await self._redownload(item)

    async def _pack(self, item: PackItem) -> Pack:
        """Inside a turn: the pack as it is now, the one the page showed."""
        found = next((p for p in await packs(self.session) if p.torrent.id == item.torrent_id), None)
        if found is None or found.attempt.account_key != self.drive.account_key:
            raise _Refused(Result.CONFLICT, "changed", "there is no such pack to decide any more")
        if found.attempt.id != item.attempt_id:
            raise _Refused(Result.CONFLICT, "changed", f"attempt {found.attempt.id} started since the page read it")
        return found

    # Drop

    async def _drop(self, item: PackItem, pack: Pack) -> Decision:
        counted = item.files or frozenset()
        if pack.status == "unwanted":
            # Dropped before, in another tab: what that drop kept stays.
            _, stays = await self._outcome(item, pack, counted - {f.id for f in pack.inbox})
            return _reply(item, *_all_trashed(stays), stays)
        if PackAction.DROP not in ANSWERS[pack.status]:
            raise _Refused(Result.REFUSED, "still_downloading")
        stopped = pack.status != "waiting"
        for attempt in pack.attempts:
            live = AttemptState(attempt.state) in (AttemptState.DOWNLOADING, AttemptState.INVENTORYING)
            if stopped and live and await self._runs(attempt, item):
                raise _Refused(Result.REFUSED, "still_downloading")
        files = pack.trashes(counted)
        downloads: list[_Download] = []
        if item.files is not None:
            for attempt in pack.attempts:
                if AttemptState(attempt.state) is not AttemptState.COMPLETE:
                    downloads.append(await self._look(attempt, files, pack))
            for download in downloads:
                for file_id in download.trash:
                    if not await self._trashed(file_id):
                        raise _Refused(Result.WAITING, "trash_unconfirmed",
                                       f"the trash of {file_id} in a/{download.attempt.id} does not read back yet")
        # A pack that stopped short may still hold videos of an earlier download.
        episodes = await self._discard(_by_slot(pack), files)
        rejected, stays = await self._outcome(item, pack, {i for d in downloads for i in d.settled})
        trashed = sum(len(d.trash) + d.trashed for d in downloads) + rejected
        if any(d.result not in _FINE for d in episodes):
            result, code = _summary(episodes)
            return _reply(item, result, code, stays, episodes, trashed)
        async with self._turn():
            await self._still_newest(item)
            if stopped:
                await self._abandon(pack.attempts)
            await self._release(downloads)
            await self._exclude_unused(pack)
        left = [f"a/{d.attempt.id}: {why}" for d in downloads for why in d.left]
        if left:
            return _reply(item, Result.NEEDS_OWNER, "files_left", "; ".join([*left, *filter(None, [stays])]), episodes,
                          trashed)
        return _reply(item, *_all_trashed(stays), stays, episodes, trashed)

    async def _runs(self, attempt: DownloadAttempt, item: PackItem) -> bool:
        """Whether the task list shows the attempt's task still running. A
        list that cannot be read stops only a drop that trashes: one that
        keeps every file writes nothing to the cloud."""
        try:
            return bool(await self.attempts.inbox.task_writes(attempt.id))
        except DriveError as e:
            if item.files is not None:
                raise
            logger.info("[pack] drop of torrent %s keeps its files; its task is not read: %s", item.torrent_id, e)
            return False

    async def _discard(self, episodes: Mapping[int, PackEpisode], files: Sequence[PackFile]) -> list[Decision]:
        """The waiting and kept videos of these episodes: the ones among
        ``files`` rejected (to the trash with the subtitles in ``files``,
        taken back from the shelf tab), the others set aside."""
        rejected, ids = {f.member_id for f in files if f.member_id}, {f.file_id for f in files}
        results = []
        for slot_id, episode in episodes.items():
            if episode.member_id is None:
                continue
            for member_id in (episode.member_id, *episode.others):
                if member_id in rejected:
                    results.append(await self.ops.reject(slot_id, member_id, None, only=ids))
                else:
                    results.append(await self.ops.keep(slot_id, member_id, None))
        return results

    async def _outcome(self, item: PackItem, pack: Pack, settled: Collection[str] = ()) -> tuple[int, str]:
        """Of the files the confirmation counted, less the ``settled``: how
        many the ledger has in the trash, and in words each one it has neither
        there nor gone ("" when none)."""
        ids = (item.files or frozenset()).difference(settled)
        stays = {i: i for i in ids} | {f.id: f.path for f in pack.inbox if f.id in ids}
        trashed = 0
        async with self._turn():
            for chunk in in_chunks(ids):
                rows = await self.session.execute(
                    select(CloudFile)
                    .where(CloudFile.account_key == self.drive.account_key, CloudFile.file_id.in_(chunk))
                    .execution_options(populate_existing=True))
                for row in rows.scalars():
                    if Placement(row.placement) in (Placement.TRASH, Placement.GONE):
                        trashed += Placement(row.placement) is Placement.TRASH
                        del stays[row.file_id]
                    else:
                        stays[row.file_id] = row.source_rel_path or row.seen_name or row.file_id
        named = ", ".join(sorted(stays.values()))
        return trashed, f"counted in the confirmation but not trashed: {named}" if named else ""

    async def _look(self, attempt: DownloadAttempt, files: Sequence[PackFile], pack: Pack) -> _Download:
        """What of one download the drop trashes: the confirmed ``files``
        still in its folder, proven its own (see the module) and not held as
        they are now (``Pack.holds``). Every file known there that the listing
        leaves out is read by ID first. A read that says nothing raises
        ``DriveError``."""
        found = _Download(attempt)
        async with self._turn():
            rows = {f.file_id: f for f in await self.repo.files_of_attempt(attempt.id)
                    if Placement(f.placement) is Placement.INBOX}
        folder, root = attempt.inbox_folder_id, attempt.root_file_id
        place = FOLDER_GONE if folder is None else await folder_place(self.drive, self.inbox, folder)
        if place == PLACE_UNKNOWN:
            raise DriveError(f"the folder of attempt {attempt.id} could not be read")
        entries: dict[str, CloudEntry] = {}
        paths: dict[str, str] = {}
        if place == IN_INBOX:
            entry = (await self.drive.stat(folder)).entry
            if entry is None or entry.name != str(attempt.id):
                found.left.append("its folder was renamed")
            else:
                # An abandoned download may still write into its folder.
                writes = await self.attempts.inbox.task_writes(attempt.id)
                if writes is None:
                    raise _Refused(Result.WAITING, "task_unlisted",
                                   f"a/{attempt.id}: the task list leaves out task {attempt.pikpak_task_id}, "
                                   "which may still run")
                if writes:
                    found.left.append("its task still runs")
            listing = await self.drive.walk(folder)
            if not listing.exhaustive:
                raise DriveError(f"the folder of attempt {attempt.id} is not listed in full")
            for path, e in listing.entries:
                entries[e.file_id], paths[e.file_id] = e, path
        elif place != FOLDER_GONE:
            found.left.append("its folder left the inbox")
        ids = {f.file_id for f in files if f.attempt_id == attempt.id}
        only_paths = {f.path for f in files if f.attempt_id == attempt.id and f.file_id is None}
        known = seen_files(attempt, rows.values())
        if place == IN_INBOX and root is not None and root not in entries and root not in {f.file_id for f in known}:
            await self._left(attempt, PackFile(attempt.id, "the download itself", None, root), place)
        listed = set(paths.values())
        for file in known:
            if file.file_id in entries or (file.file_id is None and file.path in listed):
                continue
            read = await self._left(attempt, file, place)
            found.settled.add(file.id)
            found.trashed += read.seen is Seen.TRASHED and file.file_id in ids
            if file.file_id in rows:
                found.gone.append((rows[file.file_id], read))
            else:
                found.left_inbox.append(file.path)
        if place != IN_INBOX or found.left:
            return found
        kept: list[str] = []
        async with self._turn():
            for file_id, e in entries.items():
                if e.is_folder:
                    continue
                path, row = paths[file_id], rows.get(file_id)
                file = PackFile(attempt.id, path, e.size, file_id)
                if (file_id not in ids and path not in only_paths) or pack.holds(attempt, file):
                    kept.append(path)
                elif row is not None and row.op_id is None:
                    found.trash.append(file_id)
                    found.rows.append(row)
                elif (row is None and root in entries and _under(entries, e, root)
                        and proven_by_hash(attempt, file, pack.manifest) is not None
                        and await self.repo.file_by_cloud_id(self.drive.account_key, file_id) is None):
                    found.trash.append(file_id)
                    found.left_inbox.append(path)
                else:
                    kept.append(path)
                    continue
                found.settled |= {file_id, PackFile(attempt.id, path, e.size, None).id}
        if kept:
            found.left.append(f"kept {', '.join(sorted(kept))}: not counted in the confirmation, of an episode "
                              "whose old video is not found, or not proven to be part of the download")
        return found

    async def _left(self, attempt: DownloadAttempt, file: PackFile, place: str) -> FileStat:
        """The read by ID that shows a known file its folder's listing leaves
        out is no longer there; ``file_unlisted`` when none does."""
        if file.file_id is None and place != IN_INBOX:
            return CONFIRMED_GONE  # it went with the folder, itself read by ID
        read = NOT_VISIBLE if file.file_id is None else await self.drive.stat(file.file_id)
        if read.seen is Seen.NOT_VISIBLE or (
                read.seen is Seen.LIVE and place == IN_INBOX
                and await self.drive.is_under(file.file_id, attempt.inbox_folder_id) is not False):
            raise _Refused(Result.WAITING, "file_unlisted",
                           f"a/{attempt.id}: {file.path} may still be in it, but its listing leaves it out")
        return read

    async def _trashed(self, file_id: str) -> bool:
        """Trash it and read it back: True only once it reads trashed or gone."""
        try:
            await self.drive.trash(file_id)
        except DriveError as e:
            logger.warning("[pack] trash of %s: %s", file_id, e)
        for delay in (0.0, *self.settle_delays):
            if delay:
                await self.sleep(delay)
            if (await self.drive.stat(file_id)).seen in _GONE:
                return True
        return False

    async def _release(self, downloads: Sequence[_Download]) -> None:
        """Inside a turn: the ledger lets go of each recorded file trashed or
        gone, and each download's note of each unrecorded one."""
        for download in downloads:
            for row in download.rows:
                await self.repo.release_inbox_file(row.id, Seen.TRASHED, parent_id=row.seen_parent_id,
                                                   name=row.seen_name)
            for row, read in download.gone:
                parent, name = read.position if read.entry else (row.seen_parent_id, row.seen_name)
                await self.repo.release_inbox_file(row.id, read.seen, parent_id=parent, name=name)
            if download.left_inbox:
                current = await self.session.get(DownloadAttempt, download.attempt.id, populate_existing=True)
                note = InventoryNote.read(current.problem_detail)
                note.let_go_foreign(download.left_inbox)
                current.problem_detail = note.text()

    async def _exclude_unused(self, pack: Pack) -> None:
        """Inside a turn: exclude the torrent when none of its files is in the
        library; a used one is kept, and never fetched again anyway."""
        for attempt in pack.attempts:
            if any(Placement(f.placement) in _IN_USE for f in await self.repo.files_of_attempt(attempt.id)):
                return
        torrent = await self.session.get(Torrent, pack.torrent.id, populate_existing=True)
        if torrent is not None:
            torrent.state = TorrentState.EXCLUDED
            torrent.downloaded = True

    async def _abandon(self, attempts: Sequence[DownloadAttempt]) -> None:
        """Inside a turn: every unfinished download of the pack is given up."""
        for attempt in attempts:
            current = await self.session.get(DownloadAttempt, attempt.id, populate_existing=True)
            if AttemptState(current.state) in (AttemptState.COMPLETE, AttemptState.ABANDONED, AttemptState.LEGACY):
                continue
            decision = await self.attempts.abandon_in_turn(attempt.id)
            if decision.result is not Result.DONE:
                raise _Refused(decision.result, decision.code or "changed", decision.detail)

    async def _still_newest(self, item: PackItem) -> None:
        newest = (await self.repo.newest_attempts([item.torrent_id])).get(item.torrent_id)
        if newest is None or newest.id != item.attempt_id:
            raise _Refused(Result.CONFLICT, "changed", "another download of the pack started meanwhile")

    # Replace

    async def _replace(self, item: PackItem, pack: Pack) -> Decision:
        if PackAction.REPLACE not in ANSWERS[pack.status]:
            raise _Refused(Result.CONFLICT, "changed", f"the pack is {pack.status} now")
        picks = {p.slot_id: p for p in item.episodes}
        if not picks:
            raise _Refused(Result.REFUSED, "nothing_picked")
        episodes = _by_slot(pack)
        files = pack.trashes(item.files or (), picks)
        results = [await self._replace_one(e, picks[slot_id]) for slot_id, e in episodes.items() if slot_id in picks]
        others = {slot_id: e for slot_id, e in episodes.items() if slot_id not in picks}
        discarded = await self._discard(others, files)
        trashed, stays = await self._outcome(item, pack)
        result, code = _summary(results + [d for d in discarded if d.result not in _FINE])
        if result is Result.DONE:
            result, code = _all_trashed(stays)
        return _reply(item, result, code, stays, results + discarded, trashed)

    async def _replace_one(self, episode: PackEpisode, pick: EpisodePick) -> Decision:
        slot_id = pick.slot_id

        def stopped(result: Result, code: Optional[str], detail: str) -> Decision:
            return Decision("replace", result, slot_id, pick.member_id, code=code, detail=detail)

        if pick.member_id not in (episode.member_id, *episode.others):
            return stopped(Result.CONFLICT, "changed", "the pack's video of this episode changed")
        current = episode.current
        try:
            if current is None:
                return await self.ops.place(slot_id, pick.member_id, pick.shown_slot_version)
            shown: Optional[int] = pick.shown_slot_version
            if not current["bound"] and not current["from_pack"]:
                if pick.bind is None:
                    return stopped(Result.REFUSED, "not_bound", episode.bind_skip or "")
                bound = await self.binding.confirm(slot_id, pick.bind.member_id, pick.bind.file_id,
                                                   pick.bind.fingerprint, pick.shown_slot_version)
                if bound.result is not Result.DONE:
                    return stopped(bound.result, bound.code, bound.detail)
                shown = None
            return await self.ops.replace(slot_id, pick.member_id, shown)
        except DriveError as e:
            logger.warning("[pack] replace of slot %s waits on the drive: %s", slot_id, e)
            return stopped(Result.WAITING, "drive_error", str(e))

    # Redownload

    async def _redownload(self, item: PackItem) -> Decision:
        from module.scheduler.jobs.rss_refresh import wake_inbox_dispatch

        async with self._turn():
            pack = await self._pack(item)
            if pack.status == "downloading" and AttemptState(pack.attempt.state) is AttemptState.ABANDONED:
                return _reply(item, Result.DONE, "already_queued")
            if PackAction.REDOWNLOAD not in ANSWERS[pack.status]:
                raise _Refused(Result.REFUSED, "not_stopped", f"the pack is {pack.status}")
            await self._abandon(pack.attempts)
            torrent = await self.session.get(Torrent, pack.torrent.id, populate_existing=True)
            bangumi = await self.session.get(Bangumi, pack.bangumi.id, populate_existing=True)
            if torrent is None or bangumi is None:
                raise _Refused(Result.CONFLICT, "changed")
            refused = await wait_for_inbox(self.session, torrent, bangumi)
            if refused is not None:
                raise _Refused(Result.REFUSED, refused)
        wake_inbox_dispatch([item.torrent_id])
        return _reply(item, Result.DONE)


def _by_slot(pack: Pack) -> dict[int, PackEpisode]:
    """The pack's episodes by slot ID, read before its first op: an op that
    stops may roll its turn back, which expires every row read so far."""
    return {e.slot.id: e for e in pack.episodes if e.slot is not None}


def _under(entries: dict[str, CloudEntry], entry: CloudEntry, root: str) -> bool:
    seen = set()
    while entry.file_id != root:
        parent = entries.get(entry.parent_id)
        if parent is None or parent.file_id in seen:
            return False
        seen.add(parent.file_id)
        entry = parent
    return True


def _all_trashed(stays: str) -> tuple[Result, Optional[str]]:
    """The answer of a pack with nothing else to say (``stays``: ``_outcome``)."""
    return (Result.NEEDS_OWNER, "not_trashed") if stays else (Result.DONE, None)


def _summary(decisions: Sequence[Decision]) -> tuple[Result, Optional[str]]:
    """Done when every episode went through; ``needs_owner`` ``partial`` when
    only some did; else what stopped the first."""
    stopped = [d for d in decisions if d.result not in _FINE]
    if not stopped:
        return Result.DONE, None
    if len(stopped) < len(decisions):
        return Result.NEEDS_OWNER, "partial"
    return stopped[0].result, stopped[0].code
