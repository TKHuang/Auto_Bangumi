"""A RELOCATE op: a card edit of a show's title, season, year or offset
moves the show's placed files, by file ID, to the Season folder and names
the edit gives them, and flips the rule and the episode slots' keys in the
turn that commits the op (Item 37 Wave 2, ``docs/agents/series-and-season.md``).

``Relocation`` is the op's from and to (``ledger_op.relocation``): every
write of the commit, the rollback and the old folder's cleanup is derived
from it and from the op's steps, so each may run again."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from typing import Any, Optional


@dataclass(frozen=True)
class Place:
    """One Season folder of a show: the rule that names it and the folder."""

    title: str
    season: int
    year: Optional[int]
    offset: int
    root_path: str
    """``series.root_path`` (from) or ``gen_root_path`` of the edit (to)."""
    season_path: str
    """The rule's save path."""
    season_folder_id: str
    """From: the one folder the show's files sit in; to: the folder made for them."""
    versions_folder_id: Optional[str] = None
    """Its ``.versions/``; None when no shelved file moves."""


@dataclass(frozen=True)
class SlotMove:
    """One episode slot: its key and official name before and after."""

    slot_id: int
    from_key: str
    to_key: str
    from_name: str
    to_name: str
    had_official: bool
    """The slot held a ``current`` official target: a rollback puts it back."""


@dataclass(frozen=True)
class Relocation:
    series_id: int
    bangumi_id: int
    src: Place
    dst: Place
    slots: tuple[SlotMove, ...]
    clears_path_override: bool
    cleanup: Optional[str] = None
    """None until the commit; then ``pending`` (``pending:<reason>`` after a
    read that told nothing), ``trashed``, ``kept:<reason>`` or ``same_folder``.
    The one field written after the commit."""

    @property
    def moves_folder(self) -> bool:
        return self.src.season_folder_id != self.dst.season_folder_id

    def with_cleanup(self, cleanup: Optional[str]) -> "Relocation":
        return replace(self, cleanup=cleanup)

    def json(self) -> dict[str, Any]:
        return asdict(self)

    def text(self) -> str:
        return json.dumps(self.json(), ensure_ascii=False, sort_keys=True)

    @staticmethod
    def read(text: Optional[str]) -> Optional["Relocation"]:
        """The relocation ``text`` keeps; None when it is missing or unreadable."""
        if not text:
            return None
        try:
            raw = json.loads(text)
            return Relocation(
                series_id=int(raw["series_id"]), bangumi_id=int(raw["bangumi_id"]),
                src=_place(raw["src"]), dst=_place(raw["dst"]),
                slots=tuple(SlotMove(int(s["slot_id"]), str(s["from_key"]), str(s["to_key"]),
                                     str(s["from_name"]), str(s["to_name"]), bool(s["had_official"]))
                            for s in raw["slots"]),
                clears_path_override=bool(raw["clears_path_override"]),
                cleanup=None if raw.get("cleanup") is None else str(raw["cleanup"]),
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            return None


def _place(raw: dict[str, Any]) -> Place:
    year = raw.get("year")
    versions = raw.get("versions_folder_id")
    return Place(str(raw["title"]), int(raw["season"]), None if year is None else int(year), int(raw["offset"]),
                 str(raw["root_path"]), str(raw["season_path"]), str(raw["season_folder_id"]),
                 None if versions is None else str(versions))
