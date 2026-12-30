"""Which episode slot each release of a show belongs in, once slots an older
program left are put right. Pure: no session, no downloader.

A release is of one episode: the one its names read as, with its card's
offset. Older programs broke that in three ways, and an edit repairs them before
it changes anything:

* an edit gave a release a new slot and left it in the old one too, where it
  is in use and pinned, while the new slot, still held by the next episode's
  release, holds it as ``token_mismatch``;
* an offset was added to the number of a special;
* an offset was saved for a show pinned to its folder, and the episodes were
  left where they were. The rows do not tell which of the two is right, so only
  an edit of such a show, whose page showed the offset, goes by it
  (``by_offset``).

A slot follows the release in use in it, so its pin, its line and its other
versions stay together. When two episodes turn out to be one, the pin beside the
file in use holds; any other is a question for the owner (``PINNED_BEFORE``). An
older program wrote whether a file is there in one of the two only: where they
disagree the rows cannot tell, and the settle looks."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Optional

from module.domain.episode_naming import split_slot_key
from module.domain.episode_versions import HoldReason

_DOUBTS = frozenset({HoldReason.TOKEN_MISMATCH, HoldReason.MULTI_CANDIDATES})
"""The holds that compare a release with the others of its slot."""

PINNED_BEFORE_DETAIL = "它原本被當成另一集，並且鎖定在它；其實是同一集，而這一集現在用的是另一個檔案"


@dataclass(frozen=True)
class Seat:
    """One release in one slot."""

    member_id: int
    torrent_id: int
    hold: Optional[HoldReason]
    gone: Optional[bool]
    """Its file is no longer there; None: its rows disagree."""


@dataclass(frozen=True)
class SeatedSlot:
    slot_id: int
    season: int
    key: str
    active: Optional[int]
    pinned: Optional[int]
    lineage: Optional[int]
    name: str
    """Its official name."""
    seats: tuple[Seat, ...]

    @property
    def place(self) -> tuple[int, str]:
        return self.season, self.key

    def of(self, torrent_id: int) -> Optional[Seat]:
        return next((seat for seat in self.seats if seat.torrent_id == torrent_id), None)

    def in_use(self) -> Optional[Seat]:
        by_id = {seat.member_id: seat for seat in self.seats}
        named = next((by_id[m] for m in (self.active, self.pinned, self.lineage) if m in by_id), None)
        return named or next((seat for seat in self.seats if seat.hold is None), None)


def _kind(key: str) -> str:
    found = split_slot_key(key)
    return found[0] if found else key


def seat_releases(
    slots: Sequence[SeatedSlot], season: int, read: Callable[[int], Optional[str]], *, by_offset: bool = False
) -> list[SeatedSlot]:
    """The slots of a show, now of ``season``, with every release in the one
    slot it belongs in. ``read`` is the key of the slot a torrent reads as,
    None when its name does not tell. ``by_offset``: also a regular episode
    whose release is in one slot goes by that; without it nothing is known to
    be wrong there. Names stay as they are. A slot that is not returned has no
    release any more."""
    places: dict[int, list[SeatedSlot]] = defaultdict(list)
    for slot in slots:
        for seat in slot.seats:
            places[seat.torrent_id].append(slot)

    def right_place(slot: SeatedSlot) -> tuple[int, str]:
        in_use = slot.in_use()
        if in_use is None or (
                not by_offset and _kind(slot.key) == "E" and len(places[in_use.torrent_id]) == 1):
            return slot.place
        key = read(in_use.torrent_id)
        return slot.place if key is None or _kind(key) != _kind(slot.key) else (season, key)

    right = {slot.slot_id: right_place(slot) for slot in slots}
    said: dict[int, set[Optional[bool]]] = defaultdict(set)
    for slot in slots:
        for seat in slot.seats:
            said[seat.torrent_id].add(seat.gone)
    gone = {torrent: next(iter(told)) if len(told) == 1 else None for torrent, told in said.items()}

    def stays(slot: SeatedSlot, seat: Seat) -> bool:
        among = places[seat.torrent_id]
        if len(among) == 1:
            if seat.hold is not HoldReason.TOKEN_MISMATCH:
                return True
            key = read(seat.torrent_id)
            return key is None or _kind(key) != _kind(slot.key) or (season, key) == right[slot.slot_id]
        key = read(seat.torrent_id)
        own = [s for s in among if right[s.slot_id] == (season, key)]
        return slot in own if own else slot is max(among, key=lambda s: _claim(s, s.of(seat.torrent_id)))

    together: dict[tuple[int, str], list[SeatedSlot]] = defaultdict(list)
    for slot in slots:
        seats = tuple(seat for seat in slot.seats if stays(slot, seat))
        if seats:
            together[right[slot.slot_id]].append(replace(slot, seats=seats))
    return [_one_slot(place, group, gone, read) for place, group in together.items()]


def _claim(slot: SeatedSlot, seat: Seat) -> tuple:
    return (seat.member_id == slot.pinned, seat.member_id == slot.active, seat.hold is None, seat.member_id)


def _one_slot(
    place: tuple[int, str], group: list[SeatedSlot], gone: dict[int, Optional[bool]],
    read: Callable[[int], Optional[str]],
) -> SeatedSlot:
    """The slots of one episode as one: the one that has its key already, with
    the release in use there, takes in the others."""
    releases = {seat.member_id: seat.torrent_id for slot in group for seat in slot.seats}

    def there(member: Optional[int]) -> bool:
        return member in releases and gone[releases[member]] is False

    base = max(group, key=lambda s: (s.place == place, there(s.active), s.slot_id))
    order = [base, *(slot for slot in group if slot is not base)]
    seats: dict[int, Seat] = {}
    for slot in order:
        for seat in slot.seats:
            seats.setdefault(seat.torrent_id, seat)

    def seated(member: Optional[int]) -> Optional[int]:
        return seats[releases[member]].member_id if member in releases else None

    def first(members: Sequence[Optional[int]]) -> Optional[int]:
        return next((m for m in members if m is not None), None)

    used = next((s for s in order if there(s.active)), None) or next(
        (s for s in order if seated(s.active) is not None), base)
    active = seated(used.active)
    # A pin that came from another slot than the file in use would have that
    # file replaced, and deleted, by an edit nobody made for it.
    pinned = seated(used.pinned) if there(used.pinned) or len(group) == 1 else None
    if pinned is None:
        pinned = first([p for s in order if (p := seated(s.pinned)) is not None and active in (None, p)])
    left_open = {seated(s.pinned) for s in order if s.pinned in releases and not gone[releases[s.pinned]]} - {pinned}

    def cleared(seat: Seat) -> bool:
        """The hold compared the release with one that is not in use here."""
        alone = active is None and read(seat.torrent_id) in (None, place[1])
        return seat.hold in _DOUBTS and (alone or seat.member_id == active)

    def hold(seat: Seat) -> Optional[HoldReason]:
        if seat.member_id in left_open:
            return HoldReason.PINNED_BEFORE
        return None if cleared(seat) else seat.hold

    return SeatedSlot(
        base.slot_id, *place, active, pinned, first([seated(s.lineage) for s in order]), base.name,
        tuple(replace(seat, hold=hold(seat), gone=gone[seat.torrent_id]) for seat in seats.values()),
    )
