"""What differs between the kinds of a ledger op.

``services/ledger_executor.py`` runs an op of every kind the same way and
asks the op's rules (``rules_of``) wherever a kind answers differently:
where a file was and which compensations put the op back, whether it takes
the official video to ``recovery/``, what the owner may answer, what is read
before a write, what a file the owner moved away does, what becomes of a
trashed video's member and what is settled with the op's end. A kind's class
states only where it differs from ``KindRules``. No session and no drive:
what a rule needs is passed in, what it decides is returned, and the
executor reads and writes it.

A legacy-fill has no entry of its own: it is a PLACE with one more thing to
read (``_Place.fill``) that answers everything else as any PLACE does, and
it is told from one by the op's scope, trigger and steps, which its kind
alone does not give.

What an op is for (``purpose_of``) is told from what the op stores, never
from its steps: it is the kind, but for RESTORE, which two decisions open.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Union

from module.domain.ledger_states import (
    FileKind,
    MemberDisposition,
    OpKind,
    OpTrigger,
    Placement,
    StepAction,
    StepState,
)
from module.domain.legacy_binding import FillScope, PurgeScope
from module.domain.models.ledger import LedgerOp, LedgerStep
from module.domain.relocate import Relocation


@dataclass(frozen=True)
class Step:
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
    scope: Optional[PurgeScope] = None

    @classmethod
    def of(cls, row: LedgerStep) -> "Step":
        return cls(row.id, row.seq, row.file_ref, StepAction(row.action), row.from_parent_id, row.to_parent_id,
                   row.to_name, Placement(row.to_placement), row.target_slot_id, bool(row.required),
                   StepState(row.state), row.compensates, row.from_name, PurgeScope.read(row.scope))

    @property
    def original(self) -> bool:
        return self.compensates is None

    def activates(self, kind: FileKind) -> bool:
        """The step that puts a video official in its slot."""
        return (self.original and kind is FileKind.VIDEO and self.to_placement is Placement.OFFICIAL
                and self.target_slot_id is not None)


class NoScope:
    """An owner's ``legacy-fill`` with no readable approved Season folder."""


NO_SCOPE = NoScope()
Fill = Union[FillScope, NoScope]

Refusal = tuple[str, str]
"""The code and detail of an owner's answer an op does not allow."""

_UNMOVED = (StepState.PENDING, StepState.SKIPPED)


class OpPurpose(str, Enum):
    """What the owner, or the tidy, opened an op for, as the page names it."""

    PLACE = "place"
    REPLACE = "replace"
    SWITCH = "switch"
    REJECT = "reject"
    PURGE = "purge"
    RELOCATE = "relocate"
    TAKE_BACK = "take_back"
    """A rejected release comes back from the trash to the inbox."""
    LEGACY_RESTORE = "legacy_restore"
    """The old video of a swap from before the ledger is restored."""


class KindRules:
    """A kind's answers; these are the ones most kinds share."""

    kind: OpKind
    came_from = Placement.INBOX
    """Where a file was when the op opened, unless the op takes it to
    ``recovery/`` (it was official)."""
    takes_official = False
    """The op moves the official video to ``recovery/``: the Season folder is
    guarded before the op's first write and before that move, and a new video
    that surely cannot go in rolls the op back by itself."""
    trashed_member = MemberDisposition.RETIRED
    """What a video's member becomes when the op trashes it."""
    projects_at_commit: Optional[bool] = None
    """Not None: the commit settles the attempt's torrent; True when the op
    put its files in the library."""
    projects_at_rollback = False
    """A rolled back op settles the attempt's torrent, having placed nothing."""
    restores_legacy_swap = False
    """The commit notes the owner's restore on the ``legacy_swap_id`` swap."""
    settles_relocation = False
    """The op's end commits or restores the records its ``relocation`` names."""
    discard_trashes = False
    """Giving a stopped op up (``discards``) also trashes the release it was
    placing, which waits in the inbox meanwhile."""
    discard_skips = False
    """Giving a stopped op up leaves each file it did not put away to the
    owner and ends the op there, a write that may still land included: its
    kind writes a file once, so no later write of it can cross that one."""
    releases_skipped = False
    """The commit lets go of each file the op skipped and left to the owner:
    it holds no episode any more, and a video's member becomes
    ``trashed_member`` as if the op had trashed it."""

    def purpose(self, op: LedgerOp) -> OpPurpose:
        return OpPurpose(self.kind.value)

    def compensations(self, steps: Sequence[Step], lost: Collection[int]) -> list[tuple[Step, Placement]]:
        """The compensations that put the op back, in the order they run,
        each the step to undo and the placement its file gets back. One per
        file an original step may have moved, back where the op found it,
        but a file read trashed or gone (``lost``: nothing to put back).
        Files that were official go back last, so the new video has left the
        Season folder before the old one returns."""
        firsts: dict[int, Step] = {}
        touched: set[int] = set()
        for s in steps:
            if not s.original:
                continue
            firsts.setdefault(s.file_ref, s)
            if s.state not in _UNMOVED and s.file_ref not in lost:
                touched.add(s.file_ref)
        back = [(first, Placement.OFFICIAL if first.to_placement is Placement.RECOVERY else self.came_from)
                for first in (firsts[ref] for ref in touched)]
        return sorted(back, key=lambda item: (item[1] is Placement.OFFICIAL, -item[0].seq))

    def compensated(self, step: Step) -> str:
        """What the compensation of ``step`` puts back, as an error names it."""
        return f"file {step.file_ref}"

    def destination(self, op: LedgerOp) -> Mapping[str, str]:
        """The folders, by ID, that must read at their path before a file
        goes into one and before the op counts it there: at its commit when
        that is what makes its files count (``settles_relocation``), else at
        each file's own step."""
        return {}

    def fill(self, op: LedgerOp, steps: Collection[Step], kinds: Mapping[int, FileKind]) -> Optional[Fill]:
        """What an owner's ``legacy-fill`` must read before each new write:
        the ``FillScope`` it kept, ``NO_SCOPE`` when that is missing or
        unreadable; None for any other op."""
        return None

    def rollback_refusal(self, op: LedgerOp, steps: Sequence[Step], placed: bool) -> Optional[Refusal]:
        """Why the owner may not roll back a stopped op of this kind, a
        rollback already begun and writes in flight aside; None when they
        may. ``placed``: its new video is official."""
        return "cannot_roll_back", self.kind.value

    def discards(self, steps: Sequence[Step], kinds: Mapping[int, FileKind]) -> bool:
        """Whether the owner may give a stopped op up (``discard``), so long
        as no video of it is official and no write of it may still land (but
        see ``discard_skips``)."""
        return False

    def leaves_to_owner(self, step: Step) -> bool:
        """Whether ``step``, finding its file moved away from where the op
        found it, is skipped, the file the owner's from then on, instead of
        stopping the op."""
        return False

    def trashed_from(self, op: LedgerOp, scope: Optional[PurgeScope]) -> Optional[Placement]:
        """Where the ledger had the file of a trash step of the op when it
        opened; ``scope``: what the step froze. None for a kind that trashes
        nothing, or where nothing tells."""
        return None

    def unused_names(self, steps: Sequence[Step], kinds: Mapping[int, FileKind]) -> list[Step]:
        """The steps whose reserved official name a rolled back op never
        used: the name is free again."""
        return [s for s in steps
                if s.activates(kinds[s.file_ref]) and s.state is not StepState.VERIFIED and s.to_parent_id]


def folders_text(folders: Mapping[str, str]) -> str:
    """The folders a tidy's PLACE puts files in, by ID, and their paths, as
    its op keeps them (``ledger_op.season_scope``)."""
    return json.dumps(dict(folders), ensure_ascii=False, sort_keys=True)


class _Place(KindRules):
    kind = OpKind.PLACE
    projects_at_commit = True
    projects_at_rollback = True
    discard_trashes = True

    def destination(self, op: LedgerOp) -> Mapping[str, str]:
        """A tidy's Season folder and its ``.versions/``. None for an owner's
        PLACE: a fill has its own check (``fill``), and the others put files
        beside the official video, wherever its folder is. None either for a
        tidy's op opened before it kept them."""
        if OpTrigger(op.trigger) is not OpTrigger.AUTO or op.season_scope is None:
            return {}
        return json.loads(op.season_scope)

    def fill(self, op: LedgerOp, steps: Collection[Step], kinds: Mapping[int, FileKind]) -> Optional[Fill]:
        """A fill is a PLACE the owner started that moves a video under the
        official name (``plan_fill``): the other owner PLACEs move subtitles
        alone (``plan_subtitles``) or a video to ``.versions/`` only
        (``plan_shelve``), and a tidy's PLACE is ``auto``, before 9c184671 as
        now, so a fill of 9c184671 without ``season_scope`` is still told."""
        if OpTrigger(op.trigger) is not OpTrigger.OWNER:
            return None
        if op.season_scope is not None:
            return FillScope.read(op.season_scope) or NO_SCOPE
        if any(s.original and kinds.get(s.file_ref) is FileKind.VIDEO and s.to_placement is Placement.OFFICIAL
               for s in steps):
            return NO_SCOPE
        return None

    def discards(self, steps: Sequence[Step], kinds: Mapping[int, FileKind]) -> bool:
        """A PLACE that moves a video (the tidy's, an owner's ``legacy-fill``
        or shelve: every file of it came from the inbox; never
        ``retry-subtitles``, which moves subtitles alone) for one episode."""
        slots = {s.target_slot_id for s in steps if s.target_slot_id is not None}
        return len(slots) == 1 and any(kinds[s.file_ref] is FileKind.VIDEO for s in steps)


class _Swap(KindRules):
    """An op whose new video takes the official one's place, the old one
    going to ``recovery/`` first."""

    takes_official = True

    def rollback_refusal(self, op: LedgerOp, steps: Sequence[Step], placed: bool) -> Optional[Refusal]:
        if not any(s.to_placement is Placement.RECOVERY for s in steps):
            return "cannot_roll_back", "the op never moved an official video"
        if placed:
            return "already_placed", "switch back to the old version instead"
        return None


class _Replace(_Swap):
    kind = OpKind.REPLACE
    projects_at_commit = True
    projects_at_rollback = True


class _Switch(_Swap):
    kind = OpKind.SWITCH
    came_from = Placement.SHELF


class _Restore(KindRules):
    """Takes files back out of the trash; no file of the library moves."""

    kind = OpKind.RESTORE
    takes_official = True
    """An old swap's video returns under the official name, so the Season
    folder is guarded as before a swap."""
    restores_legacy_swap = True

    def purpose(self, op: LedgerOp) -> OpPurpose:
        """A take-back is of one download's files; the old swap's video has
        no attempt (``legacy_swap_id`` names its swap)."""
        return OpPurpose.TAKE_BACK if op.attempt_id is not None else OpPurpose.LEGACY_RESTORE

    def compensations(self, steps: Sequence[Step], lost: Collection[int]) -> list[tuple[Step, Placement]]:
        """None: a file that came back stays where it came back, and one that
        did not is still in the trash."""
        return []

    def discards(self, steps: Sequence[Step], kinds: Mapping[int, FileKind]) -> bool:
        """What it brings back may never come (its folder or file is gone, its
        name stays taken): the owner may end it."""
        return True


class _Reject(KindRules):
    """The owner does not want a version: its files go to the trash. Given up,
    what was not trashed is theirs, and the version is rejected all the same."""

    kind = OpKind.REJECT
    trashed_member = MemberDisposition.REJECTED
    projects_at_commit = False
    discard_skips = True
    releases_skipped = True

    def discards(self, steps: Sequence[Step], kinds: Mapping[int, FileKind]) -> bool:
        """The episode and its card wait for its end: the owner may always
        end it."""
        return True

    def trashed_from(self, op: LedgerOp, scope: Optional[PurgeScope]) -> Optional[Placement]:
        """A release that waited in the inbox is of one attempt
        (``plan_reject``); the reject of a shelved one names none
        (``plan_reject_shelved``)."""
        return Placement.SHELF if op.attempt_id is None else Placement.INBOX


class _Purge(KindRules):
    kind = OpKind.PURGE
    discard_skips = True
    releases_skipped = True

    def discards(self, steps: Sequence[Step], kinds: Mapping[int, FileKind]) -> bool:
        """What its files belonged to is gone or disabled already, and
        whatever still wants them waits for its end: the owner may always
        end it."""
        return True

    def leaves_to_owner(self, step: Step) -> bool:
        return step.action is StepAction.TRASH

    def trashed_from(self, op: LedgerOp, scope: Optional[PurgeScope]) -> Optional[Placement]:
        return None if scope is None else scope.placement


class _Relocate(KindRules):
    """Moves a show's files to other folders and names; no file changes its
    placement (``domain/relocate.py``)."""

    kind = OpKind.RELOCATE
    settles_relocation = True

    def compensations(self, steps: Sequence[Step], lost: Collection[int]) -> list[tuple[Step, Placement]]:
        """One per original step that may have moved its file, latest first.
        Every file leaves the new folder for ``prepared/``, under the staging
        name its first step gave it, before any goes back to the old one, so
        a shift inside one folder never meets its own files' names on the way
        back, in ``prepared/`` or in the folder."""
        touched = [s for s in steps if s.original and s.state not in _UNMOVED and s.file_ref not in lost]
        return [(s, Placement.PREPARED if s.to_placement is not Placement.PREPARED else _kept_placement(s, steps))
                for s in sorted(touched, key=lambda s: -s.seq)]

    def compensated(self, step: Step) -> str:
        return f"step {step.seq}"

    def destination(self, op: LedgerOp) -> Mapping[str, str]:
        rel = Relocation.read(op.relocation)
        return {} if rel is None else rel.destination

    def rollback_refusal(self, op: LedgerOp, steps: Sequence[Step], placed: bool) -> Optional[Refusal]:
        if Relocation.read(op.relocation) is None:
            return "cannot_roll_back", "the op keeps no relocation it can read"
        return None

    def unused_names(self, steps: Sequence[Step], kinds: Mapping[int, FileKind]) -> list[Step]:
        """None: restoring its relocation gives the slots their old official
        names and targets back."""
        return []


def _kept_placement(first: Step, steps: Sequence[Step]) -> Placement:
    """The placement a RELOCATE's file had when the op opened and keeps:
    where its second step puts it."""
    later = [s for s in steps if s.original and s.file_ref == first.file_ref and s.seq > first.seq]
    return later[0].to_placement if later else first.to_placement


_RULES: Mapping[OpKind, KindRules] = {
    rules.kind: rules
    for rules in (_Place(), _Replace(), _Reject(), _Switch(), _Purge(), _Restore(), _Relocate())
}


def rules_of(op: LedgerOp) -> KindRules:
    """The rules of the op's kind."""
    return _RULES[OpKind(op.kind)]


def purpose_of(op: LedgerOp) -> OpPurpose:
    return rules_of(op).purpose(op)
