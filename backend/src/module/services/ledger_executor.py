"""Runs a ledger op: writes it whole first, then moves its files by ID and
believes only a read-back of each file.

Phase 1 (``open_op``), one queue turn and no network: the op (``planned``)
with every step, its claims on its slots and files, and the official names
its videos take (``official_target``). From ``running`` on the database
freezes the steps (``ledger_step_frozen_*``): nothing else may be touched.

Phase 2 (``run``), in the downloader lane: each cloud call out of the
queue, each state change in a short turn after it. A step is ``verified``
only when ``stat`` of its own file reads it live at the step's folder and
name (``LedgerRepository.verify_step``); what a write answered is never
believed. PikPak moves in the background (1–2 s) and gives a move onto a
taken name ``name(1).ext`` (``u2-pikpak-contract.md``), so:

* a move into a shared folder (a Season folder or its ``.versions/``)
  first lists that folder in full; another file under the step's name, or
  for an official video another video of the same stem, stops the step
  ``name_taken`` and the op ``needs_owner``: nothing is overwritten, and
  the other file is never touched. A listing that is not full waits;
* one write per file at a time: PikPak promises no order among
  accepted writes and moves by file ID, so a write sent again while
  an earlier one may land could land after a later step and take the file
  out of where the ledger put it. Each file has at most one write open
  (``_Writes.open``), recorded before the call, and each call goes on the
  wire once (``CloudDrive``). It closes only on proof that it can move the
  file no more (``_spent``): the drive refused it, it never left
  (``WriteNotSent``), the drive answered 401 (``WriteUnauthorized``), the
  file is gone for good, or a read shows it landed (``_lands``) while that
  read is proof: the ledger knows the write went out once and nothing
  else has been shown moving the file. A write from before writes went
  out once (no ``@``), an op stopped for the owner with it open and a read
  that caught the file where neither the write nor the place it was sent
  from explains (``_strays``: someone else moved it) take that proof away
  for good (``unproven``): a later read of the file where the write was
  going may be the owner's move while the write still waits at PikPak.
  While a write is open nothing of the file is sent and its step is never
  verified: the file is read again after each of ``SETTLE_DELAYS``, then
  the next pass reads it again. After ``PASSES_FOR_OWNER`` passes in a row
  without the landing the op stops for the owner (``write_unconfirmed``)
  with the step still ``sent``: retry only reads it again, nothing rolls
  it back, and the tick takes that retry itself only once the write is
  spent (``resume_spent``), which after the stop means the file gone for
  good. A file not visible is waited for the same way;
* a file read in the shared folder under another name (``(1)``),
  somewhere the step did not put it, trashed or gone, stops the op
  ``needs_owner`` with what the read showed on the file's row;
* a file the op takes from the inbox moves only while it is still under
  its attempt's inbox folder and that folder is still in ``<inbox>/a``:
  before the first call that takes it from there, the attempt's folder is
  read up to ``<inbox>/a`` (``inbox.folder_place``, once per ``run``) and
  the file up its parent chain to it (``is_under``). A file the owner's
  folder move took out of the inbox (its own parent ID unchanged), the
  numbered folder ``<inbox>/a/<id>`` itself moved out included, stops
  ``moved_elsewhere``, and a place a read cannot tell waits; never moved
  out of the owner's folder;
* a file is renamed only inside the op's own ``ops/<op>/prepared/`` (or
  ``recovery/``): a step into a shared folder whose file has another name
  takes it through ``prepared/`` first, since a move keeps the name.

The step that puts a video official in a slot is where the slot switches
to it: in the same turn the slot's member bound to the file (made with the
op) becomes active and the official name the slot reserved becomes its
current one; the op is ``placed``. The op is ``committed`` only once every
required step is verified (the release's other videos on ``.versions/``
too), and only then is the attempt's torrent marked renamed, and only when
no video of the attempt is left in the inbox (a PLACE only). Subtitles are
never required and move after every video: one that cannot move ends
``failed`` (``subtitle_failed: ...``) and stops nothing. A subtitle whose
write the drive refused fails ``subtitle_failed: write_refused``; a write
the drive accepted that lands late (``move_lag``), or one it never answered
(``WriteOutcomeUnknown``: a timeout, a lost answer) that may land late, is
open as a video's is: waited for, ``sent``, and read again on the next
pass, and it stops the op as a video's does, so the file is never another
op's while it is open.

A trash step (REJECT, PURGE) is verified only when ``stat`` of its file
reads it ``trashed`` or ``confirmed_gone``; it trashes only a file still
where the op found it (a file the owner moved elsewhere stops
``moved_elsewhere``). An untrash step (the owner taking a rejected release
back) is verified only when the file reads live at the step's folder and
name; a name another file holds there stops it ``name_taken`` before it is
sent.

An old video the owner bound (``origin='owner_confirmed'``, U6) is touched
only within the season scope its confirm approved
(``services/legacy_scope.py``): before the op's first write, and again
before the write that takes it from the library, the folder it is in is
read up its parent chain by IDs and must still be the confirmed Season
folder (or its ``.versions/``) at the confirmed path, with the season's
rules naming that path alone. Otherwise a PURGE skips it, left to the owner,
and any other op stops ``left_confirmed_season`` with nothing of it sent; a
chain that cannot be read waits. While an op holds such a video, every move
or rename of the op (the new video into the Season folder, the old one on
to ``.versions/``, a compensation the owner's ``rollback`` or a lost new
video started, a run, a retry or a recovery after a restart alike) first
reads the confirmed Season folder by its ID up its chain, after every other
read of the step (the name check's listing included) and right before the
write is sent: it must still be at the confirmed path, with the account and
the season's rules agreeing. Otherwise the op stops ``left_confirmed_season``
with no new write sent and is never rolled back by itself; a chain that
cannot be read waits. The owner's ``rollback`` makes the same check before
it starts: refused ``left_confirmed_season`` (or ``season_unreadable``),
the op left as it was. A write already sent is only read back first, as for
any op. The check and the write are separate cloud calls: it narrows the
window, it does not close it.

An owner's ``legacy-fill`` (an op with ``season_scope``) holds no bound old
video, yet each of its writes (a run, a retry or a recovery after a restart
alike) first lists the Season folder the fill approved in full and reads it
by its ID up its chain (``_fill_held``). The folder must hold nothing
``fill_blocks`` names: the official name, a video or unknown file of its
stem, another video of the episode, or a subtitle of the official name. It
must still be at the approved path, with the account and the season's rules
agreeing. Otherwise the step stops with that code or
``fill_season_changed``, nothing sent, and the video stays in the inbox or
``prepared/``. A read that cannot tell waits. A file dropped after that
check is not seen: it is never overwritten or deleted, but a video of the
stem under another extension may then sit beside the new one (a known
limit).

The same read comes before the fill's first write of all: the op's own
``prepared/`` folder is made only once it passes (``_start``), so a fill
still ``planned`` (its folder refused, or a restart before it) that is
stopped or waits has written nothing; a fill stopped there goes
``needs_owner`` with no folder, and the owner's retry makes it after the
read passes. A fill is told by its op, not only by ``season_scope``: a
PLACE the owner started that moves a video under the official name
(``_fill_of``; the other owner PLACEs, ``plan_subtitles`` and
``plan_shelve``, move subtitles alone or a video to ``.versions/`` only,
and a tidy's PLACE is ``auto``). A fill whose scope is missing (an op of 9c184671, opened
before migration 0022) or cannot be read has no approved folder to read
again: before each new write it stops ``fill_scope_missing``, nothing sent,
every time; the scope is never guessed from the folder as it is now. A
write already sent is still read back and may land and commit.

A REPLACE, SWITCH or RESTORE (an op that moves the official video to its
``recovery/`` folder) first lists the Season folder: a video of the
official name's stem that is neither the op's outgoing nor its incoming
video stops the op ``name_taken`` before the official video moves. When
the step that puts the new video official then fails before its move was
ever sent (the name was taken meanwhile), the drive refused every write of
it, or it reads the new video trashed or gone, the op rolls back by itself
(``rolling_back``): one compensating
step per file the op moved (``add_compensation``, the database lets it
name only a file already in the op) puts each back where the op found it,
the old official video last, into the Season folder under its old name.
Every compensation verified, the op is ``rolled_back``; one that cannot
move (a name another file took meanwhile) stops the op ``needs_owner``
with the old video safe in ``recovery/``. The owner may then ``retry``
(failed steps are read back and sent again) or ``rollback`` an op that
has not put its new video official yet and no write of which may still
land (``writes_may_land``).

A database write an op's end depends on (a file's place, its slot, member
and official name, the claims, the torrent, a step marked ``sent``) that
changed fewer rows than it names, with no error, rolls its turn back and
stops the op ``needs_owner`` (``ledger_write_lost``, ``_write_lost``), its
steps as they were: nothing is sent and nothing rolls back by itself. The
owner's ``retry`` reads each file first and only writes what is missing for
one that is already in place.

A refused write fails its step at once: no other write of the file is open
when one is sent, so none may land. A required step stops the op for the
owner, in ``running``, ``placed`` or ``rolling_back``; a subtitle fails
alone. A write that never left, or that the drive answered 401, is sent
again on the next pass.

``recover_running_ops`` runs every ``planned``, ``running``, ``placed`` and
``rolling_back`` op of the drive's account again from what the cloud
shows: a step sent before a crash is read back first and verified where it
landed, and its write stays open until a read shows it landed, so a rerun
never sends a file's write twice. An op ``needs_owner`` waits for the
owner, but one stopped ``write_unconfirmed`` goes on once its write is
spent.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from enum import Enum
from typing import Optional, Union

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.inbox_paths import clean_cloud_path, inbox_path
from module.domain.ledger_plan import OpPlan
from module.domain.ledger_states import (
    AttemptState,
    CloudOrigin,
    FileKind,
    MemberDisposition,
    OpKind,
    OpState,
    OpTrigger,
    Placement,
    Seen,
    StepAction,
    StepState,
)
from module.domain.legacy_binding import (
    Expected,
    FillBlock,
    FillScope,
    ListedFile,
    OutOfScope,
    fill_blocks,
    out_of_scope,
)
from module.domain.media_types import file_kind, known_extension, stem_key
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    VersionSwap,
)
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp, LedgerStep
from module.domain.models.torrent import Torrent
from module.domain.relocate import Relocation
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.ledger import LedgerRepository, LedgerWriteLost, Position
from module.repositories.torrent import TorrentRepository
from module.services.downloader.cloud_drive import (
    CloudDrive,
    DriveError,
    FileStat,
    WriteNotSent,
    WriteOutcomeUnknown,
    WriteUnauthorized,
)
from module.services.inbox import IN_INBOX, PLACE_UNKNOWN, folder_place
from module.services.legacy_scope import (
    approved_scope,
    chain_of_file,
    folder_chain,
    season_rule_paths,
)
from module.services.relocate import commit_relocation, restore_relocation

logger = logging.getLogger(__name__)

SETTLE_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0)
"""Seconds between the reads of a file after a move or rename was sent:
PikPak's ``batchMove`` takes effect 1–2 s after it answers."""

NAME_TAKEN = "name_taken"
SUBTITLE_FAILED = "subtitle_failed"
FILE_LOST = "file_lost"
MOVED_ELSEWHERE = "moved_elsewhere"
LEFT_LIBRARY = "left_library"
LEDGER_REFUSED = "ledger_refused"
LEDGER_WRITE_LOST = "ledger_write_lost"
"""The ``error_code`` of an op stopped because the database did not keep a
write (``LedgerWriteLost``, or ``StaleDataError`` of a row the session
flushed): the files are where the last read found them, only their record
is missing. A step it stopped in stays ``sent``, so the op is only retried."""
UNSUPPORTED = "unsupported_action"
WRITE_REFUSED = "write_refused"
NOT_ROLLED_BACK = "not_rolled_back"
RESTORED_BY_OWNER = "restored_by_owner"
"""The ``error_code`` of a version swap from before the ledger whose
retired file the owner's RESTORE op (``legacy_swap_id``) put back."""
EVERY_WRITE_REFUSED = "every_write_refused"
"""In a step's detail while the drive refused every write of it so far
(``_Writes``). It stays through a stop and the owner's retry; only then may
the step's official move compensate."""
WRITES_MAY_LAND = "writes_may_land"
"""In a failed step's detail when it stopped with a write of it open
(``_Writes.open``): a step of an op from before writes were kept open. The
owner may retry the op, never roll it back."""
WRITE_UNCONFIRMED = "write_unconfirmed"
"""The ``error_code`` of an op stopped for the owner after
``PASSES_FOR_OWNER`` passes in a row read the file of a step whose open
write (``_Writes.open``) had not landed: the step stays ``sent``, so the op
is only retried (read again), never rolled back; its write is ``unproven``
from then on."""
LEFT_SCOPE = "left_confirmed_season"
"""A step's stop code: the old video the owner bound is no longer in the
Season folder its confirm approved, at that path, or the season's rules
changed; no new write was sent."""
FILL_LEFT_SEASON = "fill_season_changed"
"""A step's stop code in an owner's ``legacy-fill``: the Season folder the
fill approved (``ledger_op.season_scope``), read by its ID up its chain, is
no longer at the approved path, or the account or the season's rules
changed; no new write was sent and the video stays where the op last put it
(the inbox or its ``prepared/``)."""
FILL_SCOPE_MISSING = "fill_scope_missing"
"""A step's stop code in an owner's ``legacy-fill`` that keeps no readable
approved Season folder (``ledger_op.season_scope`` empty or unreadable: an
op of the unreleased 9c184671): no new write is ever sent for it, a retry
stops the same way, and nothing guesses the scope from the folder now."""
SEASON_UNREADABLE = "season_unreadable"
"""The owner's ``rollback`` refused: the Season folder an old video the
owner bound was confirmed in cannot be read now; nothing was sent, the op
waits as it was."""
DESTINATION_MOVED = "destination_moved"
"""A RELOCATE's stop code: a folder the op puts files in (the new Season
folder or its ``.versions/``), read by its ID up its chain, is no longer at
the path the edit names (``Relocation.destination``). No file is moved into
it and the op does not commit; the owner puts the folder back and retries,
or rolls the op back."""
PASSES_FOR_OWNER = 4
"""Passes in a row (a tick, an owner's action) that end with a step's open
write not landed after every settle read, after which the op stops for the
owner (``WRITE_UNCONFIRMED``). Never taken for proof that the write will not
land: it only shows the op to the owner."""

ROLLBACK_KINDS: frozenset[OpKind] = frozenset({OpKind.REPLACE, OpKind.SWITCH, OpKind.RESTORE})
"""Ops that move the official video to ``recovery/`` and may roll back."""


def discardable(op: LedgerOp, steps: Collection[LedgerStep], kinds: Mapping[int, FileKind]) -> bool:
    """Whether the owner may discard a stopped op (``LedgerExecutor.rollback``
    with ``discard``): a PLACE that moves a video (the tidy's, an owner's
    ``legacy-fill`` or shelve: every file of it came from the inbox; never
    ``retry-subtitles``, which moves subtitles alone) for one episode, whose
    video is not official yet, with no rollback begun and no write that may
    still land."""
    if OpKind(op.kind) is not OpKind.PLACE:
        return False
    rows = [_Step.of(s) for s in steps]
    slots = {s.target_slot_id for s in rows if s.target_slot_id is not None}
    return (len(slots) == 1 and any(kinds[s.file_ref] is FileKind.VIDEO for s in rows)
            and not any(not s.original for s in rows)
            and not any(s.activates(kinds[s.file_ref]) and s.state is StepState.VERIFIED for s in rows)
            and not writes_may_land(steps))


_RUNNABLE: frozenset[OpState] = frozenset({OpState.RUNNING, OpState.PLACED, OpState.ROLLING_BACK})
_IN_LIBRARY: frozenset[Placement] = frozenset({Placement.OFFICIAL, Placement.SHELF})


class _NoScope:
    """An owner's ``legacy-fill`` with no readable approved Season folder."""


NO_SCOPE = _NoScope()
_Fill = Union[FillScope, _NoScope]


def _fill_of(op: LedgerOp, steps: Collection["_Step"], kinds: Mapping[int, FileKind]) -> Optional[_Fill]:
    """What an owner's ``legacy-fill`` must read before each new write: the
    ``FillScope`` it kept, ``NO_SCOPE`` when that is missing or unreadable;
    None for any other op. A fill is a PLACE the owner started that moves a
    video under the official name (``plan_fill``): the other owner PLACEs
    move subtitles alone (``plan_subtitles``) or a video to ``.versions/``
    only (``plan_shelve``), and a tidy's PLACE is ``auto``, before 9c184671
    as now, so a fill of 9c184671 without ``season_scope`` is still told."""
    if op.season_scope is not None:
        return FillScope.read(op.season_scope) or NO_SCOPE
    if OpKind(op.kind) is OpKind.PLACE and OpTrigger(op.trigger) is OpTrigger.OWNER and any(
            s.original and kinds.get(s.file_ref) is FileKind.VIDEO and s.to_placement is Placement.OFFICIAL
            for s in steps):
        return NO_SCOPE
    return None


@dataclass(frozen=True)
class Reservation:
    """An official name an op's video takes in a Season folder."""

    season_folder_id: str
    official_name: str
    slot_id: int


class OpRefused(Exception):
    """``open_op_in_turn`` found a slot, a file or a name another's; the
    caller rolls its turn back."""


_MAY_LAND = re.compile(r"may_land=([^\s;()]*)")
_OPEN = re.compile(r"open=(\??)([^\s;()@]*)(@[^\s;()]*)?")
_WAITS = re.compile(r"waits=(\d+)")
_NONE = "none"
_ANY = "*"
_UNPROVEN = "?"


@dataclass(frozen=True)
class _Writes:
    """What a step's detail says of its writes so far, kept across passes,
    crashes, a stop and the owner's retry. A step sends up to three
    segments of writes, each read back before the next is sent: a hop into
    ``prepared/``, a rename there, the move to its folder (``hop:<folder>``,
    ``rename:<folder>``, ``move:<folder>``; ``trash``, ``untrash``).

    ``open``: the one write of the file that may still land. It is recorded
    before the call, and closed only by proof that it cannot land any more
    (``_spent``). A write the drive accepted, one it never answered
    (``WriteOutcomeUnknown``) and one a crash cut off stay open, whatever a
    read before it lands shows and however long it takes. No write of the
    file is sent while one is open (``_open_write``): PikPak moves by file ID
    in the background with no promise of order, so a second write could
    land after a later step and move the file out of where the ledger put
    it. ``sent_from`` (``open=<segment>@<folder>``): the folder the file
    read in when the write was sent (empty for an untrash); written only
    since each write goes on the wire once. ``unproven`` (``open=?...``):
    a read of the file where the write goes is no proof that it landed,
    for good: the write is from before ``@`` (``*``: from before writes
    were kept open, any number of them may be queued; no ``@``: one the
    transport may have sent again after a new login), its op stopped for
    the owner with it open, or a read caught the file where neither the
    write nor ``sent_from`` explains (``_strays``).

    ``may_land``: the segments with a write the drive did not refuse (it
    may have landed or may still land); empty while the drive refused every
    write (``EVERY_WRITE_REFUSED``). ``waits``: passes in a row that ended
    with ``open`` not landed."""

    may_land: frozenset[str] = frozenset()
    open: Optional[str] = None
    waits: int = 0
    sent_from: Optional[str] = None
    unproven: bool = False

    @classmethod
    def read(cls, state: StepState, detail: Optional[str]) -> "_Writes":
        if state in (StepState.PENDING, StepState.VERIFIED, StepState.SKIPPED):
            return cls()
        text = detail or ""
        found = _MAY_LAND.search(text)
        if found is not None:
            may_land = frozenset(s for s in found.group(1).split(",") if s)
        elif EVERY_WRITE_REFUSED in text:
            may_land = frozenset()
        else:
            may_land = frozenset({_ANY})
        opened = _OPEN.search(text)
        sent_from: Optional[str] = None
        if opened is not None:
            open_write = None if opened.group(2) in ("", _NONE) else opened.group(2)
            if opened.group(3) is not None:
                sent_from = opened.group(3)[1:]
            unproven = open_write is not None and (opened.group(1) == _UNPROVEN or sent_from is None)
        else:
            open_write = _ANY if state is StepState.SENT and may_land else None
            unproven = open_write is not None
        count = _WAITS.search(text)
        return cls(may_land, open_write, int(count.group(1)) if count else 0,
                   sent_from if open_write is not None else None, unproven)

    @property
    def every_write_refused(self) -> bool:
        return not self.may_land

    def text(self) -> str:
        head = EVERY_WRITE_REFUSED if self.every_write_refused else "may_land=" + ",".join(sorted(self.may_land))
        if self.open is None:
            opened = _NONE
        else:
            sent = f"@{self.sent_from}" if self.sent_from is not None else ""
            opened = f"{_UNPROVEN if self.unproven else ''}{self.open}{sent}"
        text = f"{head}; open={opened}"
        return f"{text}; waits={self.waits}" if self.waits else text

    def closed(self) -> "_Writes":
        return _Writes(self.may_land)


def _lands(segment: str, found: FileStat, step: "_Step") -> bool:
    """Whether ``found`` shows what the write ``segment`` of ``step`` does
    done: a move or hop, the file in its folder under any name, ``(1)``
    included; a rename, under the step's name; a trash, trashed; an
    untrash, live in the step's folder. Never for ``*``: no segment known."""
    action, _, to = segment.partition(":")
    if segment == _ANY:
        return False
    if action == "trash":
        return found.seen is Seen.TRASHED
    if found.seen is not Seen.LIVE or found.entry is None:
        return False
    parent, name = found.position
    if action == "untrash":
        return parent == step.to_parent_id
    if action == "rename":
        return name == step.to_name
    return parent == to


def _spent(writes: _Writes, found: FileStat, step: "_Step") -> bool:
    """Whether the read ``found`` proves the open write of ``writes`` can
    move the file no more: the file is gone for good, or the write is not
    ``unproven`` and ``found`` shows it landed (it went on the wire once
    and a write lands once). An unproven write closes only with the file
    gone: nothing PikPak answers says a queued write was dropped."""
    if found.seen is Seen.CONFIRMED_GONE:
        return True
    return not writes.unproven and _lands(writes.open, found, step)


def _strays(writes: _Writes, found: FileStat, step: "_Step") -> bool:
    """Whether ``found`` shows the file where neither its open write nor
    the place it was sent from (``sent_from``) puts it: someone else moved
    it while the write may still land. A trash or untrash: live anywhere
    else; a move, hop or rename: trashed, or live in another folder. Not
    known (False) for a write with no ``sent_from``."""
    if writes.open is None or found.seen in (Seen.NOT_VISIBLE, Seen.CONFIRMED_GONE):
        return False
    action = writes.open.partition(":")[0]
    if action == "untrash":
        return found.seen is Seen.LIVE and not _lands(writes.open, found, step)
    if writes.sent_from is None or _lands(writes.open, found, step):
        return False
    if found.seen is not Seen.LIVE or found.entry is None:
        return action != "trash"
    return found.position[0] != writes.sent_from


@dataclass(frozen=True)
class _Sent:
    """The drive's answer to one write: ``error`` when the call raised;
    ``refused`` when it refused it (a ``DriveError`` that is neither
    ``WriteOutcomeUnknown``, ``WriteNotSent`` nor ``WriteUnauthorized``);
    ``unsent`` when it never left or the drive applied nothing of it for
    want of a login (``WriteNotSent``, ``WriteUnauthorized``): it may be
    sent again. Either way nothing of it lands."""

    error: Optional[DriveError] = None
    refused: bool = False
    unsent: bool = False


class _Outcome(str, Enum):
    DONE = "done"
    WAIT = "wait"
    OWNER = "owner"


@dataclass(frozen=True)
class _Step:
    """A step as one turn read it (no ORM object crosses a turn)."""

    id: int
    seq: int
    file_ref: int
    action: StepAction
    from_parent_id: Optional[str]
    to_parent_id: Optional[str]
    to_name: Optional[str]
    to_placement: Placement
    target_slot_id: Optional[int]
    required: bool
    state: StepState
    compensates: Optional[int] = None
    from_name: Optional[str] = None

    @classmethod
    def of(cls, row: LedgerStep) -> "_Step":
        return cls(row.id, row.seq, row.file_ref, StepAction(row.action), row.from_parent_id, row.to_parent_id,
                   row.to_name, Placement(row.to_placement), row.target_slot_id, bool(row.required),
                   StepState(row.state), row.compensates, row.from_name)

    @property
    def original(self) -> bool:
        return self.compensates is None

    def activates(self, kind: FileKind) -> bool:
        """The step that puts a video official in its slot."""
        return (self.original and kind is FileKind.VIDEO and self.to_placement is Placement.OFFICIAL
                and self.target_slot_id is not None)


@dataclass(frozen=True)
class _File:
    id: int
    file_id: str
    kind: FileKind
    inbox_folder_id: Optional[str] = None
    """The attempt's inbox folder, while the file is ``inbox``."""
    op_folders: frozenset[str] = frozenset()
    """The ``prepared/`` and ``recovery/`` folders of the ops that had a
    step of this file: an ``inbox`` file a step left there (a subtitle
    whose move failed after its rename) is still AutoBangumi's."""
    placement: Optional[Placement] = None
    """Where the ledger had the file when the turn read it."""
    confirmed: bool = False
    """An old video the owner bound (U6): touched only within its season scope."""


@dataclass(frozen=True)
class _Stop:
    code: str
    detail: str
    found: Optional[FileStat] = None


Prepare = Callable[[LedgerRepository, int], Awaitable[bool]]


def _was(kind: OpKind, first: _Step, steps: Sequence[_Step] = ()) -> Placement:
    """Where a file was when the op opened, from the op's kind and the
    file's first step: a file the op takes to ``recovery/`` was official;
    the video a SWITCH or RESTORE makes official came from the shelf; a
    REPLACE or PLACE takes its files from the inbox. A RELOCATE moves a file
    and keeps its placement: where its second step (``steps``) puts it."""
    if kind is OpKind.RELOCATE:
        later = [s for s in steps if s.original and s.file_ref == first.file_ref and s.seq > first.seq]
        return later[0].to_placement if later else first.to_placement
    if first.to_placement is Placement.RECOVERY:
        return Placement.OFFICIAL
    if kind in (OpKind.SWITCH, OpKind.RESTORE):
        return Placement.SHELF
    return Placement.INBOX


class OwnerRefused(Exception):
    """An owner action (``retry``, ``rollback``) the op's state does not allow."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def writes_may_land(steps: Collection[LedgerStep]) -> bool:
    """Whether a write of an op's steps may still land: a step ``sent``, or
    one that stopped for the owner with ``WRITES_MAY_LAND``. The owner may
    then retry the op, never roll it back."""
    return any(StepState(s.state) is StepState.SENT
               or (StepState(s.state) is StepState.FAILED and WRITES_MAY_LAND in (s.detail or ""))
               for s in steps)


async def folder_under_root(drive: CloudDrive, folder_id: Optional[str], root: str) -> Optional[bool]:
    """Whether the folder ``folder_id`` is ``root`` or below it, read up
    its parent chain to the drive's root; None when a link of it is not
    visible or the chain is deeper than the limit. A link that is
    trashed, gone or not a folder is not under it."""
    chain = await folder_chain(drive, folder_id)
    if chain is None:
        return None
    if chain.broken:
        return False
    path = chain.path
    return path == root or path.startswith(root.rstrip("/") + "/")


class LedgerExecutor:
    """Opens and runs ledger ops of one drive's account."""

    def __init__(
        self,
        session: AsyncSession,
        drive: CloudDrive,
        *,
        library_path: str,
        inbox: Optional[str] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        settle_delays: Sequence[float] = SETTLE_DELAYS,
    ):
        self.session = session
        self.drive = drive
        self.repo = LedgerRepository(session)
        self.library = clean_cloud_path(library_path)
        self.inbox = inbox_path(library_path, inbox)
        self.sleep = sleep
        self.settle_delays = tuple(settle_delays)
        self._places: dict[str, str] = {}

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

    # Phase 1

    async def open_op(
        self,
        plan: OpPlan,
        *,
        positions: Mapping[int, Position],
        reservations: Collection[Reservation] = (),
        prepare: Optional[Prepare] = None,
        shown_slot_version: Optional[int] = None,
    ) -> Optional[int]:
        """Write the op, its steps, its claims and its official names in one
        turn; its ID, or None with nothing written when a slot, a file or a
        name is another's, or ``prepare`` (the caller's own writes in the
        same turn, given the repository and the op's ID) says no."""
        try:
            async with self._turn():
                return await self.open_op_in_turn(plan, positions=positions, reservations=reservations,
                                                  prepare=prepare, shown_slot_version=shown_slot_version)
        except OpRefused as refused:
            logger.info("[ledger] op not opened: %s", refused)
            return None

    async def open_op_in_turn(
        self,
        plan: OpPlan,
        *,
        positions: Mapping[int, Position],
        reservations: Collection[Reservation] = (),
        prepare: Optional[Prepare] = None,
        shown_slot_version: Optional[int] = None,
    ) -> int:
        """``open_op`` inside the caller's queue turn. Raises ``OpRefused``;
        the caller then rolls the turn back."""
        for r in reservations:
            if not await self.repo.reserve_official_target(
                self.drive.account_key, r.season_folder_id, stem_key(r.official_name), r.slot_id
            ):
                raise OpRefused(f"the official name {r.official_name!r} is another slot's")
        op = await self.repo.open_op(plan, account_key=self.drive.account_key, positions=positions,
                                     shown_slot_version=shown_slot_version)
        if op is None:
            raise OpRefused("a slot or a file is another op's")
        if prepare is not None and not await prepare(self.repo, op.id):
            raise OpRefused("the caller refused the op")
        return op.id

    # Phase 2

    async def recover_running_ops(self) -> None:
        """Run again every unfinished op of this account the owner is not
        asked about, oldest first; an op stopped only for a write that may
        still land (``WRITE_UNCONFIRMED``) goes on once that write is spent
        (``resume_spent``)."""
        async with self._turn():
            mine = [op for op in await self.repo.unfinished_ops() if op.account_key == self.drive.account_key]
            ops = [op.id for op in mine if OpState(op.state) in (OpState.PLANNED, *_RUNNABLE)]
            unconfirmed = [op.id for op in mine
                           if OpState(op.state) is OpState.NEEDS_OWNER and op.error_code == WRITE_UNCONFIRMED]
        for op_id in ops:
            try:
                await self.run(op_id)
            except DriveError as e:
                logger.warning("[ledger] op %s waits: %s", op_id, e)
        for op_id in unconfirmed:
            try:
                await self.resume_spent(op_id)
            except DriveError as e:
                logger.warning("[ledger] op %s waits: %s", op_id, e)

    async def resume_spent(self, op_id: int) -> Optional[OpState]:
        """An op stopped ``WRITE_UNCONFIRMED`` goes on by itself, as the
        owner's ``retry`` would, once a read of each file with a write open
        proves that write spent by the rule a pass uses (``_spent``). The
        stop left the write unproven, so that is the file gone for good,
        never a read of it where the write goes; else it keeps waiting for
        the owner, nothing sent."""
        async with downloader_lane():
            async with self._turn():
                op = await self.repo.get_op(op_id)
                if (op is None or op.account_key != self.drive.account_key
                        or OpState(op.state) is not OpState.NEEDS_OWNER or op.error_code != WRITE_UNCONFIRMED):
                    return None if op is None else OpState(op.state)
                rows = await self.repo.steps(op_id)
                opened = [(_Step.of(r), _Writes.read(StepState.SENT, r.detail)) for r in rows
                          if StepState(r.state) is StepState.SENT]
                files = {f.id: f.file_id for f in await self.repo.files({s.file_ref for s, _ in opened})}
            for step, writes in opened:
                if writes.open is not None and not _spent(writes, await self.drive.stat(files[step.file_ref]), step):
                    return OpState.NEEDS_OWNER
        logger.info("[ledger] op %s: its open write can land no more; it goes on", op_id)
        try:
            return await self.retry(op_id)
        except OwnerRefused:
            async with self._turn():
                return OpState((await self.repo.get_op(op_id)).state)

    async def run(self, op_id: int) -> Optional[OpState]:
        """Carry the op as far as the cloud lets it now; its state after.
        None for an op of another account or none."""
        self._places = {}
        async with downloader_lane():
            async with self._turn():
                op = await self.repo.get_op(op_id)
                if op is None or op.account_key != self.drive.account_key:
                    return None
                state = OpState(op.state)
                steps = [_Step.of(s) for s in await self.repo.steps(op_id)]
                found = await self.repo.files({s.file_ref for s in steps})
                fill = _fill_of(op, steps, {f.id: FileKind(f.kind) for f in found})
                video = next((f.file_id for f in found if FileKind(f.kind) is FileKind.VIDEO), None)
                made = {Placement.PREPARED: op.prepared_folder_id, Placement.RECOVERY: op.recovery_folder_id}
            if state is OpState.PLANNED or (state is OpState.RUNNING and fill is not None):
                state = await self._start(op_id, steps, state, fill=fill, video=video, made=made)
            if state not in _RUNNABLE:
                return state
            try:
                return await self._steps(op_id)
            except (LedgerWriteLost, StaleDataError) as lost:
                return await self._write_lost(op_id, lost)

    async def _write_lost(self, op_id: int, lost: Exception) -> OpState:
        """A turn of the op was rolled back for a write the database did not
        keep: the op stops for the owner, its steps untouched."""
        logger.error("[ledger] op %s stops: a database write was lost: %s", op_id, lost)
        async with self._turn():
            state = OpState((await self.repo.get_op(op_id)).state)
            if state in _RUNNABLE:
                await self.repo.advance(op_id, state, OpState.NEEDS_OWNER, error_code=LEDGER_WRITE_LOST,
                                        error_detail=str(lost))
            return OpState((await self.repo.get_op(op_id)).state)

    # The owner's answers to an op that stopped

    async def retry(self, op_id: int) -> Optional[OpState]:
        """The owner fixed what stopped the op: its failed required steps
        are read back and sent again, a rollback goes on rolling back. Raises
        ``OwnerRefused`` unless the op is ``needs_owner``. A step still
        ``sent`` is only read again: its open write closes as ``_spent``
        says, so an op stopped ``write_unconfirmed`` stops again unless its
        file is gone for good. A retry the database did not keep whole
        leaves the op stopped as it was: a failed step never opened again
        would be passed over, and the steps after it sent."""
        async with downloader_lane():
            try:
                async with self._turn():
                    op = await self.repo.get_op(op_id)
                    if op is None or op.account_key != self.drive.account_key:
                        raise OwnerRefused("op_not_found", str(op_id))
                    if OpState(op.state) is not OpState.NEEDS_OWNER:
                        raise OwnerRefused("op_not_waiting", OpState(op.state).value)
                    rows = await self.repo.steps(op_id)
                    rolling = any(r.compensates is not None for r in rows)
                    for row in rows:
                        if StepState(row.state) is StepState.FAILED and row.required and (
                                (row.compensates is not None) is rolling):
                            if not await self.repo.advance_step(row.id, StepState.FAILED, StepState.SENT,
                                                                detail=f"owner retry after: {row.detail or ''}"):
                                raise LedgerWriteLost(f"step {row.seq} was not opened again")
                    if not await self.repo.advance(op_id, OpState.NEEDS_OWNER,
                                                   OpState.ROLLING_BACK if rolling else OpState.RUNNING,
                                                   error_code=None, error_detail=None):
                        raise LedgerWriteLost("the op was not opened again")
            except LedgerWriteLost as lost:
                logger.error("[ledger] op %s stays stopped, its retry was not saved: %s", op_id, lost)
                return OpState.NEEDS_OWNER
            logger.info("[ledger] op %s: the owner retries it", op_id)
            return await self.run(op_id)

    async def rollback(self, op_id: int, *, discard: bool = False) -> Optional[OpState]:
        """The owner puts back what an op that stopped moved: the old
        official video from ``recovery/`` into the Season folder under its
        old name, the new release back to the inbox. Only a REPLACE, SWITCH
        or RESTORE whose new video is not official yet and with no write
        that may still land (``writes_may_land``); raises ``OwnerRefused``
        otherwise. An op holding an old video the owner bound rolls back
        only while that video's confirmed Season folder, read by its ID up
        its chain, still holds its scope: refused ``left_confirmed_season``
        when it does not, ``season_unreadable`` when it cannot be read now,
        nothing sent and the op left as it was.

        ``discard``: the owner gives up a stopped PLACE (``discardable``):
        its files go back to the inbox the same way, and in the turn that
        starts the rollback each is bound to its episode and each video's
        member waits for the owner again (``_park``), so no tidy places them
        again, however the rollback ends."""
        async with downloader_lane():
            async with self._turn():
                kind, steps, lost, bound = await self._may_roll_back(op_id, discard=discard)
            for ref, file_id in bound:
                reason = await self._season_reason(ref)
                if reason is OutOfScope.NOT_VISIBLE:
                    raise OwnerRefused(SEASON_UNREADABLE, f"the Season folder the confirm of the old video "
                                                          f"{file_id} approved cannot be read now; nothing was sent")
                if reason is not None:
                    raise OwnerRefused(LEFT_SCOPE, f"{reason.value}: the Season folder the confirm of the old "
                                                   f"video {file_id} approved is not where it was; nothing was sent")
            async with self._turn():
                kind, steps, lost, _ = await self._may_roll_back(op_id, discard=discard)
                await self.repo.advance(op_id, OpState.NEEDS_OWNER, OpState.ROLLING_BACK,
                                        error_code=None, error_detail=None)
                await self._compensate(op_id, kind, steps, lost)
                if discard:
                    await self._park(steps)
            logger.info("[ledger] op %s: the owner rolls it back", op_id)
            return await self.run(op_id)

    async def _may_roll_back(self, op_id: int, *, discard: bool = False
                             ) -> tuple[OpKind, list[_Step], set[int], list[tuple[int, str]]]:
        """Inside a turn: the op's kind, steps, files read lost and the old
        videos the owner bound (ledger id, file ID) when the owner may roll
        it back now; raises ``OwnerRefused`` otherwise."""
        op = await self.repo.get_op(op_id)
        if op is None or op.account_key != self.drive.account_key:
            raise OwnerRefused("op_not_found", str(op_id))
        if OpState(op.state) is not OpState.NEEDS_OWNER:
            raise OwnerRefused("op_not_waiting", OpState(op.state).value)
        rows = await self.repo.steps(op_id)
        if any(r.compensates is not None for r in rows):
            raise OwnerRefused("already_rolling_back", "retry it instead")
        found = await self.repo.files({r.file_ref for r in rows})
        kinds = {f.id: FileKind(f.kind) for f in found}
        lost = {f.id for f in found if Seen(f.seen) in (Seen.TRASHED, Seen.CONFIRMED_GONE)}
        steps = [_Step.of(r) for r in rows]
        bound = [(f.id, f.file_id) for f in found if CloudOrigin(f.origin) is CloudOrigin.OWNER_CONFIRMED]
        if discard:
            if not discardable(op, rows, kinds):
                raise OwnerRefused("cannot_discard", OpKind(op.kind).value)
            return OpKind(op.kind), steps, lost, bound
        if OpKind(op.kind) is OpKind.RELOCATE:
            if writes_may_land(rows):
                raise OwnerRefused("write_in_flight", "a move of this op may still land; retry it instead")
            return OpKind.RELOCATE, steps, lost, bound
        if OpKind(op.kind) not in ROLLBACK_KINDS:
            raise OwnerRefused("cannot_roll_back", OpKind(op.kind).value)
        if not any(s.original and s.to_placement is Placement.RECOVERY for s in steps):
            raise OwnerRefused("cannot_roll_back", "the op never moved an official video")
        if any(s.activates(kinds[s.file_ref]) and s.state is StepState.VERIFIED for s in steps):
            raise OwnerRefused("already_placed", "switch back to the old version instead")
        if writes_may_land(rows):
            raise OwnerRefused("write_in_flight", "a move of this op may still land; retry it instead")
        return OpKind(op.kind), steps, lost, bound

    async def _park(self, steps: list[_Step]) -> None:
        """Inside the turn that starts a discard's rollback: each file of the
        op is bound to the one episode it was for (``cloud_file.slot_id``,
        which a tidy never takes) and each video's member waits for the
        owner again, as when the tidy found the episode taken. A file back
        in the inbox is then a waiting release, never placed by itself."""
        slot_id = next(s.target_slot_id for s in steps if s.target_slot_id is not None)
        refs = sorted({s.file_ref for s in steps})
        await self.session.execute(
            update(CloudFile).where(CloudFile.id.in_(refs), CloudFile.slot_id.is_(None))
            .values(slot_id=slot_id).execution_options(synchronize_session=False))
        await self.session.execute(
            update(SlotMember).where(SlotMember.file_ref.in_(refs), SlotMember.slot_id == slot_id)
            .values(disposition=MemberDisposition.AWAITING_OWNER, kept_current_at=None,
                    file_state=MemberFileState.PENDING, cloud_file_id=None)
            .execution_options(synchronize_session=False))

    async def _compensate(self, op_id: int, kind: OpKind, steps: list[_Step], lost: Collection[int] = ()) -> None:
        """Inside a turn, the op ``rolling_back``: one compensating step per
        file an original step may have moved, back where the op found it,
        but a file read trashed or gone (``lost``: nothing to put back).
        Files that were official go back last, so the new video has left
        the Season folder before the old one returns."""
        rows = {r.id: r for r in await self.repo.steps(op_id)}
        if kind is OpKind.RELOCATE:
            await self._compensate_each(op_id, steps, rows, lost)
            return
        firsts: dict[int, _Step] = {}
        touched: set[int] = set()
        for s in steps:
            if not s.original:
                continue
            firsts.setdefault(s.file_ref, s)
            if s.state not in (StepState.PENDING, StepState.SKIPPED) and s.file_ref not in lost:
                touched.add(s.file_ref)
        order = sorted(touched, key=lambda ref: (_was(kind, firsts[ref]) is Placement.OFFICIAL, -firsts[ref].seq))
        for ref in order:
            first = firsts[ref]
            if await self.repo.add_compensation(rows[first.id], to_placement=_was(kind, first)) is None:
                raise DriveError(f"op {op_id}: the ledger refused a compensation of file {ref}")

    async def _compensate_each(self, op_id: int, steps: list[_Step], rows: Mapping[int, LedgerStep],
                               lost: Collection[int]) -> None:
        """A RELOCATE's compensation: one step per original step that may
        have moved its file, latest first. Every file leaves the new folder
        for ``prepared/``, under the staging name its first step gave it,
        before any goes back to the old one, so a shift inside one folder
        never meets its own files' names on the way back, in ``prepared/``
        or in the folder."""
        touched = [s for s in steps if s.original and s.state not in (StepState.PENDING, StepState.SKIPPED)
                   and s.file_ref not in lost]
        for step in sorted(touched, key=lambda s: -s.seq):
            placement = (Placement.PREPARED if step.to_placement is not Placement.PREPARED
                         else _was(OpKind.RELOCATE, step, steps))
            if await self.repo.add_compensation(rows[step.id], to_placement=placement) is None:
                raise DriveError(f"op {op_id}: the ledger refused a compensation of step {step.seq}")

    async def _start(self, op_id: int, steps: list[_Step], state: OpState, *, fill: Optional[_Fill],
                     video: Optional[str], made: Mapping[Placement, Optional[str]]) -> OpState:
        """Make the op's own folders (``prepared/`` for every op that moves
        a file: a file is renamed only there), then leave ``planned``: from
        here on its steps are frozen. An owner's ``legacy-fill`` (``fill``)
        first reads its approved Season folder as before any of its writes
        (``_fill_check``): a read that cannot tell leaves the op as it is,
        a stop takes it ``needs_owner`` with no folder made, and a ``running``
        fill the owner retried makes the folders it still lacks only once
        the read passes."""
        needed = [placement for placement in (Placement.PREPARED, Placement.RECOVERY)
                  if (any(s.to_placement is placement and s.to_parent_id is None for s in steps)
                      or (placement is Placement.PREPARED and any(s.action is StepAction.MOVE for s in steps)))
                  and (state is OpState.PLANNED or made[placement] is None)]
        if fill is not None and needed:
            step = next((s for s in steps if s.original and s.state in (StepState.PENDING, StepState.SENT)), None)
            if step is None:
                return state
            verdict = await self._fill_check(op_id, step, video, fill)
            if verdict is _Outcome.WAIT:
                return state
            if isinstance(verdict, _Stop):
                if state is OpState.PLANNED:
                    async with self._turn():
                        await self.repo.advance(op_id, OpState.PLANNED, OpState.RUNNING)
                await self._stop(op_id, step, verdict)
                async with self._turn():
                    return OpState((await self.repo.get_op(op_id)).state)
        for placement in needed:
            folder = await self.drive.ensure_folder(f"{self.inbox}/ops/{op_id}/{placement.value}")
            async with self._turn():
                if not await self.repo.set_op_folder(op_id, placement, folder):
                    raise DriveError(f"op {op_id} already names another {placement.value} folder")
        if state is not OpState.PLANNED:
            return state
        async with self._turn():
            await self.repo.advance(op_id, OpState.PLANNED, OpState.RUNNING)
            return OpState((await self.repo.get_op(op_id)).state)

    async def _steps(self, op_id: int) -> OpState:
        while True:
            async with self._turn():
                op = await self.repo.get_op(op_id)
                state = OpState(op.state)
                kind = OpKind(op.kind)
                steps = [_Step.of(s) for s in await self.repo.steps(op_id)]
                files = {f.id: _File(f.id, f.file_id, FileKind(f.kind), await self._inbox_of(f),
                                     await self._op_folders(f), Placement(f.placement),
                                     CloudOrigin(f.origin) is CloudOrigin.OWNER_CONFIRMED)
                         for f in await self.repo.files({s.file_ref for s in steps})}
                folders = (op.prepared_folder_id, op.recovery_folder_id)
                fill = _fill_of(op, steps, {ref: f.kind for ref, f in files.items()})
                rel = Relocation.read(op.relocation) if kind is OpKind.RELOCATE else None
                places = rel.destination if rel is not None else {}
            if state not in _RUNNABLE:
                return state
            rolling = state is OpState.ROLLING_BACK
            step = next((s for s in steps if s.original is not rolling
                         and s.state in (StepState.PENDING, StepState.SENT)), None)
            if step is None:
                if rolling:
                    return await self._rolled_back(op_id)
                if places:
                    held = await self._destination_held(op_id, places)
                    if held is not None:
                        async with self._turn():
                            return OpState((await self.repo.get_op(op_id)).state)
                return await self._commit(op_id, state)
            if not rolling and step.state is StepState.PENDING and step is next(s for s in steps if s.original):
                guarded = await self._guard_scope(op_id, kind, steps, files)
                if guarded is not None:
                    if guarded is _Outcome.DONE:
                        continue
                    async with self._turn():
                        return OpState((await self.repo.get_op(op_id)).state)
            if not rolling and step.state is StepState.PENDING and kind in ROLLBACK_KINDS and (
                    step is next(s for s in steps if s.original) or step.to_placement is Placement.RECOVERY):
                guarded = await self._guard_official(op_id, steps, files)
                if guarded is not None:
                    if guarded is _Outcome.DONE:
                        continue
                    async with self._turn():
                        return OpState((await self.repo.get_op(op_id)).state)
            bound = tuple(f for f in files.values() if f.confirmed)
            outcome = await self._step(op_id, step, steps, files[step.file_ref], folders, kind, bound,
                                       fill if step.original else None, places)
            if outcome is not _Outcome.DONE:
                async with self._turn():
                    return OpState((await self.repo.get_op(op_id)).state)

    async def _op_folders(self, f) -> frozenset[str]:
        if Placement(f.placement) is not Placement.INBOX:
            return frozenset()
        rows = await self.session.execute(
            select(LedgerOp.prepared_folder_id, LedgerOp.recovery_folder_id)
            .join(LedgerStep, LedgerStep.op_id == LedgerOp.id).where(LedgerStep.file_ref == f.id))
        return frozenset(folder for row in rows for folder in row if folder)

    async def _inbox_of(self, f) -> Optional[str]:
        if Placement(f.placement) is not Placement.INBOX or f.attempt_id is None:
            return None
        attempt = await self.session.get(DownloadAttempt, f.attempt_id)
        return None if attempt is None else attempt.inbox_folder_id

    async def _commit(self, op_id: int, state: OpState) -> OpState:
        """The op is ``committed``; in the same turn a PLACE, REPLACE or
        REJECT settles its attempt's torrent (``_project_torrent``), and a
        RESTORE of a swap from before the ledger notes the restore on that
        swap, whichever run finishes it."""
        async with self._turn():
            op = await self.repo.get_op(op_id)
            attempt_id, legacy_swap_id = op.attempt_id, op.legacy_swap_id
            kind = OpKind(op.kind)
            if not await self.repo.advance(op_id, state, OpState.COMMITTED):
                return OpState((await self.repo.get_op(op_id)).state)
            if kind in (OpKind.PLACE, OpKind.REPLACE, OpKind.REJECT) and attempt_id is not None:
                await self._project_torrent(attempt_id, placed_by_op=kind is not OpKind.REJECT)
            if kind is OpKind.RESTORE and legacy_swap_id is not None:
                await self._restored_by_owner(op_id, legacy_swap_id)
            if kind is OpKind.RELOCATE:
                await self._relocated(op, commit_relocation)
        logger.info("[ledger] op %s committed", op_id)
        return OpState.COMMITTED

    async def _restored_by_owner(self, op_id: int, swap_id: int) -> None:
        steps = [_Step.of(s) for s in await self.repo.steps(op_id)]
        files = {f.id: f.file_id for f in await self.repo.files({s.file_ref for s in steps})}
        put_back = ", ".join(sorted({files[s.file_ref] for s in steps if s.file_ref in files}))
        await self.session.execute(
            update(VersionSwap).where(VersionSwap.id == swap_id)
            .values(error_code=RESTORED_BY_OWNER,
                    error_detail=f"the owner put file {put_back} back (ledger op {op_id})")
            .execution_options(synchronize_session=False))

    async def _rolled_back(self, op_id: int) -> OpState:
        """Every compensation verified: the op is ``rolled_back``, the
        official names it reserved and never used are free again, and its
        attempt's torrent is settled if it only waited for this op."""
        async with self._turn():
            steps = [_Step.of(s) for s in await self.repo.steps(op_id)]
            kinds = {f.id: FileKind(f.kind) for f in await self.repo.files({s.file_ref for s in steps})}
            if not await self.repo.advance(op_id, OpState.ROLLING_BACK, OpState.ROLLED_BACK):
                return OpState((await self.repo.get_op(op_id)).state)
            op = await self.repo.get_op(op_id)
            if OpKind(op.kind) is OpKind.RELOCATE:
                await self._relocated(op, restore_relocation)
                logger.info("[ledger] op %s rolled back", op_id)
                return OpState.ROLLED_BACK
            for s in steps:
                if s.activates(kinds[s.file_ref]) and s.state is not StepState.VERIFIED and s.to_parent_id:
                    await self.repo.release_official_target(self.drive.account_key, s.to_parent_id,
                                                            stem_key(s.to_name or ""), s.target_slot_id)
            if OpKind(op.kind) in (OpKind.PLACE, OpKind.REPLACE) and op.attempt_id is not None:
                await self._project_torrent(op.attempt_id, placed_by_op=False)
        logger.info("[ledger] op %s rolled back", op_id)
        return OpState.ROLLED_BACK

    async def _relocated(self, op: LedgerOp, settle) -> None:
        """Inside the turn that finishes a RELOCATE: ``settle`` (commit or
        restore) the records its ``relocation`` names; a relocation that
        cannot be read refuses the turn."""
        rel = Relocation.read(op.relocation)
        if rel is None:
            raise DriveError(f"op {op.id} keeps no relocation it can read")
        await settle(self.session, op, rel)

    async def _project_torrent(self, attempt_id: int, *, placed_by_op: bool) -> None:
        """Inside the turn that ends an op: the attempt's torrent is renamed
        once no PLACE or REPLACE of the attempt is unfinished, no video of
        it is left in the inbox and one of its files is in the library (an
        attempt the owner rejected whole never is). An op that put nothing
        there (a REJECT, a rollback: not ``placed_by_op``) only ends the
        wait of the ops before it: it leaves a torrent already renamed, or
        one downloaded again since, as it is."""
        attempt = await self.session.get(DownloadAttempt, attempt_id, populate_existing=True)
        if attempt is None or attempt.torrent_id is None or await self.repo.placing_unfinished(attempt_id):
            return
        files = await self.repo.files_of_attempt(attempt_id)
        if any(FileKind(f.kind) in (FileKind.VIDEO, FileKind.UNKNOWN) and Placement(f.placement) is Placement.INBOX
               for f in files):
            return
        torrent = await self.session.get(Torrent, attempt.torrent_id, populate_existing=True)
        if torrent is None:
            return
        if not placed_by_op:
            newest = (await self.repo.newest_attempts([torrent.id]))[torrent.id]
            again = not torrent.downloaded or (newest.id != attempt_id and AttemptState(newest.state) not in (
                AttemptState.FAILED, AttemptState.ABANDONED))
            if again or torrent.renamed_at is not None:
                return
        placed = sum(Placement(f.placement) in (Placement.OFFICIAL, Placement.SHELF) for f in files)
        if placed:
            await TorrentRepository(self.session).mark_renamed(attempt.torrent_id, placed)

    async def _guard_official(self, op_id: int, steps: list[_Step], files: Mapping[int, _File]) -> Optional[_Outcome]:
        """Before the op's first move and before the official video goes to
        ``recovery/``: in the Season folder, by a full listing, only the
        op's own videos may hold the official name's stem. Another one
        stops the step that would put the new video there ``name_taken``,
        nothing of the Season folder touched; a listing that is not full
        waits. None when the name is the op's."""
        ours = {files[s.file_ref].file_id for s in steps if s.original}
        for act in [s for s in steps if s.activates(files[s.file_ref].kind) and s.state is not StepState.VERIFIED]:
            listing = await self.drive.children(act.to_parent_id)
            if not listing.exhaustive:
                logger.info("[ledger] op %s: %s is not listed in full; waiting", op_id, act.to_parent_id)
                return _Outcome.WAIT
            key = stem_key(act.to_name or "")
            for _, entry in listing.entries:
                if entry.is_folder or entry.file_id in ours:
                    continue
                if entry.name == act.to_name or (
                        stem_key(entry.name) == key
                        and file_kind(entry.name, entry.mime_type) in (FileKind.VIDEO, FileKind.UNKNOWN)):
                    return await self._stop(op_id, act, _Stop(
                        NAME_TAKEN, f"{entry.name!r} ({entry.file_id}) holds the official name in "
                                    f"{act.to_parent_id}; nothing of the Season folder was moved"))
        return None

    async def _guard_scope(self, op_id: int, kind: OpKind, steps: list[_Step],
                           files: Mapping[int, _File]) -> Optional[_Outcome]:
        """Before the op's first write: each old video the owner bound that
        the op takes from the library is still in its season scope, read
        from the folder it is in now. A PURGE skips one that is not
        (``DONE``: read the op again); any other op stops on it. None when
        every one is."""
        for step in steps:
            f = files[step.file_ref]
            first = next(s for s in steps if s.original and s.file_ref == step.file_ref)
            if (step is not first or step.state is not StepState.PENDING or not f.confirmed
                    or f.placement not in _IN_LIBRARY):
                continue
            outcome = await self._left_scope(op_id, kind, step, f, None)
            if outcome is not None:
                return outcome
        return None

    async def _left_scope(self, op_id: int, kind: Optional[OpKind], step: _Step, f: _File,
                          found: Optional[FileStat]) -> Optional[_Outcome]:
        """Out of the queue: None while the bound old video ``f``, where
        ``found`` (else a read now) shows it, is within the season scope its
        confirm approved; a read that cannot tell waits; else the step is
        left to the owner (a PURGE skips it, any other op stops
        ``left_confirmed_season``)."""
        chain = await chain_of_file(self.drive, f.file_id, found)
        async with self._turn():
            scope, rules = await approved_scope(self.session, f.id, self.library)
        reason = out_of_scope(scope, account_key=self.drive.account_key, rule_paths=rules, chain=chain,
                              shelf=f.placement is Placement.SHELF)
        return await self._outside(op_id, kind, step, reason, found,
                                   f"the old video {f.file_id} is not where its confirm bound it")

    async def _season_held(self, op_id: int, kind: Optional[OpKind], step: _Step, bound: Collection[_File],
                           found: FileStat) -> Optional[_Outcome]:
        """Out of the queue, before a write of an op that holds the bound
        old videos ``bound``: None while the Season folder each one's
        confirm approved, read by its ID up its chain, is at the approved
        path and the account and the season's rules agree; a read that
        cannot tell waits; else the step stops ``left_confirmed_season``."""
        for f in bound:
            outcome = await self._outside(
                op_id, kind, step, await self._season_reason(f.id), found,
                f"the Season folder the confirm of the old video {f.file_id} approved is not where it was")
            if outcome is not None:
                return outcome
        return None

    async def _fill_held(self, op_id: int, step: _Step, f: _File, fill: _Fill,
                         found: FileStat) -> Optional[_Outcome]:
        """Out of the queue, right before each write of an owner's
        ``legacy-fill``, a retry and a run after a restart alike: None while
        ``_fill_check`` passes; the step waits or stops as it says."""
        verdict = await self._fill_check(op_id, step, f.file_id, fill)
        if isinstance(verdict, _Stop):
            return await self._stop(op_id, step, replace(verdict, found=found))
        return verdict

    async def _fill_check(self, op_id: int, step: _Step, own_file_id: Optional[str],
                          fill: _Fill) -> Union[None, _Outcome, _Stop]:
        """Out of the queue, before a new write of an owner's
        ``legacy-fill`` (the op's own folders included): a fill with no
        readable scope (``NO_SCOPE``) stops ``fill_scope_missing``, nothing
        read. Otherwise None while the Season folder the fill approved,
        listed in full, holds nothing against the official name
        (``fill_blocks``: the name or a video of its stem, another video of
        the episode, a subtitle of the official stem), and then, read by its
        ID up its chain, is still at the approved path with the account and
        the season's rules agreeing. A read that cannot tell is ``WAIT``;
        otherwise the stop to make (``fill_season_changed`` or the block's
        code), nothing sent. The files it finds are only named, never
        touched. The check and the write are two cloud calls, so a file
        dropped between them is not
        seen here: nothing overwrites or deletes it (PikPak suffixes a moved
        file onto a taken name, and the read-back stops on that name), but a
        video of the same stem under another extension then stays beside the
        new one. That window is a known limit, not closed here."""
        if isinstance(fill, _NoScope):
            logger.warning("[ledger] op %s step %s: the fill keeps no approved Season folder; nothing is sent",
                           op_id, step.seq)
            return _Stop(FILL_SCOPE_MISSING, "this fill keeps no Season folder it approved (an op opened before "
                                             "migration 0022, or a scope that cannot be read); no new write is "
                                             "sent for it")
        scope = fill
        async with self._turn():
            slot = await self.session.get(EpisodeSlot, scope.slot_id, populate_existing=True)
            rules = (frozenset() if slot is None
                     else await season_rule_paths(self.session, slot.series_id, slot.season, self.library))
            expected = None if slot is None else Expected(slot.official_name, slot.season, slot.episode_key)
        try:
            listing = await self.drive.children(scope.season_folder_id)
        except DriveError as e:
            logger.info("[ledger] op %s step %s: the fill's Season folder %s cannot be listed: %s", op_id,
                        step.seq, scope.season_folder_id, e)
            listing = None
        if listing is not None and not listing.exhaustive:
            logger.info("[ledger] op %s step %s: the fill's Season folder %s is not listed in full; waiting",
                        op_id, step.seq, scope.season_folder_id)
            return _Outcome.WAIT
        if expected is not None and listing is not None:
            files = [ListedFile(e.file_id, e.name, e.size, e.mime_type, e.complete)
                     for _, e in listing.entries if not e.is_folder]
            blocked = fill_blocks(expected, files, name=scope.official_name, own_file_id=own_file_id)
            if blocked is not None:
                block, held = blocked
                names = ", ".join(f"{h.name!r} ({h.file_id})" for h in held)
                what = {FillBlock.NAME_TAKEN: "holds the official name",
                        FillBlock.OTHER_VIDEO: "is another video of this episode",
                        FillBlock.OLD_SUBTITLE: ("is a subtitle of the official name the ledger does not "
                                                 "move; a player would show it with the new video")}[block]
                return _Stop(block.value, f"{names} in the Season folder {scope.season_folder_id} {what}; "
                                          "nothing was sent and it was left alone")
        chain = await folder_chain(self.drive, scope.season_folder_id)
        reason = (OutOfScope.SCOPE_UNKNOWN if slot is None
                  else out_of_scope(scope.season, account_key=self.drive.account_key, rule_paths=rules,
                                    chain=chain))
        if reason is None:
            return _Outcome.WAIT if listing is None else None
        if reason is OutOfScope.NOT_VISIBLE:
            return _Outcome.WAIT
        where = chain.path if chain is not None and not chain.broken else "no path"
        logger.warning("[ledger] op %s step %s: the fill's Season folder left its scope (%s)", op_id, step.seq,
                       reason.value)
        return _Stop(FILL_LEFT_SEASON, f"{reason.value}: the fill approved the Season folder "
                                       f"{scope.season_folder_id} at {scope.season_path!r}; it reads at {where}; "
                                       "no new write was sent")

    async def _season_reason(self, file_ref: int) -> Optional[OutOfScope]:
        """Out of the queue: why the Season folder the confirm of the bound
        old video ``file_ref`` approved, read now by its ID up its chain, no
        longer holds its scope (``NOT_VISIBLE`` when the chain cannot be
        read); None while it does."""
        async with self._turn():
            scope, rules = await approved_scope(self.session, file_ref, self.library)
        chain = None
        if scope is not None and scope.season_folder_id:
            chain = await folder_chain(self.drive, scope.season_folder_id)
        return out_of_scope(scope, account_key=self.drive.account_key, rule_paths=rules, chain=chain)

    async def _outside(self, op_id: int, kind: Optional[OpKind], step: _Step, reason: Optional[OutOfScope],
                       found: Optional[FileStat], what: str) -> Optional[_Outcome]:
        if reason is None:
            return None
        if reason is OutOfScope.NOT_VISIBLE:
            return _Outcome.WAIT
        logger.warning("[ledger] op %s step %s: %s (%s)", op_id, step.seq, what, reason.value)
        return await self._elsewhere(op_id, kind, step, _Stop(
            LEFT_SCOPE, f"{reason.value}: {what}; no new write was sent", found))

    # One step

    async def _step(self, op_id: int, step: _Step, steps: list[_Step], f: _File,
                    folders: tuple[Optional[str], Optional[str]], kind: Optional[OpKind] = None,
                    bound: Collection[_File] = (), fill: Optional[_Fill] = None,
                    places: Mapping[str, str] = {}) -> _Outcome:
        """Move one file where the step puts it, as far as the cloud lets it
        now; each write, forward or compensating, only once the season scope
        of every bound old video of the op (``bound``) still holds, read
        after the step's other reads and right before the write is sent. In
        an owner's ``legacy-fill`` (``fill``) each write also waits for the
        Season folder the fill approved to read as approved (``_fill_held``).
        A RELOCATE's ``places`` (``Relocation.destination``): a file moves
        into one of them only while it reads at its path, last before the
        write; and a bound old video the op itself put there goes back from
        it on a rollback while it does, without its confirmed folder's scope."""
        if step.action is StepAction.TRASH:
            return await self._trash(op_id, step, steps, f, folders, kind)
        if step.action is StepAction.UNTRASH:
            return await self._untrash(op_id, step, f)
        if step.action is not StepAction.MOVE:
            return await self._stop(op_id, step, _Stop(UNSUPPORTED, step.action.value))
        target = self._parent(step.to_parent_id, step.to_placement, folders)
        if target is None:
            raise DriveError(f"op {op_id} has no {step.to_placement.value} folder")
        prepared = folders[0]
        sources = self._sources(step, steps, folders)
        shared = step.to_parent_id is not None
        if shared and prepared is None:
            raise DriveError(f"op {op_id} has no prepared folder")
        last: Optional[str] = None
        answer = _Sent()
        delays = iter(self.settle_delays)
        while True:
            found = await self.drive.stat(f.file_id)
            if found.seen is Seen.NOT_VISIBLE:
                delay = next(delays, None)
                if delay is None:
                    return _Outcome.WAIT
                await self.sleep(delay)
                continue
            pending = await self._open_write(step, found)
            if pending is not None:
                delay = next(delays, None)
                if delay is None:
                    return await self._unlanded(op_id, pending, found)
                await self.sleep(delay)
                continue
            if found.seen is not Seen.LIVE or found.entry is None:
                return await self._stop(op_id, step, _Stop(FILE_LOST, f"read {found.seen.value}", found))
            parent, name = found.position
            named = step.to_name is None or name == step.to_name
            if parent == target and named:
                return await self._verify(op_id, step, f, found)
            if parent == target and shared:
                return await self._stop(op_id, step, _Stop(
                    NAME_TAKEN, f"read back as {name!r} in {target}, not {step.to_name!r}", found))
            if parent == target:
                needed, to = "rename", target
            elif shared and parent == prepared:
                needed, to = ("move", target) if named else ("rename", prepared)
            elif parent in sources:
                needed, to = ("move", target) if named or not shared else ("hop", prepared)
            else:
                return await self._stop(op_id, step, _Stop(MOVED_ELSEWHERE, f"read back in {parent} as {name!r}",
                                                           found))
            if needed == last:
                if answer.unsent:
                    return _Outcome.WAIT
                return await self._stop(op_id, step, _Stop(
                    WRITE_REFUSED, f"the {needed} was refused ({answer.error}) and it still reads in {parent}", found))
            if parent in sources and f.inbox_folder_id is not None:
                moved = await self._left_inbox(op_id, step, f, found)
                if moved is not None:
                    return moved
            if needed == "move" and shared:
                checked = await self._check_name(op_id, step, f, target, found)
                if checked is _Outcome.WAIT and step.original and to in places:
                    off = await self._destination_off(to, places[to])
                    if isinstance(off, str):
                        return await self._stop(op_id, step, _Stop(
                            DESTINATION_MOVED, f"the folder {to} reads at {off}, not {places[to]}; the file "
                                               "stays in the op's prepared folder", found))
                if checked is not None:
                    return checked
            unchecked = bound
            if parent in sources and parent not in folders and f.confirmed and f.placement in _IN_LIBRARY:
                landed = await self._put_there(step, steps, parent, places)
                if landed is _Outcome.WAIT:
                    return _Outcome.WAIT
                if not landed:
                    left = await self._left_scope(op_id, kind, step, f, found)
                    if left is not None:
                        return left
                    unchecked = [b for b in bound if b.id != f.id]
            if unchecked:
                held = await self._season_held(op_id, kind, step, unchecked, found)
                if held is not None:
                    return held
            if fill is not None:
                held = await self._fill_held(op_id, step, f, fill, found)
                if held is not None:
                    return held
            if needed == "move" and step.original and to in places:
                off = await self._destination_off(to, places[to])
                if off is _Outcome.WAIT:
                    return _Outcome.WAIT
                if off is not None:
                    return await self._stop(op_id, step, _Stop(
                        DESTINATION_MOVED, f"the folder {to} reads at {off}, not {places[to]}; the file stays "
                                           "in the op's prepared folder", found))
            if needed == "rename":
                answer = await self._send(step, f"rename:{to}", parent,
                                          lambda: self.drive.rename(f.file_id, step.to_name))
            else:
                answer = await self._send(step, f"{needed}:{to}", parent, lambda: self.drive.move(f.file_id, to))
            last, delays = needed, iter(self.settle_delays)

    async def _destination_off(self, folder: str, path: str) -> Union[None, _Outcome, str]:
        """Out of the queue: None while ``folder`` reads at ``path`` by its
        ID up its chain; ``WAIT`` when the chain cannot be read; else where
        it reads now."""
        chain = await folder_chain(self.drive, folder)
        if chain is None:
            return _Outcome.WAIT
        if chain.is_at(path):
            return None
        return "no path (trashed or gone)" if chain.broken else chain.path

    async def _destination_held(self, op_id: int, places: Mapping[str, str]) -> Optional[_Outcome]:
        """Out of the queue, before a RELOCATE commits: None while every
        folder the op put files in reads at its path; ``WAIT`` when one
        cannot be read; else the op stops ``destination_moved`` and does
        not commit."""
        for folder, path in places.items():
            off = await self._destination_off(folder, path)
            if off is None:
                continue
            if off is _Outcome.WAIT:
                logger.info("[ledger] op %s: %s cannot be read up its chain; waiting", op_id, folder)
                return _Outcome.WAIT
            detail = f"the folder {folder} the files went to reads at {off}, not {path}; the op did not commit"
            async with self._turn():
                op = await self.repo.get_op(op_id)
                await self.repo.advance(op_id, OpState(op.state), OpState.NEEDS_OWNER,
                                        error_code=DESTINATION_MOVED, error_detail=detail)
            logger.warning("[ledger] op %s %s: %s", op_id, DESTINATION_MOVED, detail)
            return _Outcome.OWNER
        return None

    async def _put_there(self, step: _Step, steps: list[_Step], parent: str,
                         places: Mapping[str, str]) -> Union[bool, _Outcome]:
        """Out of the queue: whether ``step`` is a RELOCATE's compensation
        finding its file in a folder of ``places`` a verified step of the op
        put it in, and that folder still reads at its path (``WAIT`` when it
        cannot be read). Such a bound old video goes back from there by the
        op's own record; anywhere else its confirmed scope judges it."""
        if step.original or parent not in places or not any(
                s.original and s.file_ref == step.file_ref and s.to_parent_id == parent
                and s.state is StepState.VERIFIED for s in steps):
            return False
        off = await self._destination_off(parent, places[parent])
        return off if off is _Outcome.WAIT else off is None

    @staticmethod
    def _parent(to_parent: Optional[str], placement: Placement,
                folders: tuple[Optional[str], Optional[str]]) -> Optional[str]:
        if to_parent is not None:
            return to_parent
        if placement is Placement.PREPARED:
            return folders[0]
        if placement is Placement.RECOVERY:
            return folders[1]
        return None

    def _sources(self, step: _Step, steps: list[_Step],
                 folders: tuple[Optional[str], Optional[str]]) -> set[Optional[str]]:
        """The folders the step may find its file in: where the file's step
        before it put it, else where the op found it. A compensation finds
        it wherever the op's steps of it may have left it."""
        own = [s for s in steps if s.file_ref == step.file_ref and s.original]
        if not step.original:
            return {own[0].from_parent_id} | {self._parent(s.to_parent_id, s.to_placement, folders) for s in own}
        before = [s for s in own if s.seq < step.seq]
        if before:
            return {self._parent(before[-1].to_parent_id, before[-1].to_placement, folders)}
        return {step.from_parent_id}

    async def _left_inbox(self, op_id: int, step: _Step, f: _File, found: FileStat, *,
                          kind: Optional[OpKind] = None) -> Optional[_Outcome]:
        """Out of the queue: None while the file is still under its
        attempt's inbox folder and that folder in ``<inbox>/a``; a file the
        owner's folder move took out of either stops ``moved_elsewhere``; a
        place a read cannot tell waits."""
        place = self._places.get(f.inbox_folder_id)
        if place is None:
            place = await folder_place(self.drive, self.inbox, f.inbox_folder_id)
            if place == PLACE_UNKNOWN:
                return _Outcome.WAIT
            self._places[f.inbox_folder_id] = place
        if place != IN_INBOX:
            return await self._elsewhere(op_id, kind, step, _Stop(
                MOVED_ELSEWHERE, f"its attempt's folder {f.inbox_folder_id} left {self.inbox}/a ({place})", found))
        if found.position[0] == f.inbox_folder_id or found.position[0] in f.op_folders:
            return None
        under = await self.drive.is_under(f.file_id, f.inbox_folder_id)
        if under is True:
            return None
        if under is None:
            return _Outcome.WAIT
        return await self._elsewhere(op_id, kind, step, _Stop(
            MOVED_ELSEWHERE, f"its folder left the inbox folder {f.inbox_folder_id}", found))

    async def _elsewhere(self, op_id: int, kind: Optional[OpKind], step: _Step, stop: _Stop) -> _Outcome:
        """A file the owner moved away from where the op found it: a PURGE's
        trash step skips it (it is the owner's now, never trashed); any
        other step stops ``moved_elsewhere``. A skip keeps the ledger's last
        place of the file: a place outside the library never becomes a
        place an op may take the file from."""
        if kind is not OpKind.PURGE or step.action is not StepAction.TRASH:
            return await self._stop(op_id, step, stop)
        async with self._turn():
            row = await self.session.get(LedgerStep, step.id, populate_existing=True)
            if StepState(row.state) not in (StepState.PENDING, StepState.FAILED):
                skipped = False
            else:
                skipped = await self.repo.advance_step(step.id, StepState(row.state), StepState.SKIPPED,
                                                       detail=f"{stop.code}: {stop.detail}; left to the owner")
        if not skipped:
            return await self._stop(op_id, step, stop)
        logger.warning("[ledger] op %s step %s skipped: %s", op_id, step.seq, stop.detail)
        return _Outcome.DONE

    async def _send(self, step: _Step, segment: str, sent_from: str,
                    call: Callable[[], Awaitable[None]]) -> _Sent:
        """Mark the step sent with ``segment`` its open write (``_Writes``),
        sent from the folder ``sent_from`` (``""``: the trash), committed
        before the call, then make the call, which goes on the wire once.
        Only a refusal, a write that never left or a 401 closes it again;
        any other answer, an error that may hide a landing and a crash leave
        it open for the next read (``_open_write``). Never called while a
        write of the file is open."""
        async with self._turn():
            row = await self.session.get(LedgerStep, step.id, populate_existing=True)
            state = StepState(row.state)
            before = _Writes.read(state, row.detail)
            if before.open is not None:
                raise DriveError(f"step {step.id} still has the write {before.open} open")
            detail = _Writes(before.may_land | {segment}, segment, sent_from=sent_from).text()
            if state is not StepState.SENT:
                noted = await self.repo.advance_step(step.id, state, StepState.SENT, detail=detail)
            else:
                noted = await self.repo.set_sent_step_detail(step.id, detail)
            if not noted:
                raise LedgerWriteLost(f"step {step.seq}: its {segment} was not noted, so it was not sent")
        try:
            await call()
        except WriteOutcomeUnknown as e:
            logger.warning("[ledger] step %s (#%s): the drive did not answer the write (%s); it stays open",
                           step.id, step.seq, e)
            return _Sent(e)
        except (WriteNotSent, WriteUnauthorized) as e:
            logger.warning("[ledger] step %s (#%s): nothing of the write was applied (%s)", step.id, step.seq, e)
            await self._close(step, before.may_land)
            return _Sent(e, unsent=True)
        except DriveError as e:
            logger.warning("[ledger] step %s (#%s): the drive refused the write (%s)", step.id, step.seq, e)
            await self._close(step, before.may_land)
            return _Sent(e, refused=True)
        return _Sent()

    async def _close(self, step: _Step, may_land: frozenset[str]) -> None:
        """The step's open write can land no more: a refusal, a write that
        never left or a 401 (``may_land`` as before it was sent)."""
        async with self._turn():
            await self.repo.set_sent_step_detail(step.id, _Writes(may_land).text())

    async def _open_write(self, step: _Step, found: FileStat) -> Optional[tuple[_Step, str]]:
        """The write of the file that may still land, as of the read
        ``found``, and the step that sent it (any step of the file still
        ``sent``, this one or another): None when there is none. One the
        read proves spent (``_spent``) is closed here, for good: a later
        read elsewhere never opens it again. One the read catches astray
        (``_strays``) is ``unproven`` from here on."""
        landed: list[tuple[_Step, str]] = []
        astray: list[tuple[_Step, str]] = []
        pending: Optional[tuple[_Step, str]] = None
        async with self._turn():
            rows = (await self.session.execute(
                select(LedgerStep).where(LedgerStep.file_ref == step.file_ref, LedgerStep.state == StepState.SENT)
                .order_by(LedgerStep.id).execution_options(populate_existing=True))).scalars().all()
            for row in rows:
                writes = _Writes.read(StepState.SENT, row.detail)
                if writes.open is None:
                    continue
                sender = _Step.of(row)
                if _spent(writes, found, sender):
                    await self.repo.set_sent_step_detail(row.id, writes.closed().text())
                    landed.append((sender, writes.open))
                    continue
                if not writes.unproven and _strays(writes, found, sender):
                    await self.repo.set_sent_step_detail(row.id, replace(writes, unproven=True).text())
                    astray.append((sender, writes.open))
                if pending is None:
                    pending = (sender, writes.open)
        for sender, segment in landed:
            logger.info("[ledger] step %s (#%s): its write %s landed", sender.id, sender.seq, segment)
        for sender, segment in astray:
            logger.warning("[ledger] step %s (#%s): its file reads where its open %s does not put it (%s); "
                           "a read where it goes is no proof any more", sender.id, sender.seq, segment, found)
        return pending

    async def _unlanded(self, op_id: int, pending: tuple[_Step, str], found: FileStat) -> _Outcome:
        """A pass ends with the file's open write (``pending``: the step that
        sent it and its segment) not landed after every settle read: wait
        for it, sending nothing, and after ``PASSES_FOR_OWNER`` such passes
        in a row stop the op for the owner (``WRITE_UNCONFIRMED``) with that
        step still ``sent`` and its write ``unproven``: shown to the owner,
        a read of the file where the write goes may be the owner's own move
        while PikPak still holds the write. The owner may retry, which reads
        it again; nothing rolls it back."""
        step, segment = pending
        position = found.position if found.seen is Seen.LIVE and found.entry is not None else None
        where = f"it reads in {position[0]} as {position[1]!r}" if position else f"it reads {found.seen.value}"
        async with self._turn():
            row = await self.session.get(LedgerStep, step.id, populate_existing=True)
            writes = _Writes.read(StepState(row.state), row.detail)
            waits = writes.waits + 1
            if waits < PASSES_FOR_OWNER:
                await self.repo.set_sent_step_detail(step.id, replace(writes, waits=waits).text())
                return _Outcome.WAIT
            if position is not None:
                await self.repo.record_seen(step.file_ref, found.seen, parent_id=position[0], name=position[1])
            op = await self.repo.get_op(op_id)
            state = OpState(op.state)
            if state not in _RUNNABLE:
                await self.repo.set_sent_step_detail(step.id, replace(writes, waits=waits).text())
                return _Outcome.WAIT
            await self.repo.set_sent_step_detail(step.id, replace(writes, waits=waits, unproven=True).text())
            if not writes.unproven:
                why = ""
            elif writes.sent_from is None:
                why = "it was sent before each write went out once, so more than one may be queued"
            else:
                why = ("an earlier stop, or a read that found the file where neither the write nor the folder "
                       "it was sent from puts it, already took away the proof a read would give")
            await self.repo.advance(op_id, state, OpState.NEEDS_OWNER, error_code=WRITE_UNCONFIRMED,
                                    error_detail=f"step {step.seq}: its {segment} may still land and was not "
                                                 f"read landed in {waits} passes{f' ({why})' if why else ''}; "
                                                 f"{where}. PikPak moves the file by its ID whenever it runs "
                                                 "the write and nothing it answers shows the write dropped, so "
                                                 "nothing of this file is sent, judged or rolled back any more "
                                                 "and a read of it where the write goes is no proof: retry only "
                                                 "reads it again. Do not move the file yourself")
        logger.warning("[ledger] op %s step %s: its %s has not landed in %s passes; waiting for the owner",
                       op_id, step.seq, segment, waits)
        return _Outcome.OWNER

    async def _check_name(self, op_id: int, step: _Step, f: _File, target: str,
                          found: Optional[FileStat] = None) -> Optional[_Outcome]:
        """None when the step's name is free in the shared folder ``target``
        by a full listing. A name another file holds stops the step
        ``name_taken``; a listing that is not full waits."""
        listing = await self.drive.children(target)
        if not listing.exhaustive:
            logger.info("[ledger] op %s step %s: %s is not listed in full; waiting", op_id, step.seq, target)
            return _Outcome.WAIT
        official_video = step.to_placement is Placement.OFFICIAL and f.kind is FileKind.VIDEO
        key = stem_key(step.to_name or "")
        for _, entry in listing.entries:
            if entry.file_id == f.file_id:
                continue
            clash = entry.name == step.to_name or (
                official_video and not entry.is_folder and stem_key(entry.name) == key
                and file_kind(entry.name, entry.mime_type) in (FileKind.VIDEO, FileKind.UNKNOWN)
            )
            if clash:
                return await self._stop(op_id, step, _Stop(
                    NAME_TAKEN, f"{entry.name!r} ({entry.file_id}) holds the name in {target}", found))
        return None

    async def _trash(self, op_id: int, step: _Step, steps: list[_Step], f: _File,
                     folders: tuple[Optional[str], Optional[str]], kind: Optional[OpKind] = None) -> _Outcome:
        """Trash one file still where the op found it; verified once ``stat``
        reads it trashed or gone. A live read after the trash was sent is
        PikPak still showing it (its trash lands 1–2 s later): read again
        after each settle delay, then wait for the next pass. A file the
        owner moved away from where the op found it is never trashed: a
        PURGE skips it (the owner took it out of the library), any other op
        stops ``moved_elsewhere``. So is a file whose folder the owner moved
        out of the root its place is under (the library for an official or
        shelved file, else the inbox), read up the folder chain before the
        trash is sent. A refusal stops the step at once; a trash sent and
        not read landed stays open (``_open_write``) and is never sent
        again while it is."""
        sources = self._sources(step, steps, folders)
        sent_now = False
        answer = _Sent()
        delays = iter(self.settle_delays)
        while True:
            found = await self.drive.stat(f.file_id)
            if found.seen is Seen.NOT_VISIBLE:
                delay = next(delays, None)
                if delay is None:
                    return _Outcome.WAIT
                await self.sleep(delay)
                continue
            pending = await self._open_write(step, found)
            if pending is not None:
                delay = next(delays, None)
                if delay is None:
                    return await self._unlanded(op_id, pending, found)
                await self.sleep(delay)
                continue
            if found.seen in (Seen.TRASHED, Seen.CONFIRMED_GONE):
                return await self._verify(op_id, step, f, found)
            if sent_now:
                if answer.unsent:
                    return _Outcome.WAIT
                return await self._stop(op_id, step, _Stop(
                    WRITE_REFUSED, f"the trash was refused ({answer.error}) and it still reads live", found))
            parent, name = found.position
            if parent not in sources:
                return await self._elsewhere(op_id, kind, step, _Stop(
                    MOVED_ELSEWHERE, f"read back in {parent} as {name!r}, not where the op found it", found))
            if f.inbox_folder_id is None:
                root = self.library if f.placement in _IN_LIBRARY else self.inbox
                inside = await folder_under_root(self.drive, parent, root)
                if inside is None:
                    return _Outcome.WAIT
                if not inside:
                    return await self._elsewhere(op_id, kind, step, _Stop(
                        LEFT_LIBRARY, f"its folder {parent} is no longer under {root}", found))
            if f.inbox_folder_id is not None:
                moved = await self._left_inbox(op_id, step, f, found, kind=kind)
                if moved is not None:
                    return moved
            if f.confirmed and f.placement in _IN_LIBRARY:
                left = await self._left_scope(op_id, kind, step, f, found)
                if left is not None:
                    return left
            answer = await self._send(step, "trash", parent, lambda: self.drive.trash(f.file_id))
            sent_now = True
            delays = iter(self.settle_delays)

    async def _untrash(self, op_id: int, step: _Step, f: _File) -> _Outcome:
        """Take one file back from the trash to the folder and name it left
        (PikPak restores a file where it was); verified once ``stat`` reads
        it live there. A name another file took there meanwhile stops the
        step ``name_taken`` before it is sent. A refusal stops the step at
        once; an untrash not read landed stays open and is never sent again
        while it is."""
        target = step.to_parent_id
        if target is None:
            raise DriveError(f"op {op_id} step {step.seq} names no folder to untrash into")
        sent_now = False
        answer = _Sent()
        delays = iter(self.settle_delays)
        while True:
            found = await self.drive.stat(f.file_id)
            if found.seen is Seen.NOT_VISIBLE:
                delay = next(delays, None)
                if delay is None:
                    return _Outcome.WAIT
                await self.sleep(delay)
                continue
            pending = await self._open_write(step, found)
            if pending is not None:
                delay = next(delays, None)
                if delay is None:
                    return await self._unlanded(op_id, pending, found)
                await self.sleep(delay)
                continue
            if found.seen is Seen.LIVE and found.entry is not None:
                parent, name = found.position
                if parent == target and (step.to_name is None or name == step.to_name):
                    return await self._verify(op_id, step, f, found)
                code = NAME_TAKEN if parent == target else MOVED_ELSEWHERE
                return await self._stop(op_id, step, _Stop(code, f"read back in {parent} as {name!r}", found))
            if found.seen is Seen.CONFIRMED_GONE:
                return await self._stop(op_id, step, _Stop(FILE_LOST, "read confirmed_gone", found))
            if sent_now:
                if answer.unsent:
                    return _Outcome.WAIT
                return await self._stop(op_id, step, _Stop(
                    WRITE_REFUSED, f"the untrash was refused ({answer.error}) and it still reads trashed", found))
            if step.to_name is not None:
                checked = await self._check_name(op_id, step, f, target, found)
                if checked is not None:
                    return checked
            answer = await self._send(step, "untrash", "", lambda: self.drive.untrash(f.file_id))
            sent_now = True
            delays = iter(self.settle_delays)

    async def _stop(self, op_id: int, step: _Step, stop: _Stop) -> _Outcome:
        """Fail the step with what the cloud showed. A required step stops
        the op for the owner; a subtitle (not required) only fails itself.
        The step that puts the new video official in an op that already
        took the old one to ``recovery/`` rolls the op back instead, when
        its move was never sent, the drive refused every write of it
        (``write_refused`` with ``EVERY_WRITE_REFUSED``) or the new video
        reads trashed or gone: the new video is surely not in the Season
        folder and no move of it is in flight; never for a season scope a
        bound old video left (``left_confirmed_season``): the rollback would
        put it back where its confirm no longer holds. A required step's detail
        keeps what ``_Writes`` knew, through the owner's retry. Raises
        ``LedgerWriteLost`` with nothing written when the failure or the stop
        was not saved: a run passes over a failed step of an op not stopped,
        and tries a step not failed again at once."""
        detail = f"{stop.code}: {stop.detail}"
        if not step.required:
            detail = f"{SUBTITLE_FAILED}: {detail}"
        rolled = False
        async with self._turn():
            if stop.found is not None:
                parent, name = stop.found.position
                await self.repo.record_seen(step.file_ref, stop.found.seen, parent_id=parent, name=name)
            row = await self.session.get(LedgerStep, step.id, populate_existing=True)
            never_sent = StepState(row.state) is StepState.PENDING
            writes = _Writes.read(StepState(row.state), row.detail)
            landing = writes.open is not None
            if step.required:
                detail = f"{detail} ({writes.text()}{'; ' + WRITES_MAY_LAND if landing else ''})"
            if not await self.repo.advance_step(step.id, StepState(row.state), StepState.FAILED, detail=detail):
                raise LedgerWriteLost(f"step {step.seq}: {stop.code}, and its failure was not noted")
            if step.required:
                op = await self.repo.get_op(op_id)
                state, kind = OpState(op.state), OpKind(op.kind)
                error = dict(error_code=stop.code, error_detail=f"step {step.seq}: {stop.detail}")
                if state is OpState.RUNNING and kind in ROLLBACK_KINDS and step.original and not landing and (
                        stop.code != LEFT_SCOPE) and (
                        never_sent or stop.code == FILE_LOST
                        or (stop.code == WRITE_REFUSED and writes.every_write_refused)):
                    rolled = await self._roll_back_after(op_id, kind, step, error)
                if not rolled and not await self.repo.advance(op_id, state, OpState.NEEDS_OWNER, **error):
                    raise LedgerWriteLost(f"step {step.seq}: {stop.code}, and the stop was not noted")
        logger.warning("[ledger] op %s step %s %s%s", op_id, step.seq, detail, "; rolling back" if rolled else "")
        return _Outcome.DONE if rolled or not step.required else _Outcome.OWNER

    async def _roll_back_after(self, op_id: int, kind: OpKind, step: _Step, error: dict) -> bool:
        """Inside ``_stop``'s turn: roll the op back when ``step`` is the
        one that puts the new video official, the old video already left
        for ``recovery/`` (its step verified) and no other move is in
        flight."""
        steps = [_Step.of(r) for r in await self.repo.steps(op_id)]
        kinds = {f.id: FileKind(f.kind) for f in await self.repo.files({s.file_ref for s in steps})}
        if not step.activates(kinds[step.file_ref]):
            return False
        if not any(s.original and s.to_placement is Placement.RECOVERY and s.state is StepState.VERIFIED
                   for s in steps):
            return False
        if any(s.state is StepState.SENT for s in steps):
            return False
        if not await self.repo.advance(op_id, OpState.RUNNING, OpState.ROLLING_BACK, **error):
            raise LedgerWriteLost(f"step {step.seq}: {error['error_code']}, and the rollback was not noted")
        await self._compensate(op_id, kind, steps, lost={step.file_ref} if error["error_code"] == FILE_LOST else ())
        return True

    async def _verify(self, op_id: int, step: _Step, f: _File, found: FileStat) -> _Outcome:
        parent, name = found.position
        try:
            async with self._turn():
                row = await self.session.get(LedgerStep, step.id, populate_existing=True)
                if not await self.repo.verify_step(row, StepState(row.state), parent_id=parent, name=name,
                                                   seen=found.seen):
                    raise OpRefused("verify_step refused the placement")
                if step.target_slot_id is not None and f.kind is FileKind.VIDEO:
                    await self._bind_member(op_id, step, f)
                elif f.kind is FileKind.VIDEO and step.action in (StepAction.TRASH, StepAction.UNTRASH):
                    await self._member_follows(op_id, step, f)
        except OpRefused as refused:
            return await self._stop(op_id, step, _Stop(LEDGER_REFUSED, str(refused), found))
        except (LedgerWriteLost, StaleDataError) as lost:
            async with self._turn():
                await self.repo.record_seen(step.file_ref, found.seen, parent_id=parent, name=name)
            raise LedgerWriteLost(f"step {step.seq}: read back in {parent} as {name!r}, but {lost}") from lost
        return _Outcome.DONE

    async def _member_follows(self, op_id: int, step: _Step, f: _File) -> None:
        """Inside the verify's turn: the member of a video the owner
        rejected is ``rejected``; of one a card's delete trashed,
        ``retired`` (an active one leaves its slot empty); of one the owner
        took back from the trash, ``awaiting_owner`` again."""
        member = (await self.session.execute(
            select(SlotMember).where(SlotMember.file_ref == f.id))).scalar_one_or_none()
        if member is None:
            return
        if step.action is StepAction.UNTRASH:
            member.disposition = MemberDisposition.AWAITING_OWNER
            member.file_state = MemberFileState.PENDING
            await self.session.flush()
            return
        op = await self.repo.get_op(op_id)
        member.disposition = (MemberDisposition.REJECTED if OpKind(op.kind) is OpKind.REJECT
                              else MemberDisposition.RETIRED)
        member.file_state = MemberFileState.TRASHED
        member.cloud_file_id = None
        await self.session.flush()
        slot = await self.session.get(EpisodeSlot, member.slot_id, populate_existing=True)
        if slot is not None and slot.active_member_id == member.id:
            await EpisodeVersionRepository(self.session).clear_active(slot.id)

    async def _bind_member(self, op_id: int, step: _Step, f: _File) -> None:
        """Inside the verify's turn: the slot's member of the file follows
        it; an official video makes it the slot's active member and its
        name the slot's current official name. The release an owner's
        ``legacy-fill`` took it from is no longer excluded from then on,
        whichever run finishes the fill."""
        member = (await self.session.execute(
            select(SlotMember).where(SlotMember.file_ref == f.id, SlotMember.slot_id == step.target_slot_id)
        )).scalar_one_or_none()
        if member is None:
            raise OpRefused(f"slot {step.target_slot_id} has no member bound to file {f.id}")
        official = step.to_placement is Placement.OFFICIAL
        member.file_state = MemberFileState.READY
        member.disposition = MemberDisposition.KEPT
        member.cloud_file_id = f.file_id if official else None
        await self.session.flush()
        if not official:
            return
        if not await EpisodeVersionRepository(self.session).set_active(step.target_slot_id, member.id):
            raise LedgerWriteLost(f"the current version of slot {step.target_slot_id} was not saved")
        slot = await self.session.get(EpisodeSlot, step.target_slot_id, populate_existing=True)
        extension = known_extension(step.to_name or "")
        stem = (step.to_name or "")[: -len(extension)] if extension else step.to_name
        if slot is not None and stem and slot.official_name != stem:
            slot.official_name = stem
            await self.session.flush()
        if not await self.repo.settle_official_target(self.drive.account_key, step.to_parent_id,
                                                      stem_key(step.to_name or ""), step.target_slot_id):
            raise LedgerWriteLost(f"the official name {step.to_name!r} of slot {step.target_slot_id} was not saved")
        op = await self.repo.get_op(op_id)
        if member.torrent_id is not None and _fill_of(op, (step,), {f.id: f.kind}) is not None:
            await TorrentRepository(self.session).lift_exclusion(member.torrent_id)
        if OpState(op.state) is OpState.RUNNING:
            await self.repo.advance(op_id, OpState.RUNNING, OpState.PLACED)
