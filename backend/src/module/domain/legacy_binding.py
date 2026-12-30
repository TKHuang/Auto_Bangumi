"""Binding a video from before the ledger: what one read of its Season folder
shows, judged. Pure: no session, no network.

A video can be bound only when it sits directly in the Season folder under
the episode's official name. Everything else the folder holds for that
episode is shown to the owner and can never be bound. Nothing is picked for
them: several videos under the name are ``ambiguous``, none is ``no_file``.

A confirm binds a video within one season's scope (``SeasonScope``): the
account, the Season folder by its ID, and the path the audit read it at,
which the rules of the season name. ``out_of_scope`` judges a read of the
folder a bound video is in, up its parent chain by IDs, against that scope
and the rules now; the confirm and every op that would touch the video
after it judge the same way.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Optional

from module.domain.editions import VERSIONS_DIR
from module.domain.episode_naming import split_slot_key
from module.domain.ledger_states import AuditState, FileKind, Placement
from module.domain.media_types import file_kind, stem_key, subtitle_suffix
from module.domain.parser.episode import episode_key_for_name


class AuditReason(str, Enum):
    CANDIDATE = "candidate"
    AMBIGUOUS = "ambiguous"
    NO_FILE = "no_file"
    SEASON_FOLDER_UNKNOWN = "season_folder_unknown"
    SEASON_FOLDERS_DISAGREE = "season_folders_disagree"
    SEASON_FOLDER_MISSING = "season_folder_missing"
    SEASON_FOLDER_MOVED = "season_folder_moved"
    SEASON_FOLDER_OUTSIDE_LIBRARY = "season_folder_outside_library"
    SEASON_FOLDER_NOT_VISIBLE = "season_folder_not_visible"
    LISTING_INCOMPLETE = "listing_incomplete"
    READ_FAILED = "read_failed"


BINDABLE_REASONS = frozenset({AuditReason.CANDIDATE, AuditReason.AMBIGUOUS})

UNREAD_REASONS = frozenset(
    {AuditReason.SEASON_FOLDER_NOT_VISIBLE, AuditReason.LISTING_INCOMPLETE, AuditReason.READ_FAILED}
)
"""The cloud could not be read: nothing is known, not even that no file is there."""


class Block(str, Enum):
    INCOMPLETE = "incomplete"
    NOT_RECORDED_FILE = "not_recorded_file"
    ALREADY_IN_LEDGER = "already_in_ledger"
    OLD_SWAP_UNFINISHED = "old_swap_unfinished"


class Why(str, Enum):
    OTHER_NAME = "other_name"
    SUBTITLE = "subtitle"


@dataclass(frozen=True)
class ListedFile:
    """A file directly in the Season folder, as one listing showed it."""

    file_id: str
    name: str
    size: Optional[int]
    mime_type: Optional[str]
    complete: bool


@dataclass(frozen=True)
class Expected:
    """What the database says of the old version. ``required_file_id``: the
    ID migration 0020 already recorded for it, the only one that may be
    confirmed. ``recorded_file_id``: any ID on record, shown as evidence.
    ``old_swap_unfinished``: a swap from before the ledger retired a file of
    the episode and never finished, so which version holds the official name
    is not settled and nothing is bound."""

    official_name: str
    season: int
    episode_key: str
    recorded_size: Optional[int] = None
    recorded_file_id: Optional[str] = None
    required_file_id: Optional[str] = None
    old_swap_unfinished: bool = False


@dataclass(frozen=True)
class Candidate:
    file_id: str
    name: str
    size: Optional[int]
    mime_type: Optional[str]
    size_match: Optional[bool]
    id_match: Optional[bool]
    blocked: Optional[str] = None


@dataclass(frozen=True)
class Related:
    """A file of the episode the owner should see; never bound."""

    file_id: str
    name: str
    size: Optional[int]
    why: str


@dataclass(frozen=True)
class Audit:
    """One read of the Season folder for one old version."""

    account_key: str
    reason: AuditReason
    season_path: Optional[str] = None
    season_folder_id: Optional[str] = None
    candidates: tuple[Candidate, ...] = ()
    related: tuple[Related, ...] = ()

    @property
    def state(self) -> AuditState:
        if self.reason is AuditReason.CANDIDATE:
            return AuditState.CANDIDATE
        if self.reason is AuditReason.AMBIGUOUS:
            return AuditState.AMBIGUOUS
        return AuditState.MISSING

    @property
    def fingerprint(self) -> str:
        """Of everything a confirm rests on: the account, the folder and
        each video under the official name."""
        shown = [self.account_key, self.season_folder_id,
                 sorted([c.file_id, c.name, c.size, c.blocked or ""] for c in self.candidates)]
        return hashlib.sha256(json.dumps(shown, ensure_ascii=False).encode("utf-8")).hexdigest()

    def candidate(self, file_id: str) -> Optional[Candidate]:
        return next((c for c in self.candidates if c.file_id == file_id), None)

    def json(self) -> dict[str, Any]:
        return {
            "account_key": self.account_key, "reason": self.reason.value, "season_path": self.season_path,
            "season_folder_id": self.season_folder_id, "fingerprint": self.fingerprint,
            "candidates": [asdict(c) for c in self.candidates], "related": [asdict(r) for r in self.related],
        }

    def text(self) -> str:
        return json.dumps(self.json(), ensure_ascii=False)

    @staticmethod
    def read(text: Optional[str]) -> Optional["Audit"]:
        try:
            raw = json.loads(text or "")
            return Audit(
                raw["account_key"], AuditReason(raw["reason"]), raw["season_path"], raw["season_folder_id"],
                tuple(Candidate(**c) for c in raw["candidates"]), tuple(Related(**r) for r in raw["related"]),
            )
        except (ValueError, KeyError, TypeError):
            return None


def _same_episode(expected: Expected, name: str) -> bool:
    split = split_slot_key(expected.episode_key)
    if split is None or split[0] != "E":
        return False
    return episode_key_for_name(name) == (expected.season, split[1])


def judge(
    expected: Expected,
    files: Iterable[ListedFile],
    *,
    account_key: str,
    season_path: str,
    season_folder_id: str,
    taken: Collection[str] = (),
) -> Audit:
    """The audit of a Season folder listed in full. ``taken``: the file IDs
    the ledger already holds for this account."""
    official = stem_key(expected.official_name)
    candidates: list[Candidate] = []
    related: list[Related] = []
    for f in sorted(files, key=lambda item: (item.name, item.file_id)):
        kind = file_kind(f.name, f.mime_type)
        if kind is FileKind.VIDEO and stem_key(f.name) == official:
            blocked = None
            if expected.old_swap_unfinished:
                blocked = Block.OLD_SWAP_UNFINISHED
            elif expected.required_file_id is not None and f.file_id != expected.required_file_id:
                blocked = Block.NOT_RECORDED_FILE
            elif f.file_id in taken:
                blocked = Block.ALREADY_IN_LEDGER
            elif not f.complete:
                blocked = Block.INCOMPLETE
            candidates.append(Candidate(
                f.file_id, f.name, f.size, f.mime_type,
                None if expected.recorded_size is None or f.size is None else f.size == expected.recorded_size,
                None if expected.recorded_file_id is None else f.file_id == expected.recorded_file_id,
                blocked.value if blocked else None,
            ))
        elif kind is FileKind.VIDEO and _same_episode(expected, f.name):
            related.append(Related(f.file_id, f.name, f.size, Why.OTHER_NAME.value))
        elif kind is FileKind.SUBTITLE:
            stem = f.name[: -len(subtitle_suffix(f.name))]
            if stem_key(stem) == official:
                related.append(Related(f.file_id, f.name, f.size, Why.SUBTITLE.value))
    reason = (AuditReason.NO_FILE if not candidates
              else AuditReason.AMBIGUOUS if len(candidates) > 1 else AuditReason.CANDIDATE)
    return Audit(account_key, reason, season_path, season_folder_id, tuple(candidates), tuple(related))


@dataclass(frozen=True)
class FolderChain:
    """A folder read up its parent chain by IDs to the drive's root:
    ``links`` are each folder's ID and name, the root's child first and the
    folder itself last. ``broken``: a link read trashed, gone or not a
    folder, so the folder has no path in the drive."""

    links: tuple[tuple[str, str], ...] = ()
    broken: bool = False

    @property
    def path(self) -> str:
        return "/" + "/".join(name for _, name in self.links)

    def is_at(self, path: str) -> bool:
        """Whether the folder reads at ``path``, part by part as
        ``folder_key`` compares paths."""
        return not self.broken and tuple(name.strip() for _, name in self.links) == _parts(path)


@dataclass(frozen=True)
class SeasonScope:
    """Where the owner's confirm bound an old video: the account, the
    Season folder by its ID, and the path the audit read that folder at."""

    account_key: str
    season_path: str
    season_folder_id: str


class OutOfScope(str, Enum):
    """Why a bound old video may not be touched now."""

    SCOPE_UNKNOWN = "scope_unknown"
    ACCOUNT_CHANGED = "account_changed"
    RULES_CHANGED = "season_rules_changed"
    LEFT_SEASON = "left_season_folder"
    SEASON_MOVED = "season_folder_moved"
    NOT_VISIBLE = "season_folder_not_visible"


def _parts(path: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in path.split("/") if part.strip())


def out_of_scope(
    scope: Optional[SeasonScope],
    *,
    account_key: str,
    rule_paths: Collection[str],
    chain: Optional[FolderChain],
    shelf: bool = False,
) -> Optional[OutOfScope]:
    """None when the folder a bound video is in, read as ``chain``, is the
    scope's Season folder (its ``.versions/`` for a ``shelf`` video), by ID,
    at the path the audit read, and the season's rules (``rule_paths``) name
    that path alone. ``NOT_VISIBLE`` when the chain could not be read: wait,
    never guess."""
    if scope is None or not scope.season_folder_id or not scope.season_path:
        return OutOfScope.SCOPE_UNKNOWN
    if scope.account_key != account_key:
        return OutOfScope.ACCOUNT_CHANGED
    season = _parts(scope.season_path)
    if {_parts(p) for p in rule_paths} != {season}:
        return OutOfScope.RULES_CHANGED
    if chain is None:
        return OutOfScope.NOT_VISIBLE
    links = chain.links
    if shelf:
        if chain.broken or len(links) < 2 or links[-1][1] != VERSIONS_DIR:
            return OutOfScope.LEFT_SEASON
        links = links[:-1]
    if chain.broken or not links or links[-1][0] != scope.season_folder_id:
        return OutOfScope.LEFT_SEASON
    if not FolderChain(links).is_at(scope.season_path):
        return OutOfScope.SEASON_MOVED
    return None


@dataclass(frozen=True)
class FillScope:
    """The Season folder an owner's ``legacy-fill`` approved for one
    episode (``ledger_op.season_scope``): the account, the folder by its ID
    and the path its fresh read found it at, and the slot and official name
    the op puts its one video under."""

    account_key: str
    season_path: str
    season_folder_id: str
    slot_id: int
    official_name: str

    @property
    def season(self) -> SeasonScope:
        return SeasonScope(self.account_key, self.season_path, self.season_folder_id)

    def text(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @staticmethod
    def read(text: Optional[str]) -> Optional["FillScope"]:
        """The scope ``text`` keeps; None when it is missing, unreadable or
        names no account, folder, path or official name."""
        if not text:
            return None
        try:
            raw = json.loads(text)
            scope = FillScope(str(raw["account_key"]), str(raw["season_path"]), str(raw["season_folder_id"]),
                              int(raw["slot_id"]), str(raw["official_name"]))
        except (ValueError, KeyError, TypeError):
            return None
        if not (scope.account_key and scope.season_path and scope.season_folder_id and scope.official_name):
            return None
        return scope


@dataclass(frozen=True)
class PurgeScope:
    """What a PURGE may touch of one file, frozen when it opened
    (``ledger_step.scope``): the card it goes with, its slot and its rules may
    be gone by the time the op runs. ``placement``: where the ledger had the
    file. ``season`` and ``rule_paths``: for an old video the owner bound,
    the scope its confirm approved and the paths its season's rules named."""

    placement: Placement
    season: Optional[SeasonScope] = None
    rule_paths: frozenset[str] = frozenset()

    def text(self) -> str:
        return json.dumps({
            "placement": self.placement.value,
            "season": None if self.season is None else asdict(self.season),
            "rule_paths": sorted(self.rule_paths),
        }, ensure_ascii=False)

    @staticmethod
    def read(text: Optional[str]) -> Optional["PurgeScope"]:
        """None for a step that keeps none (every other kind of op, and a
        PURGE opened before migration 0027)."""
        if not text:
            return None
        raw = json.loads(text)
        season = raw["season"]
        return PurgeScope(Placement(raw["placement"]), None if season is None else SeasonScope(**season),
                          frozenset(raw["rule_paths"]))


class FillBlock(str, Enum):
    """Why a fill may not put its video under the official name now."""

    NAME_TAKEN = "name_taken"
    OTHER_VIDEO = "other_video_of_episode"
    OLD_SUBTITLE = "old_subtitle_present"


def fill_blocks(expected: Expected, files: Iterable[ListedFile], *, name: str,
                own_file_id: Optional[str] = None) -> Optional[tuple[FillBlock, tuple[ListedFile, ...]]]:
    """What one full listing of the Season folder shows against putting a
    video there as ``name`` (the official name with its extension), the
    fill's own file (``own_file_id``) aside; None when nothing does. In
    order: a file of that very name, or a video or unknown file of its
    stem; another video of the episode under another name; a subtitle of
    the official stem, which a player would show beside the new video
    although it belongs to another version. The subtitle is only reported:
    never claimed, moved or deleted."""
    official = stem_key(expected.official_name)
    key = stem_key(name)
    taken: list[ListedFile] = []
    others: list[ListedFile] = []
    subtitles: list[ListedFile] = []
    for f in sorted(files, key=lambda item: (item.name, item.file_id)):
        if f.file_id == own_file_id:
            continue
        kind = file_kind(f.name, f.mime_type)
        if f.name == name or (stem_key(f.name) in (key, official) and kind in (FileKind.VIDEO, FileKind.UNKNOWN)):
            taken.append(f)
        elif kind is FileKind.VIDEO and _same_episode(expected, f.name):
            others.append(f)
        elif kind is FileKind.SUBTITLE and stem_key(f.name[: -len(subtitle_suffix(f.name))]) in (key, official):
            subtitles.append(f)
    for block, found in ((FillBlock.NAME_TAKEN, taken), (FillBlock.OTHER_VIDEO, others),
                         (FillBlock.OLD_SUBTITLE, subtitles)):
        if found:
            return block, tuple(found)
    return None
