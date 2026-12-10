"""``domain/relocate.py``: the RELOCATE op's from and to, and the pure
planning that moves a show's files in two phases."""

from __future__ import annotations

import pytest

from module.domain.ledger_plan import LedgerFile, OpPlan, Refused
from module.domain.ledger_states import FileKind, OpKind, Placement
from module.domain.relocate import (
    Destination,
    Place,
    Relocation,
    SlotFacts,
    SlotMove,
    new_name,
    plan_relocate,
    relocate_blocks,
    shift_key,
    slot_name,
)
from module.domain.value_objects import EpisodeType
from module.services.tidy import official_stem as tidy_stem

SRC = Place("Show", 1, None, 0, "/Bangumi/Show", "/Bangumi/Show/Season 1", "D1", "V1")
DST = Place("Show", 2, 2024, 0, "/Bangumi/Show (2024)", "/Bangumi/Show (2024)/Season 2", "D2", None)
REL = Relocation(7, 9, SRC, DST, (SlotMove(3, "E01", "E01", "Show S01E01", "Show S02E01", True),), True)


@pytest.mark.unit
def test_a_relocation_reads_back_what_it_wrote():
    assert Relocation.read(REL.text()) == REL
    cleaned = REL.with_cleanup("kept:not_empty (1 files: a.ass)")
    assert Relocation.read(cleaned.text()) == cleaned and cleaned.moves_folder


@pytest.mark.unit
@pytest.mark.parametrize("text", [None, "", "{", "[]", '{"series_id": 1}', REL.text().replace('"src"', '"from"')])
def test_an_unreadable_relocation_is_none(text):
    assert Relocation.read(text) is None


@pytest.mark.unit
@pytest.mark.parametrize(("key", "delta", "shifted"), [
    ("E12", 0, "E12"), ("E12", -11, "E01"), ("E26", -25, "E01"), ("E01", 12, "E13"),
    ("E06.5", 1, "E07.5"), ("E12", -12, None), ("E01", -1, None), ("E06.5", -7, None),
    ("SP01", -11, "SP01"), ("OVA02", 3, "OVA02"), ("OAD01", -1, "OAD01"), ("MOVIE", -1, "MOVIE"),
])
def test_shift_key_moves_only_regular_episodes_and_never_to_zero(key, delta, shifted):
    assert shift_key(key, delta) == shifted


@pytest.mark.unit
@pytest.mark.parametrize(("key", "name"), [
    ("E12", "Show S02E12"), ("E06.5", "Show S02E06.5"), ("SP01", "Show SP 01"), ("MOVIE", "Show"),
])
def test_slot_name_names_an_episode_as_the_tidy_does(key, name):
    assert slot_name("Show", 2, key) == name


@pytest.mark.unit
@pytest.mark.parametrize(("key", "episode", "kind"), [("E12", 12, None), ("E06.5", 6.5, None),
                                                      ("SP01", 1, EpisodeType.SP)])
def test_slot_name_is_the_tidys_official_stem(key, episode, kind):
    assert slot_name("某番 第二季", 2, key) == tidy_stem("某番 第二季", 2, episode, kind)


MOVE = SlotMove(1, "E12", "E12", "Show S01E12", "Show S02E12", True)
VIDEO, SUB, OTHER = FileKind.VIDEO, FileKind.SUBTITLE, FileKind.OTHER
OFF, SHELF = Placement.OFFICIAL, Placement.SHELF


@pytest.mark.unit
@pytest.mark.parametrize(("name", "kind", "placement", "renamed"), [
    ("Show S01E12.mkv", VIDEO, OFF, "Show S02E12.mkv"),
    ("Show S01E12.chs.ass", SUB, OFF, "Show S02E12.chs.ass"),
    ("Show S01E12 - Previous.mp4", VIDEO, SHELF, "Show S02E12 - Previous.mp4"),
    ("Show S01E12 - TV.sc.ass", SUB, SHELF, "Show S02E12 - TV.sc.ass"),
    ("[A] Show - 12.mkv", VIDEO, OFF, "Show S02E12.mkv"),
    ("[A] Show - 12.tc.ass", SUB, OFF, "Show S02E12.tc.ass"),
    ("[A] Show - 12 - TV.mkv", VIDEO, SHELF, None),
    ("[A] Show - 12", VIDEO, OFF, None),
])
def test_new_name_changes_the_old_stem_for_the_new_one(name, kind, placement, renamed):
    assert new_name(name, kind, placement, MOVE) == renamed


@pytest.mark.unit
def test_relocate_blocks_names_every_reason_at_once():
    slots = [SlotFacts(1, 1, "E01", op_id=8), SlotFacts(2, 1, "E02", unbound="no_file_id"),
             SlotFacts(3, 2, "E03"), SlotFacts(4, 1, "E05"), SlotFacts(5, 1, "E05.0")]
    blocks = relocate_blocks(slots, series_season=1, delta=-1, unaccounted=["Show 26-38 合集"],
                             offset_shared=True)
    assert [b.code for b in blocks] == ["op_in_flight", "stray_slots", "legacy_unbound", "unaccounted_downloads",
                                        "offset_shared", "episode_below_one", "episode_key_collision"]
    assert {b.code: b.status for b in blocks}["op_in_flight"] == 409
    assert "E01 (op 8)" in blocks[0].detail and "E02" in blocks[2].detail and "合集" in blocks[3].detail_zh


@pytest.mark.unit
def test_relocate_blocks_finds_keys_that_become_one_and_nothing_when_clear():
    clash = [SlotFacts(1, 1, "E05"), SlotFacts(2, 1, "E05.0")]
    assert [b.code for b in relocate_blocks(clash, series_season=1, delta=1)] == ["episode_key_collision"]
    clear = [SlotFacts(1, 1, "E12"), SlotFacts(2, 1, "SP01")]
    assert relocate_blocks(clear, series_season=1, delta=0) == []
    assert [b.code for b in relocate_blocks(clear, series_season=1, delta=0, foreign_files=["F9"])] == [
        "legacy_unbound"]


def _f(ref, slot, name, kind=VIDEO, placement=OFF):
    return LedgerFile(ref, kind, placement, name, slot_id=slot, mime_type="video/x-matroska" if kind is VIDEO else None)


TWO = (SlotMove(1, "E01", "E01", "Show S01E01", "Show S02E01", True),
       SlotMove(2, "E02", "E02", "Show S01E02", "Show S02E02", True))


@pytest.mark.unit
def test_plan_relocate_takes_every_file_out_first_then_puts_each_in_at_its_placement():
    files = [_f(11, 1, "Show S01E01.chs.ass", SUB), _f(10, 1, "Show S01E01.mkv"),
             _f(12, 1, "Show S01E01 - Previous.mp4", VIDEO, SHELF), _f(20, 2, "Show S01E02.mkv")]
    plan = plan_relocate(TWO, files, Destination("D2", "V2"))
    assert isinstance(plan, OpPlan) and plan.kind is OpKind.RELOCATE
    phase1, phase2 = plan.steps[:4], plan.steps[4:]
    assert [(s.file_ref, s.to_parent, s.to_placement, s.target_slot_id) for s in phase1] == [
        (10, None, Placement.PREPARED, None), (20, None, Placement.PREPARED, None),
        (12, None, Placement.PREPARED, None), (11, None, Placement.PREPARED, None)]
    assert [(s.file_ref, s.to_parent, s.to_name, s.to_placement, s.target_slot_id) for s in phase2] == [
        (10, "D2", "Show S02E01.mkv", OFF, 1), (20, "D2", "Show S02E02.mkv", OFF, 2),
        (12, "V2", "Show S02E01 - Previous.mp4", SHELF, 1), (11, "D2", "Show S02E01.chs.ass", OFF, 1)]
    assert all(s.required for s in plan.steps)
    assert [s.to_name for s in phase1] == [f"{s.file_ref}-{s.to_name}" for s in phase2]
    assert [(a.slot_id, a.file_ref, a.after_seq) for a in plan.activations] == [(1, 10, 5), (2, 20, 6)]
    assert plan.slots == {1, 2}


@pytest.mark.unit
def test_plan_relocate_shifts_inside_one_folder_without_meeting_its_own_names():
    moves = (SlotMove(1, "E26", "E01", "Show S02E26", "Show S02E01", True),
             SlotMove(2, "E27", "E02", "Show S02E27", "Show S02E02", True),
             SlotMove(3, "E02", "E01", "x", "y", False))
    plan = plan_relocate(moves[:2], [_f(1, 1, "Show S02E26.mkv"), _f(2, 2, "Show S02E27.mkv")],
                         Destination("D1"))
    assert [s.to_placement for s in plan.steps] == [Placement.PREPARED] * 2 + [OFF] * 2
    assert [s.to_name for s in plan.steps[2:]] == ["Show S02E01.mkv", "Show S02E02.mkv"]
    assert [s.to_name for s in plan.steps[:2]] == ["1-Show S02E01.mkv", "2-Show S02E02.mkv"]


@pytest.mark.unit
def test_plan_relocate_gives_no_two_files_one_name_in_prepared_even_when_old_meets_new():
    moves = (SlotMove(1, "E01", "E02", "Show S01E01", "Show S01E02", True),
             SlotMove(2, "E02", "E03", "Show S01E02", "Show S01E03", True))
    plan = plan_relocate(moves, [_f(1, 1, "Show S01E01.mkv"), _f(2, 2, "Show S01E02.mkv")], Destination("D1"))
    staged = [s.to_name for s in plan.steps[:2]]
    assert len(set(staged)) == 2
    assert not set(staged) & {"Show S01E01.mkv", "Show S01E02.mkv", "Show S01E03.mkv"}


@pytest.mark.unit
def test_plan_relocate_keeps_a_shelved_cut_and_its_subtitle_together_around_a_taken_name():
    files = [_f(1, 1, "Show S01E01 - TV.mkv", VIDEO, SHELF), _f(2, 1, "Show S01E01 - TV.sc.ass", SUB, SHELF)]
    plan = plan_relocate(TWO[:1], files, Destination("D2", "V2", frozenset({"Show S02E01 - TV.mkv"})))
    assert [s.to_name for s in plan.steps[2:]] == ["Show S02E01 - TV (2).mkv", "Show S02E01 - TV (2).sc.ass"]


@pytest.mark.unit
@pytest.mark.parametrize(("files", "dst", "reason"), [
    ([_f(1, 9, "Show S01E09.mkv")], Destination("D2", "V2"), "unauthorized_file"),
    ([_f(1, 1, "Show S01E01.mkv", VIDEO, Placement.INBOX)], Destination("D2", "V2"), "not_in_library"),
    ([_f(1, 1, "Show S01E01 - TV.mkv", VIDEO, SHELF)], Destination("D2"), "no_versions_folder"),
    ([_f(1, 1, "Show S01E01.mkv"), _f(1, 1, "Show S01E01.mkv")], Destination("D2"), "file_twice"),
    ([_f(1, 1, "Show S01E01.mkv"), _f(2, 1, "[A] Show 01.mkv")], Destination("D2"), "name_twice"),
    ([_f(1, 1, "odd", OTHER)], Destination("D2"), "unnamed_file"),
    ([], Destination("D2"), "nothing_to_do"),
])
def test_plan_relocate_refuses_what_it_cannot_move_whole(files, dst, reason):
    plan = plan_relocate(TWO, files, dst)
    assert isinstance(plan, Refused) and plan.reason == reason
