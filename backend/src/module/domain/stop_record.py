"""Why a ledger op stopped, as the database keeps it.

A failed step's ``detail``, the writes of a ``sent`` one and a stopped op's
``error_detail`` are English text: people read it, and the ledger reads facts
back from it. Only this module writes it and reads it back; every other
module takes the facts (``read_step``, ``read_op``) or a condition on the
column (``detail_says_name_taken``, ``detail_says_subtitle_failed``). The
text is never migrated, so a row of every build reads the same.

A step:

* stopped: ``<code>: <what>``; a required one goes on with ``(<writes>)``
  and, while a write is open, ``; writes_may_land`` inside the brackets; a
  subtitle, which is not required, is ``subtitle_failed: <code>: <what>``;
* sent: ``<writes>`` (``Writes``), or ``owner retry after: <detail>`` until
  its next write or stop;
* skipped: ``<code>: <what>; left to the owner`` (``given_up``: the owner gave
  the op up, ``detail_says_given_up``, with ``(writes_may_land)`` after
  ``<what>`` when its trash may still land, ``read_given_up``).

An op: ``step <seq>: <what>``; for a write the database did not keep after
the step read its file in place,
``step <seq>: read back in <folder> as <name>, but <why>``.

The file that holds a name reads ``<name> (<file ID>) holds the name in
<folder>``, the name a Python ``repr``, so a name with a quote, a bracket or
any character a ``repr`` escapes reads back whole.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import NamedTuple, Optional

from sqlalchemy.sql.elements import ColumnElement

from module.domain.ledger_states import Seen, StepState
from module.domain.models.ledger import LedgerStep

NAME_TAKEN = "name_taken"
SUBTITLE_FAILED = "subtitle_failed"
FILE_LOST = "file_lost"
MOVED_ELSEWHERE = "moved_elsewhere"
DOWNLOAD_FOLDER_GONE = "download_folder_gone"
LEFT_LIBRARY = "left_library"
LEDGER_REFUSED = "ledger_refused"
LEDGER_WRITE_LOST = "ledger_write_lost"
"""The ``error_code`` of an op stopped because the database did not keep a
write (``LedgerWriteLost``, or ``StaleDataError`` of a row the session
flushed): the files are where the last read found them, only their record
is missing. A step it stopped in stays ``sent``, so the op is only retried."""
GIVEN_UP = "given_up"
"""A step's skip code: the owner gave up the PURGE that was to trash its file."""
UNSUPPORTED = "unsupported_action"
WRITE_REFUSED = "write_refused"
EVERY_WRITE_REFUSED = "every_write_refused"
"""In a step's detail while the drive refused every write of it so far
(``Writes``). It stays through a stop and the owner's retry; only then may
the step's official move compensate."""
WRITES_MAY_LAND = "writes_may_land"
"""In a failed step's detail when it stopped with a write of it open
(``Writes.open``): a step of an op from before writes were kept open. The
owner may retry the op, never roll it back."""
WRITE_UNCONFIRMED = "write_unconfirmed"
"""The ``error_code`` of an op stopped for the owner after
``PASSES_FOR_OWNER`` passes in a row read the file of a step whose open
write (``Writes.open``) had not landed: the step stays ``sent``, so the op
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
DESTINATION_MOVED = "destination_moved"
"""A RELOCATE's or a tidy's PLACE's stop code: a folder the op puts files in
(the Season folder or its ``.versions/``), read by its ID up its chain, is no
longer at the path it was chosen by (``KindRules.destination``). No file is
moved into it. One that landed there meanwhile does not count: the RELOCATE
does not commit, the PLACE's step is not verified. The owner puts the folder
back and retries, or rolls the RELOCATE back, or discards the PLACE."""

# The writes of a step

_MAY_LAND = re.compile(r"may_land=([^\s;()]*)")
_OPEN = re.compile(r"open=(\??)([^\s;()@]*)(@[^\s;()]*)?")
_WAITS = re.compile(r"waits=(\d+)")
_NONE = "none"
ANY_SEGMENT = "*"
"""The open write of a step from before writes were kept open: no segment known."""
_UNPROVEN = "?"


@dataclass(frozen=True)
class Writes:
    """What a step's detail says of its writes so far, kept across passes,
    crashes, a stop and the owner's retry. A step sends up to three
    segments of writes, each read back before the next is sent: a hop into
    ``prepared/``, a rename there, the move to its folder (``hop:<folder>``,
    ``rename:<folder>``, ``move:<folder>``; ``trash``, ``untrash``).

    ``open``: the one write of the file that may still land. It is recorded
    before the call, and closed only by proof that it cannot land any more
    (the executor's ``_spent``). A write the drive accepted, one it never
    answered (``WriteOutcomeUnknown``) and one a crash cut off stay open,
    whatever a read before it lands shows and however long it takes. No
    write of the file is sent while one is open (``_open_write``): PikPak
    moves by file ID in the background with no promise of order, so a second
    write could land after a later step and move the file out of where the
    ledger put it. ``sent_from`` (``open=<segment>@<folder>``): the folder
    the file read in when the write was sent (empty for an untrash); written
    only since each write goes on the wire once. ``unproven``
    (``open=?...``): a read of the file where the write goes is no proof that
    it landed, for good: the write is from before ``@`` (``*``: from before
    writes were kept open, any number of them may be queued; no ``@``: one
    the transport may have sent again after a new login), its op stopped for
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
    def read(cls, state: StepState, detail: Optional[str]) -> Writes:
        if state in (StepState.PENDING, StepState.VERIFIED, StepState.SKIPPED):
            return cls()
        text = detail or ""
        found = _MAY_LAND.search(text)
        if found is not None:
            may_land = frozenset(s for s in found.group(1).split(",") if s)
        elif EVERY_WRITE_REFUSED in text:
            may_land = frozenset()
        else:
            may_land = frozenset({ANY_SEGMENT})
        opened = _OPEN.search(text)
        sent_from: Optional[str] = None
        if opened is not None:
            open_write = None if opened.group(2) in ("", _NONE) else opened.group(2)
            if opened.group(3) is not None:
                sent_from = opened.group(3)[1:]
            unproven = open_write is not None and (opened.group(1) == _UNPROVEN or sent_from is None)
        else:
            open_write = ANY_SEGMENT if state is StepState.SENT and may_land else None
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

    def closed(self) -> Writes:
        return Writes(self.may_land)


class Unprovable(str, Enum):
    """Why no read could prove the write of a ``write_unconfirmed`` stop
    before the stop itself."""

    EARLIER_BUILD = "earlier_build"
    """Sent before each write went out once: more than one may be queued."""
    PROOF_LOST = "proof_lost"
    """An earlier stop, or a read that found the file astray."""


_EARLIER_BUILD = "before each write went out once"
_PROOF_LOST = "already took away the proof a read would give"
_WHY = {
    Unprovable.EARLIER_BUILD: f"it was sent {_EARLIER_BUILD}, so more than one may be queued",
    Unprovable.PROOF_LOST: ("an earlier stop, or a read that found the file where neither the write nor the folder "
                            f"it was sent from puts it, {_PROOF_LOST}"),
}

# Writing


def holds_name(name: str, file_id: str, folder_id: str) -> str:
    return f"{name!r} ({file_id}) holds the name in {folder_id}"


def holds_official_name(name: str, file_id: str, folder_id: str) -> str:
    return f"{name!r} ({file_id}) holds the official name in {folder_id}; nothing of the Season folder was moved"


def held_in_season(held: Iterable[tuple[str, str]], folder_id: str, what: str) -> str:
    """The files ``(name, file ID)`` of the Season folder that stop a fill,
    and ``what`` they are."""
    names = ", ".join(f"{name!r} ({file_id})" for name, file_id in held)
    return f"{names} in the Season folder {folder_id} {what}; nothing was sent and it was left alone"


def failed_detail(code: str, what: str, writes: Writes, *, required: bool) -> str:
    """The detail of a step that stopped: a required one keeps what
    ``writes`` knew of it."""
    detail = f"{code}: {what}"
    if not required:
        return f"{SUBTITLE_FAILED}: {detail}"
    return f"{detail} ({writes.text()}{'; ' + WRITES_MAY_LAND if writes.open is not None else ''})"


def skipped_detail(code: str, what: str) -> str:
    return f"{code}: {what}; left to the owner"


def given_up_detail(what: str, *, may_land: bool) -> str:
    """The detail of a step whose file the owner gave up."""
    return skipped_detail(GIVEN_UP, f"{what} ({WRITES_MAY_LAND})" if may_land else what)


def retried_detail(previous: Optional[str]) -> str:
    return f"owner retry after: {previous or ''}"


def op_detail(seq: int, what: str) -> str:
    """The ``error_detail`` of an op stopped in its step ``seq``."""
    return f"step {seq}: {what}"


def unconfirmed_detail(seq: int, segment: str, writes: Writes, waits: int, seen: Seen,
                       position: Optional[tuple[str, str]]) -> str:
    """The ``error_detail`` of an op stopped ``write_unconfirmed``:
    ``segment`` had not landed after ``waits`` passes; the last read saw the
    file at ``position`` (folder, name), else only ``seen``. ``writes`` as
    before this stop."""
    why = None
    if writes.unproven:
        why = Unprovable.EARLIER_BUILD if writes.sent_from is None else Unprovable.PROOF_LOST
    where = f"it reads in {position[0]} as {position[1]!r}" if position else f"it reads {seen.value}"
    return op_detail(seq, (
        f"its {segment} may still land and was not read landed in {waits} passes"
        f"{f' ({_WHY[why]})' if why else ''}; {where}. PikPak moves the file by its ID whenever it runs "
        "the write and nothing it answers shows the write dropped, so nothing of this file is sent, judged "
        "or rolled back any more and a read of it where the write goes is no proof: retry only reads it "
        "again. Do not move the file yourself"))


def unrecorded_detail(seq: int, parent_id: str, name: str, lost: object) -> str:
    """The ``error_detail`` of a write the database did not keep after step
    ``seq`` read its file where it puts it."""
    return op_detail(seq, f"read back in {parent_id} as {name!r}, but {lost}")


# Reading

_REPR = r"('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")"
"""A Python ``repr`` of a str."""
_CODE = re.compile(r"([a-z_]+): ")
_HOLDER = re.compile(rf"{NAME_TAKEN}: {_REPR} \(([^()\s]+)\) holds the name in (\S+?)(?: \(|$)")
_NAMED_FILE = re.compile(rf"{_REPR} \(([^()\s]+)\)")
_OP_STEP = re.compile(r"step (\d+):")
_DEAD_READ = re.compile(r"step \d+:.*it reads (trashed|not_visible|confirmed_gone)\b", re.DOTALL)
_READ_IN_PLACE = re.compile(r"step \d+: read back in ")


def _literal(quoted: str) -> Optional[str]:
    """The Python ``repr`` of a str back to the str; None for anything else."""
    try:
        value = ast.literal_eval(quoted)
    except (ValueError, SyntaxError):
        return None
    return value if isinstance(value, str) else None


class HeldName(NamedTuple):
    """The file that holds a name a step wanted."""

    name: str
    file_id: str
    folder_id: str


class OpenWrite(NamedTuple):
    """The one write of a step's file that may still land (``Writes``)."""

    segment: str
    """``hop``, ``rename``, ``move``, ``trash``, ``untrash`` or ``ANY_SEGMENT``."""
    target: Optional[str]
    """The folder it goes to."""
    source: Optional[str]
    """The folder the file read in when it was sent."""


@dataclass(frozen=True)
class StepStop:
    """The facts of one step."""

    code: Optional[str]
    """Why a failed one stopped (``name_taken``, ``write_refused``, ...)."""
    subtitle_failed: bool
    holder: Optional[HeldName]
    """Of a ``name_taken`` stop that read the file under its name."""
    open_write: Optional[OpenWrite]
    may_land: bool
    """Whether a write of it may still land: it is ``sent``, or it stopped
    for the owner with ``WRITES_MAY_LAND``."""


def read_step(state: StepState, detail: Optional[str]) -> StepStop:
    text = detail or ""
    subtitle = text.startswith(f"{SUBTITLE_FAILED}: ")
    body = text.removeprefix(f"{SUBTITLE_FAILED}: ")
    holder = None
    found = _HOLDER.match(body)
    if found is not None:
        name = _literal(found.group(1))
        if name is not None:
            holder = HeldName(name, found.group(2), found.group(3))
    writes = Writes.read(state, detail)
    open_write = None
    if writes.open is not None:
        segment, _, target = writes.open.partition(":")
        open_write = OpenWrite(segment, target or None, writes.sent_from or None)
    code = _CODE.match(body) if state is StepState.FAILED else None
    return StepStop(None if code is None else code.group(1), subtitle, holder, open_write,
                    state is StepState.SENT or (state is StepState.FAILED and WRITES_MAY_LAND in text))


def read_given_up(state: StepState, detail: Optional[str]) -> Optional[bool]:
    """Of a step whose file the owner gave up: whether its trash may still
    land. None for any other step."""
    text = detail or ""
    if state is not StepState.SKIPPED or not text.startswith(f"{GIVEN_UP}: "):
        return None
    return text.endswith(skipped_detail("", f"({WRITES_MAY_LAND})")[2:])


def holder_of(detail: Optional[str]) -> Optional[HeldName]:
    """The file a required step's ``name_taken`` stop read under its name."""
    stop = read_step(StepState.FAILED, detail)
    return None if stop.subtitle_failed else stop.holder


def writes_may_land(steps: Collection[LedgerStep]) -> bool:
    """Whether a write of an op's steps may still land. The owner may then
    retry the op, never roll it back."""
    return any(read_step(StepState(s.state), s.detail).may_land for s in steps)


@dataclass(frozen=True)
class OpStop:
    """The facts of a stopped op."""

    step: Optional[int]
    """The ``seq`` of the step it stopped in."""
    holder_name: Optional[str]
    """Of a ``name_taken`` stop: the name of the file that holds the name."""
    dead_read: Optional[Seen]
    """What the last read of the step's open write showed when it found no
    live file. It is in no column: the file's ``seen`` stays as it was."""
    read_in_place: bool
    """The step read its file where it puts it; only the record is missing."""
    unprovable: Optional[Unprovable]


def read_op(error_code: Optional[str], error_detail: Optional[str]) -> OpStop:
    text = error_detail or ""
    step = _OP_STEP.match(text)
    named = _NAMED_FILE.search(text) if error_code == NAME_TAKEN else None
    dead = _DEAD_READ.match(text)
    unprovable = None
    if _EARLIER_BUILD in text:
        unprovable = Unprovable.EARLIER_BUILD
    elif _PROOF_LOST in text:
        unprovable = Unprovable.PROOF_LOST
    return OpStop(
        None if step is None else int(step.group(1)),
        None if named is None else _literal(named.group(1)),
        None if dead is None else Seen(dead.group(1)),
        error_code == LEDGER_WRITE_LOST and _READ_IN_PLACE.match(text) is not None,
        unprovable,
    )


# Conditions on ``ledger_step.detail``


def detail_says_name_taken() -> ColumnElement[bool]:
    """A required step that stopped ``name_taken``."""
    return LedgerStep.detail.startswith(f"{NAME_TAKEN}: ", autoescape=True)


def detail_says_given_up() -> ColumnElement[bool]:
    """A skipped step whose file the owner's ``discard`` left to them."""
    return LedgerStep.detail.startswith(f"{GIVEN_UP}: ", autoescape=True)


def detail_says_subtitle_failed() -> ColumnElement[bool]:
    """A subtitle's step that stopped."""
    return LedgerStep.detail.startswith(SUBTITLE_FAILED, autoescape=True)
