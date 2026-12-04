"""Binding a video from before the ledger: what one read of its Season folder
shows, judged. Pure: no session, no network.

A video can be bound only when it sits directly in the Season folder under
the episode's official name. Everything else the folder holds for that
episode is shown to the owner and can never be bound. Nothing is picked for
them: several videos under the name are ``ambiguous``, none is ``no_file``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Optional

from module.domain.episode_naming import split_slot_key
from module.domain.ledger_states import AuditState, FileKind
from module.domain.media_types import file_kind, stem_key, subtitle_suffix
from module.domain.parser.episode import episode_key_for_name


class AuditReason(str, Enum):
    CANDIDATE = "candidate"
    AMBIGUOUS = "ambiguous"
    NO_FILE = "no_file"
    SEASON_FOLDER_UNKNOWN = "season_folder_unknown"
    SEASON_FOLDERS_DISAGREE = "season_folders_disagree"
    SEASON_FOLDER_MISSING = "season_folder_missing"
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
