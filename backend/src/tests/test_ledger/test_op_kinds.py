"""What differs between the kinds of a ledger op (``domain/op_kinds.py``),
asked with literal steps: no database, no drive."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional

import pytest

from module.domain.ledger_states import (
    FileKind,
    MemberDisposition,
    OpKind,
    Placement,
    StepAction,
    StepState,
)
from module.domain.models.ledger import LedgerOp
from module.domain.op_kinds import Step, rules_of


def rules(kind: OpKind):
    return rules_of(LedgerOp(kind=kind.value))


def step(seq: int, file_ref: int, to: Placement, *, action: StepAction = StepAction.MOVE,
         state: StepState = StepState.VERIFIED, slot: Optional[int] = None) -> Step:
    return Step(id=seq, seq=seq, file_ref=file_ref, action=action, from_parent_id=None,
                to_parent_id=None if slot is None else "season", to_name="name.mkv", to_placement=to,
                target_slot_id=slot, required=True, state=state)


def trash(seq: int, file_ref: int) -> Step:
    return step(seq, file_ref, Placement.TRASH, action=StepAction.TRASH)


PREPARED, RECOVERY, OFFICIAL, SHELF, INBOX = (Placement.PREPARED, Placement.RECOVERY, Placement.OFFICIAL,
                                              Placement.SHELF, Placement.INBOX)
Back = list[tuple[int, Placement]]
"""Compensations in order: the ``seq`` of the step undone and where its file goes back."""


@dataclass(frozen=True)
class Case:
    steps: tuple[Step, ...]
    back: Back
    lost: int
    """A file read trashed or gone."""
    back_without_lost: Back
    pending_from: int
    """The ``seq`` of the first step not sent yet: it and every later one are pending."""
    back_so_far: Back


def swap(came_from: Placement) -> Case:
    """A new video 1 for the official video 2, which ends on the shelf."""
    return Case((step(1, 1, PREPARED), step(2, 2, RECOVERY), step(3, 1, OFFICIAL, slot=5), step(4, 2, SHELF, slot=5)),
                [(1, came_from), (2, OFFICIAL)], 1, [(2, OFFICIAL)], 2, [(1, came_from)])


def untrash(seq: int, file_ref: int) -> Step:
    return step(seq, file_ref, Placement.INBOX, action=StepAction.UNTRASH)


TRASHES = Case((trash(1, 1), trash(2, 2)), [(2, INBOX), (1, INBOX)], 1, [(2, INBOX)], 2, [(1, INBOX)])

CASES: dict[OpKind, Case] = {
    # The official video 1, another version 2 and a subtitle 3.
    OpKind.PLACE: Case(
        (step(1, 1, PREPARED), step(2, 1, OFFICIAL, slot=5), step(3, 2, SHELF, slot=5), step(4, 3, OFFICIAL, slot=5)),
        [(4, INBOX), (3, INBOX), (1, INBOX)], 2, [(4, INBOX), (1, INBOX)], 4, [(3, INBOX), (1, INBOX)]),
    # A new video 1 and its other cut 2 for the official video 3.
    OpKind.REPLACE: Case(
        (step(1, 1, PREPARED), step(2, 2, SHELF, slot=5), step(3, 3, RECOVERY), step(4, 1, OFFICIAL, slot=5),
         step(5, 3, SHELF, slot=5)),
        [(2, INBOX), (1, INBOX), (3, OFFICIAL)], 1, [(2, INBOX), (3, OFFICIAL)], 3, [(2, INBOX), (1, INBOX)]),
    OpKind.SWITCH: swap(SHELF),
    # What came back stays, what did not is still in the trash.
    OpKind.RESTORE: Case((untrash(1, 1), untrash(2, 2)), [], 1, [], 2, []),
    OpKind.REJECT: TRASHES,
    OpKind.PURGE: TRASHES,
    # Videos 1 (official) and 2 (shelved) through prepared/ to their new folders.
    OpKind.RELOCATE: Case(
        (step(1, 1, PREPARED), step(2, 2, PREPARED), step(3, 1, OFFICIAL, slot=5), step(4, 2, SHELF, slot=6)),
        [(4, PREPARED), (3, PREPARED), (2, SHELF), (1, OFFICIAL)], 2, [(3, PREPARED), (1, OFFICIAL)],
        4, [(3, PREPARED), (2, SHELF), (1, OFFICIAL)]),
}


@dataclass(frozen=True)
class Answers:
    guards_official: bool = False
    skips_a_moved_trash: bool = False
    trashed_member: MemberDisposition = MemberDisposition.RETIRED
    torrent_at_commit: Optional[bool] = None
    """``placed_by_op`` of the torrent the commit settles; None: none."""
    torrent_at_rollback: bool = False
    legacy_swap: bool = False
    relocation: bool = False
    frees_unused_names: bool = True


ANSWERS: dict[OpKind, Answers] = {
    OpKind.PLACE: Answers(torrent_at_commit=True, torrent_at_rollback=True),
    OpKind.REPLACE: Answers(guards_official=True, torrent_at_commit=True, torrent_at_rollback=True),
    OpKind.SWITCH: Answers(guards_official=True),
    OpKind.RESTORE: Answers(guards_official=True, legacy_swap=True),
    OpKind.REJECT: Answers(trashed_member=MemberDisposition.REJECTED, torrent_at_commit=False),
    OpKind.PURGE: Answers(skips_a_moved_trash=True),
    OpKind.RELOCATE: Answers(relocation=True, frees_unused_names=False),
}


def test_every_kind_has_its_rules():
    assert [rules(kind).kind for kind in OpKind] == list(OpKind)
    assert set(CASES) == set(ANSWERS) == set(OpKind)


def undone(kind: OpKind, steps: tuple[Step, ...], lost: tuple[int, ...] = ()) -> Back:
    return [(s.seq, placement) for s, placement in rules(kind).compensations(steps, set(lost))]


@pytest.mark.parametrize("kind", OpKind)
def test_compensations_put_each_moved_file_back_in_order(kind):
    case = CASES[kind]
    assert undone(kind, case.steps) == case.back
    assert undone(kind, case.steps, (case.lost,)) == case.back_without_lost
    so_far = tuple(replace(s, state=StepState.PENDING) if s.seq >= case.pending_from else s for s in case.steps)
    assert undone(kind, so_far) == case.back_so_far


@pytest.mark.parametrize("kind", OpKind)
def test_what_a_kind_guards_skips_and_settles(kind):
    r = rules(kind)
    placing = step(1, 1, OFFICIAL, state=StepState.PENDING, slot=5)
    placed = step(2, 2, OFFICIAL, slot=6)
    answers = Answers(
        guards_official=r.takes_official,
        skips_a_moved_trash=r.leaves_to_owner(trash(1, 1)),
        trashed_member=r.trashed_member,
        torrent_at_commit=r.projects_at_commit,
        torrent_at_rollback=r.projects_at_rollback,
        legacy_swap=r.restores_legacy_swap,
        relocation=r.settles_relocation,
        frees_unused_names=r.unused_names((placing, placed), {1: FileKind.VIDEO, 2: FileKind.VIDEO}) == [placing],
    )
    assert answers == ANSWERS[kind]
    assert not r.leaves_to_owner(step(1, 1, SHELF))
