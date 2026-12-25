"""The owner's answers to a pack (``services/pack_view.py``), each pack on its
own; ``api/v1/ledger.py`` sends them as ``/answers`` items of kind ``pack``:

* ``pack_drop`` (keep what plays, not this pack): its waiting videos are rejected
  (``trash``) or set aside; a pack that stopped short has its downloads given
  up (abandoned) and, with ``trash``, what each download made is trashed in
  the inbox. Only in a folder still ``<inbox>/a/<attempt id>`` whose task no
  longer runs, under the task's root (read there when the download was made),
  none of whose files the ledger uses elsewhere. Of those files only the ones
  proven the download's: recorded in the ledger, named and sized as the
  manifest says, or named by the info-hash with the size of one entry. The
  whole root goes when all are proven, else only the proven files, and the
  answer names what was kept. A recorded file the listing leaves out is read
  by ID: while it may
  still be in the folder nothing changes (``file_unlisted``); gone or moved
  out, the ledger lets it go. A trash that does not read back leaves the pack
  as it was, to be asked again; the next answer finds what did go. A pack
  none of whose files is in the library is then excluded, so it is never
  fetched again and its card episode count drops it.
* ``pack_replace``: each picked episode's version is replaced by the pack's, its
  old file bound first where the ledger never confirmed it; each episode on
  its own, so one that fails changes nothing for the others. Waiting videos
  of the episodes not picked are rejected (``trash``) or set aside.
* ``pack_redownload``: in one turn the unfinished downloads are given up, the
  exclusion lifted and the torrent queued for a new download; a second press
  finds it queued.

Every answer names the pack's newest attempt as the page showed it; a newer
one answers ``conflict`` ``changed``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.collection import hash_named
from module.domain.file_classify import SeenFile, match_manifest
from module.domain.ledger_states import AttemptState, Placement, Seen
from module.domain.models.bangumi import Bangumi
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.torrent import Torrent, TorrentState
from module.domain.torrent_manifest import Manifest
from module.repositories.ledger import LedgerRepository
from module.services.bangumi_download import wait_for_inbox
from module.services.downloader.cloud_drive import CloudEntry, DriveError, FileStat
from module.services.inbox import (
    FOLDER_GONE,
    IN_INBOX,
    PLACE_UNKNOWN,
    InventoryNote,
    folder_place,
    owner_manifest,
)
from module.services.ledger_center import AttemptActions
from module.services.ledger_executor import SETTLE_DELAYS
from module.services.ledger_ops import Decision, LedgerOps, Result
from module.services.legacy_binding import LegacyBinding
from module.services.pack_view import Pack, PackEpisode, packs

logger = logging.getLogger(__name__)

_FINE = (Result.DONE, Result.KEPT)
_IN_USE = (Placement.OFFICIAL, Placement.SHELF, Placement.PREPARED, Placement.RECOVERY)
_GONE = (Seen.TRASHED, Seen.CONFIRMED_GONE)


class PackAction(str, Enum):
    DROP = "pack_drop"
    REPLACE = "pack_replace"
    REDOWNLOAD = "pack_redownload"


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
    trash: bool = True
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
    """Cloud file IDs to trash: the proven root, or its proven files."""
    rows: list[CloudFile] = field(default_factory=list)
    """Recorded files the trash takes."""
    gone: list[tuple[CloudFile, FileStat]] = field(default_factory=list)
    """Recorded files a read shows no longer in the download's folder."""
    unrecorded: int = 0
    """Files the trash takes that the ledger has no row of."""
    left_inbox: list[str] = field(default_factory=list)
    """``InventoryNote.foreign`` paths trashed or no longer there."""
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
        if pack.status == "unwanted":
            return _reply(item, Result.DONE)
        if pack.status == "downloading":
            raise _Refused(Result.REFUSED, "still_downloading")
        stopped = pack.status != "waiting"
        for attempt in pack.attempts:
            live = AttemptState(attempt.state) in (AttemptState.DOWNLOADING, AttemptState.INVENTORYING)
            if stopped and live and await self._task_runs(attempt):
                raise _Refused(Result.REFUSED, "still_downloading")
        downloads: list[_Download] = []
        if item.trash:
            for attempt in pack.attempts:
                if AttemptState(attempt.state) is not AttemptState.COMPLETE:
                    downloads.append(await self._look(attempt))
            for download in downloads:
                for file_id in download.trash:
                    if not await self._trashed(file_id):
                        raise _Refused(Result.WAITING, "trash_unconfirmed",
                                       f"the trash of {file_id} in a/{download.attempt.id} does not read back yet")
        # A pack that stopped short may still hold videos of an earlier download.
        episodes = await self._discard(pack.episodes, item.trash)
        if any(d.result not in _FINE for d in episodes):
            result, code = _summary(episodes)
            return _reply(item, result, code, episodes=episodes, trashed=_rejected(episodes))
        async with self._turn():
            await self._still_newest(item)
            if stopped:
                await self._abandon(pack.attempts)
            released = await self._release(downloads)
            await self._exclude_unused(pack)
        trashed = released + _rejected(episodes)
        left = [f"a/{d.attempt.id}: {why}" for d in downloads for why in d.left]
        if left:
            return _reply(item, Result.NEEDS_OWNER, "files_left", "; ".join(left), episodes, trashed)
        return _reply(item, Result.DONE, episodes=episodes, trashed=trashed)

    async def _discard(self, episodes: Sequence[PackEpisode], trash: bool) -> list[Decision]:
        """The waiting and set-aside videos of these episodes: rejected (to the
        trash, taken back from the shelf tab) or set aside."""
        results = []
        for episode in episodes:
            if episode.slot is None or episode.state not in ("waiting", "kept", "official"):
                continue
            for member_id in (episode.member_id, *episode.others):
                if member_id is None:
                    continue
                call = self.ops.reject if trash else self.ops.keep
                results.append(await call(episode.slot.id, member_id, None))
        return results

    async def _task_runs(self, attempt: DownloadAttempt) -> bool:
        if not attempt.pikpak_task_id:
            return False
        task = await self.drive.task(attempt.pikpak_task_id)
        return task is not None and task.phase in ("pending", "running")

    async def _look(self, attempt: DownloadAttempt) -> _Download:
        """What of one download the drop may trash: only what is proven the
        download's (see the module). A recorded file the folder's listing
        leaves out is read by ID: while it may still be there the drop stops
        (``file_unlisted``). A read that says nothing raises
        ``DriveError``."""
        found = _Download(attempt)
        note = InventoryNote.read(attempt.problem_detail)
        async with self._turn():
            rows = [f for f in await self.repo.files_of_attempt(attempt.id)
                    if Placement(f.placement) is Placement.INBOX]
            manifest = await self._manifest(attempt)
        folder = attempt.inbox_folder_id
        place = FOLDER_GONE if folder is None else await folder_place(self.drive, self.inbox, folder)
        if place == PLACE_UNKNOWN:
            raise DriveError(f"the folder of attempt {attempt.id} could not be read")
        entries: dict[str, CloudEntry] = {}
        paths: dict[str, str] = {}
        if place == IN_INBOX:
            entry = (await self.drive.stat(folder)).entry
            if entry is None or entry.name != str(attempt.id):
                found.left.append("its folder was renamed")
            elif await self._task_runs(attempt):
                # An abandoned download may still write into its folder.
                found.left.append("its task still runs")
            listing = await self.drive.walk(folder)
            if not listing.exhaustive:
                raise DriveError(f"the folder of attempt {attempt.id} is not listed in full")
            for path, e in listing.entries:
                entries[e.file_id], paths[e.file_id] = e, path
        elif place != FOLDER_GONE:
            found.left.append("its folder left the inbox")
        for row in rows:
            if row.file_id in entries:
                continue
            read = await self.drive.stat(row.file_id)
            if read.seen is Seen.NOT_VISIBLE or (
                    read.seen is Seen.LIVE and place == IN_INBOX
                    and await self.drive.is_under(row.file_id, folder) is not False):
                raise _Refused(Result.WAITING, "file_unlisted",
                               f"a/{attempt.id}: {row.source_rel_path} may still be in it, "
                               "but its listing leaves it out")
            found.gone.append((row, read))
        if place != IN_INBOX:
            found.left_inbox = list(note.foreign)
            return found
        if found.left:
            return found
        listed = set(paths.values())
        found.left_inbox = [path for path in note.foreign if path not in listed]
        files = [e for e in entries.values() if not e.is_folder]
        if not files:
            return found
        root = attempt.root_file_id
        if root is None or not note.root_verified:
            found.left.append("no download of this attempt is proven to be what it holds")
            return found
        inside = [e for e in files if root in entries and _under(entries, e, root)]
        held: dict[str, CloudFile] = {}
        async with self._turn():
            for e in inside:
                row = await self.repo.file_by_cloud_id(self.drive.account_key, e.file_id)
                if row is None:
                    continue
                if row.attempt_id != attempt.id or row.op_id is not None or Placement(row.placement) in _IN_USE:
                    found.left.append(f"{e.name} in it is in use")
                    return found
                held[e.file_id] = row
        named: set[str] = set()
        sizes: list[int] = []
        if manifest is not None:
            seen = [SeenFile(paths[e.file_id], e.size, e.file_id) for e in inside]
            named = {path for path, _ in match_manifest(manifest, seen).matched}
            sizes = [m.size for m in manifest.files]
        proven = {e.file_id for e in inside if e.file_id in held or paths[e.file_id] in named
                  or hash_named(e.name, e.size, attempt.info_hash, sizes)}
        unproven = sorted(paths[e.file_id] for e in inside if e.file_id not in proven)
        found.trash = [root] if inside and not unproven else sorted(proven)
        found.rows = [held[file_id] for file_id in sorted(proven) if file_id in held]
        found.unrecorded = len(proven) - len(found.rows)
        found.left_inbox += [paths[file_id] for file_id in proven]
        if unproven:
            found.left.append(f"kept {', '.join(unproven)}: not proven to be part of the download")
        if outside := len(files) - len(inside):
            found.left.append(f"{outside} other files in its folder are not part of the download")
        return found

    async def _manifest(self, attempt: DownloadAttempt) -> Optional[Manifest]:
        """The manifest the attempt's inventory matches against."""
        confirmed, manifest = owner_manifest(InventoryNote.read(attempt.problem_detail), attempt.info_hash)
        if not confirmed:
            known = await self.repo.manifest(attempt.info_hash)
            manifest = None if known is None else known[1]
        return manifest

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

    async def _release(self, downloads: Sequence[_Download]) -> int:
        """Inside a turn: the ledger lets go of each recorded file trashed or
        gone, and each download's note of each unrecorded one. Returns how
        many files are in the trash."""
        trashed = 0
        for download in downloads:
            for row in download.rows:
                if await self.repo.release_inbox_file(row.id, Seen.TRASHED, parent_id=row.seen_parent_id,
                                                      name=row.seen_name):
                    trashed += 1
            for row, read in download.gone:
                parent, name = read.position if read.entry else (row.seen_parent_id, row.seen_name)
                if await self.repo.release_inbox_file(row.id, read.seen, parent_id=parent, name=name) \
                        and read.seen is Seen.TRASHED:
                    trashed += 1
            trashed += download.unrecorded
            if download.left_inbox:
                current = await self.session.get(DownloadAttempt, download.attempt.id, populate_existing=True)
                note = InventoryNote.read(current.problem_detail)
                note.left_inbox = sorted(set(note.left_inbox) | set(download.left_inbox))
                current.problem_detail = note.text()
        return trashed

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
        if pack.status != "waiting":
            raise _Refused(Result.CONFLICT, "changed", f"the pack is {pack.status} now")
        picks = {p.slot_id: p for p in item.episodes}
        if not picks:
            raise _Refused(Result.REFUSED, "nothing_picked")
        results = [await self._replace_one(e, picks[e.slot.id])
                   for e in pack.episodes if e.slot is not None and e.slot.id in picks]
        others = [e for e in pack.episodes
                  if e.slot is not None and e.slot.id not in picks and e.state in ("waiting", "kept")]
        discarded = await self._discard(others, item.trash)
        result, code = _summary(results + [d for d in discarded if d.result not in _FINE])
        return _reply(item, result, code, episodes=results + discarded, trashed=_rejected(discarded))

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
            if pack.status not in ("incomplete", "mismatched", "unwanted"):
                raise _Refused(Result.REFUSED, "not_stopped", f"the pack is {pack.status}")
            await self._abandon(pack.attempts)
            torrent = await self.session.get(Torrent, pack.torrent.id, populate_existing=True)
            bangumi = await self.session.get(Bangumi, pack.bangumi.id, populate_existing=True)
            if torrent is None or bangumi is None:
                raise _Refused(Result.CONFLICT, "changed")
            if torrent.state == TorrentState.EXCLUDED:
                torrent.state = TorrentState.PENDING
            refused = await wait_for_inbox(self.session, torrent, bangumi)
            if refused is not None:
                raise _Refused(Result.REFUSED, refused)
        wake_inbox_dispatch([item.torrent_id])
        return _reply(item, Result.DONE)


def _under(entries: dict[str, CloudEntry], entry: CloudEntry, root: str) -> bool:
    seen = set()
    while entry.file_id != root:
        parent = entries.get(entry.parent_id)
        if parent is None or parent.file_id in seen:
            return False
        seen.add(parent.file_id)
        entry = parent
    return True


def _rejected(decisions: Sequence[Decision]) -> int:
    return sum(d.action == "reject" and d.result in _FINE for d in decisions)


def _summary(decisions: Sequence[Decision]) -> tuple[Result, Optional[str]]:
    """Done when every episode went through; ``needs_owner`` ``partial`` when
    only some did; else what stopped the first."""
    stopped = [d for d in decisions if d.result not in _FINE]
    if not stopped:
        return Result.DONE, None
    if len(stopped) < len(decisions):
        return Result.NEEDS_OWNER, "partial"
    return stopped[0].result, stopped[0].code
