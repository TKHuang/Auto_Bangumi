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
  folder under the official name, the release's other videos (REPLACE
  only) to ``.versions/``, the current official video to the op's
  ``recovery/`` folder (never the trash), the new video into the Season
  folder (the slot switches here), then the old video to ``.versions/``,
  where it stays. Every required video of a REPLACE is of its episode.
* A step into an episode's Season folder or ``.versions/`` names the slot
  (``target_slot_id``) the file belongs to once it is verified.
* Subtitles are never required and move after every video; a release's
  subtitle goes only with the video it is named after, and a shelved
  video's name leaves its subtitles' names free too.
* A later release of an episode that has more than one version waits for
  the owner; a single-version episode's same-group upgrade may run alone.
"""

from __future__ import annotations

import functools
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Union

from module.domain.editions import (
    EditionKind,
    kind_label,
    pick_official,
    shelf_name,
)
from module.domain.file_classify import Classification, EpisodeVerdict
from module.domain.ledger_states import (
    AttemptProblem,
    FileKind,
    OpKind,
    OpTrigger,
    Placement,
    StepAction,
)
from module.domain.media_types import known_extension, media_extension, subtitle_suffix

PREVIOUS_LABEL = "Previous"
EXTRA_LABEL = "Extra"


@dataclass(frozen=True)
class LedgerFile:
    """A ``cloud_file`` row as a planner sees it. Its kind, placement and
    edition are their enums even when handed as values (``"video"``), so a
    value never passes where the enum would not; any other value raises
    ``ValueError``."""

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

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", FileKind(self.kind))
        object.__setattr__(self, "placement", Placement(self.placement))
        if self.edition_kind is not None:
            object.__setattr__(self, "edition_kind", EditionKind(self.edition_kind))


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

    def __post_init__(self) -> None:
        object.__setattr__(self, "action", StepAction(self.action))
        object.__setattr__(self, "to_placement", Placement(self.to_placement))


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

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", OpKind(self.kind))
        object.__setattr__(self, "trigger", OpTrigger(self.trigger))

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

    def name(self, label: str, extension: str, subtitle_suffixes: Iterable[str] = ()) -> str:
        """A free ``.versions`` name for a video whose subtitles (one per
        suffix) go beside it: ``label``, else ``label (2)`` … until the video
        and every subtitle name are free."""
        taken = self.taken | self.target.shelf_taken
        suffixes = sorted(set(subtitle_suffixes))
        candidate, n = label, 1
        while True:
            video = shelf_name(self.target.official_name, candidate, extension)
            names = {video, *(_stem(video, extension) + suffix for suffix in suffixes)}
            if len(names) == 1 + len(suffixes) and not names & taken:
                break
            n += 1
            candidate = f"{label} ({n})"
        self.taken |= names
        return video


def _swap_in(b: _Builder, target: SlotTarget, incoming: LedgerFile, outgoing: Optional[LedgerFile],
             outgoing_label: Optional[str], shelf: Optional[_Shelf] = None, *,
             siblings: Sequence[tuple[LedgerFile, Sequence[str]]] = (),
             outgoing_suffixes: Sequence[str] = ()) -> tuple[Optional[str], dict[int, str]]:
    """prepared -> the release's other videos to the shelf -> recovery ->
    official (slot switches) -> shelf. Every shelved video's name is chosen
    with its subtitles' names (``siblings`` and ``outgoing_suffixes``).
    Returns the shelved old video's stem and each sibling's stem."""
    shelf = shelf or _Shelf(target)
    official, _ = _video_name(target.official_name, incoming)
    b.step(incoming.id, StepAction.MOVE, None, official, Placement.PREPARED)
    sibling_stems: dict[int, str] = {}
    for f, suffixes in siblings:
        _, extension = _video_name(target.official_name, f)
        name = shelf.name(_label(f, EXTRA_LABEL), extension, suffixes)
        b.into(target, f.id, target.versions_folder_id, name, Placement.SHELF)
        sibling_stems[f.id] = _stem(name, extension)
    if outgoing is not None:
        b.step(outgoing.id, StepAction.MOVE, None, outgoing.name, Placement.RECOVERY)
    placed = b.into(target, incoming.id, target.season_folder_id, official, Placement.OFFICIAL)
    b.activate(target.slot_id, incoming.id, placed)
    if outgoing is None:
        return None, sibling_stems
    _, extension = _video_name(target.official_name, outgoing)
    name = shelf.name(outgoing_label or _label(outgoing, PREVIOUS_LABEL), extension, outgoing_suffixes)
    b.into(target, outgoing.id, target.versions_folder_id, name, Placement.SHELF)
    return _stem(name, extension), sibling_stems


def _shelve(b: _Builder, shelf: _Shelf, f: LedgerFile, label: str) -> None:
    _, extension = _video_name(shelf.target.official_name, f)
    b.into(shelf.target, f.id, shelf.target.versions_folder_id, shelf.name(label, extension), Placement.SHELF)


@_refusing
def plan_shelve(target: SlotTarget, video: LedgerFile) -> PlanResult:
    """The owner keeps a release waiting in the inbox beside the official
    video: the one ``video`` (of this episode, in the inbox, of its attempt)
    goes to ``.versions/<official> - <label><ext>`` under a name free there,
    as Plan B shelves a release's other cuts. The official video and every
    other file stay where they are; the slot keeps its official video."""
    _require(video.kind is FileKind.VIDEO, "not_a_video", str(video.id))
    _require(video.placement is Placement.INBOX, "not_in_inbox", f"{video.id} is {video.placement.value}")
    _require(video.attempt_id is not None, "other_attempt", str(video.id))
    _require(video.slot_id == target.slot_id, "video_of_another_episode", str(video.id))
    _require(bool(target.versions_folder_id), "no_versions_folder", str(target.slot_id))
    b = _Builder(_authorize([video]))
    _shelve(b, _Shelf(target), video, _label(video, EXTRA_LABEL))
    return b.plan(OpKind.PLACE, OpTrigger.OWNER, video.attempt_id)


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
    chosen: Optional[Mapping[int, int]] = None,
) -> PlanResult:
    """First placement of an attempt's videos in the slots of ``targets``
    (slots with no official video yet). One video of each episode takes the
    official name: the one ``chosen`` names for the slot (the owner's
    "Place this", refused ``chosen_not_of_episode`` unless it is a video of
    the episode), else uncensored first; its other editions and extras go to
    ``.versions/``; subtitles of the official video follow, not required:
    those the classification ties to it (``video_ref``) first, then those
    of the episode tied to no video, unless their name writes another
    edition than the official video's. A subtitle of another video of the
    episode (its TV cut, or in its folder: ``TV/Subs/``), of another
    edition, or one the classification could tie to neither a video nor
    the episode (``conflict``) never takes the official names; it stays in
    the inbox.
    Refused unless every video and every file of unknown kind it is handed
    gets a step. ``trigger`` is an ``OpTrigger`` or its value; any other
    value raises ``ValueError``."""
    trigger = OpTrigger(trigger)
    _require(classification.problem is None, "attempt_problem",
             classification.problem.value if classification.problem else "")
    authorized = _authorize(files)
    for f in authorized.values():
        _require(f.placement is Placement.INBOX, "not_in_inbox", f"{f.id} is {f.placement.value}")
        _require(f.attempt_id == attempt_id, "other_attempt", str(f.id))
    b = _Builder(authorized)
    subtitles: list[tuple[SlotTarget, bool, EpisodeVerdict]] = []
    for slot_id in sorted(targets):
        target = targets[slot_id]
        videos = [v for v in classification.videos_of(slot_id) if v.file_ref in authorized]
        full = [v for v in videos if not v.extra]
        picked = (chosen or {}).get(slot_id)
        if picked is not None:
            _require(any(v.file_ref == picked for v in videos), "chosen_not_of_episode", str(picked))
            official_ref = picked
        elif not full:
            continue
        else:
            official_ref = full[0].file_ref if len(full) == 1 else pick_official(
                [(v.file_ref, v.edition or EditionKind.OTHER, authorized[v.file_ref].size) for v in full]
            )
        official_edition = next(v.edition for v in videos if v.file_ref == official_ref)
        _swap_in(b, target, authorized[official_ref], None, None)
        shelf = _Shelf(target)
        for v in videos:
            if v.file_ref != official_ref:
                f = authorized[v.file_ref]
                _shelve(b, shelf, f, v.label or (EXTRA_LABEL if v.extra else _label(f, EXTRA_LABEL)))
        for v in classification.subtitles_of(slot_id):
            if v.file_ref not in authorized:
                continue
            own = v.video_ref == official_ref
            episode_wide = v.video_ref is None and not v.conflict and (
                v.edition is None or official_edition is None or v.edition is official_edition)
            if own or episode_wide:
                subtitles.append((target, own, v))
    planned = {step.file_ref for step in b.steps}
    left = sorted(f.id for f in authorized.values()
                  if f.kind in (FileKind.VIDEO, FileKind.UNKNOWN) and f.id not in planned)
    _require(not left, "unplanned_video", ", ".join(map(str, left)))
    taken: set[tuple[int, str]] = set()
    for target, _, v in sorted(subtitles, key=lambda item: (item[0].slot_id, not item[1], item[2].file_ref)):
        name = target.official_name + subtitle_suffix(authorized[v.file_ref].name)
        if (target.slot_id, name) in taken:
            continue
        taken.add((target.slot_id, name))
        b.into(target, v.file_ref, target.season_folder_id, name, Placement.OFFICIAL, required=False)
    return b.plan(OpKind.PLACE, trigger, attempt_id)


@_refusing
def plan_fill(target: SlotTarget, video: LedgerFile) -> PlanResult:
    """The owner's pick fills an official place that holds no video: the one
    ``video`` (in the inbox, of its attempt) to ``prepared/`` under the
    official name, then into the Season folder, where the slot switches to
    it. Nothing else of its release moves in this op: once it committed, the
    caller shelves its other cuts, each by its own ``plan_shelve`` op."""
    _require(video.kind is FileKind.VIDEO, "not_a_video", str(video.id))
    _require(video.placement is Placement.INBOX, "not_in_inbox", f"{video.id} is {video.placement.value}")
    _require(video.attempt_id is not None, "other_attempt", str(video.id))
    b = _Builder(_authorize([video]))
    _swap_in(b, target, video, None, None)
    return b.plan(OpKind.PLACE, OpTrigger.OWNER, video.attempt_id)


def _subtitle_stem(name: str) -> str:
    return unicodedata.normalize("NFKC", _stem(name, subtitle_suffix(name))).casefold()


def _video_stem(name: str) -> str:
    return unicodedata.normalize("NFKC", _stem(name, known_extension(name) or "")).casefold()


def subtitle_stem(name: str) -> str:
    """The stem a subtitle is named after (``Show - 11`` of ``Show - 11.sc.ass``), normalized."""
    return _subtitle_stem(name)


def video_stem(name: str) -> str:
    """A video's name without its extension, normalized as ``subtitle_stem``."""
    return _video_stem(name)


def _check_siblings(target: SlotTarget, incoming: LedgerFile, sibling_videos: Sequence[LedgerFile],
                    classification: Optional[Classification], trigger: OpTrigger) -> None:
    """Each sibling is of this attempt and this episode: bound to the slot,
    or placed in it by ``classification``; and no video ``classification``
    puts in the slot is left out of the op. An automatic replace takes the
    incoming video only when ``classification`` places it in the slot with
    no conflict; the owner may pick it for the slot when the classification
    gave it none."""
    verdicts = {v.file_ref: v for v in classification.verdicts} if classification else {}
    if classification is not None and trigger is OpTrigger.AUTO:
        verdict = verdicts.get(incoming.id)
        _require(verdict is not None, "unclassified_video", str(incoming.id))
        _require(not verdict.conflict, AttemptProblem.AMBIGUOUS_EPISODE.value, str(incoming.id))
        _require(verdict.slot_id == target.slot_id, "video_of_another_episode", str(incoming.id))
    elif incoming.id in verdicts:
        slot = verdicts[incoming.id].slot_id
        _require(slot in (None, target.slot_id), "video_of_another_episode", str(incoming.id))
    for v in sibling_videos:
        _require(v.kind is FileKind.VIDEO and v.placement is Placement.INBOX and v.attempt_id == incoming.attempt_id,
                 "not_a_sibling_video", str(v.id))
        verdict = verdicts.get(v.id)
        of_episode = (
            (v.slot_id == target.slot_id and (verdict is None or verdict.slot_id == target.slot_id))
            or (v.slot_id is None and verdict is not None and verdict.slot_id == target.slot_id
                and not verdict.conflict)
        )
        _require(of_episode, "sibling_of_another_episode", str(v.id))
    if classification is not None:
        handed = {incoming.id, *(v.id for v in sibling_videos)}
        left = sorted(v.file_ref for v in classification.videos_of(target.slot_id) if v.file_ref not in handed)
        _require(not left, "unplanned_video", ", ".join(map(str, left)))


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
    classification: Optional[Classification] = None,
) -> PlanResult:
    """Replace the official video with a newer release from the inbox. The
    release's other videos (``sibling_videos``, its other editions) go to
    ``.versions/`` first, required, before the old video is touched; the old
    video ends on ``.versions/`` (never the trash), its ledger subtitles
    with it; then the new subtitles take the official names.

    A sibling must be of this episode: bound to the slot, or placed in it by
    ``classification`` (the attempt's classification). Given a
    classification, every video it puts in the slot must be handed in, and
    an automatic replace needs the incoming video placed in the slot with no
    conflict (refused ``ambiguous_episode`` or ``video_of_another_episode``
    otherwise); an owner replace may take a video the classification gave
    no slot, never one it placed in another slot. A new
    subtitle goes with the video it is named after (``Show - 11.sc.ass`` for
    ``Show - 11.mkv``): the incoming video's to the official names, a
    sibling's to the shelf beside it; a slot alone never places one. A
    release with several videos is never automatic. ``trigger`` is an
    ``OpTrigger`` or its value (``"auto"`` is ``OpTrigger.AUTO``); any other
    value raises ``ValueError``."""
    trigger = OpTrigger(trigger)
    if trigger is OpTrigger.AUTO:
        _require(not multi_version and not sibling_videos, LaterRelease.AWAITING_OWNER.value)
    authorized = _authorize([incoming, outgoing, *sibling_videos, *incoming_subtitles, *outgoing_subtitles])
    _require(incoming.kind is FileKind.VIDEO and incoming.placement is Placement.INBOX
             and incoming.slot_id in (None, target.slot_id), "not_an_inbox_video", str(incoming.id))
    _check_official(outgoing, target)
    _check_siblings(target, incoming, sibling_videos, classification, trigger)
    owners = {_video_stem(incoming.name): incoming.id}
    for v in sibling_videos:
        owners.setdefault(_video_stem(v.name), v.id)
    paired: dict[int, list[LedgerFile]] = {}
    for s in incoming_subtitles:
        _require(s.kind is FileKind.SUBTITLE and s.placement is Placement.INBOX
                 and s.attempt_id == incoming.attempt_id, "not_an_inbox_subtitle", str(s.id))
        owner = owners.get(_subtitle_stem(s.name))
        _require(owner is not None and s.slot_id in (None, target.slot_id), "subtitle_of_another_episode", str(s.id))
        paired.setdefault(owner, []).append(s)
    for s in outgoing_subtitles:
        _require(s.kind is FileKind.SUBTITLE and s.placement is Placement.OFFICIAL
                 and s.slot_id == target.slot_id, "not_an_official_subtitle", str(s.id))
    b = _Builder(authorized)
    siblings = [(v, [subtitle_suffix(s.name) for s in paired.get(v.id, [])]) for v in sibling_videos]
    shelved, sibling_stems = _swap_in(b, target, incoming, outgoing, outgoing_label, siblings=siblings,
                                      outgoing_suffixes=[subtitle_suffix(s.name) for s in outgoing_subtitles])
    names: set[str] = set()
    for s in outgoing_subtitles:
        name = f"{shelved}{subtitle_suffix(s.name)}"
        if name not in names:
            names.add(name)
            b.into(target, s.id, target.versions_folder_id, name, Placement.SHELF, required=False)
    for v in sibling_videos:
        for s in paired.get(v.id, []):
            name = f"{sibling_stems[v.id]}{subtitle_suffix(s.name)}"
            if name not in names:
                names.add(name)
                b.into(target, s.id, target.versions_folder_id, name, Placement.SHELF, required=False)
    names.clear()
    for s in paired.get(incoming.id, []):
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
    outgoing_subtitles: Sequence[LedgerFile] = (),
    incoming_subtitles: Sequence[LedgerFile] = (),
    kept_names: Iterable[str] = (),
) -> PlanResult:
    """The owner makes a shelved edition official (TV <-> uncensored); the
    current official video goes to the shelf. Its own official subtitles
    (``outgoing_subtitles``: of its edition, never the episode's shared
    ones or the owner's) go to the shelf beside it, then the wanted video's
    own subtitles (``incoming_subtitles``, shelved beside it or still in
    the inbox) take the official names, never required; a name a subtitle
    that stays official holds (``kept_names``) is left to it."""
    authorized = _authorize([wanted, current, *outgoing_subtitles, *incoming_subtitles])
    _require(wanted.kind is FileKind.VIDEO and wanted.placement is Placement.SHELF
             and wanted.slot_id == target.slot_id, "not_a_shelved_video", str(wanted.id))
    _check_official(current, target)
    for s in outgoing_subtitles:
        _require(s.kind is FileKind.SUBTITLE and s.placement is Placement.OFFICIAL
                 and s.slot_id == target.slot_id, "not_an_official_subtitle", str(s.id))
    for s in incoming_subtitles:
        _require(s.kind is FileKind.SUBTITLE and s.placement in (Placement.SHELF, Placement.INBOX)
                 and s.slot_id in (None, target.slot_id), "not_its_subtitle", str(s.id))
    b = _Builder(authorized)
    shelved, _ = _swap_in(b, target, wanted, current, current_label,
                          outgoing_suffixes=[subtitle_suffix(s.name) for s in outgoing_subtitles])
    names: set[str] = set()
    for s in outgoing_subtitles:
        name = f"{shelved}{subtitle_suffix(s.name)}"
        if name not in names:
            names.add(name)
            b.into(target, s.id, target.versions_folder_id, name, Placement.SHELF, required=False)
    names = set(kept_names)
    for s in sorted(incoming_subtitles, key=lambda f: (f.placement is not Placement.SHELF, f.id)):
        name = target.official_name + subtitle_suffix(s.name)
        if name not in names:
            names.add(name)
            b.into(target, s.id, target.season_folder_id, name, Placement.OFFICIAL, required=False)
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
    slots of the files it trashes, so no other op changes them meanwhile.
    Every step is required, a subtitle too: the card goes only once each
    file is trashed or left to the owner (skipped), never with one the
    drive refused to trash."""
    authorized = _authorize(files)
    b = _Builder(authorized)
    order = sorted(authorized.values(), key=lambda f: (f.kind is not FileKind.VIDEO, f.id))
    slots: set[int] = set()
    for f in order:
        if f.placement in _PURGEABLE:
            b.step(f.id, StepAction.TRASH, None, None, Placement.TRASH, required=True)
            if f.slot_id is not None:
                slots.add(f.slot_id)
    return b.plan(OpKind.PURGE, OpTrigger.OWNER, None, frozenset(slots))


@_refusing
def plan_reject_shelved(target: SlotTarget, video: LedgerFile, subtitles: Sequence[LedgerFile] = ()) -> PlanResult:
    """The owner does not want a version kept on the shelf (``.versions/``):
    it goes to the trash with its shelved subtitles (those named after it).
    Never the official video, never a file of another episode."""
    authorized = _authorize([video, *subtitles])
    _require(video.kind is FileKind.VIDEO and video.placement is Placement.SHELF
             and video.slot_id == target.slot_id, "not_a_shelved_video", str(video.id))
    stem = _video_stem(video.name)
    for s in subtitles:
        _require(s.kind is FileKind.SUBTITLE and s.placement is Placement.SHELF and s.slot_id == target.slot_id
                 and _subtitle_stem(s.name) == stem, "not_its_shelved_subtitle", str(s.id))
    b = _Builder(authorized)
    b.step(video.id, StepAction.TRASH, None, None, Placement.TRASH, required=True)
    for s in subtitles:
        b.step(s.id, StepAction.TRASH, None, None, Placement.TRASH, required=False)
    return b.plan(OpKind.REJECT, OpTrigger.OWNER, None, frozenset({target.slot_id}))


@_refusing
def plan_untrash(files: Sequence[LedgerFile], places: Mapping[int, tuple[str, str]]) -> PlanResult:
    """The owner takes back a release they rejected: its ledger files come
    back from the trash to the inbox folder and name each left
    (``places``), still the owner's to decide. Only trashed files of one
    attempt."""
    authorized = _authorize(files)
    attempts = {f.attempt_id for f in authorized.values()}
    _require(len(attempts) == 1 and None not in attempts, "one_attempt_only")
    b = _Builder(authorized)
    for f in sorted(authorized.values(), key=lambda f: (f.kind is not FileKind.VIDEO, f.id)):
        _require(f.placement is Placement.TRASH, "not_in_trash", f"{f.id} is {f.placement.value}")
        _require(f.id in places, "no_place_to_return", str(f.id))
        parent, name = places[f.id]
        b.step(f.id, StepAction.UNTRASH, parent, name, Placement.INBOX, required=f.kind is FileKind.VIDEO)
    return b.plan(OpKind.RESTORE, OpTrigger.OWNER, attempts.pop())


@_refusing
def plan_subtitles(target: SlotTarget, official: LedgerFile, subtitles: Sequence[LedgerFile],
                   shelving: Sequence[tuple[LedgerFile, str, str]] = ()) -> PlanResult:
    """The owner retries subtitles a tidy, a replace or a switch could not
    move: first each official subtitle of another cut or release
    (``shelving``: ``(subtitle, folder, name)`` beside its video) goes to
    the shelf, then the official video's own subtitles (in the inbox, on
    the shelf or left in an op's folder) take the official names beside it,
    never required. Each must be of this episode and of the official
    video's attempt."""
    _check_official(official, target)
    authorized = _authorize([*subtitles, *(s for s, _, _ in shelving)])
    b = _Builder(authorized)
    for s, folder, name in shelving:
        _require(s.kind is FileKind.SUBTITLE and s.placement is Placement.OFFICIAL and s.slot_id == target.slot_id,
                 "not_an_official_subtitle", str(s.id))
        b.into(target, s.id, folder, name, Placement.SHELF, required=False)
    names: set[str] = set()
    for s in sorted(subtitles, key=lambda f: f.id):
        _require(s.kind is FileKind.SUBTITLE
                 and s.placement in (Placement.INBOX, Placement.SHELF, Placement.OFFICIAL)
                 and s.slot_id in (None, target.slot_id) and s.attempt_id == official.attempt_id,
                 "not_its_subtitle", str(s.id))
        name = target.official_name + subtitle_suffix(s.name)
        if name in names:
            continue
        names.add(name)
        b.into(target, s.id, target.season_folder_id, name, Placement.OFFICIAL, required=False)
    return b.plan(OpKind.PLACE, OpTrigger.OWNER, official.attempt_id)


@_refusing
def plan_legacy_restore(target: SlotTarget, retired: LedgerFile, name: str) -> PlanResult:
    """The owner puts back the official video a version swap from before
    the ledger retired to the trash and then failed (``name_taken``): it
    comes back from the trash into the Season folder under the official
    name ``name`` and is the slot's official video again. Only a trashed
    video of this slot."""
    authorized = _authorize([retired])
    _require(retired.kind is FileKind.VIDEO and retired.placement is Placement.TRASH
             and retired.slot_id == target.slot_id, "not_a_retired_video", str(retired.id))
    _require(_video_stem(name) == _video_stem(target.official_name + (known_extension(name) or "")),
             "not_the_official_name", name)
    b = _Builder(authorized)
    seq = b.step(retired.id, StepAction.UNTRASH, target.season_folder_id, name, Placement.OFFICIAL,
                 slot_id=target.slot_id)
    b.activate(target.slot_id, retired.id, seq)
    return b.plan(OpKind.RESTORE, OpTrigger.OWNER, None)
