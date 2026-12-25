"""The download inbox: send a torrent into its own folder, find its task
again after a crash, and put what arrived in the file ledger.

Every attempt downloads into ``<inbox>/a/<attempt id>`` (``inbox_paths``:
beside the library, never in it). Nothing here moves a file: the files stay
in the inbox, ``placement='inbox'``, until a ledger op (U4) places them.
The ledger tick (``ledger_runtime.ledger_tick``) runs ``run_once`` and
``clean_inbox_folders``. Every entry point works on attempts of its drive's
account only.

An attempt that turns ``complete`` marks its torrent row downloaded in the
same turn (``TorrentRepository.mark_downloaded_by_attempt``, a row still
waiting only): a crash between a refresh's submit and its own record never
sends the torrent again, and a re-download the owner asks for later starts
a new attempt.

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
  the attempt's own only once its root is read live in the folder or
  ``tasks_in`` finds it there (``root_verified``). The task list is never
  proof of whose a task is: it lags 1–2 minutes and names no folder, so a
  task missing from it may be My Pack's or the owner's. An attempt that
  fails with a task it never proved its own lets go of the task and root
  (``dropped_task``, ``dropped_root``: kept in the note for the owner to
  compare, nothing more);
* ``SubmitRefused('duplicate')``: forget the tasks of finished attempts of
  the hash that still hold a task they proved their own (``_forgettable``,
  whatever their problem; ``delete_files`` is always false) and, when the
  drive forgot one, send once more. One send calls ``drive.submit`` at
  most twice: the resend refused again (``throttled`` too:
  ``throttled_after_retry``), or answered with a finished attempt's task,
  fails the attempt. A duplicate with no such task to forget fails the
  attempt with ``DUPLICATE_HINT``: the owner removes the failed or
  duplicate offline task in PikPak, then submits again;
* ``SubmitRefused('throttled')`` of a first call: no task was made
  (``submit=not_sent``); recovery begins a new send after
  ``RESUBMIT_COOLDOWN``, from the same attempt into the same folder, only
  if the owner still wants the torrent then (below);
* ``SubmitRefused('rejected')``: the attempt fails ``task_error``
  (``submit=not_sent``) and, for a send that asked the owner, its row waits
  for the downloader again (``requeue_unsent``);
* any other ``DriveError``: the outcome is unknown (``submit=uncertain``).
  Nothing is forgotten and nothing is sent again into that folder.

The one rule for forgetting: ``drive.forget_task`` (always
``delete_files=false``) is called only for a task proven this system's own
(``_proven_own``: the attempt is ``complete`` or its note says
``root_verified``). A task whose owner is not proven, or one a send of
unknown outcome may have made, is never forgotten, by itself or by the
owner through this service: the owner removes it in PikPak.

``recover_submitting`` finishes an attempt a crash or an unknown outcome
left ``submitting`` (a crash, a folder or listing the drive could not make
or read, a throttled send). Every send it begins is one known not to have
gone out: it asks the owner in the queue turn that begins it, as the
dispatch does (``_owner_wants``: the card that owns the row now is enabled
and not waiting for review, the row is not excluded, has a link and passes
the filter). A torrent the owner no longer wants fails the attempt
``withdrawn_before_send`` and nothing is sent; a refusal of any kind that
fails the attempt puts its row back to wait (``requeue_unsent``), so the
Torrents list shows the refusal and the next refresh, or Download, sends it
in a new attempt. A send whose outcome is unknown is never authorized
again: it is only read and reconciled, whatever the owner changed since.
No folder recorded: no task was sent, so it makes the
folder and sends. A folder recorded: it must still be a live folder at
``<inbox>/a`` (else the attempt fails ``unmatched_files``). With no send
begun (``next_check_at`` unset) or the drive's word that it made no task,
a task or file in the folder is the owner's (``unmatched_files``) and an
empty folder listed in full is sent into, after the cooldown (a throttled
send keeps its cooldown, attempt and folder). With a send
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
and, unless the root was read in the folder before, the task ID leaves the
attempt: PikPak handed back a task that is not this one. A task in
``error`` fails it, but while its root was never read in the folder and
now reads ``not_visible`` (or its place is not known) it waits for a clear
read. The inventory reads the task first (``complete``, ``error``,
``running`` or ``unavailable``) and ends the same ways: ``error``, and once
complete a root trashed, gone or moved out; and once complete with the
root live, a recorded required file trashed or moved out of the root, or
gone ``ROOT_GONE_GRACE`` long (that same file, ``missing_files_since`` by
cloud file ID; only a full walk starts that clock) and absent from a full
walk; a file named so that a fresh read, or the failure's own read of the
files, shows live or not visible takes the failure back. A failure reads
the attempt's recorded files again: one trashed or no longer in its folder
in ``<inbox>/a`` leaves the inbox (``placement='gone'``, with what the read
showed in ``seen``); one read gone leaves only when its folder or the
task's root was read trashed or gone, or it is the file whose grace ran
out (else ``not_visible``: one 404 says nothing).

A ``downloading`` attempt whose task the task list leaves out while its
root is not live in the folder, or is live there but not ready for
inventory (a partial file, a folder short of its manifest), starts a clock
(``task_unseen_since``); a listed task or a root ready in the folder stops
it (the ready root goes to inventory). ``TASK_GONE_PATIENCE``
(30 minutes, far beyond the list's 1–2 minute lag) later, with the root
not live and a full walk of the folder holding no file, the owner removed
the task and nothing landed: the attempt fails ``task_gone`` (the task,
never proven its own, dropped, never forgotten), so the torrent can be
downloaded again. With anything in the folder (a partial root too), or a
walk that is not full, it stays ``downloading`` with the problem
``task_gone`` and Needs you offers Abandon (the files stay where they are).

The inventory (``inventorying``) walks the folder and records, by file id,
each complete file under the task's root (the root file itself, or the
root folder's subtree) whose path a hash-checked manifest names
(``match_manifest``), with its path, size and MIME type and the kind they
give (an extensionless ``video/x-matroska`` file is a video: 令和 EP11/12;
a weak type, ``weak_mime``: missing, malformed or
``application/octet-stream`` with any parameters, is read again by
``stat``, and a recorded file's weak type is replaced once a later read
gives one that is not weak: video, subtitle or another, ``text/plain`` an
attachment). A file under an entry the manifest names as a video is
recorded ``unknown`` until the cloud says ``video/*`` and is only ever
settled as a video, so the attempt waits for it. A file
recorded before keeps its path and kind; it counts only when this run saw
it under the root, in the walk or by ``stat``: one gone, trashed or moved
out keeps the attempt waiting (``incomplete_listing``) while the task runs
(a complete task's ends it, as above), one not visible too
(``waiting_listing``). Any
other file is foreign and never recorded. The attempt is ``complete`` only
when the walk is exhaustive, nothing under the root is still downloading,
every required entry (``video``, ``unknown``) has a file whose kind is
known (``_unsure_media`` waits, ``no_extension`` after 30 minutes) and one
of them is a video. Only a task read ``complete`` lets an optional entry
stay missing: while it runs or cannot be read, also every optional entry
and the task's size (when known). Otherwise it waits with a problem and
a next check (1, 5, then every 15 minutes); ``waiting_listing`` becomes
``incomplete_listing`` after 30 minutes (for a task the list leaves out,
30 minutes after it first did: ``task_unseen_since``). With no manifest it
never completes by itself: after two identical exhaustive walks of the root
whose size is the task's and whose files no other attempt holds, the owner
may confirm them (``confirm_seen_files``): the attempt's own manifest,
in its note, never the hash's; a file with no known extension and a weak
type is an ``unknown`` (required) entry of it. The note keeps it when the
attempt fails, and ``manifest_for_attempt`` reads it before the hash's.
A ``confirmed`` that is present but malformed is never read as absent:
both read ``owner_manifest``, which gives no manifest then, never the
hash's.

PikPak names the one output file of a torrent it has no cached copy of
by the info-hash, with no extension (``offline_link`` sends no ``dn=``;
attempts 1014 and 1015, 2026-12). No path names that file, so
``match_manifest`` leaves it out. ``_sole_root`` pairs it all the same, and
only it: a manifest of exactly one file, a video entry, the task's root a
live file (not a folder) in the attempt's folder and the only complete file
under it, recorded by no attempt, named the attempt's info-hash (any case,
no extension), of the entry's size (above 0) and of a ``video/*`` MIME type
(another name, a ``.torrent`` or ``.mp4`` name, another size or a type that
is not ``video/*`` never pairs). Its row keeps the entry's path
(``source_rel_path``: the tidy reads the episode and the extension there)
and the name the cloud shows (``seen_name``).

``unmatched_files`` (a full walk, nothing downloading, a required entry
missing and a file no entry names) waits 1, 5, then 15 minutes; once the
problem has stood ``UNMATCHED_PATIENCE`` with the task read ``complete``
(``unmatched_complete_since``, written at the first such wait, never the
problem's ``since``) nothing will change by itself, so the inventory stops
checking (``next_check_at`` NULL, which ``advance`` skips for this problem)
until the owner's "check again" (``reinventory``), which counts the hour
again.

``clean_inbox_folders`` (the tick, at most ``CLEANUP_PER_TICK`` folders a
pass) trashes the folder of a finished attempt only when
``check_empty_inbox_folder`` found it safe: two full empty listings
``EMPTY_FOLDER_GAP`` apart (empty: an exhaustive ``walk`` of the whole
folder tree finds no file at any depth; empty subfolders, such as the
torrent folder a multi-file download leaves once its videos are placed, do
not keep it), the folder still in ``<inbox>/a``, no file of
the attempt ``inbox`` or held by an op and every one read elsewhere, and
for a failed or abandoned attempt its task read ``complete`` or ``error``
(a task the list does not show waits). One with no task is cleaned only
when its note proves nothing was sent (``not_sent``, or a message of a
failure before the send); any other, an empty ``submit`` of an older note
included, is never cleaned. It marks ``folder_trashed_at`` before the
trash and reads the folder back trashed or gone before the note says
``folder_cleanup``; until then a pass only reads it again. A folder the
owner already trashed or deleted, or moved out of ``<inbox>/a``, ends the
cleanup too, untouched. Each attempt's progress (``folder_empty_at``,
``folder_check_at``) is in its note, so a folder is looked at again only
when due.

``problem_detail`` holds the attempt's note as JSON (``InventoryNote``).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from functools import partial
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
from module.domain.media_types import file_kind, known_extension, video_mime, weak_mime
from module.domain.models.ledger import DownloadAttempt
from module.domain.models.torrent import Torrent, TorrentState
from module.domain.torrent_manifest import (
    Manifest,
    ManifestError,
    ManifestFile,
    normalize_info_hash,
    offline_link,
)
from module.repositories.bangumi import BangumiRepository
from module.repositories.ledger import LedgerRepository
from module.repositories.torrent import TorrentRepository
from module.services.downloader.cloud_drive import (
    NOT_VISIBLE,
    CloudDrive,
    CloudEntry,
    DriveError,
    FileStat,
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
TASK_GONE_PATIENCE = LISTING_PATIENCE
"""How long a ``downloading`` attempt's task may be missing from the task
list (which lags 1–2 minutes) before the attempt stops waiting for it."""
EMPTY_FOLDER_GAP = timedelta(hours=24)
UNMATCHED_PATIENCE = timedelta(hours=1)
CLEANUP_PER_TICK = 5
CLEANUP_RETRY = timedelta(hours=1)
FINISHED_STATES = frozenset({AttemptState.COMPLETE, AttemptState.FAILED, AttemptState.ABANDONED})
DRIVE_ROOT_IDS = frozenset({"", None})

SENDING = "sending"
UNCERTAIN = "uncertain"
NOT_SENT = "not_sent"
SUBMIT_OUTCOME_UNKNOWN = "submit_outcome_unknown"
WITHDRAWN = "withdrawn_before_send"
DUPLICATE_UNVERIFIED = "duplicate_unverified"
DUPLICATE_HINT = (
    f"{DUPLICATE_UNVERIFIED}: PikPak reports the task as a duplicate and this system cannot prove the task its "
    "own, so it never forgets it, by itself or by hand: check PikPak, remove the failed or duplicate offline "
    "task there, then submit again"
)

IN_INBOX = "in_inbox"
PLACE_UNKNOWN = "place_unknown"
FOLDER_GONE = "inbox_folder_gone"
FOLDER_RELOCATED = "inbox_folder_relocated"
TRASHED = "trashed"
SEND_UNKNOWN = "send_outcome_unknown"
"""A failed or abandoned attempt with no task whose note does not prove it
was never sent (``_never_sent``): a task PikPak may still run could write
into its folder, so it is never cleaned."""
NEVER_SENT_MESSAGES = (WITHDRAWN, "submit refused", "throttled_after_retry")
"""How the message of a failure before any send begins, also in notes
written before ``submit`` was kept on a failure."""
TASK_NOT_VISIBLE = "task_not_visible"
TASK_GONE_MARK = "task_gone"
"""How the note's message of a ``task_gone`` attempt begins."""
CLEANUP_ENDS = frozenset({TRASHED, FOLDER_GONE, FOLDER_RELOCATED, SEND_UNKNOWN})
CLEANUP_WAITS = frozenset({PLACE_UNKNOWN, "listing_incomplete", "file_not_visible", TASK_NOT_VISIBLE})
"""Reasons that say nothing of the folder: look again in ``CLEANUP_RETRY``,
keeping the first empty listing."""
CHECKS_STOPPED = "no automatic check until the owner checks again"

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


async def folder_place(drive: CloudDrive, inbox: str, folder_id: str) -> str:
    """Where an attempt's folder is, out of the queue: ``in_inbox`` when it
    and every folder above it read live and the chain is ``<inbox>/a``;
    ``place_unknown`` when a read said nothing; else ``inbox_folder_gone``
    or ``inbox_folder_relocated`` (the owner moved it out of the inbox)."""
    found = await drive.stat(folder_id)
    if found.seen is Seen.NOT_VISIBLE:
        return PLACE_UNKNOWN
    if found.seen is not Seen.LIVE or found.entry is None or not found.entry.is_folder:
        return FOLDER_GONE
    parent = found.entry.parent_id
    for name in reversed([part for part in f"{inbox}/a".split("/") if part]):
        if parent in DRIVE_ROOT_IDS:
            return FOLDER_RELOCATED
        above = await drive.stat(parent)
        if above.seen is Seen.NOT_VISIBLE:
            return PLACE_UNKNOWN
        if above.seen is not Seen.LIVE or above.entry is None or not above.entry.is_folder:
            return FOLDER_RELOCATED
        if above.entry.name != name:
            return FOLDER_RELOCATED
        parent = above.entry.parent_id
    return IN_INBOX if parent in DRIVE_ROOT_IDS else FOLDER_RELOCATED


def _moment(text: Optional[str]) -> Optional[datetime]:
    if not isinstance(text, str) or not text:
        return None
    try:
        return _utc(datetime.fromisoformat(text))
    except (ValueError, OverflowError):
        return None


def _never_sent(note: "InventoryNote") -> bool:
    """Whether the note of an attempt with no task proves nothing was ever
    sent into its folder: the drive refused the send (``not_sent``), or the
    failure's message is one written before any send (``NEVER_SENT_MESSAGES``).
    An empty ``submit`` proves nothing: before ``submit`` was kept on a
    failure, a failure after the send cleared it too."""
    if note.submit in (SENDING, UNCERTAIN) or SUBMIT_OUTCOME_UNKNOWN in note.message:
        return False
    return note.submit == NOT_SENT or note.message.startswith(NEVER_SENT_MESSAGES)


def _is_text_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


@dataclass
class InventoryNote:
    """What the attempt keeps between runs, in ``problem_detail``."""

    since: Optional[str] = None
    """When the current problem was first found (ISO, UTC)."""
    tries: int = 0
    unmatched_complete_since: Optional[str] = None
    """When an inventory first found ``unmatched_files`` with the task read
    ``complete`` (ISO, UTC), since the problem or the task's phase last
    changed or the owner last checked again: the inventory stops checking
    ``UNMATCHED_PATIENCE`` after it, never after ``since``."""
    missing: list[str] = field(default_factory=list)
    """Required manifest entries with no file under the root this run."""
    foreign: list[str] = field(default_factory=list)
    """Files in the folder no manifest entry names or outside the task's root: never recorded."""
    foreign_sizes: dict[str, int] = field(default_factory=dict)
    """The size the walk gave each ``foreign`` file, by path, for the owner;
    kept for the ones a later listing leaves out."""
    foreign_ids: dict[str, str] = field(default_factory=dict)
    """By cloud file ID: the path of every file any run found ``foreign``. A
    later listing that leaves one out does not forget it: only a read by its
    ID says it left (``seen_foreign``)."""
    downloading: list[str] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)
    """Recorded files this run found gone, trashed or out of the root."""
    fingerprint: Optional[str] = None
    """With no manifest: the last exhaustive listing of the root."""
    listed: str = ""
    """With no manifest: the listing ``fingerprint`` hashes, as JSON rows
    ``[path, file_id, size, complete]``; the files the owner is shown and
    confirms (``offered_files``)."""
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
    """A task the attempt let go of on failing: never proven its own, so
    never forgotten. Kept for the owner to find it in PikPak."""
    dropped_root: Optional[str] = None
    missing_files_since: dict[str, str] = field(default_factory=dict)
    """By cloud file ID: when each recorded required file of the complete
    task first read gone, since it last read otherwise."""
    task_unseen_since: Optional[str] = None
    """When the inventory first found the task list without the task (or
    unreadable), since it last listed it; while ``downloading``, when the
    task list first left the task out while its root was not live in the
    folder, since it last listed the task or the root read live there."""
    left_inbox: list[str] = field(default_factory=list)
    """``foreign`` paths no longer in the inbox: trashed by a pack's drop, or
    found gone by it (``services/pack_actions.py``)."""
    task_ended: bool = False
    """The last read that listed the task showed it complete, or failed: a
    list that leaves it out later does not make it unknown."""
    confirmed: object = None
    """The files the owner confirmed for this attempt alone
    (``confirm_seen_files``), as JSON: its manifest while no ``.torrent``
    one was known; never the hash's. Kept as read, whatever its type, so a
    malformed value stays malformed (``owner_manifest``) and is never
    taken for no value."""
    message: str = ""
    assigned_episode: Optional[str] = None
    """The episode the owner said every video of a complete attempt is
    (``ambiguous_episode``), as text (``"3"``, ``"12.5"``): the tidy reads
    each file as that episode, whatever its names say."""
    folder_empty_at: Optional[str] = None
    """Of a finished attempt: when a full listing first found its inbox
    folder empty, since it last found it otherwise (``clean_inbox_folders``)."""
    folder_check_at: Optional[str] = None
    """Of a finished attempt: when the cleanup may look at its folder again."""
    folder_cleanup: str = ""
    """How the cleanup ended: ``trashed`` (read back trashed or gone), the
    folder already ``inbox_folder_gone`` or ``inbox_folder_relocated``, or
    ``send_outcome_unknown`` (kept); empty while it goes on."""
    folder_trashed_at: Optional[str] = None
    """When the cleanup trashed the folder and has not yet read it back
    trashed or gone: the next pass only reads it again, never trashes it
    again blindly."""

    def assigned(self) -> Optional[float]:
        """``assigned_episode`` as a number above 0; None when unset or not one."""
        try:
            value = float(self.assigned_episode) if self.assigned_episode is not None else None
        except ValueError:
            return None
        return value if value is not None and value > 0 else None

    def seen_foreign(self) -> list[tuple[str, Optional[str]]]:
        """``(path, cloud file ID)`` of each foreign file any run saw and no
        drop has trashed or found gone (``left_inbox``). The ID is None where
        a note from before ``foreign_ids`` holds the path alone."""
        with_id = set(self.foreign_ids.values())
        found = [(path, file_id) for file_id, path in self.foreign_ids.items()]
        found += [(path, None) for path in self.foreign if path not in with_id]
        return sorted((f for f in found if f[0] not in self.left_inbox), key=lambda f: f[0])

    @classmethod
    def read(cls, text: Optional[str]) -> "InventoryNote":
        """The note in ``text``; a field of the wrong type keeps its default
        (``confirmed`` is kept whatever it is)."""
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
            if spec.name == "confirmed":
                fits = True
            elif isinstance(default, list):
                fits = _is_text_list(value)
            elif isinstance(default, dict):
                value_type = int if spec.name == "foreign_sizes" else str
                fits = isinstance(value, dict) and all(
                    isinstance(k, str) and type(v) is value_type for k, v in value.items())
            elif isinstance(default, bool):
                fits = isinstance(value, bool)
            elif isinstance(default, int):
                fits = type(value) is int and value >= 0
            elif isinstance(default, str):
                fits = isinstance(value, str)
            else:
                fits = value is None or isinstance(value, str)
            if fits:
                if spec.name != "confirmed" and isinstance(value, (list, dict)):
                    value = type(value)(value)
                setattr(note, spec.name, value)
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
class Listed:
    """A torrent's newest attempt (its ID and state, or none) as a dispatch
    read it when it listed the torrent to send (``InboxService.submit``)."""

    attempt_id: Optional[int] = None
    state: Optional[AttemptState] = None

    @classmethod
    def of(cls, row: Optional[DownloadAttempt]) -> "Listed":
        return cls() if row is None else cls(row.id, AttemptState(row.state))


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
class _Ending:
    """An inventory's finding that fails the attempt; ``gone_files``: the
    recorded files that read gone ``ROOT_GONE_GRACE`` long to make it."""

    problem: AttemptProblem
    message: str
    gone_files: frozenset[str] = frozenset()


@dataclass(frozen=True)
class EmptyInboxCheck:
    """Whether an attempt's inbox folder may be cleaned. Nothing is ever
    deleted here: ``safe`` only says all three conditions hold."""

    safe: bool
    empty_at: Optional[datetime]
    """When this check listed the folder in full and empty; None otherwise.
    The caller keeps the first one and hands it back as ``first_empty_at``."""
    reason: str


def _listing(files: list[tuple[str, CloudEntry]], exhaustive: bool) -> Optional[str]:
    if not exhaustive:
        return None
    return json.dumps(sorted((path, e.file_id, e.size, e.complete) for path, e in files))


def _hash(listing: Optional[str]) -> Optional[str]:
    return None if listing is None else hashlib.sha256(listing.encode()).hexdigest()


def _fingerprint(files: list[tuple[str, CloudEntry]], exhaustive: bool) -> Optional[str]:
    return _hash(_listing(files, exhaustive))


def offered_files(note: InventoryNote) -> Optional[list[tuple[str, int]]]:
    """The files an attempt with no manifest offers the owner to confirm,
    ``(path, size)`` each: only while the inventory found them twice the
    same (``confirmable``) and the listing kept is the one ``fingerprint``
    hashes. None otherwise: the owner can only check again."""
    if not note.confirmable or note.confirmed is not None or not note.fingerprint:
        return None
    if _hash(note.listed) != note.fingerprint:
        return None
    try:
        rows = json.loads(note.listed)
    except ValueError:
        return None
    offered = []
    for row in rows if isinstance(rows, list) else ():
        if not (isinstance(row, list) and len(row) == 4 and isinstance(row[0], str)
                and type(row[2]) is int and row[3] is True):
            return None
        offered.append((row[0], row[2]))
    return offered or None


def _no_video_problem(files: list[tuple[str, FileKind]]) -> AttemptProblem:
    """Why an attempt with every required file holds no video (94d96895):
    no file at all, a file with no extension the cloud gives no video type,
    or only files that are not videos."""
    if not files:
        return AttemptProblem.NO_FILES
    if any(not known_extension(name) for name, _ in files):
        return AttemptProblem.NO_EXTENSION
    return AttemptProblem.NO_MEDIA


def _unsure_media(entry_kind: FileKind, name: str, kind: FileKind, mime: Optional[str]) -> bool:
    """A required file whose kind the cloud has not said yet: no known
    extension and no MIME type, or only a weak one; or a file under a
    manifest entry that is a video by its extension that is not a video
    yet (an extensionless one the cloud first called ``text/plain``)."""
    if entry_kind is FileKind.VIDEO and kind is not FileKind.VIDEO:
        return True
    return (kind is FileKind.UNKNOWN or (kind is FileKind.OTHER and weak_mime(mime))) and not known_extension(name)


def _recorded_kind(entry_kind: FileKind, name: str, mime: Optional[str]) -> FileKind:
    """The kind a file is first recorded with: ``file_kind``, but
    ``unknown`` under a manifest entry that is a video when the cloud does
    not say video, so a later ``video/*`` may still settle it."""
    kind = file_kind(name, mime)
    if entry_kind is FileKind.VIDEO and kind is not FileKind.VIDEO:
        return FileKind.UNKNOWN
    return kind


def _seen_kind(name: str, mime: Optional[str]) -> FileKind:
    """``file_kind``, but ``unknown`` for a file with no known extension
    whose MIME type is missing or weak in any case: what it is stays open
    until the cloud gives a type that says."""
    if not known_extension(name) and weak_mime(mime):
        return FileKind.UNKNOWN
    return file_kind(name, mime)


def _manifest_text(manifest: Manifest) -> str:
    return json.dumps({"root": manifest.root_name,
                       "files": [[f.index, f.rel_path, f.size, f.kind.value] for f in manifest.files]},
                      ensure_ascii=False)


def owner_manifest(note: InventoryNote, info_hash: str) -> tuple[bool, Optional[Manifest]]:
    """Whether the note holds the owner's confirmed manifest at all
    (``confirmed`` present and not null), and that manifest when it is well
    formed: a non-empty JSON string of an object whose ``root`` is a string
    and whose ``files`` is a non-empty list of ``[index, path, size, kind]``
    rows, the indexes exactly ``0 .. n-1`` (integers, not booleans), each
    path a non-empty string once, each size an integer not negative, each
    kind a ``FileKind``. ``(True, None)``: present but malformed; never the
    hash's manifest then, another index space. The inventory and
    ``manifest_for_attempt`` both read it here."""
    text = note.confirmed
    if text is None:
        return False, None
    if not isinstance(text, str) or not text:
        return True, None
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        return True, None
    if not isinstance(raw, dict):
        return True, None
    root, rows = raw.get("root"), raw.get("files")
    if not isinstance(root, str) or not isinstance(rows, list) or not rows:
        return True, None
    files = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 4:
            return True, None
        index, path, size, kind = row
        if (type(index) is not int or not isinstance(path, str) or not path or type(size) is not int or size < 0
                or not isinstance(kind, str) or kind not in {k.value for k in FileKind}):
            return True, None
        files.append(ManifestFile(index, path, size, FileKind(kind)))
    if sorted(f.index for f in files) != list(range(len(files))) or len({f.rel_path for f in files}) != len(files):
        return True, None
    return True, Manifest(info_hash, root, tuple(files))


def _proven_own(state: AttemptState, problem_detail: Optional[str]) -> bool:
    """An attempt whose task was proven its own: complete (its root was
    walked in its folder), or its note says the root was read there
    (``root_verified``). The task list is never proof: it lags 1–2 minutes
    and names no folder, so a task missing from it may still be My Pack's
    or the owner's."""
    if state is AttemptState.COMPLETE:
        return True
    return InventoryNote.read(problem_detail).root_verified


def _forgettable(row: DownloadAttempt, info_hash: str) -> bool:
    """Whether a retry of ``info_hash`` may forget ``row``'s task: a
    finished attempt of the hash that still holds a task it proved its own.
    ``_forget_finished_tasks`` and ``_record_task`` both ask only this."""
    state = AttemptState(row.state)
    return (state in FINISHED_STATES and row.info_hash == info_hash and bool(row.pikpak_task_id)
            and _proven_own(state, row.problem_detail))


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
                    drop_task: bool = False, folder_in_inbox: bool = True,
                    container_gone: bool = False,
                    gone_files: frozenset[str] = frozenset(),
                    sightings: Optional[list[tuple[int, str, FileStat, bool]]] = None) -> Optional[_Attempt]:
        """Fail the attempt from the state it was read in, and read again
        where its recorded files are (``_sightings``; ``folder_in_inbox``
        false: its folder left ``<inbox>/a``; ``container_gone``: the
        folder or the task's root was read trashed or gone; ``gone_files``:
        files that read gone ``ROOT_GONE_GRACE`` long and were absent from
        a full walk; ``sightings``: that read, when the caller made it)."""
        if sightings is None:
            sightings = await self._sightings(attempt, folder_in_inbox, container_gone, gone_files)
        async with self._turn():
            current = await self._attempt(attempt.id)
            if current is None:
                return None
            if await self._fail_now(current, attempt.state, problem, message, drop_task=drop_task):
                for ref, _, found, left in sightings:
                    parent_id, name = found.position
                    if left:
                        await self.repo.release_inbox_file(ref, found.seen, parent_id=parent_id, name=name)
                    else:
                        await self.repo.record_seen(ref, found.seen, parent_id=parent_id, name=name)
            return await self._attempt(attempt.id)

    async def _fail_now(self, current: _Attempt, expected: AttemptState, problem: AttemptProblem, message: str,
                        *, drop_task: bool = False) -> bool:
        """Inside a queue turn: fail the attempt from ``expected``. The note
        keeps the owner's ``confirmed`` manifest (its files' indexes point
        into it). A task the attempt never proved its own (``root_verified``),
        or one ``drop_task`` says is not the attempt's, leaves the attempt
        with its root and stays in the note only (``dropped_task``): a later
        retry never forgets it."""
        old = InventoryNote.read(current.problem_detail)
        note = InventoryNote(message=message, confirmed=old.confirmed, root_verified=not drop_task and old.root_verified,
                             submit=old.submit, sent_at=old.sent_at, foreign_ids=old.foreign_ids,
                             foreign_sizes=old.foreign_sizes,
                             task_ended=old.task_ended or problem in (AttemptProblem.TASK_ERROR, AttemptProblem.TASK_GONE)
                             or message.startswith("completed_task"))
        values = {}
        if not note.root_verified and (current.pikpak_task_id or current.root_file_id):
            values = dict(pikpak_task_id=None, root_file_id=None)
            note.dropped_task, note.dropped_root = current.pikpak_task_id, current.root_file_id
            note.message = f"{message} (task {current.pikpak_task_id}, root {current.root_file_id}" + (
                ")" if drop_task else ", never proven the attempt's)")
        return await self.repo.advance_attempt(current.id, expected, AttemptState.FAILED, problem=problem,
                                               problem_detail=note.text(), next_check_at=None, **values)

    async def _sightings(self, attempt: _Attempt, folder_in_inbox: bool, container_gone: bool,
                         gone_files: frozenset[str]) -> list[tuple[int, str, FileStat, bool]]:
        """Each recorded file still ``inbox`` (its row and cloud file ID) as
        a fresh ``stat`` shows it, and whether it left the inbox: trashed,
        gone, or live but not under
        the attempt's folder (or the folder itself left ``<inbox>/a``). A
        file not visible, or whose place is not known, has not left. One
        read gone has left only when its folder or the task's root was read
        trashed or gone (``container_gone``) or it is one of ``gone_files``;
        otherwise one 404 says nothing (a live file reads 404 for a moment)
        and it stays ``inbox``, ``not_visible``."""
        async with self._turn():
            files = [(f.id, f.file_id) for f in await self.repo.files_of_attempt(attempt.id)
                     if Placement(f.placement) is Placement.INBOX]
        folder_id = attempt.inbox_folder_id
        found: list[tuple[int, str, FileStat, bool]] = []
        for ref, file_id in files:
            read = await self.drive.stat(file_id)
            if read.seen is Seen.NOT_VISIBLE:
                left = False
            elif read.seen is Seen.CONFIRMED_GONE:
                left = container_gone or file_id in gone_files
                if not left:
                    read = NOT_VISIBLE
            elif read.seen is not Seen.LIVE or read.entry is None:
                left = True
            elif not folder_in_inbox:
                left = True
            else:
                left = read.entry.parent_id != folder_id and await self.drive.is_under(file_id, folder_id) is False
            found.append((ref, file_id, read, left))
        return found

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
        return await folder_place(self.drive, self.inbox, folder_id)

    async def task_writes(self, attempt_id: int) -> Optional[bool]:
        """Whether the attempt's task may still write into its folder, for a
        pack's drop. The task list may leave a task out: one it does not show
        has ended only when an earlier read showed it ended, or once it has
        been missing ``TASK_GONE_PATIENCE`` (the first such read starts the
        clock); None until then."""
        attempt = await self._read(attempt_id)
        if attempt is None or not attempt.pikpak_task_id:
            return False
        task = await self.drive.task(attempt.pikpak_task_id)
        note = InventoryNote.read(attempt.problem_detail)
        since = _moment(note.task_unseen_since)
        if task is not None:
            if since is not None:
                note.task_unseen_since = None
                await self._note(attempt.id, attempt.state, attempt.problem, note)
            return task.phase in ("pending", "running")
        if note.task_ended or note.unmatched_complete_since is not None:
            return False
        if since is None:
            note.task_unseen_since = self._now().isoformat()
            await self._note(attempt.id, attempt.state, attempt.problem, note)
            return None
        return None if self._now() - since < TASK_GONE_PATIENCE else False

    # Submit

    async def submit(self, torrent_id: int,
                     still_wanted: Optional[Callable[[], Awaitable[object]]] = None,
                     listed: Optional[Listed] = None,
                     owner_wants: Optional[Callable[[], Awaitable[object]]] = None) -> Optional[int]:
        """Start a new attempt of the torrent; its ID, or None when the
        torrent has no hash, is gone, already has a live attempt,
        ``still_wanted`` answers falsy, or its newest attempt is no longer
        ``listed`` (another dispatch started or ended one since the caller
        listed the torrent: that send stands, a refusal included, and the
        next refresh lists it again). ``still_wanted`` runs in the lane, in
        the queue turn that creates the attempt, so a row the caller read
        before it waited for the lane is decided on as it is now.
        ``owner_wants`` runs in the queue turn that begins the send
        (``_send``), so a row the owner turned off while the folder was made
        is never sent. A dispatch's attempt (``owner_wants`` given) that
        ends before any task puts its row back to wait
        (``requeue_unsent``). An attempt left ``submitting`` (the folder or
        its listing failed, or a throttled send) is sent later by
        ``recover_submitting``, which asks the owner the same way."""
        async with downloader_lane():
            async with self._turn():
                if listed is not None and listed != Listed.of(
                        (await self.repo.newest_attempts([torrent_id])).get(torrent_id)):
                    logger.info("[inbox] torrent %s: another dispatch sent it since it was listed; "
                                "not sent again now", torrent_id)
                    return None
                if still_wanted is not None and not await still_wanted():
                    return None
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
                await self._send(attempt_id, url, info_hash, folder_id, owner_wants)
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

    async def _send(self, attempt_id: int, url: str, info_hash: str, folder_id: str,
                    owner_wants: Optional[Callable[[], Awaitable[object]]] = None) -> None:
        """Submit into the attempt's folder and record the task. Before the
        call, ``next_check_at`` and the note ``sending`` are committed: from
        then on a task may exist, and only the drive's word that it made
        none lets this folder be sent into again. ``owner_wants`` is read
        in that same queue turn: when it answers falsy the attempt fails
        there (``withdrawn_before_send``), its row waits again, and nothing
        is sent. A change committed after that turn finds the request in
        flight and lets it finish."""
        now = self._now()
        began = InventoryNote(submit=SENDING, sent_at=now.isoformat())
        async with self._turn():
            current = await self._attempt(attempt_id)
            if current is None or current.state is not AttemptState.SUBMITTING:
                return
            withdrawn = owner_wants is not None and not await owner_wants()
            if withdrawn:
                if await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.FAILED, problem=AttemptProblem.TASK_ERROR,
                    problem_detail=InventoryNote(message=f"{WITHDRAWN}: the torrent no longer waited for "
                                                         "download (disabled, excluded or filtered out)").text(),
                    next_check_at=None,
                ):
                    await self._requeue(current)
            else:
                await self.repo.set_attempt_problem(attempt_id, None, began.text(), now + RESUBMIT_COOLDOWN)
        if withdrawn:
            logger.info("[inbox] attempt %s: the torrent no longer waits for download; never sent", attempt_id)
            return
        task, resent = await self._submit(attempt_id, url, info_hash, folder_id, may_forget=True,
                                          requeue=owner_wants is not None)
        if task is not None:
            await self._record_task(attempt_id, url, info_hash, folder_id, task, may_retry=not resent)

    async def _submit(self, attempt_id: int, url: str, info_hash: str, folder_id: str, *,
                      may_forget: bool, requeue: bool = False) -> tuple[Optional[TaskState], bool]:
        """The task the drive made, or None with the reason on the attempt;
        and whether it was sent a second time (after a duplicate).
        ``may_forget`` false: this is the attempt's second send, so a
        refusal of any kind fails it. A duplicate that fails the attempt
        says, in its message, to remove the task in PikPak
        (``_duplicate_hint``)."""
        try:
            return await self.drive.submit(offline_link(url, info_hash), folder_id), False
        except SubmitRefused as e:
            refused = e
        except DriveError as e:
            logger.warning("[inbox] attempt %s: submit outcome unknown: %s", attempt_id, e)
            await self._mark_submit(attempt_id, UNCERTAIN, str(e))
            return None, False
        logger.warning("[inbox] attempt %s: submit refused (%s): %s", attempt_id, refused.reason, refused)
        if refused.reason == "duplicate" and may_forget and await self._forget_finished_tasks(attempt_id, info_hash):
            again, _ = await self._submit(attempt_id, url, info_hash, folder_id, may_forget=False, requeue=requeue)
            return again, True
        message = f"submit refused ({refused.reason}): {refused}"
        if refused.reason == "throttled" and may_forget:
            async with self._turn():
                asked = await self._asked_collection(attempt_id)
            if not asked:
                await self._mark_submit(attempt_id, NOT_SENT, str(refused), due=self._now() + RESUBMIT_COOLDOWN)
                return None, False
        elif refused.reason == "throttled":
            message = f"throttled_after_retry: the resend was refused ({refused}); start a new attempt"
        async with self._turn():
            if refused.reason == "duplicate":
                message += await self._duplicate_hint(attempt_id, info_hash)
            moved = await self.repo.advance_attempt(
                attempt_id, AttemptState.SUBMITTING, AttemptState.FAILED, problem=AttemptProblem.TASK_ERROR,
                problem_detail=InventoryNote(submit=NOT_SENT, message=message).text(),
                next_check_at=None,
            )
            if moved and not await self._hold_asked(attempt_id) and requeue:
                await self._requeue(await self._attempt(attempt_id))
        return None, False

    async def _asked_collection(self, attempt_id: int) -> Optional[Torrent]:
        """Inside a queue turn: the attempt's row when it is a collection the
        owner asked to download (``TorrentState.QUEUED``, set by Download)."""
        attempt = await self._attempt(attempt_id)
        if attempt is None or attempt.torrent_id is None:
            return None
        torrent = await self.session.get(Torrent, attempt.torrent_id, populate_existing=True)
        if torrent is None or torrent.state != TorrentState.QUEUED or torrent.bangumi_id is None:
            return None
        bangumi = await BangumiRepository(self.session).get_by_id(torrent.bangumi_id)
        if bangumi is None or not await self.repo.pack_torrents(
                {torrent.id: (attempt.info_hash, torrent.name, bangumi.season)}):
            return None
        return torrent

    async def _hold_asked(self, attempt_id: int) -> bool:
        """Inside the queue turn that fails an attempt which made no task of
        its own: a collection the owner asked for is not left waiting for the
        downloader, so no refresh or recovery sends it again; the owner does.
        False for every other row."""
        torrent = await self._asked_collection(attempt_id)
        if torrent is None:
            return False
        torrent.downloaded = True
        return True

    async def _requeue(self, attempt: Optional[_Attempt]) -> None:
        """Inside a queue turn: a dispatch's attempt ended before any task.
        Another dispatch that saw it live may have marked its row
        downloaded; the row waits again (no other attempt of it can be
        live, ``uq_attempt_live``)."""
        if attempt is not None and attempt.torrent_id is not None:
            await TorrentRepository(self.session).requeue_unsent(attempt.torrent_id)

    async def _duplicate_hint(self, attempt_id: int, info_hash: str) -> str:
        """Inside a queue turn: ``DUPLICATE_HINT``, with what the ledger
        knows that may help the owner find the task in PikPak: the tasks
        failed attempts of this hash and account let go of
        (``dropped_task``) and the attempts whose send's outcome stayed
        unknown (``submit_outcome_unknown``)."""
        dropped: list[str] = []
        unknown: list[str] = []
        for row in await self.repo.attempts_in([AttemptState.FAILED], account_key=self.drive.account_key):
            if row.id == attempt_id or row.info_hash != info_hash:
                continue
            note = InventoryNote.read(row.problem_detail)
            if note.dropped_task and note.dropped_task not in dropped:
                dropped.append(note.dropped_task)
            if note.message.startswith(SUBMIT_OUTCOME_UNKNOWN):
                unknown.append(str(row.id))
        known = ([f"unverified task {', '.join(dropped)}"] if dropped else []) + (
            [f"{SUBMIT_OUTCOME_UNKNOWN} of attempt {', '.join(unknown)}"] if unknown else [])
        return f"; {DUPLICATE_HINT}" + (f" ({'; '.join(known)})" if known else "")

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
        """Forget the tasks of finished attempts of this hash that proved
        them their own (``_forgettable``; task record only, never files);
        ``only``: just that one of them. True when the drive forgot at least
        one (or said it is gone); an empty read of the lagging task list is
        no proof."""
        async with self._turn():
            tasks = list(dict.fromkeys(
                row.pikpak_task_id
                for row in await self.repo.finished_attempts_of_hash(self.drive.account_key, info_hash,
                                                                     besides=attempt_id)
                if _forgettable(row, info_hash)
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
        hash answered again fails it. A task whose root reads outside the
        folder fails the attempt and stays in its note only
        (``dropped_task``)."""
        async with self._turn():
            owner = await self.repo.attempt_by_task(self.drive.account_key, task.task_id)
            owner_id = None if owner is None else owner.id
            reused = owner is not None and _forgettable(owner, info_hash)
        place: Optional[bool] = True if in_folder else None
        if owner_id is None and place is None:
            place = await self._root_place(task, folder_id)
        if owner_id is None and place is False:
            note = InventoryNote(message=f"the drive answered task {task.task_id} whose root file "
                                         f"{task.root_file_id} is outside the attempt's folder",
                                 dropped_task=task.task_id, dropped_root=task.root_file_id)
            async with self._turn():
                if await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.FAILED, problem=AttemptProblem.UNMATCHED_FILES,
                    problem_detail=note.text(), next_check_at=None,
                ):
                    await self._hold_asked(attempt_id)
            logger.warning("[inbox] attempt %s: drive answered task %s from outside its folder", attempt_id,
                           task.task_id)
            return
        if owner_id is None or owner_id == attempt_id:
            note = InventoryNote(root_verified=bool(place))
            async with self._turn():
                moved = await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.DOWNLOADING,
                    pikpak_task_id=task.task_id, root_file_id=task.root_file_id,
                    problem=None, problem_detail=note.text() if note.root_verified else None,
                    next_check_at=None,
                )
            if moved:
                logger.info("[inbox] attempt %s: task %s in folder %s", attempt_id, task.task_id, folder_id)
            return
        if not (reused and may_retry):
            async with self._turn():
                if await self.repo.advance_attempt(
                    attempt_id, AttemptState.SUBMITTING, AttemptState.FAILED,
                    problem=AttemptProblem.UNMATCHED_FILES,
                    problem_detail=InventoryNote(message=f"the drive answered task {task.task_id} of "
                                                         f"attempt {owner_id}").text(),
                    next_check_at=None,
                ):
                    await self._hold_asked(attempt_id)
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
                    await self._send(current.id, url, current.info_hash, folder_id,
                                     partial(self._owner_wants, current.torrent_id))
                return
            place = await self._folder_place(current.inbox_folder_id)
            if place == PLACE_UNKNOWN:
                return
            if place != IN_INBOX:
                await self._fail(current, AttemptProblem.UNMATCHED_FILES,
                                 f"{place}: folder {current.inbox_folder_id} is no longer in {self.inbox}/a",
                                 folder_in_inbox=False, container_gone=place == FOLDER_GONE)
                logger.warning("[inbox] attempt %s: %s; never sent into", current.id, place)
                return
            note = InventoryNote.read(current.problem_detail)
            if current.next_check_at is None or note.submit == NOT_SENT:
                await self._recover_unsent(current, url, note)
            else:
                await self._recover_sent(current, url, note)

    async def _recover_unsent(self, attempt: _Attempt, url: Optional[str], note: InventoryNote) -> None:
        """No task of this attempt exists: it never began a send, or the
        drive said it made none. Anything in the folder is someone else's.
        An empty folder is sent into once its cooldown passed, and only if
        the owner still wants the torrent in the turn that begins the send."""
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
            note.foreign_ids = {e.file_id: path for path, e in listing.files()}
            note.message = f"files in the folder {why}"
            await self._note(attempt.id, AttemptState.SUBMITTING, AttemptProblem.UNMATCHED_FILES, note)
            return
        if attempt.next_check_at is not None and self._now() < attempt.next_check_at:
            return
        if url:
            await self._send(attempt.id, url, attempt.info_hash, folder_id,
                             partial(self._owner_wants, attempt.torrent_id))

    async def _owner_wants(self, torrent_id: Optional[int]) -> bool:
        """Inside the queue turn that begins a recovery's send: the owner
        still wants the torrent sent (``wanted_with_owner``: card enabled
        and not waiting for review, row not excluded, with a link, through
        the filter), whether or not it is marked downloaded. Recovery has no
        listing of its own to compare: it asks of the card that owns the row
        now."""
        return torrent_id is not None and await TorrentRepository(self.session).wanted_with_owner(
            torrent_id) is not None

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
                         f"{SUBMIT_OUTCOME_UNKNOWN}: no task in the folder {SUBMIT_PATIENCE} after the send "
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
        if not force and attempt.next_check_at is None and attempt.problem is AttemptProblem.UNMATCHED_FILES:
            return attempt.state
        if not force and attempt.next_check_at is not None and self._now() < attempt.next_check_at:
            return attempt.state
        return await self._inventory(attempt)

    async def reinventory(self, attempt_id: int) -> Optional[AttemptState]:
        """The owner's "check again": inventory now, whatever the backoff;
        an ``unmatched_files`` that stopped checking (or would soon) counts
        its ``UNMATCHED_PATIENCE`` again from this inventory."""
        async with self._turn():
            current = await self._attempt(attempt_id)
            if (current is not None and current.account_key == self.drive.account_key
                    and current.state is AttemptState.INVENTORYING):
                note = InventoryNote.read(current.problem_detail)
                if note.unmatched_complete_since is not None:
                    note.unmatched_complete_since = None
                    await self.repo.set_attempt_problem(attempt_id, current.problem, note.text(),
                                                        current.next_check_at)
        return await self.advance(attempt_id, force=True)

    async def _check_download(self, attempt: _Attempt) -> Optional[_Attempt]:
        """Whether the download is done, the root file first (the task list
        lags). A folder that left ``<inbox>/a`` fails the attempt; a root
        read outside the folder too, before the task's phase: the task is
        not this attempt's, unless its root was read in the folder before
        (then it was moved out). A task in ``error`` whose root was never
        read in the folder waits while the root is not visible (or its place
        not known): only a clear read says whose it is. A task the list
        leaves out while the root is not live in the folder, or live there
        but not ready for inventory (a partial file, a folder short of its
        manifest), waits ``TASK_GONE_PATIENCE``, then ends the attempt or
        asks the owner (``_task_unseen``); a root ready in the folder goes
        to inventory however the task list lags."""
        folder_id = attempt.inbox_folder_id
        if folder_id is None:
            return attempt
        place = await self._folder_place(folder_id)
        if place == PLACE_UNKNOWN:
            return attempt
        if place != IN_INBOX:
            logger.warning("[inbox] attempt %s: %s while downloading", attempt.id, place)
            return await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                                    f"{place}: folder {folder_id} is no longer in {self.inbox}/a; nothing recorded",
                                    folder_in_inbox=False, container_gone=place == FOLDER_GONE)
        task = await self.drive.task(attempt.pikpak_task_id) if attempt.pikpak_task_id else None
        root = attempt.root_file_id or (task.root_file_id if task is not None else None)
        verified = InventoryNote.read(attempt.problem_detail).root_verified
        found, under = None, None
        if root is not None:
            if attempt.root_file_id is None:
                async with self._turn():
                    await self.repo.set_attempt_root(attempt.id, root)
            found = await self.drive.stat(root)
            if found.seen is Seen.LIVE and found.entry is not None:
                under = True if found.entry.parent_id == folder_id else await self.drive.is_under(root, folder_id)
                if under is False and verified:
                    return await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                                            f"root_relocated: the task's root file {root} left the attempt's folder")
                if under is False:
                    return await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                                            f"the task's root file {root} is outside the attempt's folder",
                                            drop_task=True)
                if under is True:
                    attempt = await self._verified(attempt)
                    verified = True
            elif (found.seen is Seen.TRASHED and not verified and found.entry is not None
                  and found.entry.parent_id != folder_id):
                return await self._fail(attempt, AttemptProblem.UNMATCHED_FILES,
                                        f"the task's root file {root} is in the recycle bin from outside the "
                                        f"attempt's folder", drop_task=True)
        ready = None
        if task is None and under is True:
            ready = await self._ready(attempt, found.entry, finished=False)
        if task is not None or (under is True and (ready or not attempt.pikpak_task_id)):
            attempt = await self._task_seen(attempt)
        elif attempt.pikpak_task_id:
            return await self._task_unseen(attempt, root, found, folder_id, under)
        if task is not None and task.phase == "error":
            if not verified and found is not None and (
                    found.seen is Seen.NOT_VISIBLE or (found.seen is Seen.LIVE and under is None)):
                logger.info("[inbox] attempt %s: task %s failed; its root %s is not readable yet",
                            attempt.id, task.task_id, root)
                return attempt
            logger.info("[inbox] attempt %s: task %s failed: %s", attempt.id, task.task_id, task.error_detail)
            return await self._fail(attempt, AttemptProblem.TASK_ERROR, task.error_detail or "the task failed")
        if root is None:
            await self._note_rootless(attempt, folder_id)
            return attempt
        finished = task is not None and task.phase == "complete"
        if finished and found.seen is Seen.TRASHED:
            return await self._fail(attempt, AttemptProblem.NO_FILES,
                                    f"completed_task_root_trashed: root file {root} is in the recycle bin",
                                    container_gone=True)
        if finished and found.seen is Seen.CONFIRMED_GONE:
            return await self._root_gone(attempt, root, folder_id)
        if under is not True:
            return attempt
        if ready is None:
            ready = await self._ready(attempt, found.entry, finished)
        if not ready:
            return attempt
        async with self._turn():
            await self.repo.advance_attempt(attempt.id, AttemptState.DOWNLOADING, AttemptState.INVENTORYING,
                                            problem=None, problem_detail=InventoryNote(root_verified=True).text(),
                                            next_check_at=None)
            return await self._attempt(attempt.id)

    async def _ready(self, attempt: _Attempt, entry: CloudEntry, finished: bool) -> bool:
        """Whether the root live in the folder may go to inventory: the task
        finished, a complete file, or a folder holding its whole manifest."""
        if finished or (not entry.is_folder and entry.complete):
            return True
        return entry.is_folder and await self._folder_ready(attempt, entry)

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

    async def _task_seen(self, attempt: _Attempt) -> _Attempt:
        """The task list shows the task again, or its root reads live in the
        folder ready for inventory: the missing task's clock
        (``task_unseen_since``) and its ``task_gone`` stop end."""
        note = InventoryNote.read(attempt.problem_detail)
        if note.task_unseen_since is None and attempt.problem is not AttemptProblem.TASK_GONE:
            return attempt
        logger.info("[inbox] attempt %s: task %s is listed again, or its root is in the folder (missing since %s)",
                    attempt.id, attempt.pikpak_task_id, note.task_unseen_since)
        note.task_unseen_since = None
        if note.message.startswith(TASK_GONE_MARK):
            note.message = ""
        problem = None if attempt.problem is AttemptProblem.TASK_GONE else attempt.problem
        await self._note(attempt.id, attempt.state, problem, note)
        async with self._turn():
            return await self._attempt(attempt.id) or attempt

    async def _task_unseen(self, attempt: _Attempt, root: Optional[str], found: Optional[FileStat],
                           folder_id: str, under: Optional[bool] = None) -> Optional[_Attempt]:
        """The task list does not show the task and its root is not live in
        the folder, or is live there (``under``) but not ready for inventory
        (a partial file nothing finishes now). The task list lags 1–2
        minutes, so this only starts a
        clock (``task_unseen_since``). ``TASK_GONE_PATIENCE`` later, with the
        root not live (none recorded, gone, not visible or trashed) and a
        full walk of the folder holding no file at any depth, nothing of the
        task landed and nothing will: the attempt fails ``task_gone`` (the
        owner removed the task in PikPak), so it no longer holds the
        torrent's one live attempt. Otherwise (a file in the folder, a walk
        that is not full, a live root, partial or of unknown place) it stays
        ``downloading`` with the problem ``task_gone``, which Needs you shows
        with Abandon; no cloud file is touched. A task never proven the
        attempt's own is dropped by the failure (``dropped_task``) and never
        forgotten."""
        note = InventoryNote.read(attempt.problem_detail)
        now = self._now()
        seen = "nothing (no root recorded)" if found is None else found.seen.value
        since = _moment(note.task_unseen_since)
        if since is None:
            note.task_unseen_since = now.isoformat()
            logger.info("[inbox] attempt %s: task %s is not in PikPak's task list; root %s reads %s; "
                        "waiting %s for it", attempt.id, attempt.pikpak_task_id, root, seen, TASK_GONE_PATIENCE)
            await self._note(attempt.id, attempt.state, attempt.problem, note)
            async with self._turn():
                return await self._attempt(attempt.id) or attempt
        logger.debug("[inbox] attempt %s: task %s still not listed (since %s); root %s reads %s",
                     attempt.id, attempt.pikpak_task_id, since.isoformat(), root, seen)
        if now - since < TASK_GONE_PATIENCE:
            return attempt
        listing = await self.drive.walk(folder_id)
        files = [path for path, _ in listing.files()]
        missing = (f"{TASK_GONE_MARK}: task {attempt.pikpak_task_id} has been missing from PikPak's task list "
                   f"since {since.isoformat()} and its root {root} reads {seen}")
        if listing.exhaustive and not files and (found is None or found.seen is not Seen.LIVE):
            logger.warning("[inbox] attempt %s: %s; folder %s holds no file, so the attempt fails",
                           attempt.id, missing, folder_id)
            return await self._fail(attempt, AttemptProblem.TASK_GONE,
                                    f"{missing}; folder {folder_id} holds no file")
        held = (f"folder {folder_id} holds {len(files)} file(s): " + ", ".join(files[:5])) if files else (
            f"folder {folder_id} could not be listed in full" if not listing.exhaustive
            else f"root {root} reads live in the folder, not complete" if under
            else f"root {root} reads live and its place is not known")
        message = f"{missing}; {held}; it stays downloading until the owner abandons it"
        if attempt.problem is not AttemptProblem.TASK_GONE or note.message != message:
            logger.info("[inbox] attempt %s: %s", attempt.id, message)
            note.message = message
            await self._note(attempt.id, attempt.state, AttemptProblem.TASK_GONE, note)
        return attempt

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
                                f"completed_task_root_gone: root file {root} has read gone since {since.isoformat()}",
                                container_gone=True)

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

    async def _sole_root(self, attempt: _Attempt, manifest: Manifest, root: _Root,
                         complete: list[tuple[str, CloudEntry]], named: dict[str, ManifestFile], held: set[str],
                         ) -> Optional[tuple[str, CloudEntry, ManifestFile, Optional[str]]]:
        """The task's root file that PikPak named by the info-hash, paired
        with the manifest's one entry: only when no path paired anything,
        the manifest holds one file and it is a video of a known size, the
        root is a live file in the folder and the only complete file under
        it, no attempt recorded it (``held``), its name is the attempt's
        info-hash (any case, no extension), its size is the entry's and
        its MIME type is ``video/*`` (never guessed from a name). Its path,
        entry, the entry and its type; None otherwise."""
        if named or len(manifest.files) != 1 or root.ok is not True or root.is_folder or len(complete) != 1:
            return None
        (wanted,) = manifest.files
        path, entry = complete[0]
        if (wanted.kind is not FileKind.VIDEO or not wanted.size or wanted.size <= 0 or entry.size != wanted.size
                or entry.file_id != root.entry.file_id or entry.file_id in held
                or not attempt.info_hash or (entry.name or "").lower() != attempt.info_hash.lower()):
            return None
        mime = await self._strong_mime(entry)
        if not video_mime(mime):
            return None
        logger.info("[inbox] attempt root %s (%s) taken for %s by its hash name, size and type", entry.file_id,
                    path, wanted.rel_path)
        return path, entry, wanted, mime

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
                f"{place}: folder {folder_id} is no longer in {self.inbox}/a", folder_in_inbox=False,
                container_gone=place == FOLDER_GONE))
        phase, task = await self._task_phase(attempt)
        if phase == TASK_ERROR:
            logger.info("[inbox] attempt %s: task %s failed while inventorying", attempt.id, task.task_id)
            return _state(await self._fail(attempt, AttemptProblem.TASK_ERROR, task.error_detail or "the task failed"))
        confirmed, manifest = owner_manifest(InventoryNote.read(attempt.problem_detail), attempt.info_hash)
        if not confirmed:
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
                f"completed_task_root_trashed: root file {attempt.root_file_id} is in the recycle bin",
                container_gone=True))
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
        wanted_kinds = {} if manifest is None else {m.index: m.kind for m in manifest.files}
        for f in ledgered:
            entry = live.get(f.id)
            if entry is None or not (f.kind is FileKind.UNKNOWN or (f.kind is FileKind.OTHER
                                                                    and weak_mime(f.mime_type))):
                continue
            mime = await self._strong_mime(entry)
            if weak_mime(mime):
                continue
            kind = file_kind(entry.name, mime)
            if kind is FileKind.UNKNOWN or (wanted_kinds.get(f.manifest_index) is FileKind.VIDEO
                                            and kind is not FileKind.VIDEO):
                continue
            settled[f.id] = (mime, kind)
        to_record: list[tuple[str, CloudEntry, ManifestFile, Optional[str], str]] = []
        if manifest is not None:
            match = match_manifest(manifest, [SeenFile(p, e.size, e.file_id) for p, e in complete
                                              if e.file_id not in others])
            named = dict(match.matched)
            sole = await self._sole_root(attempt, manifest, root, complete, named, mine | others)
            if sole is not None:
                path, entry, wanted, mime = sole
                to_record.append((path, entry, wanted, mime, wanted.rel_path))
                named[path] = wanted
            for path, entry in complete:
                if entry.file_id in mine or (sole is not None and path == sole[0]):
                    continue
                if entry.file_id in others or path not in named:
                    foreign.append(path)
                    continue
                if root.is_folder and entry.parent_id != attempt.root_file_id and (
                        await self.drive.is_under(entry.file_id, attempt.root_file_id) is not True):
                    foreign.append(path)
                    continue
                to_record.append((path, entry, named[path], await self._strong_mime(entry), path))
        async with self._turn():
            current = await self._attempt(attempt.id)
            if current is None or current.state is not AttemptState.INVENTORYING:
                return None if current is None else current.state
            recorded: list[tuple[int, str, FileKind, Optional[str]]] = []
            for path, entry, wanted, mime, source in to_record:
                kind = _recorded_kind(wanted.kind, entry.name, mime)
                row = await self.repo.record_file(
                    account_key=self.drive.account_key, file_id=entry.file_id, origin=CloudOrigin.ATTEMPT,
                    kind=kind, placement=Placement.INBOX, attempt_id=attempt.id, manifest_index=wanted.index,
                    source_rel_path=source, size=entry.size, mime_type=mime, parent_id=entry.parent_id,
                    name=entry.name,
                )
                if row is None:
                    foreign.append(path)
                else:
                    recorded.append((wanted.index, entry.name, kind, mime))
                    mine.add(entry.file_id)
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
            sizes = {path: e.size for path, e in listing.files() if e.size is not None}
            note.foreign_sizes |= {path: sizes[path] for path in note.foreign if path in sizes}
            unnamed = set(note.foreign)
            note.foreign_ids |= {e.file_id: path for path, e in listing.files() if path in unnamed}
            note.foreign_ids = {i: path for i, path in note.foreign_ids.items() if i not in mine}
            note.downloading = downloading
            note.lost = [f"{f.source_rel_path} ({f.file_id}: {'moved' if seen is Seen.LIVE else seen.value})"
                         for f, seen, _ in lost]
            note.message = ""
            if root.ok is True:
                note.root_verified, note.missing_root_since = True, None
            exhaustive = listing.exhaustive and root.ok is True and not unseen
            outcome = await self._settle(
                current, manifest, exhaustive, complete, covered, files, note, phase, task, bool(others),
                lost={f.manifest_index: (seen, f.file_id) for f, seen, _ in lost if f.manifest_index is not None},
                media=media, root_live=root.ok is True, walked=listing.exhaustive)
        if isinstance(outcome, _Ending):
            return await self._end(current, note, outcome)
        return outcome

    async def _end(self, current: _Attempt, note: InventoryNote, ending: _Ending) -> Optional[AttemptState]:
        """Fail the attempt as the inventory found. A failure for files read
        gone ``ROOT_GONE_GRACE`` long (``ending.gone_files``) stands only
        while each of them still reads gone: they are read again
        (``_read_back``), then every recorded file (``_sightings``, the
        read the failure writes on the files). One of them read live
        (anywhere) or not visible in either read withdraws the failure
        (``_withdraw``), so the attempt never fails on a file its last read
        showed there."""
        sightings = None
        if ending.gone_files:
            back = await self._read_back(ending.gone_files)
            if not back:
                sightings = await self._sightings(current, True, False, ending.gone_files)
                back = {file_id: read for _, file_id, read, _ in sightings
                        if file_id in ending.gone_files and read.seen in (Seen.LIVE, Seen.NOT_VISIBLE)}
            if back:
                return await self._withdraw(current, note, back)
        logger.warning("[inbox] attempt %s: %s", current.id, ending.message)
        return _state(await self._fail(current, ending.problem, ending.message, gone_files=ending.gone_files,
                                       sightings=sightings))

    async def _read_back(self, file_ids: frozenset[str]) -> dict[str, FileStat]:
        """Of the files an inventory found gone long enough to fail the
        attempt, what a fresh read shows of each that no longer reads gone
        or trashed: live (under the root again, or moved, which the next
        inventory tells) or not visible."""
        back = {}
        for file_id in sorted(file_ids):
            found = await self.drive.stat(file_id)
            if found.seen in (Seen.LIVE, Seen.NOT_VISIBLE):
                back[file_id] = found
        return back

    async def _withdraw(self, current: _Attempt, note: InventoryNote,
                        back: dict[str, FileStat]) -> Optional[AttemptState]:
        """Take back a ``completed_task_required_file_gone`` failure whose
        file a fresh read shows live or not visible: its row keeps what that
        read showed (``seen``, never ``confirmed_gone`` then), its clock
        starts over, the other files' clocks stay, and the attempt keeps
        waiting."""
        async with self._turn():
            now = await self._attempt(current.id)
            if now is None or now.state is not AttemptState.INVENTORYING or now.problem_detail != current.problem_detail:
                return None if now is None else now.state
            refs = {f.file_id: f.id for f in await self.repo.files_of_attempt(current.id)
                    if Placement(f.placement) is Placement.INBOX}
            for file_id, read in sorted(back.items()):
                note.missing_files_since.pop(file_id, None)
                if file_id in refs:
                    parent_id, name = read.position
                    await self.repo.record_seen(refs[file_id], read.seen, parent_id=parent_id, name=name)
            note.message = "read again, the failure withdrawn: " + ", ".join(
                f"{file_id} ({read.seen.value})" for file_id, read in sorted(back.items()))
            logger.info("[inbox] attempt %s: %s", current.id, note.message)
            return await self._wait(now, AttemptProblem.INCOMPLETE_LISTING, note, self._now())

    async def _settle(self, attempt: _Attempt, manifest: Optional[Manifest], exhaustive: bool,
                      complete: list[tuple[str, CloudEntry]], covered: set[int], files: list[tuple[str, FileKind]],
                      note: InventoryNote, phase: str, task: Optional[TaskState], held_by_others: bool, *,
                      lost: dict[int, tuple[Seen, str]], media: dict[int, tuple[str, FileKind, Optional[str]]],
                      root_live: bool, walked: bool) -> AttemptState | _Ending:
        """Decide, inside the queue turn, what the inventory found. Only a
        task read ``complete`` lets optional entries (subtitles) stay
        missing; while it runs or cannot be read, every entry and the
        task's size must be here. A required file whose kind is not known
        yet (``_unsure_media``) keeps the attempt waiting too. ``lost``:
        what this run read of each recorded file it found gone, trashed or
        moved out of the root (``live``), and its cloud file ID, by manifest
        index. An ``_Ending`` says the attempt fails, which the caller does
        after the turn. A note whose ``confirmed`` manifest is malformed
        (``manifest`` None) never completes and is never offered to confirm."""
        now = self._now()
        if phase != TASK_UNAVAILABLE:
            note.task_unseen_since, note.task_ended = None, phase == TASK_COMPLETE
        elif _moment(note.task_unseen_since) is None:
            note.task_unseen_since = now.isoformat()
        if manifest is None:
            if note.confirmed is not None:
                note.confirmable, note.fingerprint, note.listed, note.missing = False, None, "", []
                note.message = "confirmed_manifest_malformed: the owner's confirmed manifest cannot be read"
                return await self._wait(attempt, AttemptProblem.MANIFEST_MISSING, note, now)
            listing = _listing(complete, exhaustive and not note.downloading)
            fingerprint = _hash(listing)
            total = sum(e.size or 0 for _, e in complete)
            note.confirmable = bool(
                fingerprint is not None and fingerprint == note.fingerprint and complete and not held_by_others
                and task is not None and task.file_size == total
            )
            note.fingerprint = fingerprint
            note.listed = listing or ""
            note.missing = []
            return await self._wait(attempt, AttemptProblem.MANIFEST_MISSING, note, now)
        missing = [m for m in manifest.files if m.kind in REQUIRED_KINDS and m.index not in covered]
        note.missing = [m.rel_path for m in missing]
        lost_required = {m.index: m for m in missing if m.index in lost}
        if phase == TASK_COMPLETE and root_live and lost_required:
            ending = self._lost_required(lost_required, lost, note, now, walked)
            if ending is not None:
                return ending
        else:
            note.missing_files_since = {}
        if missing or note.downloading or not exhaustive:
            if lost_required:
                return await self._wait(attempt, AttemptProblem.INCOMPLETE_LISTING, note, now)
            if missing and exhaustive and note.foreign and not note.downloading:
                return await self._wait(attempt, AttemptProblem.UNMATCHED_FILES, note, now,
                                        stop_after=UNMATCHED_PATIENCE if phase == TASK_COMPLETE else None)
            return await self._wait(attempt, AttemptProblem.WAITING_LISTING, note, now,
                                    escalate_to=AttemptProblem.INCOMPLETE_LISTING)
        unsure = [m.rel_path for m in manifest.files
                  if m.kind in REQUIRED_KINDS and m.index in media and _unsure_media(m.kind, *media[m.index])]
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
                                        escalate_to=AttemptProblem.INCOMPLETE_LISTING,
                                        escalate_from=_moment(note.task_unseen_since))
        if not any(kind is FileKind.VIDEO for _, kind in files):
            problem = _no_video_problem(files)
            return await self._wait(attempt, problem, note, now)
        kept = InventoryNote(foreign=note.foreign, foreign_ids=note.foreign_ids, confirmed=note.confirmed)
        detail = kept.text() if note.foreign_ids or note.confirmed is not None else None
        completed = await self.repo.advance_attempt(attempt.id, AttemptState.INVENTORYING, AttemptState.COMPLETE,
                                                    problem=None, problem_detail=detail, next_check_at=None)
        if completed and attempt.torrent_id is not None and await TorrentRepository(
                self.session).mark_downloaded_by_attempt(attempt.torrent_id):
            logger.info("[inbox] attempt %s: torrent %s marked downloaded", attempt.id, attempt.torrent_id)
        logger.info("[inbox] attempt %s: complete, %d files", attempt.id, len(files))
        return AttemptState.COMPLETE

    def _lost_required(self, required: dict[int, ManifestFile], lost: dict[int, tuple[Seen, str]],
                       note: InventoryNote, now: datetime, walked: bool) -> Optional[_Ending]:
        """A complete task whose root is live in the folder lost a recorded
        required file. Trashed or moved out of the root, the attempt ends
        now; gone, once that same file has read gone ``ROOT_GONE_GRACE`` long
        (``missing_files_since``, by cloud file ID: a file that read
        otherwise since starts over) and this walk of the folder was full.
        Only a full walk starts a file's clock: a walk that was not full
        keeps the clocks a full one started (of files still read gone) and
        starts none, so a file it left out is never counted gone from it.
        The task stays the attempt's (``root_verified``), so a retry
        forgets it. None: keep waiting."""
        def paths(seen: Seen) -> str:
            return ", ".join(m.rel_path for index, m in sorted(required.items()) if lost[index][0] is seen)

        if any(lost[index][0] is Seen.TRASHED for index in required):
            return _Ending(AttemptProblem.NO_FILES, f"completed_task_required_file_trashed: {paths(Seen.TRASHED)}")
        if any(lost[index][0] is Seen.LIVE for index in required):
            return _Ending(AttemptProblem.UNMATCHED_FILES,
                           f"completed_task_required_file_relocated: {paths(Seen.LIVE)} left the task's root")
        gone = {lost[index][1]: m for index, m in sorted(required.items()) if lost[index][0] is Seen.CONFIRMED_GONE}
        clocks = {}
        for file_id in gone:
            since = _moment(note.missing_files_since.get(file_id))
            if since is not None:
                clocks[file_id] = since
            elif walked:
                clocks[file_id] = now
        note.missing_files_since = {file_id: since.isoformat() for file_id, since in clocks.items()}
        due = sorted(file_id for file_id, since in clocks.items() if now - since >= ROOT_GONE_GRACE)
        if not due or not walked:
            return None
        return _Ending(AttemptProblem.NO_FILES, "completed_task_required_file_gone: " + ", ".join(
            f"{gone[file_id].rel_path} ({file_id}) has read gone since {clocks[file_id].isoformat()}"
            for file_id in due), gone_files=frozenset(due))

    async def _wait(self, attempt: _Attempt, problem: AttemptProblem, note: InventoryNote, now: datetime, *,
                    escalate_to: Optional[AttemptProblem] = None,
                    escalate_from: Optional[datetime] = None,
                    stop_after: Optional[timedelta] = None) -> AttemptState:
        """Keep the attempt waiting with ``problem`` and back off; after
        ``LISTING_PATIENCE`` of it (or since ``escalate_from``), with
        ``escalate_to`` instead. ``stop_after`` (the task read complete):
        that long after the first such wait (``unmatched_complete_since``,
        never ``since``), no next check: only the owner's "check again"
        looks again."""
        if attempt.problem is not problem and (escalate_to is None or attempt.problem is not escalate_to):
            note.since, note.tries, note.unmatched_complete_since = None, 0, None
        since = note.since_at() or now
        note.since = since.isoformat()
        note.tries += 1
        delay = INVENTORY_BACKOFF[min(note.tries, len(INVENTORY_BACKOFF)) - 1]
        if escalate_to is not None and now - (escalate_from or since) >= LISTING_PATIENCE:
            problem = escalate_to
        due: Optional[datetime] = now + delay
        if stop_after is None:
            note.unmatched_complete_since = None
        else:
            complete_since = _moment(note.unmatched_complete_since) or now
            note.unmatched_complete_since = complete_since.isoformat()
            if now - complete_since >= stop_after:
                due = None
        if due is None:
            note.message = note.message or (
                f"{problem.value}: the same for {stop_after} after the task completed; {CHECKS_STOPPED}")
        elif CHECKS_STOPPED in note.message:
            note.message = ""
        await self.repo.set_attempt_problem(attempt.id, problem, note.text(), due)
        logger.info("[inbox] attempt %s: %s (try %d, next in %s)", attempt.id, problem.value, note.tries,
                    delay if due is not None else "never: checks stopped")
        return AttemptState.INVENTORYING

    # The owner

    async def confirm_seen_files(self, attempt_id: int, fingerprint: str) -> bool:
        """The owner's "these are all the files" for an attempt with no
        manifest, for the files the page showed (``fingerprint``, of
        ``offered_files``): when those are still what the inventory offers,
        its folder is still in ``<inbox>/a``, a full listing of the task's
        root shows exactly them, every file complete, under the root and of no
        other attempt, and the task's size is still theirs, they become
        this attempt's own manifest (the note's ``confirmed``; never the
        hash's, so another attempt of the hash still fetches its
        ``.torrent``) and the inventory runs. False, with nothing written,
        otherwise: also when the hash got a manifest meanwhile, and for a
        note that keeps no listing to show (one from before ``listed``)."""
        attempt = await self._read(attempt_id)
        if attempt is None or attempt.state is not AttemptState.INVENTORYING:
            return False
        note = InventoryNote.read(attempt.problem_detail)
        if (attempt.problem is not AttemptProblem.MANIFEST_MISSING or offered_files(note) is None
                or fingerprint != note.fingerprint):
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
            tuple(ManifestFile(index, path, entry.size or 0, _seen_kind(entry.name, entry.mime_type))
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

    async def manifest_for_attempt(self, attempt_id: int) -> Optional[Manifest]:
        """The manifest an attempt's files' ``manifest_index`` values index
        (the U3 to U4 hand-over; never ``LedgerRepository.manifest`` alone):
        the owner's confirmed one in the attempt's note first, kept also
        when the attempt failed, else the hash's ``.torrent`` one. None for
        an attempt of another account, with no manifest, or whose note
        holds a ``confirmed`` that is malformed (``owner_manifest``: any
        value but null that is not a well-formed manifest): never the
        hash's then, another index space."""
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            if attempt is None or attempt.account_key != self.drive.account_key:
                return None
            confirmed, manifest = owner_manifest(InventoryNote.read(attempt.problem_detail), attempt.info_hash)
            if confirmed:
                return manifest
            known = await self.repo.manifest(attempt.info_hash)
        return None if known is None else known[1]

    async def check_empty_inbox_folder(self, attempt_id: int, *,
                                       first_empty_at: Optional[datetime] = None) -> EmptyInboxCheck:
        """Whether the attempt's folder may be cleaned: the attempt is
        finished, no file of it is still ``inbox`` or held by an op, its
        folder is still in ``<inbox>/a``, a fresh ``stat`` shows every file
        of it, and every foreign one an inventory saw there
        (``foreign_ids``), elsewhere, this full listing of the folder is empty at least
        ``EMPTY_FOLDER_GAP`` after the one at ``first_empty_at``, and, for
        an attempt that did not complete, its task (kept or dropped) reads
        ``complete`` or ``error`` (a task the list does not show waits:
        ``task_not_visible``); one with no task is safe only when its note
        proves it was never sent (``_never_sent``), else never
        (``send_outcome_unknown``). Empty means the whole folder tree holds
        no file at any depth, read by an exhaustive ``walk``: empty
        subfolders (a multi-file torrent's own folder, its videos placed)
        are allowed; any file, complete or not, keeps it (``not_empty``) and
        a walk that is not exhaustive (a read failed, a page or the depth
        limit) waits (``listing_incomplete``). The database is read before
        the cloud. Reads only: it never trashes or deletes."""
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            rows = [] if attempt is None else await self.repo.files_of_attempt(attempt_id)
            files = [(Placement(f.placement), f.file_id, f.op_id) for f in rows]
        if attempt is not None and attempt.account_key != self.drive.account_key:
            return EmptyInboxCheck(False, None, "other_account")
        if attempt is None or attempt.inbox_folder_id is None:
            return EmptyInboxCheck(False, None, "no_folder")
        if attempt.state not in FINISHED_STATES:
            return EmptyInboxCheck(False, None, "attempt_not_finished")
        note = InventoryNote.read(attempt.problem_detail)
        task_id = None if attempt.state is AttemptState.COMPLETE else (attempt.pikpak_task_id or note.dropped_task)
        if attempt.state is not AttemptState.COMPLETE and task_id is None and not _never_sent(note):
            return EmptyInboxCheck(False, None, SEND_UNKNOWN)
        if any(placement is Placement.INBOX for placement, _, _ in files):
            return EmptyInboxCheck(False, None, "file_in_inbox")
        if any(op_id is not None for _, _, op_id in files):
            return EmptyInboxCheck(False, None, "op_in_flight")
        folder_id = attempt.inbox_folder_id
        place = await self._folder_place(folder_id)
        if place != IN_INBOX:
            return EmptyInboxCheck(False, None, place)
        for file_id in [*(file_id for _, file_id, _ in files), *note.foreign_ids]:
            found = await self.drive.stat(file_id)
            if found.seen is Seen.NOT_VISIBLE:
                return EmptyInboxCheck(False, None, "file_not_visible")
            if found.seen is Seen.LIVE and found.entry is not None and (
                    found.entry.parent_id == folder_id
                    or await self.drive.is_under(file_id, folder_id) is not False):
                return EmptyInboxCheck(False, None, "file_still_in_folder")
        listing = await self.drive.walk(folder_id)
        if not listing.exhaustive:
            return EmptyInboxCheck(False, None, "listing_incomplete")
        if listing.files():
            return EmptyInboxCheck(False, None, "not_empty")
        now = self._now()
        first = _utc(first_empty_at)
        if first is None or now - first < EMPTY_FOLDER_GAP:
            return EmptyInboxCheck(False, now if first is None else first, "empty_once")
        if task_id is not None:
            task = await self.drive.task(task_id)
            if task is None:
                return EmptyInboxCheck(False, None, TASK_NOT_VISIBLE)
            if task.phase not in (TASK_COMPLETE, TASK_ERROR):
                return EmptyInboxCheck(False, None, "task_running")
        return EmptyInboxCheck(True, now, "empty_twice")

    async def clean_inbox_folders(self, limit: int = CLEANUP_PER_TICK) -> dict[int, str]:
        """Trash the inbox folders of finished attempts that are safe to
        clean (``check_empty_inbox_folder``), at most ``limit`` folders a
        pass, those never looked at first, then the longest due. What each
        looked-at attempt ended with, by ID."""
        now = self._now()
        async with self._turn():
            rows = await self.repo.attempts_in(list(FINISHED_STATES), account_key=self.drive.account_key)
            due: list[tuple[bool, datetime, int]] = []
            for row in rows:
                note = InventoryNote.read(row.problem_detail)
                at = _moment(note.folder_check_at)
                if row.inbox_folder_id and not note.folder_cleanup and (at is None or at <= now):
                    due.append((at is not None, at or now, row.id))
        outcomes: dict[int, str] = {}
        for _, _, attempt_id in sorted(due)[:limit]:
            try:
                outcomes[attempt_id] = await self._clean_folder(attempt_id)
            except DriveError as e:
                logger.warning("[inbox] attempt %s: folder cleanup waits: %s", attempt_id, e)
                await self._folder_note(attempt_id, check_at=self._now() + CLEANUP_RETRY)
                outcomes[attempt_id] = "drive_error"
        return outcomes

    async def _clean_folder(self, attempt_id: int) -> str:
        """One attempt's cleanup, in the downloader lane so no op of ours
        moves a file into the folder between the check and the trash. The
        note says ``folder_trashed_at`` before the trash is sent: until a
        read shows the folder trashed or gone, a pass only reads it again
        (``_confirm_trash``), never trashes it again on its own."""
        async with downloader_lane():
            async with self._turn():
                attempt = await self._attempt(attempt_id)
            if attempt is None or attempt.state not in FINISHED_STATES:
                return "attempt_not_finished"
            note = InventoryNote.read(attempt.problem_detail)
            if note.folder_trashed_at is not None and attempt.inbox_folder_id:
                return await self._confirm_trash(attempt_id, attempt.inbox_folder_id, again=True)
            check = await self.check_empty_inbox_folder(attempt_id, first_empty_at=_moment(note.folder_empty_at))
            now = self._now()
            if check.reason in CLEANUP_ENDS:
                await self._folder_note(attempt_id, ended=check.reason)
                logger.info("[inbox] attempt %s: folder cleanup ends: %s", attempt_id, check.reason)
                return check.reason
            if check.reason == "empty_once":
                await self._folder_note(attempt_id, empty_at=check.empty_at,
                                        check_at=check.empty_at + EMPTY_FOLDER_GAP)
                return check.reason
            if check.reason in CLEANUP_WAITS:
                await self._folder_note(attempt_id, check_at=now + CLEANUP_RETRY)
                return check.reason
            if not check.safe:
                await self._folder_note(attempt_id, empty_at=None, check_at=now + EMPTY_FOLDER_GAP)
                return check.reason
            folder_id = attempt.inbox_folder_id
            await self._folder_note(attempt_id, trashed_at=now, check_at=now + CLEANUP_RETRY)
            await self.drive.trash(folder_id)
            return await self._confirm_trash(attempt_id, folder_id, again=False)

    async def _confirm_trash(self, attempt_id: int, folder_id: str, *, again: bool) -> str:
        """Read back a folder the cleanup trashed (``folder_trashed_at``):
        trashed or gone ends the cleanup ``trashed``; not visible, or a
        live read right after the trash, waits ``CLEANUP_RETRY`` with the
        mark kept. A live read on a later pass (``again``): the trash did
        not take, so the mark goes and the next pass checks the folder in
        full before it may trash it."""
        found = await self.drive.stat(folder_id)
        now = self._now()
        if found.seen in (Seen.TRASHED, Seen.CONFIRMED_GONE):
            await self._folder_note(attempt_id, ended=TRASHED)
            logger.info("[inbox] attempt %s: empty inbox folder %s trashed", attempt_id, folder_id)
            return TRASHED
        if found.seen is Seen.LIVE and again:
            logger.warning("[inbox] attempt %s: folder %s still reads live after the trash; checked in full "
                           "again next pass", attempt_id, folder_id)
            await self._folder_note(attempt_id, trashed_at=None, check_at=now + CLEANUP_RETRY)
            return "trash_not_taken"
        logger.warning("[inbox] attempt %s: folder %s reads %s after the trash; read again in %s", attempt_id,
                       folder_id, found.seen.value, CLEANUP_RETRY)
        await self._folder_note(attempt_id, check_at=now + CLEANUP_RETRY)
        return "trash_unconfirmed"

    async def _folder_note(self, attempt_id: int, *, empty_at=_KEEP, check_at=_KEEP, trashed_at=_KEEP,
                           ended: str = "") -> None:
        """Write the cleanup's progress into the note of a finished attempt,
        keeping its problem, the rest of its note and its next check."""
        async with self._turn():
            current = await self._attempt(attempt_id)
            if current is None or current.state not in FINISHED_STATES:
                return
            note = InventoryNote.read(current.problem_detail)
            if empty_at is not _KEEP:
                note.folder_empty_at = None if empty_at is None else empty_at.isoformat()
            if check_at is not _KEEP:
                note.folder_check_at = check_at.isoformat()
            if trashed_at is not _KEEP:
                note.folder_trashed_at = None if trashed_at is None else trashed_at.isoformat()
            if ended:
                note.folder_cleanup, note.folder_check_at, note.folder_trashed_at = ended, None, None
            await self.repo.set_attempt_problem(attempt_id, current.problem, note.text(), current.next_check_at)
