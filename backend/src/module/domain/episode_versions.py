"""Which release of an episode holds its official name, and when to switch.

An episode slot is one official name in a Season folder (``Title S01E06.mp4``).
Several releases can fit it (v1, v2, a silent repost, another group); exactly
one is active. These functions decide from names and saved facts alone: no
database, no downloader.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Literal, NamedTuple, Optional, Protocol, Union

from module.domain.value_objects import EpisodeType

MOVIE_KEY = "MOVIE"
SINGLE_SHAPE = "single"
SILENT_REPOST_MAX_SIZE_CHANGE = 0.10
UNKNOWN_GROUP = "unknown"
"""The group name a rule gets when none was read (``Bangumi.group_name`` default)."""
NAMING_METHODS = ("advance", "pn")
"""The rename methods that give a file a name of its own. With any other the
files keep the names they have, so no two releases compete for one."""
_TAG_NOT_GROUP = re.compile(
    r"\d{3,4}[pi]|\d{3,4}x\d{3,4}|[248]k|[fu]?hd|web-?(?:dl|rip)|bd(?:rip)?|hevc|avc|x26[45]|aac|mp4|mkv",
    re.IGNORECASE,
)


class EpisodeKey(NamedTuple):
    series_id: int
    season: int
    key: str


class HoldReason(str, Enum):
    OTHER_GROUP = "other_group"
    TITLE_MISMATCH = "title_mismatch"
    TOKEN_MISMATCH = "token_mismatch"
    SHAPE_MISMATCH = "shape_mismatch"
    MULTI_CANDIDATES = "multi_candidates"
    PARSE_DISAGREE = "parse_disagree"
    SIZE_ANOMALY = "size_anomaly"
    PINNED_BEFORE = "pinned_before"
    UNMANAGED_NAME = "unmanaged_name"
    PRE_EXISTING = "pre_existing"


class HoldKind(str, Enum):
    """What a hold asks the owner: ``parse`` the episode may be misread,
    ``same_line`` a newer release of the active one, or the one the owner had
    pinned (``release_seats.py``), waits for approval, ``other_line`` a release
    unlike the active one, ``unmanaged`` a file AutoBangumi does not know holds
    the official name."""

    PARSE = "parse"
    SAME_LINE = "same_line"
    OTHER_LINE = "other_line"
    UNMANAGED = "unmanaged"


_HOLD_KINDS: dict[HoldReason, HoldKind] = {
    HoldReason.MULTI_CANDIDATES: HoldKind.PARSE,
    HoldReason.PARSE_DISAGREE: HoldKind.PARSE,
    HoldReason.TOKEN_MISMATCH: HoldKind.PARSE,
    HoldReason.SIZE_ANOMALY: HoldKind.SAME_LINE,
    HoldReason.PINNED_BEFORE: HoldKind.SAME_LINE,
    HoldReason.PRE_EXISTING: HoldKind.SAME_LINE,
    HoldReason.OTHER_GROUP: HoldKind.OTHER_LINE,
    HoldReason.TITLE_MISMATCH: HoldKind.OTHER_LINE,
    HoldReason.SHAPE_MISMATCH: HoldKind.OTHER_LINE,
    HoldReason.UNMANAGED_NAME: HoldKind.UNMANAGED,
}


def hold_kind(reason: HoldReason) -> HoldKind:
    return _HOLD_KINDS[reason]


class UpgradeRule(str, Enum):
    RELEASE = "release"
    SILENT_REPOST = "silent_repost"


class StandbyReason(str, Enum):
    PINNED = "pinned"
    NOT_NEWER = "not_newer"
    RULE_DISABLED = "rule_disabled"
    SWAP_IN_FLIGHT = "swap_in_flight"
    PAUSED = "paused"


class SlotState(str, Enum):
    EMPTY = "empty"
    AUTO = "auto"
    AUTO_SWAPPING = "auto_swapping"
    PINNED = "pinned"
    PINNED_SWAPPING = "pinned_swapping"
    PINNED_UNFINISHED = "pinned_unfinished"


class ConflictAction(str, Enum):
    REPARSE = "reparse"
    ASSIGN_EPISODE = "assign_episode"
    DISMISS = "dismiss"
    KEEP_CURRENT = "keep_current"
    USE_THIS = "use_this"
    KEEP_BOTH = "keep_both"
    RECHECK = "recheck"


@dataclass(frozen=True)
class ReleaseFacts:
    """One release that fits a slot, read from its names and saved rows.

    ``torrent_episode`` and ``file_episode`` are the episodes the torrent name
    and the media file name read as (None when a name reads none); they must
    not disagree for the release to be used.
    """

    member_id: int
    group_key: str
    title_key: str
    episode_token: Optional[str]
    shape: str
    release_version: int
    version_marked: bool
    first_seen_at: datetime
    file_size: Optional[int]
    torrent_episode: Optional[float] = None
    file_episode: Optional[float] = None
    hold_reason: Optional[HoldReason] = None


@dataclass(frozen=True)
class VersionPolicy:
    auto_upgrade_release: bool
    auto_upgrade_silent_repost: bool
    retire_action: Literal["trash", "delete"]


class SwitchBlock(str, Enum):
    """Why AutoBangumi does not switch between the versions of an episode."""

    OWN_FOLDER = "own_folder"
    NAMING_METHOD = "naming_method"
    RULE_DISABLED = "rule_disabled"
    RETIRE_ACTION = "retire_action"
    """The settings ask for the recycle bin, and the downloader has none."""


class RuleState(NamedTuple):
    """What the rule of a release says of switching to or from it."""

    disabled: bool
    own_folder: bool


def unmanaged(method: str, own_folder: bool) -> Optional[SwitchBlock]:
    """Why AutoBangumi keeps no versions of an episode of this rule, or None."""
    if own_folder:
        return SwitchBlock.OWN_FOLDER
    return None if method in NAMING_METHODS else SwitchBlock.NAMING_METHOD


@dataclass(frozen=True)
class SwitchRules:
    """The one verdict on switching the versions of an episode. The slot
    plan, the version center and the swap all ask it; the first fill of the
    slots asks ``unmanaged`` alone."""

    policy: VersionPolicy
    method: str
    retire_actions: frozenset[str]
    """How the downloader can remove one file (``DownloaderCapabilities``)."""

    def unmanaged(self, own_folder: bool) -> Optional[SwitchBlock]:
        return unmanaged(self.method, own_folder)

    def cannot_retire(self) -> Optional[SwitchBlock]:
        return None if self.policy.retire_action in self.retire_actions else SwitchBlock.RETIRE_ACTION

    def block(self, to: Optional[RuleState], active: Optional[RuleState], *, replaces: bool) -> Optional[SwitchBlock]:
        """What stops a switch to a release of the rule ``to`` (None: it has
        none any more), or None. ``replaces``: a release of the rule
        ``active`` holds the episode's name and is removed for it."""
        if to is None or to.disabled or (active is not None and active.disabled):
            return SwitchBlock.RULE_DISABLED
        return self.unmanaged(to.own_folder) or (self.cannot_retire() if replaces else None)

    def action_block(
        self, action: ConflictAction, held: Optional[RuleState], active: Optional[RuleState], *, replaces: bool
    ) -> Optional[SwitchBlock]:
        """What stops this answer to a held release of the rule ``held``."""
        if action is ConflictAction.USE_THIS:
            return self.block(held, active, replaces=replaces)
        if action is ConflictAction.ASSIGN_EPISODE:
            return self.block(held, None, replaces=False)
        if action is ConflictAction.KEEP_CURRENT:
            if held is None:
                return SwitchBlock.RULE_DISABLED
            return SwitchBlock.OWN_FOLDER if held.own_folder else self.cannot_retire()
        return None


class SlotPointers(Protocol):
    id: int
    active_member_id: Optional[int]
    lineage_member_id: Optional[int]
    pinned_member_id: Optional[int]


@dataclass(frozen=True)
class SlotView:
    """A slot as a decision sees it.

    ``auto_paused`` is True while the slot's bangumi has an unresolved
    ``multi_candidates`` hold: a parser misreading one name likely misreads
    its neighbours, so no slot of it switches on its own meanwhile. A slot
    also stays as it is while the owner has to say which file they want
    (``pinned_before``).
    """

    slot_id: int
    active: Optional[ReleaseFacts]
    lineage: Optional[ReleaseFacts]
    pinned_member_id: Optional[int]
    swap_in_flight: bool
    auto_paused: bool = False

    @classmethod
    def of(
        cls,
        slot: SlotPointers,
        facts_by_id: Mapping[int, ReleaseFacts],
        *,
        swap_in_flight: bool,
        auto_paused: bool,
    ) -> SlotView:
        return cls(
            slot_id=slot.id,
            active=facts_by_id.get(slot.active_member_id) if slot.active_member_id else None,
            lineage=facts_by_id.get(slot.lineage_member_id) if slot.lineage_member_id else None,
            pinned_member_id=slot.pinned_member_id,
            swap_in_flight=swap_in_flight,
            auto_paused=auto_paused or any(
                facts.hold_reason is HoldReason.PINNED_BEFORE for facts in facts_by_id.values()),
        )


@dataclass(frozen=True)
class SlotDisplayState:
    state: SlotState
    needs_attention: bool


@dataclass(frozen=True)
class Place:
    member_id: int


@dataclass(frozen=True)
class Replace:
    from_member_id: int
    to_member_id: int
    rule: UpgradeRule


@dataclass(frozen=True)
class Standby:
    member_id: int
    reason: StandbyReason


@dataclass(frozen=True)
class Hold:
    member_ids: tuple[int, ...]
    reason: HoldReason
    detail: str


Decision = Union[Place, Replace, Standby, Hold]


def episode_slot_key(
    episode: Optional[float],
    episode_type: Optional[EpisodeType] = None,
    is_movie: bool = False,
) -> str:
    """``E06``, ``E06.5``, ``SP01``, ``OVA02``, ``OAD01`` or ``MOVIE``: the slot an episode names."""
    if is_movie or episode is None:
        return MOVIE_KEY
    prefix = episode_type.value if episode_type is not None else "E"
    if float(episode).is_integer():
        return f"{prefix}{int(episode):02d}"
    whole, fraction = str(float(episode)).split(".")
    return f"{prefix}{int(whole):02d}.{fraction}"


def release_shape(episode: Optional[float], episode_end: Optional[float]) -> str:
    """``single``, or ``batch:<start>-<end>`` for a release of an episode range."""
    if episode is None or episode_end is None:
        return SINGLE_SHAPE
    return f"batch:{_number_text(episode)}-{_number_text(episode_end)}"


def release_group_key(
    mikan_subgroup_id: Optional[int],
    group_name: Optional[str],
    rule_group: Optional[str],
    bangumi_id: int,
) -> str:
    """The group a release comes from: its Mikan subgroup, the group its name
    credits and the group its rule names.

    All must match for two releases to be one line, so all are in the key. A
    title can credit no group (``[1080p]`` reads as one), so the rule's group
    tells two rules apart; a rule naming none, without a Mikan subgroup, is
    only its own line. ``Unknown`` is the name every rule gets when no group
    was read, so it names none.
    """
    subgroup = str(mikan_subgroup_id) if mikan_subgroup_id is not None else ""
    named = (rule_group or "").strip()
    if named.lower() == UNKNOWN_GROUP:
        named = ""
    rule = named or ("" if subgroup else f"#{bangumi_id}")
    return f"mikan:{subgroup}|{(group_name or '').strip()}|{rule}"


def group_label(group_key: str) -> str:
    """The group a person knows a release by: the one its own name credits,
    else its rule's group. Two releases under one rule credit their own
    groups (``LoliHouse`` beside ``弗里吉亚宫内厅字幕组&LoliHouse``); a first
    bracket that is only a tag such as ``[1080p]`` credits none."""
    _, credited, rule = (group_key.split("|") + ["", ""])[:3]
    credited = credited.strip()
    if credited and not _TAG_NOT_GROUP.fullmatch(credited):
        return credited
    named_rule = rule if rule and not rule.startswith("#") else ""
    return named_rule or credited


def _number_text(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _names_disagree(release: ReleaseFacts) -> bool:
    return (
        release.torrent_episode is not None
        and release.file_episode is not None
        and float(release.torrent_episode) != float(release.file_episode)
    )


def _line_mismatch(
    candidate: ReleaseFacts, line: ReleaseFacts
) -> Optional[tuple[HoldReason, str]]:
    if candidate.group_key != line.group_key:
        return HoldReason.OTHER_GROUP, "字幕組不同，不是同一條版本線"
    if candidate.shape != line.shape:
        return HoldReason.SHAPE_MISMATCH, "發布形式不同（單集與合集，或合集範圍不同）"
    if candidate.episode_token != line.episode_token:
        return (
            HoldReason.TOKEN_MISMATCH,
            f"名字裡的集數 {candidate.episode_token!r} 與 {line.episode_token!r} 不同，比較像集數看錯",
        )
    if candidate.title_key != line.title_key:
        return HoldReason.TITLE_MISMATCH, "去掉版號後標題不同"
    return None


def same_line(one: ReleaseFacts, other: ReleaseFacts) -> bool:
    """Versions of one release: the newer one replaces the older by itself."""
    return _line_mismatch(one, other) is None


def _is_newer(new: ReleaseFacts, old: ReleaseFacts) -> bool:
    explicit = new.version_marked and new.release_version > old.release_version
    silent = (
        not new.version_marked
        and not old.version_marked
        and new.release_version == old.release_version
        and new.first_seen_at > old.first_seen_at
    )
    return explicit or silent


def ledger_upgrade(new: ReleaseFacts, old: ReleaseFacts, policy: VersionPolicy) -> bool:
    """Whether a later release replaces the official one by itself in the
    file ledger: the policy allows release upgrades, it is of the same line
    (group, shape, episode token and title), its names agree on the
    episode, and its version mark is newer (``v2`` over ``v1`` or none). A
    silent repost never replaces a file by itself here; the owner decides."""
    return (
        policy.auto_upgrade_release
        and _line_mismatch(new, old) is None
        and not _names_disagree(new)
        and new.version_marked
        and new.release_version > old.release_version
    )


def _upgrade_rule(
    new: ReleaseFacts, old: ReleaseFacts, policy: VersionPolicy
) -> Optional[UpgradeRule]:
    if not policy.auto_upgrade_release or not _is_newer(new, old):
        return None
    if new.version_marked:
        return UpgradeRule.RELEASE
    if policy.auto_upgrade_silent_repost:
        return UpgradeRule.SILENT_REPOST
    return None


def _size_change_ok(new: ReleaseFacts, old: ReleaseFacts) -> bool:
    if not new.file_size or not old.file_size:
        return False
    change = abs(new.file_size - old.file_size) / old.file_size
    return change <= SILENT_REPOST_MAX_SIZE_CHANGE


def _size_anomaly(new: ReleaseFacts, old: ReleaseFacts) -> bool:
    """A silent repost of ``old`` whose size is too far off to be the same episode (G8)."""
    silent = not new.version_marked and _is_newer(new, old)
    return silent and not _size_change_ok(new, old)


def _replaces(new: ReleaseFacts, old: ReleaseFacts, policy: VersionPolicy) -> Optional[UpgradeRule]:
    """The rule by which ``new`` replaces ``old`` of its line, when every gate holds."""
    if _names_disagree(new) or _size_anomaly(new, old):
        return None
    return _upgrade_rule(new, old, policy)


def _line_mismatch_with(slot: SlotView, candidate: ReleaseFacts) -> Optional[tuple[HoldReason, str]]:
    for line in (slot.lineage, slot.active):
        mismatch = _line_mismatch(candidate, line) if line is not None else None
        if mismatch is not None:
            return mismatch
    return None


def _size_hold(candidate: ReleaseFacts) -> Hold:
    return Hold(
        (candidate.member_id,),
        HoldReason.SIZE_ANOMALY,
        "同名重發，但大小差超過 10%（或無法比較）",
    )


def decide(
    slot: SlotView,
    candidate: ReleaseFacts,
    pending: Sequence[ReleaseFacts],
    policy: VersionPolicy,
) -> Decision:
    """What to do with a release that fits ``slot``.

    ``pending`` holds the other members of the slot still waiting for a
    decision (not the active one). Only ``Replace`` leads to a file being
    removed, and only when every gate passes; anything unlike "a newer release
    of the active one" is held for the user and touches nothing. A release
    that fails G1 (its names disagree) or G8 (a silent repost of another size)
    is held even on a pinned slot or with its rule off, so it never waits
    unheld for a later pin change or setting to put it in place.
    """
    if _names_disagree(candidate):
        return Hold(
            (candidate.member_id,),
            HoldReason.PARSE_DISAGREE,
            f"種子名讀成第 {_number_text(candidate.torrent_episode)} 集，"
            f"檔名讀成第 {_number_text(candidate.file_episode)} 集",
        )
    active = slot.active
    if active is None and slot.pinned_member_id == candidate.member_id:
        return Place(candidate.member_id)
    if slot.pinned_member_id is not None:
        if active is not None and _line_mismatch_with(slot, candidate) is None and _size_anomaly(candidate, active):
            return _size_hold(candidate)
        return Standby(candidate.member_id, StandbyReason.PINNED)
    if active is None:
        return Place(candidate.member_id)

    others = [member for member in pending if member.member_id != candidate.member_id]
    if others:
        member_ids = (candidate.member_id, *(member.member_id for member in others))
        return Hold(
            member_ids,
            HoldReason.MULTI_CANDIDATES,
            f"{len(member_ids)} 個檔案都想放進這一集；正常的修正版只會有 1 個，比較像集數看錯",
        )

    mismatch = _line_mismatch_with(slot, candidate)
    if mismatch is not None:
        reason, detail = mismatch
        return Hold((candidate.member_id,), reason, detail)

    if not _is_newer(candidate, active):
        return Standby(candidate.member_id, StandbyReason.NOT_NEWER)
    if _size_anomaly(candidate, active):
        return _size_hold(candidate)
    rule = _replaces(candidate, active, policy)
    if rule is None:
        return Standby(candidate.member_id, StandbyReason.RULE_DISABLED)
    if slot.swap_in_flight:
        return Standby(candidate.member_id, StandbyReason.SWAP_IN_FLIGHT)
    if slot.auto_paused:
        return Standby(candidate.member_id, StandbyReason.PAUSED)
    return Replace(active.member_id, candidate.member_id, rule)


def desired_member(
    slot: SlotView, members: Sequence[ReleaseFacts], policy: VersionPolicy
) -> Optional[int]:
    """The member that should hold the slot's name: the pinned one, else the newest of its line.

    The line is the lineage member (the first placed) and every unheld member
    with its group, shape, title and episode token. It starts from the active
    member when that one is of the line, so a rule turned off never steps
    back to an older release. A member counts as newer only through the same
    gates ``decide`` uses (``_replaces``: the policy, G1 and G8).
    """
    if slot.pinned_member_id is not None:
        return slot.pinned_member_id
    active = slot.active
    reference = slot.lineage or active
    if slot.auto_paused or reference is None:
        return active.member_id if active is not None else None
    in_line = active is not None and _line_mismatch(active, reference) is None
    best = active if in_line else reference
    line = sorted(
        (
            member
            for member in members
            if member.hold_reason is None
            and member.member_id != best.member_id
            and _line_mismatch(member, reference) is None
        ),
        key=lambda member: (member.release_version, member.first_seen_at),
    )
    for member in line:
        if _replaces(member, best, policy) is not None:
            best = member
    return best.member_id


def switches_by_itself(
    slot: SlotView, there: Sequence[ReleaseFacts], policy: VersionPolicy
) -> Optional[int]:
    """The member the slot is switched to without the owner asking for this
    very switch, or None. ``there``: its members whose file is not gone."""
    active = slot.active.member_id if slot.active is not None else None
    desired = desired_member(slot, there, policy)
    if desired == active or all(member.member_id != desired for member in there):
        return None
    return desired


def derive_slot_display_state(
    slot: SlotView, members: Sequence[ReleaseFacts]
) -> SlotDisplayState:
    active_id = slot.active.member_id if slot.active is not None else None
    if slot.pinned_member_id is not None:
        if slot.swap_in_flight:
            state = SlotState.PINNED_SWAPPING
        elif slot.pinned_member_id == active_id:
            state = SlotState.PINNED
        else:
            state = SlotState.PINNED_UNFINISHED
    elif slot.swap_in_flight:
        state = SlotState.AUTO_SWAPPING
    elif active_id is None:
        state = SlotState.EMPTY
    else:
        state = SlotState.AUTO
    return SlotDisplayState(
        state=state,
        needs_attention=any(member.hold_reason is not None for member in members),
    )


_PARSE_ACTIONS = frozenset(
    {ConflictAction.REPARSE, ConflictAction.ASSIGN_EPISODE, ConflictAction.DISMISS}
)
_CHOOSE_ACTIONS = frozenset(
    {ConflictAction.KEEP_CURRENT, ConflictAction.USE_THIS, ConflictAction.KEEP_BOTH}
)
_ALLOWED_ACTIONS: dict[HoldKind, frozenset[ConflictAction]] = {
    HoldKind.PARSE: _PARSE_ACTIONS,
    HoldKind.SAME_LINE: _CHOOSE_ACTIONS,
    HoldKind.OTHER_LINE: _CHOOSE_ACTIONS,
    HoldKind.UNMANAGED: frozenset({ConflictAction.RECHECK}),
}
_FILE_REMOVING_ACTIONS = frozenset({ConflictAction.KEEP_CURRENT, ConflictAction.USE_THIS})


def allowed_actions_for_hold_reason(reason: HoldReason) -> frozenset[ConflictAction]:
    """The choices the version center offers for a held release.

    A hold that looks like a misread episode offers nothing that removes a file.
    """
    return _ALLOWED_ACTIONS[hold_kind(reason)]


def action_removes_files(action: ConflictAction) -> bool:
    return action in _FILE_REMOVING_ACTIONS
