"""The file ledger's values and the moves between them.

A download attempt, a ledger operation and each of its steps move only along
the edges below. Repositories refuse any other move, so a state is never
written by a path that skipped the one before it. Pure data: no session, no
network, no files.
"""

from __future__ import annotations

from enum import Enum

LEGACY_ACCOUNT = "legacy"
"""The account of the rows migration 0020 carried over: made for every
downloader, and never confirmed by a PikPak account."""


class FileKind(str, Enum):
    VIDEO = "video"
    SUBTITLE = "subtitle"
    OTHER = "other"
    UNKNOWN = "unknown"


class ManifestSource(str, Enum):
    TORRENT_FILE = "torrent_file"
    OWNER_CONFIRMED = "owner_confirmed"


class AttemptState(str, Enum):
    LEGACY = "legacy"
    SUBMITTING = "submitting"
    DOWNLOADING = "downloading"
    INVENTORYING = "inventorying"
    COMPLETE = "complete"
    FAILED = "failed"
    ABANDONED = "abandoned"


class AttemptProblem(str, Enum):
    MANIFEST_MISSING = "manifest_missing"
    WAITING_LISTING = "waiting_listing"
    INCOMPLETE_LISTING = "incomplete_listing"
    NO_FILES = "no_files"
    NO_MEDIA = "no_media"
    NO_EXTENSION = "no_extension"
    UNMATCHED_FILES = "unmatched_files"
    AMBIGUOUS_EPISODE = "ambiguous_episode"
    TASK_ERROR = "task_error"
    TASK_GONE = "task_gone"


class OpKind(str, Enum):
    PLACE = "place"
    REPLACE = "replace"
    REJECT = "reject"
    SWITCH = "switch"
    PURGE = "purge"
    RESTORE = "restore"
    RELOCATE = "relocate"


class OpTrigger(str, Enum):
    AUTO = "auto"
    OWNER = "owner"


class OpState(str, Enum):
    PLANNED = "planned"
    RUNNING = "running"
    PLACED = "placed"
    COMMITTED = "committed"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"
    NEEDS_OWNER = "needs_owner"


class CloudOrigin(str, Enum):
    ATTEMPT = "attempt"
    OWNER_CONFIRMED = "owner_confirmed"
    LEGACY_KNOWN = "legacy_known"


class Placement(str, Enum):
    """Where AutoBangumi put a file: written only after a read-back shows it there."""

    INBOX = "inbox"
    PREPARED = "prepared"
    RECOVERY = "recovery"
    OFFICIAL = "official"
    SHELF = "shelf"
    TRASH = "trash"
    GONE = "gone"


class Seen(str, Enum):
    """What the cloud last showed of a file. Never changes a placement."""

    LIVE = "live"
    NOT_VISIBLE = "not_visible"
    TRASHED = "trashed"
    CONFIRMED_GONE = "confirmed_gone"


class StepAction(str, Enum):
    MOVE = "move"
    RENAME = "rename"
    TRASH = "trash"
    UNTRASH = "untrash"


class StepState(str, Enum):
    PENDING = "pending"
    SENT = "sent"
    VERIFIED = "verified"
    FAILED = "failed"
    SKIPPED = "skipped"


class TargetState(str, Enum):
    CURRENT = "current"
    RESERVED = "reserved"


class AuditState(str, Enum):
    CANDIDATE = "candidate"
    AMBIGUOUS = "ambiguous"
    MISSING = "missing"
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"


class MemberBinding(str, Enum):
    VERIFIED = "verified"
    CANDIDATE = "candidate"
    UNVERIFIED = "unverified"


class MemberDisposition(str, Enum):
    KEPT = "kept"
    AWAITING_OWNER = "awaiting_owner"
    REJECTED = "rejected"
    RETIRED = "retired"


REQUIRED_KINDS: frozenset[FileKind] = frozenset({FileKind.VIDEO, FileKind.UNKNOWN})
"""Manifest entries an attempt waits for before it is complete. A file with no
extension is ``unknown`` until the cloud's MIME type says what it is."""

LIVE_ATTEMPT_STATES: frozenset[AttemptState] = frozenset(
    {AttemptState.SUBMITTING, AttemptState.DOWNLOADING, AttemptState.INVENTORYING}
)


def speaks_for_row(state: AttemptState, *, newest: bool, downloaded: bool) -> bool:
    """Whether a download attempt in ``state`` still says what became of its
    torrent: from its send until the torrent is queued again (``downloaded``
    false) or has a newer attempt (not ``newest``). A torrent with a live
    attempt is never queued again, so a live one whose torrent is not marked
    downloaded only lost the record of its send."""
    return newest and (downloaded or state in LIVE_ATTEMPT_STATES)


ATTEMPT_NEXT: dict[AttemptState, frozenset[AttemptState]] = {
    AttemptState.LEGACY: frozenset({AttemptState.ABANDONED}),
    AttemptState.SUBMITTING: frozenset(
        {AttemptState.DOWNLOADING, AttemptState.FAILED, AttemptState.ABANDONED}
    ),
    AttemptState.DOWNLOADING: frozenset(
        {AttemptState.INVENTORYING, AttemptState.FAILED, AttemptState.ABANDONED}
    ),
    AttemptState.INVENTORYING: frozenset(
        {AttemptState.COMPLETE, AttemptState.FAILED, AttemptState.ABANDONED}
    ),
    AttemptState.COMPLETE: frozenset({AttemptState.ABANDONED}),
    AttemptState.FAILED: frozenset({AttemptState.ABANDONED}),
    AttemptState.ABANDONED: frozenset(),
}

OP_NEXT: dict[OpState, frozenset[OpState]] = {
    OpState.PLANNED: frozenset({OpState.RUNNING, OpState.ROLLED_BACK}),
    OpState.RUNNING: frozenset(
        {OpState.PLACED, OpState.COMMITTED, OpState.ROLLING_BACK, OpState.NEEDS_OWNER}
    ),
    OpState.PLACED: frozenset({OpState.COMMITTED, OpState.NEEDS_OWNER}),
    OpState.ROLLING_BACK: frozenset({OpState.ROLLED_BACK, OpState.NEEDS_OWNER}),
    OpState.NEEDS_OWNER: frozenset({OpState.RUNNING, OpState.ROLLING_BACK}),
    OpState.COMMITTED: frozenset(),
    OpState.ROLLED_BACK: frozenset(),
}

STEP_NEXT: dict[StepState, frozenset[StepState]] = {
    StepState.PENDING: frozenset(
        {StepState.SENT, StepState.VERIFIED, StepState.FAILED, StepState.SKIPPED}
    ),
    StepState.SENT: frozenset({StepState.VERIFIED, StepState.FAILED, StepState.SKIPPED}),
    StepState.FAILED: frozenset({StepState.SENT, StepState.SKIPPED}),
    StepState.VERIFIED: frozenset(),
    StepState.SKIPPED: frozenset(),
}
"""``pending -> verified`` is a rerun that finds the file already where the
step puts it; ``failed -> sent`` is the owner's retry; ``sent -> skipped`` is
the owner giving up a PURGE whose trash may still land."""

FINISHED_OP_STATES: frozenset[OpState] = frozenset(
    state for state, following in OP_NEXT.items() if not following
)


class IllegalTransition(ValueError):
    """A state move that is not an edge of its table."""


def check_attempt_move(current: AttemptState, new: AttemptState) -> None:
    if new not in ATTEMPT_NEXT[AttemptState(current)]:
        raise IllegalTransition(f"attempt {current} -> {new}")


def check_op_move(current: OpState, new: OpState) -> None:
    if new not in OP_NEXT[OpState(current)]:
        raise IllegalTransition(f"op {current} -> {new}")


def check_step_move(current: StepState, new: StepState) -> None:
    if new not in STEP_NEXT[StepState(current)]:
        raise IllegalTransition(f"step {current} -> {new}")
