"""A download attempt's note, what it keeps between runs in
``problem_detail``, and what it says of the attempt.

``InventoryNote`` is the stored JSON. The inbox (``services/inbox.py``)
writes it, its messages with the words below, which facts are read back
from. Everyone else asks a function or a method here, or shows a field to
people.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from typing import Optional, Protocol

from module.domain.file_classify import SeenFile, own_files
from module.domain.ledger_states import (
    LIVE_ATTEMPT_STATES,
    AttemptProblem,
    AttemptState,
    FileKind,
)
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.services.downloader.cloud_drive import CloudEntry

UNWANTED_PATIENCE = timedelta(hours=24)
"""How long a download nobody wants may go on before the owner is asked."""
SENDING = "sending"
UNCERTAIN = "uncertain"
NOT_SENT = "not_sent"
"""The values of ``submit``."""

WITHDRAWN = "withdrawn_before_send"
SUBMIT_REFUSED = "submit refused"
THROTTLED_AFTER_RETRY = "throttled_after_retry"
NEVER_SENT_MESSAGES = (WITHDRAWN, SUBMIT_REFUSED, THROTTLED_AFTER_RETRY)
"""How the message of a failure before any send begins, also in notes
written before ``submit`` was kept on a failure."""
SUBMIT_OUTCOME_UNKNOWN = "submit_outcome_unknown"
DUPLICATE_UNVERIFIED = "duplicate_unverified"
DUPLICATE_HINT = (
    f"{DUPLICATE_UNVERIFIED}: PikPak reports the task as a duplicate and this system cannot prove the task its "
    "own, so it never forgets it, by itself or by hand: check PikPak, remove the failed or duplicate offline "
    "task there, then submit again"
)
TASK_GONE_MARK = "task_gone"
"""How the note's message of a ``task_gone`` attempt begins."""
COMPLETED_TASK = "completed_task"
"""How the message of a failure begins whose task had completed: files it
made left the folder or the drive."""
TASK_STILL_RUNS = "the task still runs"
"""How the message begins while the inventory waits for a running task."""

OUTSIDE_FOLDER = "outside the attempt's folder"
"""In the message of a failure whose task's root was read somewhere else: the
task is not the attempt's (``InventoryNote.named_root``)."""

FOLDER_TRASHED = "trashed"
FOLDER_GONE = "inbox_folder_gone"
FOLDER_RELOCATED = "inbox_folder_relocated"
FOLDER_RENAMED = "inbox_folder_renamed"
"""How a download's inbox folder ended (``InventoryNote.folder_cleanup``)."""
THE_OWNERS = frozenset({FOLDER_RELOCATED, FOLDER_RENAMED})
"""The owner moved it out of the inbox or renamed it: it is theirs now, with
everything in it (``InventoryNote.folder_is_owners``)."""

TASK_COMPLETE = "complete"
TASK_ERROR = "error"
TASK_RUNNING = "running"
TASK_UNLISTED = "unlisted"
TASK_UNREADABLE = "unreadable"
"""What one read of the task list said of an attempt's task: ``complete``,
``error``, ``running`` (pending or running), ``unlisted`` (the list was read
and leaves it out) or ``unreadable`` (the list could not be read)."""
TASK_GONE_PATIENCE = timedelta(minutes=30)
"""How long a task may be missing from the task list (which lags 1–2 minutes)
before it counts as stopped."""


def utc(moment: Optional[datetime]) -> Optional[datetime]:
    """SQLite gives datetimes back naive; they are UTC."""
    if moment is None:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def moment(text: Optional[str]) -> Optional[datetime]:
    """The UTC time a note's ISO ``text`` names; None when it names none."""
    if not isinstance(text, str) or not text:
        return None
    try:
        return utc(datetime.fromisoformat(text))
    except (ValueError, OverflowError):
        return None


def listing_text(files: list[tuple[str, CloudEntry]], exhaustive: bool) -> Optional[str]:
    """A listing of the task's root as ``listed`` keeps it; None when not exhaustive."""
    if not exhaustive:
        return None
    return json.dumps(sorted((path, e.file_id, e.size, e.complete) for path, e in files))


def fingerprint_of(listing: Optional[str]) -> Optional[str]:
    return None if listing is None else hashlib.sha256(listing.encode()).hexdigest()


def manifest_text(manifest: Manifest) -> str:
    """A manifest as ``confirmed`` keeps it (``owner_manifest`` reads it)."""
    return json.dumps({"root": manifest.root_name,
                       "files": [[f.index, f.rel_path, f.size, f.kind.value] for f in manifest.files]},
                      ensure_ascii=False)


def _is_text_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


@dataclass(frozen=True)
class Offer:
    """The files the owner may confirm are all of a download, ``(path, size)``
    each, their cloud file IDs, and the fingerprint of the listing that showed
    them."""

    fingerprint: str
    files: list[tuple[str, int]]
    file_ids: tuple[str, ...]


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
    """Files in the folder no manifest entry names or outside the task's root:
    not recorded by the inventory. An answer that decides about the folder
    takes out those it proves the download's and records (``now_recorded``)."""
    foreign_sizes: dict[str, int] = field(default_factory=dict)
    """The size the walk gave each ``foreign`` file, by path, for the owner;
    kept for the ones a later listing leaves out."""
    foreign_ids: dict[str, str] = field(default_factory=dict)
    """By cloud file ID: the path of every file any run found ``foreign``. A
    later listing that leaves one out does not forget it: only a read by its
    ID says it left (``inbox_foreign``)."""
    in_root: Optional[dict[str, int]] = None
    """By cloud file ID: the size of every complete ``foreign_ids`` file any
    look read under the task's root, those that left it since too. None: a
    note from before it was kept, which proves nothing (``unrecorded_own``)."""
    left_root: list[str] = field(default_factory=list)
    """The ``in_root`` IDs the last look that showed them read elsewhere in
    the folder."""
    downloading: list[str] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)
    """Recorded files this run found gone, trashed or out of the root."""
    fingerprint: Optional[str] = None
    """With no manifest: the last exhaustive listing of the root."""
    listed: str = ""
    """With no manifest: the listing ``fingerprint`` hashes, as JSON rows
    ``[path, file_id, size, complete]``; the files the owner is shown and
    confirms (``offer``)."""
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
    """The root that task named: it proves the task all the same once a look
    reads it in the folder (``named_root``)."""
    missing_files_since: dict[str, str] = field(default_factory=dict)
    """By cloud file ID: when each recorded required file of the complete
    task first read gone, since it last read otherwise."""
    task_unseen_since: Optional[str] = None
    """When a read of the task list first left the task out, since it last
    listed it; while ``downloading``, since it last listed the task or its
    root read ready in the folder."""
    task_unread_since: Optional[str] = None
    """When the task list first could not be read, since it last listed the
    task: it proves nothing of the task."""
    left_inbox: list[str] = field(default_factory=list)
    """The cloud file IDs of the ``foreign`` files a later look found no
    longer in the inbox (``services/inbox_survey.py``); their paths in a note
    from before IDs were kept."""
    looked_over: bool = False
    """Of a download given up: a look read its folder in full once its task
    had stopped, or found the folder gone or the owner's
    (``InboxLeftovers.look_over``): nothing more of it is AutoBangumi's to
    find."""
    look_at: Optional[str] = None
    """Of a download given up: when its folder is looked at again (ISO, UTC)."""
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
    """How the folder ended: the cleanup's ``trashed`` (read back trashed or
    gone) or ``send_outcome_unknown`` (kept), the folder already
    ``inbox_folder_gone``, or the owner's (``THE_OWNERS``), which a look
    writes too; empty while it is still the download's."""
    folder_trashed_at: Optional[str] = None
    """When the cleanup trashed the folder and has not yet read it back
    trashed or gone: the next pass only reads it again, never trashes it
    again blindly."""

    def folder_gone(self) -> bool:
        """Whether the attempt's inbox folder is gone: the cleanup trashed it
        (or sent the trash and has not read it back), or read it already gone."""
        return self.folder_trashed_at is not None or self.folder_cleanup in (FOLDER_TRASHED, FOLDER_GONE)

    def folder_is_owners(self) -> bool:
        """Whether the attempt's inbox folder is the owner's now: the one
        answer the look, the page, a trash and the cleanup go by, for good.
        Nothing of it is recorded, listed, trashed or read again."""
        return self.folder_cleanup in THE_OWNERS

    def end_folder(self, how: str) -> None:
        self.folder_cleanup, self.folder_check_at, self.folder_trashed_at = how, None, None

    def named_root(self) -> Optional[str]:
        """The root a dropped task named (``drop_unproven``), which a look
        that reads it in the attempt's folder proves; None once a read found
        it somewhere else: put there later it proves nothing."""
        return None if OUTSIDE_FOLDER in self.message else self.dropped_root

    def saw_task(self, phase: str, now: datetime) -> bool:
        """Keep what one read of the task list (``phase``) said of the task;
        whether the note changed."""
        before = (self.task_unseen_since, self.task_unread_since, self.task_ended)
        if phase == TASK_UNLISTED:
            if moment(self.task_unseen_since) is None:
                self.task_unseen_since = now.isoformat()
        elif phase == TASK_UNREADABLE:
            if moment(self.task_unread_since) is None:
                self.task_unread_since = now.isoformat()
        else:
            self.task_unseen_since = self.task_unread_since = None
            self.task_ended = phase != TASK_RUNNING
        return before != (self.task_unseen_since, self.task_unread_since, self.task_ended)

    def task_stopped(self, phase: str, now: datetime) -> Optional[bool]:
        """Whether the task writes no more, by the last read of the task list
        (``phase``, which ``saw_task`` kept): the one rule for every end that
        rests on it. A listed task says it itself. One the list leaves out has
        stopped when an earlier read showed it ended, or once it has been
        missing ``TASK_GONE_PATIENCE``. None: nothing proves it yet."""
        if phase == TASK_RUNNING:
            return False
        if phase in (TASK_COMPLETE, TASK_ERROR) or self.task_ended or self.unmatched_complete_since is not None:
            return True
        since = moment(self.task_unseen_since)
        return True if phase == TASK_UNLISTED and since is not None and now - since >= TASK_GONE_PATIENCE else None

    def assigned(self) -> Optional[float]:
        """``assigned_episode`` as a number above 0; None when unset or not one."""
        try:
            value = float(self.assigned_episode) if self.assigned_episode is not None else None
        except ValueError:
            return None
        return value if value is not None and value > 0 else None

    def assign(self, episode: float) -> None:
        """The owner says every video of the attempt is ``episode``."""
        self.assigned_episode = f"{episode:g}"

    def left_to_owner(self, why: str) -> None:
        """The tidy leaves the files of the complete attempt in the inbox:
        ``why`` is for people, everything else the note holds stays."""
        self.message = why

    def offer(self) -> Optional[Offer]:
        """The files an attempt with no manifest offers the owner to confirm:
        only while the inventory found them twice the same (``confirmable``)
        and the listing kept is the one ``fingerprint`` hashes. None
        otherwise: the owner can only check again."""
        if not self.confirmable or self.confirmed is not None or not self.fingerprint:
            return None
        if fingerprint_of(self.listed) != self.fingerprint:
            return None
        try:
            rows = json.loads(self.listed)
        except ValueError:
            return None
        offered, ids = [], []
        for row in rows if isinstance(rows, list) else ():
            if not (isinstance(row, list) and len(row) == 4 and isinstance(row[0], str)
                    and type(row[2]) is int and row[3] is True):
                return None
            offered.append((row[0], row[2]))
            ids.append(row[1])
        return Offer(self.fingerprint, offered, tuple(ids)) if offered else None

    def foreign_files(self) -> list[tuple[str, Optional[int]]]:
        """``(path, size)`` of each file the last inventory saw in the folder
        that no manifest entry names, or outside the task's root."""
        return [(path, self.foreign_sizes.get(path)) for path in self.foreign]

    def let_go_foreign(self, files: Collection[str]) -> None:
        """These ``foreign`` files (cloud IDs, or paths known alone) are no
        longer in the inbox."""
        self.left_inbox = sorted(set(self.left_inbox) | set(files))

    def saw_foreign(self, path: str, entry: CloudEntry) -> None:
        """A look at the folder after the last inventory found this file, which
        the ledger does not hold. ``foreign`` stays what the inventory saw: a
        download's files are counted by it."""
        self.foreign_ids[entry.file_id] = path
        if entry.size is not None:
            self.foreign_sizes[path] = entry.size
        self.left_inbox = [f for f in self.left_inbox if f not in (path, entry.file_id)]

    def saw_root(self, files: Mapping[str, CloudEntry], under: Collection[str]) -> None:
        """One look at the folder showed ``files`` (by cloud ID), those of
        ``under`` in the task's root. Of the ones in ``foreign_ids``, keep
        which they are. A file a note from before this was kept knows, and
        this look does not show, may have been in the root."""
        if self.in_root is None:
            root = {i: self.foreign_sizes[path] for i, path in self.foreign_ids.items()
                    if i not in files and path in self.foreign_sizes}
            left = set(root)
        else:
            root, left = dict(self.in_root), set(self.left_root)
        for file_id, entry in files.items():
            if file_id not in under:
                left |= {file_id} & root.keys()
            elif entry.complete and entry.size is not None:
                root[file_id] = entry.size
                left.discard(file_id)
        self.in_root = {i: size for i, size in root.items() if i in self.foreign_ids}
        self.left_root = sorted(left & self.in_root.keys())

    def now_recorded(self, file_id: str) -> None:
        """A ``foreign`` file proven the download's own is in the ledger now."""
        path = self.foreign_ids.pop(file_id, None)
        self.foreign = [p for p in self.foreign if p != path]
        if path not in self.foreign_ids.values():
            self.foreign_sizes.pop(path, None)
        if self.in_root is not None:
            self.in_root.pop(file_id, None)

    def drop_unproven(self, task_id: Optional[str], root_id: Optional[str]) -> bool:
        """Let go of a task never proven the attempt's own: it and its root
        stay in the note only (``dropped_task``, ``dropped_root``), for the
        owner to find in PikPak, never to be forgotten. False, with nothing
        changed, when the root was read in the folder or there is neither."""
        if self.root_verified or not (task_id or root_id):
            return False
        self.dropped_task, self.dropped_root = task_id, root_id
        return True

    def never_sent(self) -> bool:
        """Whether the note of an attempt with no task proves nothing was ever
        sent into its folder: the drive refused the send (``not_sent``), or the
        failure's message is one written before any send
        (``NEVER_SENT_MESSAGES``). An empty ``submit`` proves nothing: before
        ``submit`` was kept on a failure, a failure after the send cleared it
        too."""
        if self.submit in (SENDING, UNCERTAIN) or SUBMIT_OUTCOME_UNKNOWN in self.message:
            return False
        return self.submit == NOT_SENT or self.message.startswith(NEVER_SENT_MESSAGES)

    def duplicate_unverified(self) -> bool:
        """PikPak called the send a duplicate of a task this system cannot
        prove its own (``DUPLICATE_HINT``)."""
        return DUPLICATE_UNVERIFIED in self.message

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
            elif isinstance(default, dict) or spec.name == "in_root":
                value_type = int if spec.name in ("foreign_sizes", "in_root") else str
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
        return moment(self.since)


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


# What an attempt row says


class _Waiting(Protocol):
    """What a confirm reads of an attempt row, or of the inbox's copy of one."""

    @property
    def state(self) -> AttemptState: ...

    @property
    def problem(self) -> Optional[AttemptProblem]: ...

    @property
    def problem_detail(self) -> Optional[str]: ...

    @property
    def next_check_at(self) -> Optional[datetime]: ...


class _Rooted(Protocol):
    """What an attempt row, or the inbox's copy of one, says of its task."""

    @property
    def info_hash(self) -> str: ...

    @property
    def root_file_id(self) -> Optional[str]: ...


def surely_unsent(attempt: _Waiting) -> bool:
    """Whether no task of a ``submitting`` attempt can exist: no send began
    (``next_check_at`` is set in the turn that begins one), or the drive said
    it made none."""
    return AttemptState(attempt.state) is AttemptState.SUBMITTING and (
        attempt.next_check_at is None or InventoryNote.read(attempt.problem_detail).submit == NOT_SENT)


def withdrawn_note(why: str) -> InventoryNote:
    """The note of an attempt given up before any send."""
    return InventoryNote(message=f"{WITHDRAWN}: {why}")


def unwanted_needs_owner(attempt: DownloadAttempt, now: datetime) -> bool:
    """Whether a download nobody wants any more (``unwanted``) waits for the
    owner: it cannot end by itself (a problem no later check settles, files
    nothing proves its own, or it goes on longer than ``UNWANTED_PATIENCE``),
    or it ended with files it could not tell are its own, which stay."""
    state = AttemptState(attempt.state)
    if state is AttemptState.FAILED:
        return attempt.problem == AttemptProblem.UNMATCHED_FILES
    if state not in LIVE_ATTEMPT_STATES:
        return False
    if attempt.problem not in (None, AttemptProblem.WAITING_LISTING, AttemptProblem.MANIFEST_MISSING):
        return True
    offer = confirm_offer(attempt)
    if offer is not None and not proven_offer(attempt, offer):
        return True
    return now - utc(attempt.created_at) > UNWANTED_PATIENCE


def refusal(attempt: DownloadAttempt, *, given_up: bool = False) -> Optional[str]:
    """The cloud's words when it refused to take the download, so no task was
    made: a failed attempt whose send is ``not_sent``; ``given_up``: also one
    abandoned since. None for any other attempt."""
    states = (AttemptState.FAILED, AttemptState.ABANDONED) if given_up else (AttemptState.FAILED,)
    if AttemptState(attempt.state) not in states:
        return None
    note = InventoryNote.read(attempt.problem_detail)
    return note.message if note.submit == NOT_SENT else None


def still_running(attempt: DownloadAttempt) -> bool:
    """Whether the download still goes on: downloading or inventorying, and
    with no problem, files still downloading, or a task the inventory says
    still runs."""
    if AttemptState(attempt.state) not in (AttemptState.DOWNLOADING, AttemptState.INVENTORYING):
        return False
    if attempt.problem is None:
        return True
    note = InventoryNote.read(attempt.problem_detail)
    return bool(note.downloading) or note.message.startswith(TASK_STILL_RUNS)


def listing_offer(attempt: _Waiting) -> Optional[Offer]:
    """The listing an inventorying attempt holds for a confirm
    (``InventoryNote.offer``), whatever it waits for now."""
    if AttemptState(attempt.state) is not AttemptState.INVENTORYING:
        return None
    return InventoryNote.read(attempt.problem_detail).offer()


def confirm_offer(attempt: _Waiting) -> Optional[Offer]:
    """What the owner is asked to confirm now: ``listing_offer`` of an
    attempt waiting for its manifest. A manifest that came since keeps the
    listing in the note and asks for nothing."""
    if attempt.problem != AttemptProblem.MANIFEST_MISSING:
        return None
    return listing_offer(attempt)


def proven_offer(attempt: _Rooted, offer: Offer) -> bool:
    """Whether every offered file is the download's own by the one rule with
    no manifest (``own_files``): it is one file, the very one the task names
    as its root, by ID. Of a folder the task names the folder alone, and a
    file someone put in it reads the same as one the task wrote; the sizes
    adding up proves nothing of it."""
    files = [SeenFile(path, size, file_id) for (path, size), file_id in zip(offer.files, offer.file_ids)]
    own = own_files(None, attempt.info_hash, files, taken=(), root_id=attempt.root_file_id)
    return own.keys() == set(offer.file_ids)


def unrecorded_own(attempt: DownloadAttempt, recorded: Iterable[CloudFile],
                   manifest: Optional[Manifest]) -> dict[str, Optional[ManifestFile]]:
    """The one answer to whose an unrecorded file in the attempt's folder is
    (``own_files``), for every page and every answer: by cloud ID, each one
    that is the download's own and was last seen under the task's root, with
    its manifest entry. ``recorded``: every file the ledger ever recorded of
    the attempt, wherever it is now; ``manifest``: the hash's, which the one
    the owner confirmed for the attempt goes before (a malformed one proves
    nothing). Nothing in a folder that is the owner's now is."""
    note = InventoryNote.read(attempt.problem_detail)
    if not note.root_verified or not note.in_root or note.folder_is_owners():
        return {}
    confirmed, theirs = owner_manifest(note, attempt.info_hash)
    if confirmed and theirs is None:
        return {}
    files = [SeenFile(note.foreign_ids[i], size, i) for i, size in note.in_root.items() if i in note.foreign_ids]
    own = own_files(theirs if confirmed else manifest, attempt.info_hash, files,
                    taken={f.manifest_index for f in recorded if f.manifest_index is not None},
                    root_id=attempt.root_file_id)
    elsewhere = {*note.left_root, *note.left_inbox}
    return {file_id: entry for file_id, entry in own.items() if file_id not in elsewhere}


def name_in_folder(attempt: DownloadAttempt) -> str:
    """What the download's files say it is called, where no manifest names
    it: the one entry at the top of its folder; "" for none or several."""
    tops = {path.split("/", 1)[0] for path, _, _ in inbox_foreign(attempt)}
    return tops.pop() if len(tops) == 1 else ""


def inbox_foreign(attempt: DownloadAttempt) -> list[tuple[str, Optional[int], Optional[str]]]:
    """``(path, size, cloud file ID)`` of each foreign file any inventory saw
    and no later look found gone (``left_inbox``), by path. The ID is None
    where a note from before ``foreign_ids`` holds the path alone: nothing can
    be read of such a file, so it is the owner's until a look lists it."""
    note = InventoryNote.read(attempt.problem_detail)
    with_id, sizes = set(note.foreign_ids.values()), note.in_root or {}
    seen = [(path, sizes.get(file_id, note.foreign_sizes.get(path)), file_id)
            for file_id, path in note.foreign_ids.items()]
    seen += [(path, note.foreign_sizes.get(path), None) for path in note.foreign if path not in with_id]
    return sorted((f for f in seen if not {f[0], f[2]} & set(note.left_inbox)), key=lambda f: f[0])


def proven_own(attempt: DownloadAttempt) -> bool:
    """An attempt whose task was proven its own: complete (its root was
    walked in its folder), or its root was read there (``root_verified``).
    The task list is never proof: it lags 1–2 minutes and names no folder, so
    a task missing from it may still be My Pack's or the owner's."""
    return (AttemptState(attempt.state) is AttemptState.COMPLETE
            or InventoryNote.read(attempt.problem_detail).root_verified)
