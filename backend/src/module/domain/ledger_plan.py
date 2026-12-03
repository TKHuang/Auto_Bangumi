"""Plans of ledger operations: which ledger files move where, in what order.

A planner only sees the ledger files it is handed (``LedgerFile``) and the
folders of the episode (``SlotTarget``); it has no session and no cloud, so
it cannot pick up a file nobody authorized. Every step of a plan names one
of the files it was given.

Rules every plan keeps:

* PLACE takes only files still in the inbox, of the attempt it names. A
  rejected or trashed file is never placed again. It places every video it
  is handed or none: a video with no episode or no slot to go to refuses
  the plan, never stays behind in the inbox unnoticed.
* A slot gets at most one video under its official name.
* REPLACE, SWITCH and RESTORE run: the new video to the op's ``prepared/``
  folder under the official name, the current official video to the op's
  ``recovery/`` folder (never the trash), the new video into the Season
  folder (the slot switches here), then the old video to ``.versions/``,
  where it stays. A REPLACE by a release with several videos shelves the
  others in the same op, as required steps.
* A step into an episode's Season folder or ``.versions/`` names the slot
  (``target_slot_id``) the file belongs to once it is verified.
* Subtitles are never required and move after every video; a release's
  subtitle goes only to its own episode.
* A later release of an episode that has more than one version waits for
  the owner; a single-version episode's same-group upgrade may run alone.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Union

from module.domain.editions import (
    EditionKind,
    free_shelf_name,
    kind_label,
    pick_official,
)
from module.domain.file_classify import Classification, EpisodeVerdict
from module.domain.ledger_states import (
    FileKind,
    OpKind,
    OpTrigger,
    Placement,
    StepAction,
)
from module.domain.media_types import known_extension, media_extension

PREVIOUS_LABEL = "Previous"
EXTRA_LABEL = "Extra"
_LANGUAGE_TAG = re.compile(
    r"(?:[a-z]{2,3}(?:[-_][a-z]{2,4})?|big5|jpsc|jptc|[简簡繁][体體中日]{0,2}(?:中文)?|中文|日文)", re.IGNORECASE
)


@dataclass(frozen=True)
class LedgerFile:
    """A ``cloud_file`` row as a planner sees it."""

    id: int
    kind: FileKind
    placement: Placement
    name: str
    slot_id: Optional[int] = None
    attempt_id: Optional[int] = None
    mime_type: Optional[str] = None
    edition_kind: Optional[EditionKind] = None
    edition_label: Optional[str] = None
    size: Optional[int] = None


@dataclass(frozen=True)
class SlotTarget:
    """An episode's official name and the folders it lives in."""

    slot_id: int
    official_name: str
    season_folder_id: str
    versions_folder_id: str
    shelf_taken: frozenset[str] = frozenset()


@dataclass(frozen=True)
class StepPlan:
    """One cloud change. ``to_parent`` None means the op's own folder for
    ``to_placement`` (``prepared`` or ``recovery``), or the trash."""

    file_ref: int
    action: StepAction
    to_parent: Optional[str]
    to_name: Optional[str]
    to_placement: Placement
    required: bool = True
    target_slot_id: Optional[int] = None


@dataclass(frozen=True)
class SlotActivation:
    """Make ``file_ref`` the slot's official file once step ``after_seq``
    (1-based) is verified. Stored as that step: ``to_placement`` official,
    ``target_slot_id`` the slot."""

    slot_id: int
    file_ref: int
    after_seq: int


@dataclass(frozen=True)
class OpPlan:
    kind: OpKind
    trigger: OpTrigger
    attempt_id: Optional[int]
    steps: tuple[StepPlan, ...]
    activations: tuple[SlotActivation, ...] = ()
    other_slots: frozenset[int] = frozenset()

    @property
    def file_refs(self) -> frozenset[int]:
        return frozenset(step.file_ref for step in self.steps)

    @property
    def slots(self) -> frozenset[int]:
        """The slots the op claims: those it switches and ``other_slots``."""
        return frozenset(a.slot_id for a in self.activations) | self.other_slots


@dataclass(frozen=True)
class Refused:
    reason: str
    detail: str = ""


PlanResult = Union[OpPlan, Refused]


class LaterRelease(str, Enum):
    AUTO_REPLACE = "auto_replace"
    AWAITING_OWNER = "awaiting_owner"


def is_multi_version(slot_files: Iterable[LedgerFile], incoming_videos: int = 1) -> bool:
    """Whether an episode has more than one version: the new torrent holds
    several videos of it, or the slot keeps one on the shelf or by edition."""
    if incoming_videos > 1:
        return True
    return any(
        f.kind is FileKind.VIDEO and (f.placement is Placement.SHELF or f.edition_kind is not None)
        for f in slot_files
    )


def route_later_release(*, upgrade: bool, multi_version: bool) -> LaterRelease:
    """A later release replaces the official video by itself only when the
    version rules call it an upgrade (same group, newer version) and the
    episode has one version; otherwise the version center asks the owner."""
    return LaterRelease.AUTO_REPLACE if upgrade and not multi_version else LaterRelease.AWAITING_OWNER


def subtitle_suffix(name: str) -> str:
    """``.sc.ass`` of ``Show - 10.sc.ass``: the extension and a language tag
    before it, if any."""
    extension = known_extension(name)
    stem = name[: -len(extension)] if extension else name
    head, dot, tag = stem.rpartition(".")
    if dot and head and _LANGUAGE_TAG.fullmatch(tag):
        return f".{tag}{extension}"
    return extension


class _Builder:
    def __init__(self, files: Mapping[int, LedgerFile]):
        self.files = files
        self.steps: list[StepPlan] = []
        self.activations: list[SlotActivation] = []

    def step(self, file_ref: int, action: StepAction, to_parent: Optional[str], to_name: Optional[str],
             to_placement: Placement, required: bool = True, slot_id: Optional[int] = None) -> int:
        if file_ref not in self.files:
            raise _Refuse("unauthorized_file", str(file_ref))
        self.steps.append(StepPlan(file_ref, action, to_parent, to_name, to_placement, required, slot_id))
        return len(self.steps)

    def into(self, target: SlotTarget, file_ref: int, folder: str, name: str, placement: Placement,
             required: bool = True) -> int:
        """A move into one of the episode's folders; the file joins its slot."""
        return self.step(file_ref, StepAction.MOVE, folder, name, placement, required, target.slot_id)

    def activate(self, slot_id: int, file_ref: int, after_seq: int) -> None:
        self.activations.append(SlotActivation(slot_id, file_ref, after_seq))

    def plan(self, kind: OpKind, trigger: OpTrigger, attempt_id: Optional[int],
             other_slots: frozenset[int] = frozenset()) -> OpPlan:
        if not self.steps:
            raise _Refuse("nothing_to_do")
        return OpPlan(kind, trigger, attempt_id, tuple(self.steps), tuple(self.activations), other_slots)


@dataclass
class _Refuse(Exception):
    reason: str
    detail: str = ""


def _refusing(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs) -> PlanResult:
        try:
            return fn(*args, **kwargs)
        except _Refuse as refused:
            return Refused(refused.reason, refused.detail)
    return run


def _require(ok: bool, reason: str, detail: str = "") -> None:
    if not ok:
        raise _Refuse(reason, detail)


def _video_name(stem: str, f: LedgerFile) -> tuple[str, str]:
    extension = media_extension(f.name, f.mime_type)
    _require(extension is not None, "no_extension", f.name)
    return f"{stem}{extension}", extension


def _label(f: LedgerFile, fallback: str) -> str:
    return f.edition_label or (kind_label(f.edition_kind) if f.edition_kind else None) or fallback


@dataclass
class _Shelf:
    target: SlotTarget
    taken: set[str] = field(default_factory=set)

    def name(self, label: str, extension: str) -> str:
        name = free_shelf_name(
            self.target.official_name, label, extension, frozenset(self.taken | self.target.shelf_taken)
        )
        self.taken.add(name)
        return name


def _swap_in(b: _Builder, target: SlotTarget, incoming: LedgerFile, outgoing: Optional[LedgerFile],
             outgoing_label: Optional[str], shelf: Optional[_Shelf] = None) -> Optional[str]:
    """prepared -> recovery -> official (slot switches) -> shelf. Returns the
    shelved video's name without its extension."""
    official, _ = _video_name(target.official_name, incoming)
    b.step(incoming.id, StepAction.MOVE, None, official, Placement.PREPARED)
    if outgoing is not None:
        b.step(outgoing.id, StepAction.MOVE, None, outgoing.name, Placement.RECOVERY)
    placed = b.into(target, incoming.id, target.season_folder_id, official, Placement.OFFICIAL)
    b.activate(target.slot_id, incoming.id, placed)
    if outgoing is None:
        return None
    _, extension = _video_name(target.official_name, outgoing)
    name = (shelf or _Shelf(target)).name(outgoing_label or _label(outgoing, PREVIOUS_LABEL), extension)
    b.into(target, outgoing.id, target.versions_folder_id, name, Placement.SHELF)
    return name[: -len(extension)]


def _shelve(b: _Builder, shelf: _Shelf, f: LedgerFile, label: str) -> None:
    _, extension = _video_name(shelf.target.official_name, f)
    b.into(shelf.target, f.id, shelf.target.versions_folder_id, shelf.name(label, extension), Placement.SHELF)


def _stem(name: str, suffix: str) -> str:
    return name[: len(name) - len(suffix)] if suffix else name


def _check_official(f: LedgerFile, target: SlotTarget) -> None:
    _require(f.kind is FileKind.VIDEO and f.placement is Placement.OFFICIAL and f.slot_id == target.slot_id,
             "not_the_official_video", str(f.id))


def _authorize(files: Sequence[LedgerFile]) -> dict[int, LedgerFile]:
    authorized: dict[int, LedgerFile] = {}
    for f in files:
        _require(f.id not in authorized, "file_twice", str(f.id))
        authorized[f.id] = f
    return authorized


@_refusing
def plan_place(
    attempt_id: int,
    classification: Classification,
    files: Sequence[LedgerFile],
    targets: Mapping[int, SlotTarget],
    trigger: OpTrigger = OpTrigger.AUTO,
) -> PlanResult:
    """First placement of an attempt's videos in the slots of ``targets``
    (slots with no official video yet). One video of each episode takes the
    official name (uncensored first); its other editions and extras go to
    ``.versions/``; subtitles of the official video follow, not required.
    Refused unless every video and every file of unknown kind it is handed
    gets a step."""
    _require(classification.problem is None, "attempt_problem",
             classification.problem.value if classification.problem else "")
    authorized = _authorize(files)
    for f in authorized.values():
        _require(f.placement is Placement.INBOX, "not_in_inbox", f"{f.id} is {f.placement.value}")
        _require(f.attempt_id == attempt_id, "other_attempt", str(f.id))
    b = _Builder(authorized)
    subtitles: list[tuple[SlotTarget, EpisodeVerdict]] = []
    for slot_id in sorted(targets):
        target = targets[slot_id]
        videos = [v for v in classification.videos_of(slot_id) if v.file_ref in authorized]
        full = [v for v in videos if not v.extra]
        if not full:
            continue
        official_ref = full[0].file_ref if len(full) == 1 else pick_official(
            [(v.file_ref, v.edition or EditionKind.OTHER, authorized[v.file_ref].size) for v in full]
        )
        _swap_in(b, target, authorized[official_ref], None, None)
        shelf = _Shelf(target)
        for v in videos:
            if v.file_ref != official_ref:
                f = authorized[v.file_ref]
                _shelve(b, shelf, f, v.label or (EXTRA_LABEL if v.extra else _label(f, EXTRA_LABEL)))
        subtitles.extend((target, v) for v in classification.subtitles_of(slot_id) if v.file_ref in authorized)
    planned = {step.file_ref for step in b.steps}
    left = sorted(f.id for f in authorized.values()
                  if f.kind in (FileKind.VIDEO, FileKind.UNKNOWN) and f.id not in planned)
    _require(not left, "unplanned_video", ", ".join(map(str, left)))
    taken: set[tuple[int, str]] = set()
    for target, v in subtitles:
        name = target.official_name + subtitle_suffix(authorized[v.file_ref].name)
        if (target.slot_id, name) in taken:
            continue
        taken.add((target.slot_id, name))
        b.into(target, v.file_ref, target.season_folder_id, name, Placement.OFFICIAL, required=False)
    return b.plan(OpKind.PLACE, trigger, attempt_id)


@_refusing
def plan_replace(
    target: SlotTarget,
    incoming: LedgerFile,
    outgoing: LedgerFile,
    *,
    trigger: OpTrigger,
    multi_version: bool,
    sibling_videos: Sequence[LedgerFile] = (),
    incoming_subtitles: Sequence[LedgerFile] = (),
    outgoing_subtitles: Sequence[LedgerFile] = (),
    outgoing_label: Optional[str] = None,
) -> PlanResult:
    """Replace the official video with a newer release from the inbox. The
    old video ends on ``.versions/`` (never the trash), its ledger subtitles
    with it; the release's other videos (``sibling_videos``, its other
    editions) go to ``.versions/`` too, required; then the new subtitles take
    the official names. A new subtitle must be of this episode: already in
    the slot, or named as the incoming video is (``Show - 11.sc.ass`` for
    ``Show - 11.mkv``). A release with several videos is never automatic."""
    if trigger is OpTrigger.AUTO:
        _require(not multi_version and not sibling_videos, LaterRelease.AWAITING_OWNER.value)
    authorized = _authorize([incoming, outgoing, *sibling_videos, *incoming_subtitles, *outgoing_subtitles])
    _require(incoming.kind is FileKind.VIDEO and incoming.placement is Placement.INBOX
             and incoming.slot_id in (None, target.slot_id), "not_an_inbox_video", str(incoming.id))
    _check_official(outgoing, target)
    for v in sibling_videos:
        _require(v.kind is FileKind.VIDEO and v.placement is Placement.INBOX and v.attempt_id == incoming.attempt_id
                 and v.slot_id in (None, target.slot_id), "not_a_sibling_video", str(v.id))
    incoming_stem = _stem(incoming.name, known_extension(incoming.name) or "")
    for s in incoming_subtitles:
        _require(s.kind is FileKind.SUBTITLE and s.placement is Placement.INBOX
                 and s.attempt_id == incoming.attempt_id, "not_an_inbox_subtitle", str(s.id))
        of_episode = s.slot_id == target.slot_id or (
            s.slot_id is None and _stem(s.name, subtitle_suffix(s.name)) == incoming_stem)
        _require(of_episode, "subtitle_of_another_episode", str(s.id))
    for s in outgoing_subtitles:
        _require(s.kind is FileKind.SUBTITLE and s.placement is Placement.OFFICIAL
                 and s.slot_id == target.slot_id, "not_an_official_subtitle", str(s.id))
    b = _Builder(authorized)
    shelf = _Shelf(target)
    shelved = _swap_in(b, target, incoming, outgoing, outgoing_label, shelf)
    for v in sibling_videos:
        _shelve(b, shelf, v, _label(v, EXTRA_LABEL))
    names: set[str] = set()
    for s in outgoing_subtitles:
        name = f"{shelved}{subtitle_suffix(s.name)}"
        if name not in names:
            names.add(name)
            b.into(target, s.id, target.versions_folder_id, name, Placement.SHELF, required=False)
    names.clear()
    for s in incoming_subtitles:
        name = target.official_name + subtitle_suffix(s.name)
        if name not in names:
            names.add(name)
            b.into(target, s.id, target.season_folder_id, name, Placement.OFFICIAL, required=False)
    return b.plan(OpKind.REPLACE, trigger, incoming.attempt_id)


@_refusing
def plan_switch(
    target: SlotTarget,
    wanted: LedgerFile,
    current: LedgerFile,
    *,
    current_label: Optional[str] = None,
) -> PlanResult:
    """The owner makes a shelved edition official (TV <-> uncensored); the
    current official video goes to the shelf."""
    authorized = _authorize([wanted, current])
    _require(wanted.kind is FileKind.VIDEO and wanted.placement is Placement.SHELF
             and wanted.slot_id == target.slot_id, "not_a_shelved_video", str(wanted.id))
    _check_official(current, target)
    b = _Builder(authorized)
    _swap_in(b, target, wanted, current, current_label)
    return b.plan(OpKind.SWITCH, OpTrigger.OWNER, None)


@_refusing
def plan_restore(
    target: SlotTarget,
    previous: LedgerFile,
    current: Optional[LedgerFile],
    *,
    current_label: Optional[str] = None,
) -> PlanResult:
    """Put a replaced video back: from ``.versions/`` or from the recovery
    folder an op left it in. ``current`` (if any) goes to the shelf."""
    authorized = _authorize([previous] + ([current] if current else []))
    _require(previous.kind is FileKind.VIDEO and previous.slot_id == target.slot_id,
             "not_this_episode", str(previous.id))
    _require(previous.placement in (Placement.SHELF, Placement.RECOVERY), "not_restorable",
             previous.placement.value)
    if current is not None:
        _check_official(current, target)
    b = _Builder(authorized)
    _swap_in(b, target, previous, current, current_label)
    return b.plan(OpKind.RESTORE, OpTrigger.OWNER, None)


@_refusing
def plan_reject(files: Sequence[LedgerFile]) -> PlanResult:
    """The owner does not want a release still in the inbox: its ledger
    files go to the trash. Nothing in a Season folder is touched."""
    authorized = _authorize(files)
    attempts = {f.attempt_id for f in authorized.values()}
    _require(len(attempts) == 1 and None not in attempts, "one_attempt_only")
    b = _Builder(authorized)
    for f in authorized.values():
        _require(f.placement is Placement.INBOX, "not_in_inbox", f"{f.id} is {f.placement.value}")
        b.step(f.id, StepAction.TRASH, None, None, Placement.TRASH, required=f.kind is FileKind.VIDEO)
    return b.plan(OpKind.REJECT, OpTrigger.OWNER, attempts.pop())


_PURGEABLE = (Placement.INBOX, Placement.PREPARED, Placement.RECOVERY, Placement.OFFICIAL, Placement.SHELF)


@_refusing
def plan_purge(files: Sequence[LedgerFile]) -> PlanResult:
    """The owner deletes a card with its files: every ledger file of it that
    is not already gone goes to the trash, videos first. The op claims the
    slots of the files it trashes, so no other op changes them meanwhile."""
    authorized = _authorize(files)
    b = _Builder(authorized)
    order = sorted(authorized.values(), key=lambda f: (f.kind is not FileKind.VIDEO, f.id))
    slots: set[int] = set()
    for f in order:
        if f.placement in _PURGEABLE:
            b.step(f.id, StepAction.TRASH, None, None, Placement.TRASH, required=f.kind is FileKind.VIDEO)
            if f.slot_id is not None:
                slots.add(f.slot_id)
    return b.plan(OpKind.PURGE, OpTrigger.OWNER, None, frozenset(slots))
