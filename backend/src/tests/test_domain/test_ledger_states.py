"""ledger_states: every state has its moves, the finished ones none."""

import pytest

from module.domain.ledger_states import (
    ATTEMPT_NEXT,
    FINISHED_OP_STATES,
    OP_NEXT,
    REQUIRED_KINDS,
    STEP_NEXT,
    AttemptState,
    FileKind,
    IllegalTransition,
    OpState,
    StepState,
    check_attempt_move,
    check_op_move,
    check_step_move,
)


def test_every_state_is_in_its_table():
    assert set(ATTEMPT_NEXT) == set(AttemptState)
    assert set(OP_NEXT) == set(OpState)
    assert set(STEP_NEXT) == set(StepState)
    assert FINISHED_OP_STATES == {OpState.COMMITTED, OpState.ROLLED_BACK}
    assert REQUIRED_KINDS == {FileKind.VIDEO, FileKind.UNKNOWN}


def test_nothing_moves_back_to_planned_or_out_of_a_finished_op():
    assert all(OpState.PLANNED not in following for following in OP_NEXT.values())
    for state in FINISHED_OP_STATES:
        for new in OpState:
            with pytest.raises(IllegalTransition):
                check_op_move(state, new)


def test_moves_are_checked():
    check_attempt_move(AttemptState.SUBMITTING, AttemptState.DOWNLOADING)
    check_step_move(StepState.PENDING, StepState.VERIFIED)
    with pytest.raises(IllegalTransition):
        check_attempt_move(AttemptState.LEGACY, AttemptState.COMPLETE)
    with pytest.raises(IllegalTransition):
        check_step_move(StepState.VERIFIED, StepState.SENT)


def test_an_inventorying_attempt_may_fail_and_never_go_back():
    """U3 round 2 (Sol R2-05): an attempt that lost its root or folder while
    inventorying must leave the live states so the owner can retry."""
    check_attempt_move(AttemptState.INVENTORYING, AttemptState.FAILED)
    for back in (AttemptState.SUBMITTING, AttemptState.DOWNLOADING, AttemptState.LEGACY):
        with pytest.raises(IllegalTransition):
            check_attempt_move(AttemptState.INVENTORYING, back)
    with pytest.raises(IllegalTransition):
        check_attempt_move(AttemptState.FAILED, AttemptState.INVENTORYING)
