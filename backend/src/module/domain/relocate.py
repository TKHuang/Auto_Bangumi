"""A RELOCATE op: a card edit of a show's title, season, year or offset
moves the show's placed files, by file ID, to the Season folder and names
the edit gives them, and flips the rule and the episode slots' keys in the
turn that commits the op (Item 37 Wave 2, ``docs/agents/series-and-season.md``).

``Relocation`` is the op's from and to (``ledger_op.relocation``): every
write of the commit, the rollback and the old folder's cleanup is derived
from it and from the op's steps, so each may run again."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Optional

from module.domain.editions import VERSIONS_DIR
from module.domain.episode_naming import (
    official_stem,
    offset_number,
    split_slot_key,
    with_slot_key,
)
from module.domain.episode_versions import episode_slot_key
from module.domain.ledger_plan import (
    LedgerFile,
    OpPlan,
    PlanResult,
    Refused,
    SlotActivation,
    StepPlan,
)
from module.domain.ledger_states import (
    FileKind,
    OpKind,
    OpTrigger,
    Placement,
    StepAction,
)
from module.domain.media_types import known_extension, media_extension, subtitle_suffix
from module.domain.value_objects import EpisodeFile, EpisodeType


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
    """The title, season or year changes: every card of the show follows, so
    no pinned folder stays."""
    cleanup: Optional[str] = None
    """None until the commit; then ``pending...`` while an old folder is
    still to be looked at or read back (``services/relocate.py``
    ``clean_old_folders``), ``trashed``, ``kept:<reason>`` or
    ``same_folder``. Written after the commit, as ``show_folder_id``."""
    show_folder_id: Optional[str] = None
    """The old show folder, by its ID, when the title or the year changed:
    noted before the Season folder in it goes to the trash, which is the last
    read that tells it."""
    empty_at: Optional[str] = None
    """When the old folder the cleanup is at was first found empty (ISO, UTC);
    None before that and for the next folder."""

    @property
    def moves_folder(self) -> bool:
        return self.src.season_folder_id != self.dst.season_folder_id

    @property
    def destination(self) -> dict[str, str]:
        """Each folder the op puts files in (the new Season folder and its
        ``.versions/``) by its ID, and the path it must read at, up its chain,
        before a file goes into it and before the op commits."""
        found = {self.dst.season_folder_id: self.dst.season_path}
        if self.dst.versions_folder_id:
            found[self.dst.versions_folder_id] = f"{self.dst.season_path}/{VERSIONS_DIR}"
        return found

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
                show_folder_id=None if raw.get("show_folder_id") is None else str(raw["show_folder_id"]),
                empty_at=None if raw.get("empty_at") is None else str(raw["empty_at"]),
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            return None


def _place(raw: dict[str, Any]) -> Place:
    year = raw.get("year")
    versions = raw.get("versions_folder_id")
    return Place(str(raw["title"]), int(raw["season"]), None if year is None else int(year), int(raw["offset"]),
                 str(raw["root_path"]), str(raw["season_path"]), str(raw["season_folder_id"]),
                 None if versions is None else str(versions))


# Keys and names

def shift_key(key: str, delta: int) -> Optional[str]:
    """The key an episode has when its rule's offset changes by ``delta``
    (``offset_number``): ``E12`` and -11 is ``E01``, ``E06.5`` and +1 is
    ``E07.5``, ``SP01`` and ``MOVIE`` keep theirs. None when the episode
    would be 0 or below."""
    found = split_slot_key(key)
    if found is None:
        return key
    prefix, number = found
    kind = None if prefix == "E" else EpisodeType(prefix)
    shifted = offset_number(number, kind, delta)
    return None if shifted is None else episode_slot_key(shifted, kind)


def slot_name(title: str, season: int, key: str) -> str:
    """The official name (no extension) of the episode ``key`` of a show,
    as the tidy names it (``Title S02E12``, ``Title SP 01``)."""
    ep = with_slot_key(EpisodeFile(media_path="x.mkv", title=title, season=season, suffix=".mkv"), key)
    return official_stem(ep, title, "advance")


def staging_name(ref: int, name: str) -> str:
    """The name a file of the op holds in its ``prepared/``: its ledger ID in
    front of its new name, so no two files of the op ever meet there, on the
    way out or rolling back (a shift by one gives one file's new name to
    another file's old one)."""
    return f"{ref}-{name}"


def new_name(name: str, kind: FileKind, placement: Placement, move: SlotMove,
             mime_type: Optional[str] = None) -> Optional[str]:
    """The name a file of the slot takes: its name with the old official
    stem in front changed for the new one (a video, its subtitles, a
    ``.versions/`` cut ``<official> - <label><ext>``); a file not named
    after the old stem takes the new stem with its own extension (an
    official video, a subtitle with its language tag). None when no name
    can be told (a shelved file of another name, a video with no extension)."""
    if name.startswith(move.from_name):
        return move.to_name + name[len(move.from_name):]
    if placement is not Placement.OFFICIAL:
        return None
    if kind is FileKind.VIDEO:
        extension = media_extension(name, mime_type)
        return None if extension is None else move.to_name + extension
    if kind is FileKind.SUBTITLE:
        return move.to_name + subtitle_suffix(name)
    extension = known_extension(name)
    return move.to_name + extension if extension else None


# What stops a relocate before any cloud call


@dataclass(frozen=True)
class SlotFacts:
    """One episode slot of the show as the database holds it now."""

    slot_id: int
    season: int
    key: str
    op_id: Optional[int] = None
    unbound: Optional[str] = None
    """Why its official video is not the ledger's yet (``no_file_id``,
    ``legacy_account``), else None."""
    loose: int = 0
    """Other versions from before the ledger that may sit in the library
    with no ledger file (a member with a file ID the ledger never took)."""
    shifts: bool = True
    """False: only other cards have releases of it, so an offset change of
    the edited card leaves it alone (qBittorrent; the ledger refuses one
    while another card has downloads)."""

    def key_after(self, delta: int) -> Optional[str]:
        return shift_key(self.key, delta if self.shifts else 0)


@dataclass(frozen=True)
class Block:
    code: str
    status: int
    detail: str
    detail_zh: str


def relocate_blocks(slots: Sequence[SlotFacts], *, series_season: int, delta: int,
                    unaccounted: Sequence[str] = (), offset_shared: bool = False,
                    foreign_files: Sequence[str] = ()) -> list[Block]:
    """Every reason the show's files cannot move now, read from the
    database alone; empty when nothing stops it. ``unaccounted``: names of
    downloads the ledger holds no file of (a batch, a download from before
    the ledger); ``offset_shared``: the offset changes while another card
    of the show has downloads; ``foreign_files``: library files of the
    show's slots that are not this account's."""
    blocks: list[Block] = []
    busy = [s for s in slots if s.op_id is not None]
    if busy:
        keys = ", ".join(f"{s.key} (op {s.op_id})" for s in busy)
        blocks.append(Block("op_in_flight", 409, f"an operation is still changing {keys}; finish it in the "
                                                 "version center first",
                            f"{keys} 还有未完成的操作，请先在版本中心处理"))
    stray = [s for s in slots if s.season != series_season]
    if stray:
        keys = ", ".join(f"S{s.season:02d}{s.key}" for s in stray)
        blocks.append(Block("stray_slots", 422, f"episodes of another season are left over: {keys}",
                            f"这部番有旧季数的集数残留：{keys}"))
    unbound = [s for s in slots if s.unbound is not None or s.loose]
    if unbound or foreign_files:
        keys = ", ".join(s.key for s in unbound) or ", ".join(foreign_files[:5])
        count = len(unbound) or len(foreign_files)
        blocks.append(Block(
            "legacy_unbound", 422,
            f"{count} episode(s) are videos from before the file ledger whose file is not confirmed yet "
            f"({keys}); confirm them under Old videos in the version center first, then change the season",
            f"有 {count} 集是文件账本之前下载的旧文件，还没确认是哪个文件（{keys}），"
            "请先到版本中心的“旧文件”核对并确认，之后再修改季度"))
    if unaccounted:
        names = ", ".join(repr(n) for n in unaccounted[:3])
        blocks.append(Block(
            "unaccounted_downloads", 422,
            f"{len(unaccounted)} download(s) are not in the file ledger (such as {names}): a batch or a "
            "download from before the ledger, which a season change cannot move",
            f"有 {len(unaccounted)} 个下载不在文件账本里（例如 {names}，合集或账本之前的下载），改季度搬不到它们"))
    if offset_shared:
        blocks.append(Block("offset_shared", 422, "another card of this show has downloads; the episode offset "
                                                  "is shared by every card's files",
                            "多个字幕组共用这部番，不能只改其中一个的偏移"))
    below = [s.key for s in slots if s.key_after(delta) is None]
    if below:
        blocks.append(Block("episode_below_one", 422,
                            f"the offset change {delta:+d} puts {', '.join(below)} at episode 0 or below",
                            f"偏移 {delta:+d} 会让 {', '.join(below)} 变成第 0 集以下"))
    seen: dict[str, str] = {}
    clashes: list[str] = []
    for s in slots:
        to = s.key_after(delta)
        if to is None:
            continue
        if to in seen:
            clashes.append(f"{seen[to]} and {s.key} -> {to}")
        seen[to] = s.key
    if clashes:
        blocks.append(Block("episode_key_collision", 422, f"episodes would become one: {'; '.join(clashes)}",
                            f"这些集数会变成同一集：{'; '.join(clashes)}"))
    return blocks


# The plan


@dataclass(frozen=True)
class Destination:
    season_folder_id: str
    versions_folder_id: Optional[str] = None
    shelf_taken: frozenset[str] = frozenset()
    """Names in the destination ``.versions/`` that are not the op's own."""


_PHASE2_ORDER = {(FileKind.VIDEO, Placement.OFFICIAL): 0, (FileKind.VIDEO, Placement.SHELF): 1,
                 (FileKind.SUBTITLE, Placement.OFFICIAL): 2}


def _order(f: LedgerFile, keys: Mapping[int, str]) -> tuple:
    return (_PHASE2_ORDER.get((f.kind, f.placement), 3), keys[f.slot_id], f.id)


@dataclass
class _Names:
    move: SlotMove
    taken: set[str]
    shelf: dict[str, str] = field(default_factory=dict)
    """Each shelved video's old stem to its new stem."""

    def shelved_video(self, f: LedgerFile) -> Optional[str]:
        extension = known_extension(f.name) or media_extension(f.name, f.mime_type) or ""
        stem = f.name[: len(f.name) - len(extension)] if extension and f.name.endswith(extension) else f.name
        if not stem.startswith(self.move.from_name):
            return None
        rest, candidate, n = stem[len(self.move.from_name):], None, 1
        while True:
            candidate = self.move.to_name + rest + ("" if n == 1 else f" ({n})")
            if candidate + extension not in self.taken:
                break
            n += 1
        self.shelf[stem] = candidate
        self.taken.add(candidate + extension)
        return candidate + extension

    def shelved_other(self, f: LedgerFile) -> Optional[str]:
        stems = sorted((s for s in self.shelf if f.name.startswith(s + ".")), key=len, reverse=True)
        if stems:
            return self.shelf[stems[0]] + f.name[len(stems[0]):]
        return new_name(f.name, f.kind, f.placement, self.move, f.mime_type)


def plan_relocate(moves: Sequence[SlotMove], files: Sequence[LedgerFile], dst: Destination) -> PlanResult:
    """Every library file of the show's slots in two phases: first each to
    the op's ``prepared/`` under a name of its own (``staging_name``), then
    each into the new Season folder (or its ``.versions/``) at its old
    placement under its new name, renamed in ``prepared/`` right before it
    leaves. No file goes into a folder before every file has left it, and
    no two files share a name in ``prepared/``, so a shift inside one
    folder never meets its own files' names, nor does its rollback. Every
    step is required; each official video's second step switches its slot;
    the op claims every slot."""
    by_slot = {m.slot_id: m for m in moves}
    keys = {m.slot_id: m.from_key for m in moves}
    seen: set[int] = set()
    for f in files:
        if f.id in seen:
            return Refused("file_twice", str(f.id))
        seen.add(f.id)
        if f.slot_id not in by_slot:
            return Refused("unauthorized_file", f"{f.id} is of no slot of the move")
        if f.placement not in (Placement.OFFICIAL, Placement.SHELF):
            return Refused("not_in_library", f"{f.id} is {f.placement.value}")
        if f.placement is Placement.SHELF and not dst.versions_folder_id:
            return Refused("no_versions_folder", str(f.id))
    ordered = sorted(files, key=lambda f: _order(f, keys))
    names: dict[int, str] = {}
    per_slot = {m.slot_id: _Names(m, set(dst.shelf_taken)) for m in moves}
    for f in sorted(ordered, key=lambda f: (f.placement is not Placement.SHELF or f.kind is not FileKind.VIDEO,)):
        n = per_slot[f.slot_id]
        if f.placement is Placement.SHELF:
            name = n.shelved_video(f) if f.kind is FileKind.VIDEO else n.shelved_other(f)
        else:
            name = new_name(f.name, f.kind, f.placement, n.move, f.mime_type)
        if name is None:
            return Refused("unnamed_file", f"{f.id} {f.name!r}")
        names[f.id] = name
    for placement in (Placement.OFFICIAL, Placement.SHELF):
        placed = [names[f.id] for f in files if f.placement is placement]
        if len(placed) != len(set(placed)):
            return Refused("name_twice", f"two files would take one name in the {placement.value} folder")
    steps: list[StepPlan] = [StepPlan(f.id, StepAction.MOVE, None, staging_name(f.id, names[f.id]),
                                      Placement.PREPARED)
                             for f in ordered]
    activations: list[SlotActivation] = []
    for f in ordered:
        folder = dst.season_folder_id if f.placement is Placement.OFFICIAL else dst.versions_folder_id
        steps.append(StepPlan(f.id, StepAction.MOVE, folder, names[f.id], f.placement, True, f.slot_id))
        if f.kind is FileKind.VIDEO and f.placement is Placement.OFFICIAL:
            activations.append(SlotActivation(f.slot_id, f.id, len(steps)))
    if not steps:
        return Refused("nothing_to_do")
    return OpPlan(OpKind.RELOCATE, OpTrigger.OWNER, None, tuple(steps), tuple(activations),
                  frozenset(by_slot))
