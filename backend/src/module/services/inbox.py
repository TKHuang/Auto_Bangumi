"""The download inbox: send a torrent into its own folder, find its task
again after a crash, and put what arrived in the file ledger.

Every attempt downloads into ``<inbox>/a/<attempt id>`` (``inbox_paths``:
beside the library, never in it). Nothing here moves a file: the files stay
in the inbox, ``placement='inbox'``, until a ledger op (U4) places them.
Nothing is wired to the scheduler yet. Every entry point works on attempts
of its drive's account only.

Order of a submit (``submit``), each step committed before the next:

1. the attempt row (``submitting``), so its ID names the folder;
2. the folder, in the downloader lane and out of the change queue, then its
   ID on the attempt;
3. ``next_check_at`` and the note ``submit=sending`` (the send began), then
   the task (``CloudDrive.submit``), then its ID and root file on the
   attempt (``downloading``);
4. the ``.torrent`` manifest, out of the lane; a failure is fetched again
   at inventory.

What a submit's answer allows:

* a task: recorded only when no other attempt holds it and its root file
  is not found outside the folder (then the attempt fails
  ``unmatched_files`` and the task ID is kept in the note only). It is
  the attempt's own (``root_verified``) only once its root is read live in
  the folder or ``tasks_in`` finds it there; an attempt that fails before
  that lets go of the task and root (kept in the note only);
* ``SubmitRefused('duplicate')``: forget the tasks of finished attempts of
  the hash that proved them their own (``_proven_own``; never one that
  failed ``unmatched_files``, never one the ledger does not name;
  ``delete_files`` is always false) and, when the drive forgot one, send
  once more. An attempt posts at most twice: a resend refused again, or
  answered with a finished attempt's task, fails it;
* ``SubmitRefused('throttled')``: no task was made (``submit=not_sent``);
  recovery sends again after ``RESUBMIT_COOLDOWN``;
* ``SubmitRefused('rejected')``, or a duplicate with nothing to forget: the
  attempt fails ``task_error``;
* any other ``DriveError``: the outcome is unknown (``submit=uncertain``).
  Nothing is forgotten and nothing is sent again into that folder.

``recover_submitting`` finishes an attempt a crash or an unknown outcome
left ``submitting``. No folder recorded: no task was sent, so it makes the
folder and sends. A folder recorded: it must still be a live folder at
``<inbox>/a`` (else the attempt fails ``unmatched_files``). With no send
begun (``next_check_at`` unset) or the drive's word that it made no task,
a task or file in the folder is the owner's (``unmatched_files``) and an
empty folder listed in full is sent into, after the cooldown. With a send
begun and its outcome unknown, the folder is never sent into again: one
task whose root is in it is taken, two fail the attempt, and with none
after ``SUBMIT_PATIENCE`` (a new task's root file appears late, the task
list lags) the attempt fails (``task_error``, ``submit_outcome_unknown``,
or ``unmatched_files`` when files arrived); the owner starts a new attempt
in a new folder (``LedgerInventory``'s ``OneAttemptOneTask``).

``advance`` first checks the attempt's folder is still a live folder at
``<inbox>/a`` (moved, trashed or gone fails it ``unmatched_files``; not
visible waits), while downloading and while inventorying. It checks a
``downloading`` attempt by its root file before the task list, which lags
1–2 minutes (PikPak, probed 2026-12-03): a live, complete root file in the
attempt's folder is enough. A root file that
reads ``confirmed_gone`` or ``not_visible`` while the task runs is still
downloading (a new task's file is 404 for its first second), never gone.
Once the task is complete, a trashed root fails the attempt (``no_files``)
and one still gone ``ROOT_GONE_GRACE`` after it was first found gone, and
absent from a full listing of the folder, too. A root file outside the
folder fails it (``unmatched_files``) before the task's phase is looked at,
and the task ID leaves the attempt: PikPak handed back a task that is not
this one. A task in ``error`` fails it. The inventory reads the task first
(``complete``, ``error``, ``running`` or ``unavailable``) and ends the same
ways: ``error``, and once complete a root trashed, gone or moved out.

The inventory (``inventorying``) walks the folder and records, by file id,
each complete file under the task's root (the root file itself, or the
root folder's subtree) whose path a hash-checked manifest names
(``match_manifest``), with its path, size and MIME type and the kind they
give (an extensionless ``video/x-matroska`` file is a video: 令和 EP11/12;
a missing or ``application/octet-stream`` type is read again by ``stat``,
and a recorded file's weak type is replaced once a later read gives a
video or subtitle one). A file recorded before keeps its path and kind;
it counts only when this run saw it under the root, in the walk or by
``stat``: one gone, trashed or moved out keeps the attempt waiting
(``incomplete_listing``), one not visible too (``waiting_listing``). Any
other file is foreign and never recorded. The attempt is ``complete`` only
when the walk is exhaustive, nothing under the root is still downloading,
every required entry (``video``, ``unknown``) has a file whose kind is
known (``_unsure_media`` waits, ``no_extension`` after 30 minutes) and one
of them is a video. Only a task read ``complete`` lets an optional entry
stay missing: while it runs or cannot be read, also every optional entry
and the task's size (when known). Otherwise it waits with a problem and
a next check (1, 5, then every 15 minutes); ``waiting_listing`` becomes
``incomplete_listing`` after 30 minutes. With no manifest it never
completes by itself: after two identical exhaustive walks of the root
whose size is the task's and whose files no other attempt holds, the owner
may confirm them (``confirm_seen_files``): the attempt's own manifest,
in its note, never the hash's.

``problem_detail`` holds the attempt's note as JSON (``InventoryNote``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, fields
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
    Placement,
    Seen,
)
from module.domain.media_types import file_kind, known_extension, weak_mime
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
    SubmitRefused,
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
SUBMIT_PATIENCE = timedelta(minutes=30)
ROOT_GONE_GRACE = timedelta(minutes=10)
EMPTY_FOLDER_GAP = timedelta(hours=24)
FINISHED_STATES = frozenset({AttemptState.COMPLETE, AttemptState.FAILED, AttemptState.ABANDONED})
CLASSIFYING_KINDS = frozenset({FileKind.VIDEO, FileKind.SUBTITLE})
DRIVE_ROOT_IDS = frozenset({"", None})

SENDING = "sending"
UNCERTAIN = "uncertain"
NOT_SENT = "not_sent"

IN_INBOX = "in_inbox"
PLACE_UNKNOWN = "place_unknown"
FOLDER_GONE = "inbox_folder_gone"
FOLDER_RELOCATED = "inbox_folder_relocated"

TASK_COMPLETE = "complete"
TASK_ERROR = "error"
TASK_RUNNING = "running"
TASK_UNAVAILABLE = "unavailable"
"""What one read of the task list said of the attempt's task: ``complete``,
``error``, ``running`` (pending or running) or ``unavailable`` (the read
failed or did not list it)."""


def _utc(moment: Optional[datetime]) -> Optional[datetime]:
    """SQLite gives datetimes back naive; they are UTC."""
    if moment is None:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _moment(text: Optional[str]) -> Optional[datetime]:
    if not isinstance(text, str) or not text:
        return None
    try:
        return _utc(datetime.fromisoformat(text))
    except (ValueError, OverflowError):
        return None


def _is_text_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


@dataclass
class InventoryNote:
    """What the attempt keeps between runs, in ``problem_detail``."""

    since: Optional[str] = None
    """When the current problem was first found (ISO, UTC)."""
    tries: int = 0
    missing: list[str] = field(default_factory=list)
    """Required manifest entries with no file under the root this run."""
    foreign: list[str] = field(default_factory=list)
    """Files in the folder no manifest entry names or outside the task's root: never recorded."""
    downloading: list[str] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)
    """Recorded files this run found gone, trashed or out of the root."""
    fingerprint: Optional[str] = None
    """With no manifest: the last exhaustive listing of the root."""
    confirmable: bool = False
    """With no manifest: two identical exhaustive listings whose size is the task's."""
    submit: str = ""
    """``sending``, ``uncertain`` or ``not_sent``: what is known of the last send."""
    sent_at: Optional[str] = None
    """When the last send began."""
    missing_root_since: Optional[str] = None
    """When the finished task's root file first read gone."""
    root_verified: bool = False
    """The task's root was read live in the attempt's folder (or the task
    found among the folder's tasks): only then is the task this attempt's,
    to keep after a failure and to forget on a later retry."""
    dropped_task: Optional[str] = None
    """A task the attempt let go of on failing: never proven its own."""
    dropped_root: Optional[str] = None
    confirmed: Optional[str] = None
    """The files the owner confirmed for this attempt alone
    (``confirm_seen_files``), as JSON: its manifest while no ``.torrent``
    one was known; never the hash's."""
    message: str = ""

    @classmethod
    def read(cls, text: Optional[str]) -> "InventoryNote":
        """The note in ``text``; a field of the wrong type keeps its default."""
        try:
            raw = json.loads(text or "")
        except (ValueError, RecursionError):
            return cls()
        note = cls()
        if not isinstance(raw, dict):
            return note
        for spec in fields(cls):
            if spec.name not in raw:
                continue
            value, default = raw[spec.name], getattr(note, spec.name)
            if isinstance(default, list):
                fits = _is_text_list(value)
            elif isinstance(default, bool):
                fits = isinstance(value, bool)
            elif isinstance(default, int):
                fits = type(value) is int and value >= 0
            elif isinstance(default, str):
                fits = isinstance(value, str)
            else:
                fits = value is None or isinstance(value, str)
            if fits:
                setattr(note, spec.name, list(value) if isinstance(value, list) else value)
        return note

    def text(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    def since_at(self) -> Optional[datetime]:
        return _moment(self.since)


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
    mime_type: Optional[str] = None


@dataclass(frozen=True)
class _Root:
    """The task's root as one inventory found it: ``ok`` when it is a live
    entry in the attempt's folder; ``scope`` the files of the walk under it
    (the root file itself, or the root folder's subtree); ``seen`` what the
    read of it showed."""

    ok: Optional[bool]
    entry: Optional[CloudEntry]
    scope: frozenset[str]
    seen: Optional[Seen] = None

    @property
    def is_folder(self) -> bool:
        return self.entry is None or self.entry.is_folder


@dataclass(frozen=True)
class EmptyInboxCheck:
    """Whether an attempt's inbox folder may be cleaned. Nothing is ever
    deleted here: ``safe`` only says all three conditions hold."""

    safe: bool
    empty_at: Optional[datetime]
    """When this check listed the folder in full and empty; None otherwise.
    The caller keeps the first one and hands it back as ``first_empty_at``."""
    reason: str


def _fingerprint(files: list[tuple[str, CloudEntry]], exhaustive: bool) -> Optional[str]:
    if not exhaustive:
        return None
    rows = sorted((path, e.file_id, e.size, e.complete) for path, e in files)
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


def _unsure_media(name: str, kind: FileKind, mime: Optional[str]) -> bool:
    """A required file whose kind the cloud has not said yet: no known
    extension and no MIME type, or only a weak one."""
    return (kind is FileKind.UNKNOWN or (kind is FileKind.OTHER and weak_mime(mime))) and not known_extension(name)


def _manifest_text(manifest: Manifest) -> str:
    return json.dumps({"root": manifest.root_name,
                       "files": [[f.index, f.rel_path, f.size, f.kind.value] for f in manifest.files]},
                      ensure_ascii=False)


def _owner_manifest(note: InventoryNote, info_hash: str) -> Optional[Manifest]:
    """The manifest the owner confirmed for this attempt, when the note
    holds a well-formed one."""
    if not note.confirmed:
        return None
    try:
        raw = json.loads(note.confirmed)
        root, rows = raw["root"], raw["files"]
        if not isinstance(root, str) or not isinstance(rows, list) or not rows:
            return None
        files = []
        for row in rows:
            index, path, size, kind = row
            if type(index) is not int or not isinstance(path, str) or type(size) is not int:
                return None
            files.append(ManifestFile(index, path, size, FileKind(kind)))
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    return Manifest(info_hash, root, tuple(files))


def _proven_own(state: AttemptState, problem_detail: Optional[str]) -> bool:
    """A finished attempt whose task was proven its own: complete (its root
    was walked in its folder), or its note says the root was read there."""
    return state is AttemptState.COMPLETE or InventoryNote.read(problem_detail).root_verified


def _state(attempt: Optional["_Attempt"]) -> Optional[AttemptState]:
    return None if attempt is None else attempt.state


def _under_in_walk(listing: Walk, file_id: str, root_id: str, folder_id: str) -> bool:
    """Whether the walk of ``folder_id`` reaches ``root_id`` going up from ``file_id``."""
    parents = {e.file_id: e.parent_id for _, e in listing.entries}
    current, seen = parents.get(file_id), {file_id}
    while current is not None and current not in seen:
        if current == root_id:
            return True
        if current == folder_id:
            return False
        seen.add(current)
        current = parents.get(current)
    return False


_KEEP = object()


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
        """The attempt, when it is one of this drive's account."""
        async with self._turn():
            attempt = await self._attempt(attempt_id)
        if attempt is not None and attempt.account_key != self.drive.account_key:
            logger.warning("[inbox] attempt %s is of another account; left alone", attempt_id)
            return None
        return attempt

    async def _torrent_url(self, torrent_id: Optional[int]) -> Optional[str]:
        if torrent_id is None:
            return None
        torrent = await self.session.get(Torrent, torrent_id, populate_existing=True)
        return None if torrent is None else torrent.url

    async def _note(self, attempt_id: int, state: AttemptState, problem: Optional[AttemptProblem],
                    note: Optional[InventoryNote], next_check_at=_KEEP) -> bool:
        """Write the attempt's problem and note while it is still ``state``."""
        async with self._turn():
            current = await self._attempt(attempt_id)
            if current is None or current.state is not state:
                return False
            due = current.next_check_at if next_check_at is _KEEP else next_check_at
            await self.repo.set_attempt_problem(attempt_id, problem, None if note is None else note.text(), due)
            return True

    async def _fail(self, attempt: _Attempt, problem: AttemptProblem, message: str, *,
                    drop_task: bool = False) -> Optional[_Attempt]:
        """Fail the attempt from the state it was read in. A task whose root
        was never read in the attempt's folder (``root_verified``), or one
        ``drop_task`` says is not its own, leaves the attempt with its root
        and stays in the note only: a later retry never forgets it."""
        async with self._turn():
            current = await self._attempt(attempt.id)
            if current is None:
                return None
            verified = not drop_task and InventoryNote.read(current.problem_detail).root_verified
            note = InventoryNote(message=message, root_verified=verified)
            values = {}
            if not verified and (current.pikpak_task_id or current.root_file_id):
                values = dict(pikpak_task_id=None, root_file_id=None)
                note.dropped_task, note.dropped_root = current.pikpak_task_id, current.root_file_id
                note.message = f"{message} (task {current.pikpak_task_id}, root {current.root_file_id}" + (
                    ")" if drop_task else ", never read in the attempt's folder)")
            await self.repo.advance_attempt(attempt.id, attempt.state, AttemptState.FAILED, problem=problem,
                                            problem_detail=note.text(), next_check_at=None, **values)
            return await self._attempt(attempt.id)

    async def _verified(self, attempt: _Attempt) -> _Attempt:
        """Note that the attempt's root was read in its folder."""
        note = InventoryNote.read(attempt.problem_detail)
        if note.root_verified:
            return attempt
        note.root_verified = True
        await self._note(attempt.id, attempt.state, attempt.problem, note)
        async with self._turn():
            return await self._attempt(attempt.id) or attempt

    async def _folder_place(self, folder_id: str) -> str:
        """Where the attempt's folder is: ``in_inbox`` when it and every
        folder above it read live and the chain is ``<inbox>/a``;
        ``place_unknown`` when a read said nothing; else gone or relocated."""
        found = await self.drive.stat(folder_id)
        if found.seen is Seen.NOT_VISIBLE:
            return PLACE_UNKNOWN
        if found.seen is not Seen.LIVE or found.entry is None or not found.entry.is_folder:
            return FOLDER_GONE
        parent = found.entry.parent_id
        for name in reversed([part for part in f"{self.inbox}/a".split("/") if part]):
            if parent in DRIVE_ROOT_IDS:
                return FOLDER_RELOCATED
            above = await self.drive.stat(parent)
            if above.seen is Seen.NOT_VISIBLE:
                return PLACE_UNKNOWN
            if above.seen is not Seen.LIVE or above.entry is None or not above.entry.is_folder:
                return FOLDER_RELOCATED
            if above.entry.name != name:
                return FOLDER_RELOCATED
            parent = above.entry.parent_id
        return IN_INBOX if parent in DRIVE_ROOT_IDS else FOLDER_RELOCATED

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
        call, ``next_check_at`` and the note ``sending`` are committed: from
        then on a task may exist, and only the drive's word that it made
        none lets this folder be sent into again."""
        now = self._now()
        began = InventoryNote(submit=SENDING, sent_at=now.isoformat())
        if not await self._note(attempt_id, AttemptState.SUBMITTING, None, began, now + RESUBMIT_COOLDOWN):
            return
        task, resent = await self._submit(attempt_id, url, info_hash, folder_id, may_forget=True)
        if task is not None:
            await self._record_task(attempt_id, url, info_hash, folder_id, task, may_retry=not resent)

    async def _submit(self, attempt_id: int, url: str, info_hash: str, folder_id: str, *,
                      may_forget: bool) -> tuple[Optional[TaskState], bool]:
        """The task the drive made, or None with the reason on the attempt;
        and whether it was sent a second time (after a duplicate)."""
        try:
            return await self.drive.submit(url, folder_id), False
        except SubmitRefused as e:
            refused = e
        except DriveError as e:
            logger.warning("[inbox] attempt %s: submit outcome unknown: %s", attempt_id, e)
            await self._mark_submit(attempt_id, UNCERTAIN, str(e))
            return None, False
        logger.warning("[inbox] attempt %s: submit refused (%s): %s", attempt_id, refused.reason, refused)
        if refused.reason == "duplicate" and may_forget and await self._forget_finished_tasks(attempt_id, info_hash):
            again, _ = await self._submit(attempt_id, url, info_hash, folder_id, may_forget=False)
            return again, True
        if refused.reason == "throttled":
            await self._mark_submit(attempt_id, NOT_SENT, str(refused), due=self._now() + RESUBMIT_COOLDOWN)
            return None, False
        async with self._turn():
            await self.repo.advance_attempt(
                attempt_id, AttemptState.SUBMITTING, AttemptState.FAILED, problem=AttemptProblem.TASK_ERROR,
                problem_detail=InventoryNote(submit=NOT_SENT,
                                             message=f"submit refused ({refused.reason}): {refused}").text(),
                next_check_at=None,
            )
        return None, False

    async def _mark_submit(self, attempt_id: int, outcome: str, message: str, *, due=_KEEP) -> None:
        async with self._turn():
            current = await self._attempt(attempt_id)
            if current is None or current.state is not AttemptState.SUBMITTING:
                return
            note = InventoryNote.read(current.problem_detail)
            note.submit, note.message = outcome, message
            await self.repo.set_attempt_problem(attempt_id, None, note.text(),
                                                current.next_check_at if due is _KEEP else due)

    async def _forget_finished_tasks(self, attempt_id: int, info_hash: str, only: Optional[str] = None) -> bool:
        """Forget the tasks finished attempts of this hash proved their own
        (``_proven_own``; task record only, never files); ``only``: just
        that one of them. True when the drive forgot at least one (or said
        it is gone); an empty read of the lagging task list is no proof."""
        async with self._turn():
            tasks = list(dict.fromkeys(
                row.pikpak_task_id
                for row in await self.repo.finished_attempts_of_hash(self.drive.account_key, info_hash,
                                                                     besides=attempt_id)
                if _proven_own(AttemptState(row.state), row.problem_detail)
            ))
        if only is not None:
            tasks = [t for t in tasks if t == only]
        forgot = False
        for task_id in tasks:
            try:
                await self.drive.forget_task(task_id)
                forgot = True
                logger.info("[inbox] attempt %s: forgot finished task %s of the same hash", attempt_id, task_id)
            except DriveError as e:
                logger.warning("[inbox] attempt %s: could not forget task %s: %s", attempt_id, task_id, e)
        return forgot

    async def _root_place(self, task: TaskState, folder_id: str) -> Optional[bool]:
        """Whether the task's root file reads as one of the attempt's
        folder: True when live in it, False when live outside it or in the
        recycle bin, None when that is not known (no root yet, not found)."""
        if not task.root_file_id:
            return None
        found = await self.drive.stat(task.root_file_id)
        if found.seen is Seen.TRASHED:
            return False
        if found.seen is not Seen.LIVE or found.entry is None:
            return None
        if found.entry.parent_id == folder_id:
            return True
        return await self.drive.is_under(task.root_file_id, folder_id)

    async def _record_task(self, attempt_id: int, url: str, info_hash: str, folder_id: str, task: TaskState,
                           *, may_retry: bool, in_folder: bool = False) -> None:
        """Record the task the drive answered. ``in_folder``: it was found
        among the folder's tasks (its root is in the folder). ``may_retry``
        false: this attempt already sent twice, so a finished task of the
        hash answered again fails it."""
        async with self._turn():
            owner = await self.repo.attempt_by_task(self.drive.account_key, task.task_id)
            owner_id = None if owner is None else owner.id
            reused = owner is not None and owner.info_hash == info_hash and (
                AttemptState(owner.state) in FINISHED_STATES and owner.problem != AttemptProblem.UNMATCHED_FILES)
        place: Optional[bool] = True if in_folder else None
        if owner_id is None and place is None:
            place = await self._root_place(task, folder_id)
        if owner_id is None and place is False:
            async with self._turn():
                await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.FAILED, problem=AttemptProblem.UNMATCHED_FILES,
                    problem_detail=InventoryNote(message=f"the drive answered task {task.task_id} whose root file "
                                                         f"{task.root_file_id} is outside the attempt's "
                                                         f"folder").text(),
                    next_check_at=None,
                )
            logger.warning("[inbox] attempt %s: drive answered task %s from outside its folder", attempt_id,
                           task.task_id)
            return
        if owner_id is None or owner_id == attempt_id:
            async with self._turn():
                moved = await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.DOWNLOADING,
                    pikpak_task_id=task.task_id, root_file_id=task.root_file_id,
                    problem=None, problem_detail=InventoryNote(root_verified=True).text() if place else None,
                    next_check_at=None,
                )
            if moved:
                logger.info("[inbox] attempt %s: task %s in folder %s", attempt_id, task.task_id, folder_id)
            return
        if not (reused and may_retry):
            async with self._turn():
                await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.FAILED,
                    problem=AttemptProblem.UNMATCHED_FILES,
                    problem_detail=InventoryNote(message=f"the drive answered task {task.task_id} of "
                                                         f"attempt {owner_id}").text(),
                    next_check_at=None,
                )
            logger.warning("[inbox] attempt %s: drive answered attempt %s's task %s", attempt_id,
                           owner_id, task.task_id)
            return
        if not await self._forget_finished_tasks(attempt_id, info_hash, only=task.task_id):
            await self._mark_submit(attempt_id, UNCERTAIN, f"the drive answered finished task {task.task_id} "
                                                           "and it could not be forgotten")
            return
        again, _ = await self._submit(attempt_id, url, info_hash, folder_id, may_forget=False)
        if again is not None:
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
        """Finish every attempt of this account a crash left ``submitting``."""
        async with self._turn():
            stuck = [_Attempt.of(row) for row in await self.repo.attempts_in(
                [AttemptState.SUBMITTING], account_key=self.drive.account_key)]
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
            place = await self._folder_place(current.inbox_folder_id)
            if place == PLACE_UNKNOWN:
                return
            if place != IN_INBOX:
                await self._fail(current, AttemptProblem.UNMATCHED_FILES,
                                 f"{place}: folder {current.inbox_folder_id} is no longer in {self.inbox}/a")
                logger.warning("[inbox] attempt %s: %s; never sent into", current.id, place)
                return
            note = InventoryNote.read(current.problem_detail)
            if current.next_check_at is None or note.submit == NOT_SENT:
                await self._recover_unsent(current, url, note)
            else:
                await self._recover_sent(current, url, note)

    async def _recover_unsent(self, attempt: _Attempt, url: Optional[str], note: InventoryNote) -> None:
        """No task of this attempt exists: it never began a send, or the
        drive said it made none. Anything in the folder is someone else's."""
        folder_id = attempt.inbox_folder_id
        why = "before any submit" if attempt.next_check_at is None else "after the drive made none"
        tasks = await self.drive.tasks_in(folder_id)
        if tasks:
            note.message = "tasks " + ", ".join(t.task_id for t in tasks) + f" in the folder {why}"
            await self._note(attempt.id, AttemptState.SUBMITTING, AttemptProblem.UNMATCHED_FILES, note)
            logger.warning("[inbox] attempt %s: a task it never sent is in its folder; left to the owner",
                           attempt.id)
            return
        listing = await self.drive.walk(folder_id)
        if not listing.exhaustive:
            return
        if listing.entries:
            note.foreign = [path for path, _ in listing.entries]
            note.message = f"files in the folder {why}"
            await self._note(attempt.id, AttemptState.SUBMITTING, AttemptProblem.UNMATCHED_FILES, note)
            return
        if attempt.next_check_at is not None and self._now() < attempt.next_check_at:
            return
        if url:
            await self._send(attempt.id, url, attempt.info_hash, folder_id)

    async def _recover_sent(self, attempt: _Attempt, url: Optional[str], note: InventoryNote) -> None:
        """A send began and its outcome is unknown: a task may exist, so this
        folder is never sent into again."""
        folder_id = attempt.inbox_folder_id
        tasks = await self.drive.tasks_in(folder_id)
        if len(tasks) == 1:
            await self._record_task(attempt.id, url or "", attempt.info_hash, folder_id, tasks[0], may_retry=False,
                                    in_folder=True)
            return
        if len(tasks) > 1:
            await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                             "tasks " + ", ".join(t.task_id for t in tasks) + " in one folder")
            logger.warning("[inbox] attempt %s: %d tasks in its folder; left to the owner", attempt.id, len(tasks))
            return
        listing = await self.drive.walk(folder_id)
        if not listing.exhaustive:
            return
        sent = _moment(note.sent_at) or (attempt.next_check_at - RESUBMIT_COOLDOWN)
        if self._now() - sent < SUBMIT_PATIENCE:
            return
        if listing.entries:
            await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                             f"files in the folder and no task {SUBMIT_PATIENCE} after the send: "
                             + ", ".join(path for path, _ in listing.entries))
            return
        await self._fail(attempt, AttemptProblem.TASK_ERROR,
                         f"submit_outcome_unknown: no task in the folder {SUBMIT_PATIENCE} after the send "
                         f"({note.message or 'interrupted'}); start a new attempt")
        logger.warning("[inbox] attempt %s: submit outcome still unknown; failed, never sent again", attempt.id)

    # Download and inventory

    async def run_once(self) -> None:
        """One pass: recover, then advance every live attempt of this account that is due."""
        await self.recover_submitting()
        async with self._turn():
            live = [row.id for row in await self.repo.attempts_in(
                [AttemptState.DOWNLOADING, AttemptState.INVENTORYING], account_key=self.drive.account_key)]
        for attempt_id in live:
            try:
                await self.advance(attempt_id)
            except DriveError as e:
                logger.warning("[inbox] attempt %s waits: %s", attempt_id, e)

    async def advance(self, attempt_id: int, *, force: bool = False) -> Optional[AttemptState]:
        """Move a ``downloading`` or ``inventorying`` attempt on as far as
        the cloud shows; its state after. ``force``: ignore the backoff.
        None for an attempt of another account."""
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

    async def _check_download(self, attempt: _Attempt) -> Optional[_Attempt]:
        """Whether the download is done, the root file first (the task list
        lags). A folder that left ``<inbox>/a`` fails the attempt; a root
        read outside the folder too, before the task's phase: the task is
        not this attempt's."""
        folder_id = attempt.inbox_folder_id
        if folder_id is None:
            return attempt
        place = await self._folder_place(folder_id)
        if place == PLACE_UNKNOWN:
            return attempt
        if place != IN_INBOX:
            logger.warning("[inbox] attempt %s: %s while downloading", attempt.id, place)
            return await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                                    f"{place}: folder {folder_id} is no longer in {self.inbox}/a; nothing recorded")
        task = await self.drive.task(attempt.pikpak_task_id) if attempt.pikpak_task_id else None
        root = attempt.root_file_id or (task.root_file_id if task is not None else None)
        found, under = None, None
        if root is not None:
            if attempt.root_file_id is None:
                async with self._turn():
                    await self.repo.set_attempt_root(attempt.id, root)
            found = await self.drive.stat(root)
            if found.seen is Seen.LIVE and found.entry is not None:
                under = True if found.entry.parent_id == folder_id else await self.drive.is_under(root, folder_id)
                if under is False:
                    return await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                                            f"the task's root file {root} is outside the attempt's folder",
                                            drop_task=True)
                if under is True:
                    attempt = await self._verified(attempt)
        if task is not None and task.phase == "error":
            logger.info("[inbox] attempt %s: task %s failed: %s", attempt.id, task.task_id, task.error_detail)
            return await self._fail(attempt, AttemptProblem.TASK_ERROR, task.error_detail or "the task failed")
        if root is None:
            await self._note_rootless(attempt, folder_id)
            return attempt
        finished = task is not None and task.phase == "complete"
        if finished and found.seen is Seen.TRASHED:
            return await self._fail(attempt, AttemptProblem.NO_FILES,
                                    f"completed_task_root_trashed: root file {root} is in the recycle bin")
        if finished and found.seen is Seen.CONFIRMED_GONE:
            return await self._root_gone(attempt, root, folder_id)
        if under is not True:
            return attempt
        entry = found.entry
        ready = finished or (not entry.is_folder and entry.complete)
        if not ready and entry.is_folder:
            ready = await self._folder_ready(attempt, entry)
        if not ready:
            return attempt
        async with self._turn():
            await self.repo.advance_attempt(attempt.id, AttemptState.DOWNLOADING, AttemptState.INVENTORYING,
                                            problem=None, problem_detail=InventoryNote(root_verified=True).text(),
                                            next_check_at=None)
            return await self._attempt(attempt.id)

    async def _note_rootless(self, attempt: _Attempt, folder_id: str) -> None:
        """A task that names no root file yet, with files already in the folder: said in the note."""
        listing = await self.drive.children(folder_id)
        if not listing.entries:
            return
        note = InventoryNote.read(attempt.problem_detail)
        message = "files in the folder and the task names no root file yet: " + ", ".join(
            path for path, _ in listing.entries)
        if note.message != message:
            note.message = message
            await self._note(attempt.id, AttemptState.DOWNLOADING, attempt.problem, note)

    async def _root_gone(self, attempt: _Attempt, root: str, folder_id: str) -> Optional[_Attempt]:
        """A finished task whose root file reads gone: a moment after the
        finish it may still be 404, so it fails only once it has read gone
        for ``ROOT_GONE_GRACE`` and a full listing of the folder lacks it."""
        note = InventoryNote.read(attempt.problem_detail)
        now = self._now()
        since = _moment(note.missing_root_since)
        if since is None:
            note.missing_root_since = now.isoformat()
            note.message = f"the finished task's root file {root} reads gone"
            await self._note(attempt.id, attempt.state, attempt.problem, note)
            return attempt
        if now - since < ROOT_GONE_GRACE:
            return attempt
        listing = await self.drive.children(folder_id)
        if not listing.exhaustive or any(e.file_id == root for _, e in listing.entries):
            return attempt
        return await self._fail(attempt, AttemptProblem.NO_FILES,
                                f"completed_task_root_gone: root file {root} has read gone since {since.isoformat()}")

    async def _folder_ready(self, attempt: _Attempt, root: CloudEntry) -> bool:
        """A folder download the task list still calls running: done when a
        full listing of the root folder shows every required manifest
        entry, complete."""
        async with self._turn():
            known = await self.repo.manifest(attempt.info_hash)
        if known is None:
            return False
        listing = await self.drive.walk(root.file_id)
        files = listing.files()
        if not listing.exhaustive or not files or any(not e.complete for _, e in files):
            return False
        match = match_manifest(known[1], [SeenFile(f"{root.name}/{path}", e.size, e.file_id) for path, e in files])
        return not match.missing_required

    async def _root(self, attempt: _Attempt, listing: Walk) -> _Root:
        """The task's root in this walk of the folder, and the files under it."""
        folder_id, root_id = attempt.inbox_folder_id, attempt.root_file_id
        if root_id is None:
            return _Root(None, None, frozenset())
        entry = next((e for _, e in listing.entries if e.file_id == root_id), None)
        listed = entry is not None
        seen = Seen.LIVE
        if entry is None:
            found = await self.drive.stat(root_id)
            seen = found.seen
            if found.seen is Seen.NOT_VISIBLE:
                return _Root(None, None, frozenset(), seen)
            if found.seen is not Seen.LIVE or found.entry is None:
                return _Root(False, None, frozenset(), seen)
            entry = found.entry
        ok = True if entry.parent_id == folder_id else await self.drive.is_under(root_id, folder_id)
        if ok is not True or not listed:
            return _Root(ok, entry, frozenset(), seen)
        if not entry.is_folder:
            return _Root(True, entry, frozenset({root_id}), seen)
        return _Root(True, entry, frozenset(
            e.file_id for _, e in listing.files() if _under_in_walk(listing, e.file_id, root_id, folder_id)), seen)

    async def _in_root(self, root: _Root, entry: CloudEntry, folder_id: str) -> Optional[bool]:
        """Whether a file read by ``stat`` is under the task's root now."""
        if root.ok is not True or root.entry is None:
            return root.ok
        if not root.entry.is_folder:
            return entry.file_id == root.entry.file_id and entry.parent_id == folder_id
        if entry.parent_id == root.entry.file_id:
            return True
        return await self.drive.is_under(entry.file_id, root.entry.file_id)

    async def _strong_mime(self, entry: CloudEntry) -> Optional[str]:
        """The entry's MIME type; for an extensionless file whose listing
        gave a weak one, what ``stat`` gives instead when it is stronger."""
        if known_extension(entry.name) or not weak_mime(entry.mime_type):
            return entry.mime_type
        found = await self.drive.stat(entry.file_id)
        if found.seen is Seen.LIVE and found.entry is not None and not weak_mime(found.entry.mime_type):
            return found.entry.mime_type
        return entry.mime_type

    async def _task_phase(self, attempt: _Attempt) -> tuple[str, Optional[TaskState]]:
        """The attempt's task as one read of the task list shows it."""
        if not attempt.pikpak_task_id:
            return TASK_UNAVAILABLE, None
        try:
            task = await self.drive.task(attempt.pikpak_task_id)
        except DriveError as e:
            logger.info("[inbox] attempt %s: task list unreadable: %s", attempt.id, e)
            return TASK_UNAVAILABLE, None
        if task is None:
            return TASK_UNAVAILABLE, None
        if task.phase == "complete":
            return TASK_COMPLETE, task
        if task.phase == "error":
            return TASK_ERROR, task
        return TASK_RUNNING, task

    async def _inventory(self, attempt: _Attempt) -> Optional[AttemptState]:
        """Inventory the folder, after the checks that end the attempt: its
        folder left ``<inbox>/a`` (``unmatched_files``), its task failed
        (``task_error``), or its finished task's root was trashed, moved
        out of the folder, or read gone ``ROOT_GONE_GRACE`` long (as while
        downloading). The task is read before the walk, so a ``complete``
        read means every file it wrote is in the walk."""
        folder_id = attempt.inbox_folder_id
        place = await self._folder_place(folder_id)
        if place == PLACE_UNKNOWN:
            return attempt.state
        if place != IN_INBOX:
            logger.warning("[inbox] attempt %s: %s while inventorying", attempt.id, place)
            return _state(await self._fail(
                attempt, AttemptProblem.UNMATCHED_FILES,
                f"{place}: folder {folder_id} is no longer in {self.inbox}/a; nothing recorded"))
        phase, task = await self._task_phase(attempt)
        if phase == TASK_ERROR:
            logger.info("[inbox] attempt %s: task %s failed while inventorying", attempt.id, task.task_id)
            return _state(await self._fail(attempt, AttemptProblem.TASK_ERROR, task.error_detail or "the task failed"))
        manifest = _owner_manifest(InventoryNote.read(attempt.problem_detail), attempt.info_hash)
        if manifest is None:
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
        root = await self._root(attempt, listing)
        if phase == TASK_COMPLETE and root.seen is Seen.TRASHED:
            return _state(await self._fail(
                attempt, AttemptProblem.NO_FILES,
                f"completed_task_root_trashed: root file {attempt.root_file_id} is in the recycle bin"))
        if phase == TASK_COMPLETE and root.seen is Seen.LIVE and root.ok is False:
            return _state(await self._fail(
                attempt, AttemptProblem.UNMATCHED_FILES,
                f"completed_task_root_relocated: root file {attempt.root_file_id} left the attempt's folder"))
        if phase == TASK_COMPLETE and root.seen is Seen.CONFIRMED_GONE:
            after = await self._root_gone(attempt, attempt.root_file_id, folder_id)
            if after is None or after.state is not AttemptState.INVENTORYING:
                return _state(after)
        in_root = [(path, e) for path, e in listing.files() if e.file_id in root.scope]
        foreign = sorted(path for path, e in listing.files() if e.file_id not in root.scope)
        complete = [(path, e) for path, e in in_root if e.complete]
        downloading = sorted(path for path, e in in_root if not e.complete)
        async with self._turn():
            ledgered = [
                _Ledgered(f.id, f.file_id, f.manifest_index, FileKind(f.kind), Placement(f.placement),
                          f.source_rel_path, f.mime_type)
                for f in await self.repo.files_of_attempt(attempt.id)
            ]
            others = {
                e.file_id for _, e in in_root
                if (row := await self.repo.file_by_cloud_id(self.drive.account_key, e.file_id)) is not None
                and row.attempt_id != attempt.id
            }
        mine = {f.file_id for f in ledgered}
        listed = {e.file_id: e for _, e in in_root if e.complete}
        live: dict[int, CloudEntry] = {}
        unseen: list[_Ledgered] = []
        lost: list[tuple[_Ledgered, Seen, Optional[CloudEntry]]] = []
        for f in ledgered:
            if f.file_id in listed:
                live[f.id] = listed[f.file_id]
                continue
            found = await self.drive.stat(f.file_id)
            if found.seen is Seen.NOT_VISIBLE:
                unseen.append(f)
                continue
            if found.seen is not Seen.LIVE:
                lost.append((f, found.seen, found.entry))
                continue
            inside = await self._in_root(root, found.entry, folder_id) if found.entry.complete else None
            if inside is True:
                live[f.id] = found.entry
            elif inside is None:
                unseen.append(f)
            else:
                lost.append((f, Seen.LIVE, found.entry))
        settled: dict[int, tuple[str, FileKind]] = {}
        for f in ledgered:
            entry = live.get(f.id)
            if entry is None or f.kind not in (FileKind.UNKNOWN, FileKind.OTHER) or not weak_mime(f.mime_type):
                continue
            mime = await self._strong_mime(entry)
            kind = file_kind(entry.name, mime)
            if mime and not weak_mime(mime) and kind in CLASSIFYING_KINDS:
                settled[f.id] = (mime, kind)
        to_record: list[tuple[str, CloudEntry, ManifestFile, Optional[str]]] = []
        if manifest is not None:
            match = match_manifest(manifest, [SeenFile(p, e.size, e.file_id) for p, e in complete
                                              if e.file_id not in others])
            named = dict(match.matched)
            for path, entry in complete:
                if entry.file_id in mine:
                    continue
                if entry.file_id in others or path not in named:
                    foreign.append(path)
                    continue
                if root.is_folder and entry.parent_id != attempt.root_file_id and (
                        await self.drive.is_under(entry.file_id, attempt.root_file_id) is not True):
                    foreign.append(path)
                    continue
                to_record.append((path, entry, named[path], await self._strong_mime(entry)))
        async with self._turn():
            current = await self._attempt(attempt.id)
            if current is None or current.state is not AttemptState.INVENTORYING:
                return None if current is None else current.state
            recorded: list[tuple[int, str, FileKind, Optional[str]]] = []
            for path, entry, wanted, mime in to_record:
                kind = file_kind(entry.name, mime)
                row = await self.repo.record_file(
                    account_key=self.drive.account_key, file_id=entry.file_id, origin=CloudOrigin.ATTEMPT,
                    kind=kind, placement=Placement.INBOX, attempt_id=attempt.id, manifest_index=wanted.index,
                    source_rel_path=path, size=entry.size, mime_type=mime, parent_id=entry.parent_id,
                    name=entry.name,
                )
                if row is None:
                    foreign.append(path)
                else:
                    recorded.append((wanted.index, entry.name, kind, mime))
            kinds = {f.id: f.kind for f in ledgered}
            mimes = {f.id: f.mime_type for f in ledgered}
            for ref, (mime, kind) in settled.items():
                if await self.repo.settle_file_kind(ref, mime_type=mime, kind=kind):
                    kinds[ref], mimes[ref] = kind, mime
            for f in ledgered:
                if f.id in live:
                    await self.repo.record_seen(f.id, Seen.LIVE, parent_id=live[f.id].parent_id,
                                                name=live[f.id].name)
            for f in unseen:
                await self.repo.record_seen(f.id, Seen.NOT_VISIBLE)
            for f, seen, entry in lost:
                await self.repo.record_seen(f.id, seen, parent_id=None if entry is None else entry.parent_id,
                                            name=None if entry is None else entry.name)
            files = [(live[f.id].name, kinds[f.id]) for f in ledgered if f.id in live]
            files += [(name, kind) for _, name, kind, _ in recorded]
            covered = {f.manifest_index for f in ledgered if f.id in live and f.manifest_index is not None}
            covered |= {index for index, _, _, _ in recorded}
            media = {f.manifest_index: (live[f.id].name, kinds[f.id], mimes[f.id])
                     for f in ledgered if f.id in live and f.manifest_index is not None}
            media.update({index: (name, kind, mime) for index, name, kind, mime in recorded})
            note = InventoryNote.read(current.problem_detail)
            note.foreign = sorted(set(foreign))
            note.downloading = downloading
            note.lost = [f"{f.source_rel_path} ({f.file_id}: {'moved' if seen is Seen.LIVE else seen.value})"
                         for f, seen, _ in lost]
            note.message = ""
            if root.ok is True:
                note.root_verified, note.missing_root_since = True, None
            exhaustive = listing.exhaustive and root.ok is True and not unseen
            return await self._settle(current, manifest, exhaustive, complete, covered, files, note, phase, task,
                                      bool(others), lost_indexes={f.manifest_index for f, _, _ in lost}, media=media)

    async def _settle(self, attempt: _Attempt, manifest: Optional[Manifest], exhaustive: bool,
                      complete: list[tuple[str, CloudEntry]], covered: set[int], files: list[tuple[str, FileKind]],
                      note: InventoryNote, phase: str, task: Optional[TaskState], held_by_others: bool, *,
                      lost_indexes: set[Optional[int]],
                      media: dict[int, tuple[str, FileKind, Optional[str]]]) -> AttemptState:
        """Decide, inside the queue turn, what the inventory found. Only a
        task read ``complete`` lets optional entries (subtitles) stay
        missing; while it runs or cannot be read, every entry and the
        task's size must be here. A required file whose kind is not known
        yet (``_unsure_media``) keeps the attempt waiting too."""
        now = self._now()
        if manifest is None:
            fingerprint = _fingerprint(complete, exhaustive and not note.downloading)
            total = sum(e.size or 0 for _, e in complete)
            note.confirmable = bool(
                fingerprint is not None and fingerprint == note.fingerprint and complete and not held_by_others
                and task is not None and task.file_size == total
            )
            note.fingerprint = fingerprint
            note.missing = []
            return await self._wait(attempt, AttemptProblem.MANIFEST_MISSING, note, now)
        missing = [m for m in manifest.files if m.kind in REQUIRED_KINDS and m.index not in covered]
        note.missing = [m.rel_path for m in missing]
        if missing or note.downloading or not exhaustive:
            if any(m.index in lost_indexes for m in missing):
                return await self._wait(attempt, AttemptProblem.INCOMPLETE_LISTING, note, now)
            if missing and exhaustive and note.foreign and not note.downloading:
                return await self._wait(attempt, AttemptProblem.UNMATCHED_FILES, note, now)
            return await self._wait(attempt, AttemptProblem.WAITING_LISTING, note, now,
                                    escalate_to=AttemptProblem.INCOMPLETE_LISTING)
        unsure = [m.rel_path for m in manifest.files
                  if m.kind in REQUIRED_KINDS and m.index in media and _unsure_media(*media[m.index])]
        if unsure:
            note.message = "no video or subtitle type yet for: " + ", ".join(unsure)
            return await self._wait(attempt, AttemptProblem.WAITING_LISTING, note, now,
                                    escalate_to=AttemptProblem.NO_EXTENSION)
        if phase != TASK_COMPLETE:
            optional = [m.rel_path for m in manifest.files if m.index not in covered]
            size = sum(e.size or 0 for _, e in complete)
            expected = None if task is None else task.file_size
            if optional or (expected is not None and size < expected):
                note.missing = optional
                if phase == TASK_RUNNING:
                    note.message = "the task still runs: waiting for every file it promises"
                    return await self._wait(attempt, AttemptProblem.WAITING_LISTING, note, now)
                note.message = "the task list does not show the task: waiting for every file the manifest names"
                return await self._wait(attempt, AttemptProblem.WAITING_LISTING, note, now,
                                        escalate_to=AttemptProblem.INCOMPLETE_LISTING)
        if not any(kind is FileKind.VIDEO for _, kind in files):
            problem = _no_video_problem(files)
            return await self._wait(attempt, problem, note, now)
        kept = InventoryNote(foreign=note.foreign, confirmed=note.confirmed)
        detail = kept.text() if note.foreign or note.confirmed else None
        await self.repo.advance_attempt(attempt.id, AttemptState.INVENTORYING, AttemptState.COMPLETE,
                                        problem=None, problem_detail=detail, next_check_at=None)
        logger.info("[inbox] attempt %s: complete, %d files", attempt.id, len(files))
        return AttemptState.COMPLETE

    async def _wait(self, attempt: _Attempt, problem: AttemptProblem, note: InventoryNote, now: datetime, *,
                    escalate_to: Optional[AttemptProblem] = None) -> AttemptState:
        """Keep the attempt waiting with ``problem`` and back off; after
        ``LISTING_PATIENCE`` of it, with ``escalate_to`` instead."""
        if attempt.problem is not problem and (escalate_to is None or attempt.problem is not escalate_to):
            note.since, note.tries = None, 0
        since = note.since_at() or now
        note.since = since.isoformat()
        note.tries += 1
        delay = INVENTORY_BACKOFF[min(note.tries, len(INVENTORY_BACKOFF)) - 1]
        if escalate_to is not None and now - since >= LISTING_PATIENCE:
            problem = escalate_to
        await self.repo.set_attempt_problem(attempt.id, problem, note.text(), now + delay)
        logger.info("[inbox] attempt %s: %s (try %d, next in %s)", attempt.id, problem.value, note.tries, delay)
        return AttemptState.INVENTORYING

    # The owner

    async def confirm_seen_files(self, attempt_id: int) -> bool:
        """The owner's "these are all the files" for an attempt with no
        manifest: when its folder is still in ``<inbox>/a``, a full listing
        of the task's root shows exactly what the inventory offered
        (``confirmable``), every file complete, under the root and of no
        other attempt, and the task's size is still theirs, they become
        this attempt's own manifest (the note's ``confirmed``; never the
        hash's, so another attempt of the hash still fetches its
        ``.torrent``) and the inventory runs. False, with nothing written,
        otherwise: also when the hash got a manifest meanwhile."""
        attempt = await self._read(attempt_id)
        if attempt is None or attempt.state is not AttemptState.INVENTORYING:
            return False
        note = InventoryNote.read(attempt.problem_detail)
        if attempt.problem is not AttemptProblem.MANIFEST_MISSING or not note.confirmable:
            return False
        folder_id = attempt.inbox_folder_id
        place = await self._folder_place(folder_id)
        if place != IN_INBOX:
            logger.warning("[inbox] attempt %s: not confirmed: %s", attempt_id, place)
            return False
        listing = await self.drive.walk(folder_id)
        root = await self._root(attempt, listing)
        files = [(path, e) for path, e in listing.files() if e.file_id in root.scope]
        paths = [path for path, _ in files]
        if (root.ok is not True or not files or len(set(paths)) != len(paths) or any(not e.complete for _, e in files)
                or _fingerprint(files, listing.exhaustive) != note.fingerprint):
            return False
        for _, entry in files:
            if await self._in_root(root, entry, folder_id) is not True:
                return False
        task = await self.drive.task(attempt.pikpak_task_id) if attempt.pikpak_task_id else None
        if task is None or task.file_size != sum(e.size or 0 for _, e in files):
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
            if (current is None or current.state is not AttemptState.INVENTORYING
                    or current.problem_detail != attempt.problem_detail):
                return False
            for _, entry in files:
                row = await self.repo.file_by_cloud_id(self.drive.account_key, entry.file_id)
                if row is not None and row.attempt_id != attempt_id:
                    return False
            if await self.repo.manifest(attempt.info_hash) is not None:
                return False
            note.confirmed = _manifest_text(manifest)
            await self.repo.set_attempt_problem(attempt_id, current.problem, note.text(), current.next_check_at)
        await self.advance(attempt_id, force=True)
        return True

    async def check_empty_inbox_folder(self, attempt_id: int, *,
                                       first_empty_at: Optional[datetime] = None) -> EmptyInboxCheck:
        """Whether the attempt's folder may be cleaned: the attempt is
        finished, its folder is still in ``<inbox>/a``, every file of it
        left the inbox (its placement, and a fresh ``stat`` shows it
        elsewhere), and this full listing of the folder is empty at least
        ``EMPTY_FOLDER_GAP`` after the one at ``first_empty_at``. Reads
        only: it never trashes or deletes."""
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            files = [] if attempt is None else [
                _Ledgered(f.id, f.file_id, f.manifest_index, FileKind(f.kind), Placement(f.placement),
                          f.source_rel_path)
                for f in await self.repo.files_of_attempt(attempt_id)
            ]
        if attempt is not None and attempt.account_key != self.drive.account_key:
            return EmptyInboxCheck(False, None, "other_account")
        if attempt is None or attempt.inbox_folder_id is None:
            return EmptyInboxCheck(False, None, "no_folder")
        if attempt.state not in FINISHED_STATES:
            return EmptyInboxCheck(False, None, "attempt_not_finished")
        folder_id = attempt.inbox_folder_id
        place = await self._folder_place(folder_id)
        if place != IN_INBOX:
            return EmptyInboxCheck(False, None, place)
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
