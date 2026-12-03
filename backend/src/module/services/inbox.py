"""The download inbox: send a torrent into its own folder, find its task
again after a crash, and put what arrived in the file ledger.

Every attempt downloads into ``<inbox>/a/<attempt id>`` (``inbox_paths``:
beside the library, never in it). Nothing here moves a file: the files stay
in the inbox, ``placement='inbox'``, until a ledger op (U4) places them.
Nothing is wired to the scheduler yet.

Order of a submit (``submit``), each step committed before the next:

1. the attempt row (``submitting``), so its ID names the folder;
2. the folder, in the downloader lane and out of the change queue, then its
   ID on the attempt;
3. the task (``CloudDrive.submit``), then its ID and root file on the
   attempt (``downloading``). A submit refused for its hash may forget
   only tasks that finished attempts of that hash recorded, never one the
   ledger does not name (``delete_files`` is always false);
4. the ``.torrent`` manifest, out of the lane; a failure is fetched again
   at inventory.

``recover_submitting`` finishes an attempt a crash left ``submitting``: no
folder recorded means no task was sent, so it makes the folder and sends;
a folder recorded means a task may exist, so it takes the one task whose
root is in the folder, stops at two (``unmatched_files``), and sends again
only into a folder listed in full and empty, and only ``RESUBMIT_COOLDOWN``
after the last send. ``next_check_at`` is set and committed before every
send, so a task in a folder whose attempt has none was never sent by it and
is left to the owner (found by ``LedgerInventory``'s ``OneAttemptOneTask``).

``advance`` checks a ``downloading`` attempt by its root file before the
task list, which lags 1–2 minutes (PikPak, probed 2026-12-03): a live,
complete root file in the attempt's folder is enough. A root file that
reads ``confirmed_gone`` or ``not_visible`` is still downloading (a new
task's file is 404 for its first second), never gone; only a task in
``error`` fails the attempt. A root file outside the folder fails it
(``unmatched_files``): PikPak handed back a task that is not this one.

The inventory (``inventorying``) walks the folder and records, by file id,
each complete file whose path a hash-checked manifest names
(``match_manifest``), with its path, size and MIME type and the kind they
give (an extensionless ``video/x-matroska`` file is a video: 令和 EP11/12).
A file recorded before keeps its path, MIME type and kind; a later listing
only updates what was seen. A file no manifest entry names is foreign and
never recorded. The attempt is ``complete`` only when the walk is
exhaustive, nothing is still downloading, every required entry (``video``,
``unknown``) has a file and one of them is a video. Otherwise it waits with
a problem and a next check (1, 5, then every 15 minutes); ``waiting_listing``
becomes ``incomplete_listing`` after 30 minutes. With no manifest it never
completes by itself: after two identical exhaustive walks whose size is the
task's, the owner may confirm them (``confirm_seen_files``).

``problem_detail`` holds the inventory's note as JSON (``InventoryNote``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.file_classify import SeenFile, match_manifest
from module.domain.inbox_paths import inbox_path
from module.domain.ledger_states import (
    REQUIRED_KINDS,
    AttemptProblem,
    AttemptState,
    CloudOrigin,
    FileKind,
    ManifestSource,
    Placement,
    Seen,
)
from module.domain.media_types import file_kind, known_extension
from module.domain.models.ledger import DownloadAttempt
from module.domain.models.torrent import Torrent
from module.domain.torrent_manifest import (
    Manifest,
    ManifestError,
    ManifestFile,
    normalize_info_hash,
)
from module.repositories.ledger import LedgerRepository
from module.services.downloader.cloud_drive import (
    CloudDrive,
    CloudEntry,
    DriveError,
    TaskState,
    Walk,
)
from module.services.torrent_manifest import (
    FETCH_TIMEOUT,
    Fetcher,
    fetch_manifest,
    save_fetched,
)

logger = logging.getLogger(__name__)

INVENTORY_BACKOFF: tuple[timedelta, ...] = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))
LISTING_PATIENCE = timedelta(minutes=30)
RESUBMIT_COOLDOWN = timedelta(minutes=10)
EMPTY_FOLDER_GAP = timedelta(hours=24)
FINISHED_STATES = frozenset({AttemptState.COMPLETE, AttemptState.FAILED, AttemptState.ABANDONED})


def _utc(moment: Optional[datetime]) -> Optional[datetime]:
    """SQLite gives datetimes back naive; they are UTC."""
    if moment is None:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class InventoryNote:
    """What the inventory keeps between its runs, in ``problem_detail``."""

    since: Optional[str] = None
    """When the current problem was first found (ISO, UTC)."""
    tries: int = 0
    missing: list[str] = field(default_factory=list)
    """Required manifest entries with no file yet."""
    foreign: list[str] = field(default_factory=list)
    """Files in the folder no manifest entry names: never recorded."""
    downloading: list[str] = field(default_factory=list)
    fingerprint: Optional[str] = None
    """With no manifest: the last exhaustive listing."""
    confirmable: bool = False
    """With no manifest: two identical exhaustive listings whose size is the task's."""
    message: str = ""

    @classmethod
    def read(cls, text: Optional[str]) -> "InventoryNote":
        try:
            raw = json.loads(text or "")
        except ValueError:
            return cls()
        if not isinstance(raw, dict):
            return cls()
        known = {key: raw[key] for key in cls.__dataclass_fields__ if key in raw}
        try:
            return cls(**known)
        except TypeError:
            return cls()

    def text(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    def since_at(self) -> Optional[datetime]:
        try:
            return _utc(datetime.fromisoformat(self.since)) if self.since else None
        except ValueError:
            return None


@dataclass(frozen=True)
class _Attempt:
    """An attempt as read in one queue turn."""

    id: int
    torrent_id: Optional[int]
    info_hash: str
    account_key: str
    state: AttemptState
    inbox_folder_id: Optional[str]
    pikpak_task_id: Optional[str]
    root_file_id: Optional[str]
    problem: Optional[AttemptProblem]
    problem_detail: Optional[str]
    next_check_at: Optional[datetime]
    created_at: Optional[datetime]

    @classmethod
    def of(cls, row: DownloadAttempt) -> "_Attempt":
        return cls(
            id=row.id, torrent_id=row.torrent_id, info_hash=row.info_hash, account_key=row.account_key,
            state=AttemptState(row.state), inbox_folder_id=row.inbox_folder_id,
            pikpak_task_id=row.pikpak_task_id, root_file_id=row.root_file_id,
            problem=None if row.problem is None else AttemptProblem(row.problem),
            problem_detail=row.problem_detail, next_check_at=_utc(row.next_check_at),
            created_at=_utc(row.created_at),
        )


@dataclass(frozen=True)
class _Ledgered:
    id: int
    file_id: str
    manifest_index: Optional[int]
    kind: FileKind
    placement: Placement
    source_rel_path: str


@dataclass(frozen=True)
class EmptyInboxCheck:
    """Whether an attempt's inbox folder may be cleaned. Nothing is ever
    deleted here: ``safe`` only says all three conditions hold."""

    safe: bool
    empty_at: Optional[datetime]
    """When this check listed the folder in full and empty; None otherwise.
    The caller keeps the first one and hands it back as ``first_empty_at``."""
    reason: str


def _fingerprint(walk: Walk) -> Optional[str]:
    if not walk.exhaustive:
        return None
    rows = sorted((path, e.file_id, e.size, e.complete, e.is_folder) for path, e in walk.entries)
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def _no_video_problem(files: list[tuple[str, FileKind]]) -> AttemptProblem:
    """Why an attempt with every required file holds no video (94d96895):
    no file at all, a file with no extension the cloud gives no video type,
    or only files that are not videos."""
    if not files:
        return AttemptProblem.NO_FILES
    if any(not known_extension(name) for name, _ in files):
        return AttemptProblem.NO_EXTENSION
    return AttemptProblem.NO_MEDIA


class InboxService:
    """Submits, recovers and inventories download attempts of one drive."""

    def __init__(
        self,
        session: AsyncSession,
        drive: CloudDrive,
        *,
        library_path: str,
        inbox: Optional[str] = None,
        fetcher: Optional[Fetcher] = None,
        manifest_timeout: float = FETCH_TIMEOUT,
        now_fn: Callable[[], datetime] = _now,
    ):
        self.session = session
        self.drive = drive
        self.repo = LedgerRepository(session)
        self.inbox = inbox_path(library_path, inbox)
        self.fetcher = fetcher
        self.manifest_timeout = manifest_timeout
        self.now_fn = now_fn

    def _now(self) -> datetime:
        return _utc(self.now_fn())

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        """One queue turn that commits what it wrote, or leaves nothing."""
        async with serialized(self.session):
            try:
                yield
            except BaseException:
                await self.session.rollback()
                raise
            await self.session.commit()

    async def _attempt(self, attempt_id: int) -> Optional[_Attempt]:
        row = await self.session.get(DownloadAttempt, attempt_id, populate_existing=True)
        return None if row is None else _Attempt.of(row)

    async def _read(self, attempt_id: int) -> Optional[_Attempt]:
        async with self._turn():
            return await self._attempt(attempt_id)

    async def _torrent_url(self, torrent_id: Optional[int]) -> Optional[str]:
        if torrent_id is None:
            return None
        torrent = await self.session.get(Torrent, torrent_id, populate_existing=True)
        return None if torrent is None else torrent.url

    # Submit

    async def submit(self, torrent_id: int) -> Optional[int]:
        """Start a new attempt of the torrent; its ID, or None when the
        torrent has no hash, is gone, or already has a live attempt."""
        async with downloader_lane():
            async with self._turn():
                torrent = await self.session.get(Torrent, torrent_id, populate_existing=True)
                if torrent is None or not torrent.hash:
                    return None
                try:
                    info_hash = normalize_info_hash(torrent.hash)
                except ManifestError:
                    logger.warning("[inbox] torrent %s has no v1 info-hash", torrent_id)
                    return None
                url = torrent.url
                row = await self.repo.create_attempt(
                    torrent_id=torrent_id, info_hash=info_hash, account_key=self.drive.account_key
                )
                if row is None:
                    return None
                attempt_id = row.id
            logger.info("[inbox] attempt %s of torrent %s: submitting", attempt_id, torrent_id)
            folder_id = await self._make_folder(attempt_id)
            if folder_id is not None and await self._folder_is_empty(folder_id):
                await self._send(attempt_id, url, info_hash, folder_id)
        await self._ensure_manifest(info_hash, url)
        return attempt_id

    async def _make_folder(self, attempt_id: int) -> Optional[str]:
        """``<inbox>/a/<attempt id>``, recorded on the attempt."""
        try:
            parent = await self.drive.ensure_folder(f"{self.inbox}/a")
            folder_id = await self.drive.create_child_folder(parent, str(attempt_id))
        except DriveError as e:
            logger.warning("[inbox] attempt %s: no inbox folder yet: %s", attempt_id, e)
            return None
        async with self._turn():
            if not await self.repo.set_attempt_folder(attempt_id, folder_id):
                logger.warning("[inbox] attempt %s: folder %s is another attempt's or it left submitting",
                               attempt_id, folder_id)
                return None
        return folder_id

    async def _folder_is_empty(self, folder_id: str) -> bool:
        try:
            listing = await self.drive.children(folder_id)
        except DriveError:
            return False
        return listing.exhaustive and not listing.entries

    async def _send(self, attempt_id: int, url: str, info_hash: str, folder_id: str) -> None:
        """Submit into the attempt's folder and record the task. Before the
        call, ``next_check_at`` is set: no resubmit until it passed."""
        async with self._turn():
            await self.repo.set_attempt_problem(attempt_id, None, None, self._now() + RESUBMIT_COOLDOWN)
        task = await self._submit_once(attempt_id, url, info_hash, folder_id)
        if task is None:
            return
        await self._record_task(attempt_id, url, info_hash, folder_id, task, may_retry=True)

    async def _submit_once(self, attempt_id: int, url: str, info_hash: str, folder_id: str) -> Optional[TaskState]:
        try:
            return await self.drive.submit(url, folder_id)
        except DriveError as e:
            logger.warning("[inbox] attempt %s: submit refused: %s", attempt_id, e)
        if not await self._forget_finished_tasks(attempt_id, info_hash):
            return None
        try:
            return await self.drive.submit(url, folder_id)
        except DriveError as e:
            logger.warning("[inbox] attempt %s: submit refused again: %s", attempt_id, e)
            return None

    async def _forget_finished_tasks(self, attempt_id: int, info_hash: str, only: Optional[str] = None) -> bool:
        """Forget the tasks finished attempts of this hash recorded (task
        record only, never files); ``only``: just that one of them. False
        when there is none."""
        async with self._turn():
            tasks = await self.repo.finished_tasks_of_hash(self.drive.account_key, info_hash, besides=attempt_id)
        if only is not None:
            tasks = [t for t in tasks if t == only]
        for task_id in tasks:
            try:
                await self.drive.forget_task(task_id)
                logger.info("[inbox] attempt %s: forgot finished task %s of the same hash", attempt_id, task_id)
            except DriveError as e:
                logger.warning("[inbox] attempt %s: could not forget task %s: %s", attempt_id, task_id, e)
        return bool(tasks)

    async def _record_task(self, attempt_id: int, url: str, info_hash: str, folder_id: str, task: TaskState,
                           *, may_retry: bool) -> None:
        async with self._turn():
            owner = await self.repo.attempt_by_task(self.drive.account_key, task.task_id)
            if owner is None or owner.id == attempt_id:
                moved = await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.DOWNLOADING,
                    pikpak_task_id=task.task_id, root_file_id=task.root_file_id,
                    problem=None, problem_detail=None, next_check_at=None,
                )
                if moved:
                    logger.info("[inbox] attempt %s: task %s in folder %s", attempt_id, task.task_id, folder_id)
                return
            reused = owner.info_hash == info_hash and AttemptState(owner.state) in FINISHED_STATES
            owner_id = owner.id
            if not (reused and may_retry):
                await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.FAILED,
                    problem=AttemptProblem.UNMATCHED_FILES,
                    problem_detail=InventoryNote(message=f"the drive answered task {task.task_id} of "
                                                         f"attempt {owner_id}").text(),
                )
                logger.warning("[inbox] attempt %s: drive answered attempt %s's task %s", attempt_id,
                               owner_id, task.task_id)
                return
        await self._forget_finished_tasks(attempt_id, info_hash, only=task.task_id)
        try:
            again = await self.drive.submit(url, folder_id)
        except DriveError as e:
            logger.warning("[inbox] attempt %s: resubmit after forgetting %s refused: %s", attempt_id,
                           task.task_id, e)
            return
        await self._record_task(attempt_id, url, info_hash, folder_id, again, may_retry=False)

    async def _ensure_manifest(self, info_hash: str, url: Optional[str]) -> bool:
        """Fetch and save the manifest unless the hash has one; out of the
        queue and the lane. True when the hash has one afterwards."""
        async with self._turn():
            if await self.repo.manifest(info_hash) is not None:
                return True
        if not url:
            return False
        manifest = await fetch_manifest(url, info_hash, fetcher=self.fetcher, timeout=self.manifest_timeout)
        if manifest is None:
            return False
        async with self._turn():
            await save_fetched(self.repo, manifest)
        return True

    # Recovery

    async def recover_submitting(self) -> None:
        """Finish every attempt a crash left ``submitting``."""
        async with self._turn():
            stuck = [_Attempt.of(row) for row in await self.repo.attempts_in([AttemptState.SUBMITTING])]
        for attempt in stuck:
            try:
                await self._recover(attempt)
            except DriveError as e:
                logger.warning("[inbox] attempt %s: recovery waits: %s", attempt.id, e)

    async def _recover(self, attempt: _Attempt) -> None:
        async with self._turn():
            url = await self._torrent_url(attempt.torrent_id)
        async with downloader_lane():
            current = await self._read(attempt.id)
            if current is None or current.state is not AttemptState.SUBMITTING:
                return
            if current.inbox_folder_id is None:
                folder_id = await self._make_folder(current.id)
                if folder_id is not None and url and await self._folder_is_empty(folder_id):
                    await self._send(current.id, url, current.info_hash, folder_id)
                return
            await self._recover_in_folder(current, url)

    async def _recover_in_folder(self, attempt: _Attempt, url: Optional[str]) -> None:
        folder_id = attempt.inbox_folder_id
        tasks = await self.drive.tasks_in(folder_id)
        if tasks and attempt.next_check_at is None:
            note = InventoryNote(message="tasks " + ", ".join(t.task_id for t in tasks)
                                 + " in the folder before any submit")
            async with self._turn():
                await self.repo.set_attempt_problem(attempt.id, AttemptProblem.UNMATCHED_FILES, note.text())
            logger.warning("[inbox] attempt %s: a task it never sent is in its folder; left to the owner",
                           attempt.id)
            return
        if len(tasks) == 1:
            await self._record_task(attempt.id, url or "", attempt.info_hash, folder_id, tasks[0],
                                    may_retry=False)
            return
        if len(tasks) > 1:
            note = InventoryNote(message="tasks " + ", ".join(t.task_id for t in tasks) + " in one folder")
            async with self._turn():
                await self.repo.set_attempt_problem(attempt.id, AttemptProblem.UNMATCHED_FILES, note.text(),
                                                    attempt.next_check_at)
            logger.warning("[inbox] attempt %s: %d tasks in its folder; left to the owner", attempt.id, len(tasks))
            return
        listing = await self.drive.walk(folder_id)
        if not listing.exhaustive:
            return
        if listing.entries:
            note = InventoryNote(foreign=[path for path, _ in listing.entries],
                                 message="files in the folder and no task")
            async with self._turn():
                await self.repo.set_attempt_problem(attempt.id, AttemptProblem.UNMATCHED_FILES, note.text(),
                                                    attempt.next_check_at)
            return
        now = self._now()
        if attempt.next_check_at is not None and now < attempt.next_check_at:
            return
        if url:
            await self._send(attempt.id, url, attempt.info_hash, folder_id)

    # Download and inventory

    async def run_once(self) -> None:
        """One pass: recover, then advance every live attempt that is due."""
        await self.recover_submitting()
        async with self._turn():
            live = [row.id for row in await self.repo.attempts_in(
                [AttemptState.DOWNLOADING, AttemptState.INVENTORYING])]
        for attempt_id in live:
            try:
                await self.advance(attempt_id)
            except DriveError as e:
                logger.warning("[inbox] attempt %s waits: %s", attempt_id, e)

    async def advance(self, attempt_id: int, *, force: bool = False) -> Optional[AttemptState]:
        """Move a ``downloading`` or ``inventorying`` attempt on as far as
        the cloud shows; its state after. ``force``: ignore the backoff."""
        attempt = await self._read(attempt_id)
        if attempt is None:
            return None
        if attempt.state is AttemptState.DOWNLOADING:
            attempt = await self._check_download(attempt)
        if attempt is None or attempt.state is not AttemptState.INVENTORYING:
            return None if attempt is None else attempt.state
        if not force and attempt.next_check_at is not None and self._now() < attempt.next_check_at:
            return attempt.state
        return await self._inventory(attempt)

    async def reinventory(self, attempt_id: int) -> Optional[AttemptState]:
        """The owner's "check again": inventory now, whatever the backoff."""
        return await self.advance(attempt_id, force=True)

    async def _fail(self, attempt: _Attempt, problem: AttemptProblem, message: str) -> Optional[_Attempt]:
        async with self._turn():
            await self.repo.advance_attempt(attempt.id, attempt.state, AttemptState.FAILED, problem=problem,
                                            problem_detail=InventoryNote(message=message).text(),
                                            next_check_at=None)
            return await self._attempt(attempt.id)

    async def _check_download(self, attempt: _Attempt) -> Optional[_Attempt]:
        """Whether the download is done, the root file first (the task list lags)."""
        folder_id = attempt.inbox_folder_id
        task = await self.drive.task(attempt.pikpak_task_id) if attempt.pikpak_task_id else None
        if task is not None and task.phase == "error":
            logger.info("[inbox] attempt %s: task %s failed: %s", attempt.id, task.task_id, task.error_detail)
            return await self._fail(attempt, AttemptProblem.TASK_ERROR, task.error_detail or "the task failed")
        root = attempt.root_file_id or (task.root_file_id if task is not None else None)
        if root is None or folder_id is None:
            return attempt
        if attempt.root_file_id is None:
            async with self._turn():
                await self.repo.set_attempt_root(attempt.id, root)
        found = await self.drive.stat(root)
        if found.seen is not Seen.LIVE or found.entry is None:
            return attempt
        entry = found.entry
        under = True if entry.parent_id == folder_id else await self.drive.is_under(root, folder_id)
        if under is False:
            return await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                                    f"the task's root file {root} is outside the attempt's folder")
        if under is None:
            return attempt
        ready = (task is not None and task.phase == "complete") or (not entry.is_folder and entry.complete)
        if not ready and entry.is_folder:
            ready = await self._folder_ready(attempt, folder_id)
        if not ready:
            return attempt
        async with self._turn():
            await self.repo.advance_attempt(attempt.id, AttemptState.DOWNLOADING, AttemptState.INVENTORYING,
                                            next_check_at=None)
            return await self._attempt(attempt.id)

    async def _folder_ready(self, attempt: _Attempt, folder_id: str) -> bool:
        """A folder download the task list still calls running: done when a
        full listing shows every required manifest entry, complete."""
        async with self._turn():
            known = await self.repo.manifest(attempt.info_hash)
        if known is None:
            return False
        listing = await self.drive.walk(folder_id)
        files = listing.files()
        if not listing.exhaustive or not files or any(not e.complete for _, e in files):
            return False
        match = match_manifest(known[1], [SeenFile(path, e.size, e.file_id) for path, e in files])
        return not match.missing_required

    async def _inventory(self, attempt: _Attempt) -> Optional[AttemptState]:
        folder_id = attempt.inbox_folder_id
        async with self._turn():
            known = await self.repo.manifest(attempt.info_hash)
            url = await self._torrent_url(attempt.torrent_id)
        if known is None and await self._ensure_manifest(attempt.info_hash, url):
            async with self._turn():
                known = await self.repo.manifest(attempt.info_hash)
        manifest = None if known is None else known[1]
        try:
            listing = await self.drive.walk(folder_id)
        except DriveError as e:
            logger.warning("[inbox] attempt %s: walk failed: %s", attempt.id, e)
            listing = Walk(folder_id, (), False)
        async with self._turn():
            ledgered = [
                _Ledgered(f.id, f.file_id, f.manifest_index, FileKind(f.kind), Placement(f.placement),
                          f.source_rel_path)
                for f in await self.repo.files_of_attempt(attempt.id)
            ]
            others = {
                e.file_id for _, e in listing.files()
                if (row := await self.repo.file_by_cloud_id(self.drive.account_key, e.file_id)) is not None
                and row.attempt_id != attempt.id
            }
        mine = {f.file_id for f in ledgered}
        complete = [(path, e) for path, e in listing.files() if e.complete]
        downloading = sorted(path for path, e in listing.files() if not e.complete)
        to_record: list[tuple[str, CloudEntry, ManifestFile]] = []
        foreign: list[str] = sorted(path for path, e in complete if e.file_id in others)
        if manifest is not None:
            match = match_manifest(manifest, [SeenFile(p, e.size, e.file_id) for p, e in complete
                                              if e.file_id not in others])
            named = dict(match.matched)
            for path, entry in complete:
                if entry.file_id in mine or entry.file_id in others:
                    continue
                if path not in named:
                    foreign.append(path)
                    continue
                under = True if entry.parent_id == folder_id else await self.drive.is_under(entry.file_id, folder_id)
                if under is not True:
                    foreign.append(path)
                    continue
                to_record.append((path, entry, named[path]))
        task = None
        if manifest is None and attempt.pikpak_task_id:
            try:
                task = await self.drive.task(attempt.pikpak_task_id)
            except DriveError:
                task = None
        async with self._turn():
            current = await self._attempt(attempt.id)
            if current is None or current.state is not AttemptState.INVENTORYING:
                return None if current is None else current.state
            recorded: list[tuple[int, str, FileKind]] = []
            for path, entry, wanted in to_record:
                kind = file_kind(entry.name, entry.mime_type)
                row = await self.repo.record_file(
                    account_key=self.drive.account_key, file_id=entry.file_id, origin=CloudOrigin.ATTEMPT,
                    kind=kind, placement=Placement.INBOX, attempt_id=attempt.id, manifest_index=wanted.index,
                    source_rel_path=path, size=entry.size, mime_type=entry.mime_type, parent_id=entry.parent_id,
                    name=entry.name,
                )
                if row is None:
                    foreign.append(path)
                else:
                    recorded.append((wanted.index, entry.name, kind))
            listed = {e.file_id: e for _, e in listing.entries}
            for f in ledgered:
                seen = listed.get(f.file_id)
                if seen is not None:
                    await self.repo.record_seen(f.id, Seen.LIVE, parent_id=seen.parent_id, name=seen.name)
            names = {f.file_id: listed[f.file_id].name for f in ledgered if f.file_id in listed}
            files = [(names.get(f.file_id, posixpath.basename(f.source_rel_path)), f.kind) for f in ledgered]
            files += [(name, kind) for _, name, kind in recorded]
            covered = {f.manifest_index for f in ledgered if f.manifest_index is not None}
            covered |= {index for index, _, _ in recorded}
            note = InventoryNote.read(current.problem_detail)
            note.foreign = sorted(set(foreign))
            note.downloading = downloading
            return await self._settle(current, manifest, listing, covered, files, note, task)

    async def _settle(self, attempt: _Attempt, manifest: Optional[Manifest], listing: Walk, covered: set[int],
                      files: list[tuple[str, FileKind]], note: InventoryNote,
                      task: Optional[TaskState]) -> AttemptState:
        """Decide, inside the queue turn, what the inventory found."""
        now = self._now()
        if manifest is None:
            fingerprint = _fingerprint(listing)
            entries = listing.files()
            total = sum(e.size or 0 for _, e in entries)
            note.confirmable = bool(
                fingerprint is not None and fingerprint == note.fingerprint and entries
                and not note.downloading and task is not None and task.file_size == total
            )
            note.fingerprint = fingerprint
            note.missing = []
            return await self._wait(attempt, AttemptProblem.MANIFEST_MISSING, note, now, escalate=False)
        missing = [m for m in manifest.files if m.kind in REQUIRED_KINDS and m.index not in covered]
        note.missing = [m.rel_path for m in missing]
        if missing or note.downloading or not listing.exhaustive:
            if missing and listing.exhaustive and note.foreign and not note.downloading:
                return await self._wait(attempt, AttemptProblem.UNMATCHED_FILES, note, now, escalate=False)
            return await self._wait(attempt, AttemptProblem.WAITING_LISTING, note, now, escalate=True)
        if not any(kind is FileKind.VIDEO for _, kind in files):
            problem = _no_video_problem(files)
            return await self._wait(attempt, problem, note, now, escalate=False)
        detail = InventoryNote(foreign=note.foreign).text() if note.foreign else None
        await self.repo.advance_attempt(attempt.id, AttemptState.INVENTORYING, AttemptState.COMPLETE,
                                        problem=None, problem_detail=detail, next_check_at=None)
        logger.info("[inbox] attempt %s: complete, %d files", attempt.id, len(files))
        return AttemptState.COMPLETE

    async def _wait(self, attempt: _Attempt, problem: AttemptProblem, note: InventoryNote, now: datetime, *,
                    escalate: bool) -> AttemptState:
        """Keep the attempt waiting with ``problem`` and back off."""
        if attempt.problem is not problem and not (
            problem is AttemptProblem.WAITING_LISTING and attempt.problem is AttemptProblem.INCOMPLETE_LISTING
        ):
            note.since, note.tries = None, 0
        since = note.since_at() or now
        note.since = since.isoformat()
        note.tries += 1
        delay = INVENTORY_BACKOFF[min(note.tries, len(INVENTORY_BACKOFF)) - 1]
        if escalate and now - since >= LISTING_PATIENCE:
            problem = AttemptProblem.INCOMPLETE_LISTING
        await self.repo.set_attempt_problem(attempt.id, problem, note.text(), now + delay)
        logger.info("[inbox] attempt %s: %s (try %d, next in %s)", attempt.id, problem.value, note.tries, delay)
        return AttemptState.INVENTORYING

    # The owner

    async def confirm_seen_files(self, attempt_id: int) -> bool:
        """The owner's "these are all the files" for an attempt with no
        manifest: when a full listing shows exactly what the inventory
        offered (``confirmable``), every file complete and in the folder, it
        becomes the manifest (``owner_confirmed``) and the inventory runs.
        False, with nothing written, otherwise."""
        attempt = await self._read(attempt_id)
        if attempt is None or attempt.state is not AttemptState.INVENTORYING:
            return False
        note = InventoryNote.read(attempt.problem_detail)
        if attempt.problem is not AttemptProblem.MANIFEST_MISSING or not note.confirmable:
            return False
        folder_id = attempt.inbox_folder_id
        listing = await self.drive.walk(folder_id)
        files = listing.files()
        paths = [path for path, _ in files]
        if (_fingerprint(listing) != note.fingerprint or not files or len(set(paths)) != len(paths)
                or any(not e.complete for _, e in files)):
            return False
        for _, entry in files:
            if entry.parent_id != folder_id and await self.drive.is_under(entry.file_id, folder_id) is not True:
                return False
        roots = {path.split("/", 1)[0] for path in paths}
        manifest = Manifest(
            attempt.info_hash,
            roots.pop() if len(roots) == 1 else "",
            tuple(ManifestFile(index, path, entry.size or 0, file_kind(entry.name, entry.mime_type))
                  for index, (path, entry) in enumerate(sorted(files, key=lambda item: item[0]))),
        )
        async with self._turn():
            current = await self._attempt(attempt_id)
            if current is None or current.problem_detail != attempt.problem_detail:
                return False
            if await self.repo.manifest(attempt.info_hash) is None:
                await self.repo.save_manifest(manifest, ManifestSource.OWNER_CONFIRMED)
        await self.advance(attempt_id, force=True)
        return True

    async def check_empty_inbox_folder(self, attempt_id: int, *,
                                       first_empty_at: Optional[datetime] = None) -> EmptyInboxCheck:
        """Whether the attempt's folder may be cleaned: the attempt is
        finished, every file of it left the inbox (its placement, and a
        fresh ``stat`` shows it elsewhere), and this full listing of the
        folder is empty at least ``EMPTY_FOLDER_GAP`` after the one at
        ``first_empty_at``. Reads only: it never trashes or deletes."""
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            files = [] if attempt is None else [
                _Ledgered(f.id, f.file_id, f.manifest_index, FileKind(f.kind), Placement(f.placement),
                          f.source_rel_path)
                for f in await self.repo.files_of_attempt(attempt_id)
            ]
        if attempt is None or attempt.inbox_folder_id is None:
            return EmptyInboxCheck(False, None, "no_folder")
        if attempt.state not in FINISHED_STATES:
            return EmptyInboxCheck(False, None, "attempt_not_finished")
        folder_id = attempt.inbox_folder_id
        for f in files:
            if f.placement is Placement.INBOX:
                return EmptyInboxCheck(False, None, "file_in_inbox")
            found = await self.drive.stat(f.file_id)
            if found.seen is Seen.NOT_VISIBLE:
                return EmptyInboxCheck(False, None, "file_not_visible")
            if found.seen is Seen.LIVE and found.entry is not None and (
                    found.entry.parent_id == folder_id
                    or await self.drive.is_under(f.file_id, folder_id) is not False):
                return EmptyInboxCheck(False, None, "file_still_in_folder")
        listing = await self.drive.children(folder_id)
        if not listing.exhaustive:
            return EmptyInboxCheck(False, None, "listing_incomplete")
        if listing.entries:
            return EmptyInboxCheck(False, None, "not_empty")
        now = self._now()
        first = _utc(first_empty_at)
        if first is None or now - first < EMPTY_FOLDER_GAP:
            return EmptyInboxCheck(False, now, "empty_once")
        return EmptyInboxCheck(True, now, "empty_twice")

