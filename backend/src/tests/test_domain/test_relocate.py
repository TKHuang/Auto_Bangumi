"""``domain/relocate.py``: the RELOCATE op's from and to, and the pure
planning that moves a show's files in two phases."""

from __future__ import annotations

import pytest

from module.domain.relocate import Place, Relocation, SlotMove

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
