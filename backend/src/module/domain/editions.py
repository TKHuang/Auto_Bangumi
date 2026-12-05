"""Editions: several videos of one episode, such as ``[TV版&无修版]``.

Exactly one video takes the episode's official name (``Title S01E10.mp4``);
every other one is kept under ``<Season>/.versions/Title S01E10 - <label>.mp4``,
which AutoBangumi never deletes on its own. These functions decide from names
and sizes alone.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Optional, TypeVar

from module.domain.media_types import known_extension
from module.domain.value_objects import sanitize_path_component

VERSIONS_DIR = ".versions"
"""The folder in a Season folder that keeps the editions not in use."""

UNCENSORED_KEYWORDS: tuple[str, ...] = (
    "uncensored",
    "無修正",
    "无修正",
    "無修",
    "无修",
    "無碼",
    "无码",
)

UNCENSORED_LABEL = "Uncensored"
TV_LABEL = "TV"

PREVIEW_SHARE = 0.25
"""A video smaller than this share of the largest video of an episode is a
preview or an extra: it is kept, but never takes the official name."""

_TV_TAG = re.compile(r"(?<![A-Za-z])TV(?![A-Za-z])", re.IGNORECASE)
_TRAILING_BRACKET = re.compile(r"【([^【】]+)】\s*$")

K = TypeVar("K", bound=Hashable)


class EditionKind(str, Enum):
    UNCENSORED = "uncensored"
    TV = "tv"
    OTHER = "other"


@dataclass(frozen=True)
class EditionFile:
    """One video of an episode: ``key`` names it for the caller, ``folder``
    is the folder inside the torrent it sits in."""

    key: Hashable
    name: str
    size: Optional[int]
    folder: str = ""


def has_uncensored_keyword(text: str) -> bool:
    folded = (text or "").casefold()
    return any(keyword.casefold() in folded for keyword in UNCENSORED_KEYWORDS)


def has_tv_tag(text: str) -> bool:
    return bool(_TV_TAG.search(text or ""))


def _stem(name: str) -> str:
    base = posixpath.basename(name or "")
    extension = known_extension(base)
    return base[: -len(extension)] if extension else base


def own_kind(text: str) -> EditionKind:
    uncensored, tv = has_uncensored_keyword(text), has_tv_tag(text)
    if uncensored and not tv:
        return EditionKind.UNCENSORED
    if tv and not uncensored:
        return EditionKind.TV
    return EditionKind.OTHER


def names_both_editions(name: str) -> bool:
    """A video whose own name writes both the TV and the uncensored tag
    contradicts itself: it is no edition, not one its name forgot."""
    stem = _stem(name)
    return has_uncensored_keyword(stem) and has_tv_tag(stem)


def _file_kind(f: EditionFile) -> EditionKind:
    """A folder that names both editions (``[TV版&无修版] Show - 11/``) holds
    both, so it says nothing of one video in it: the video's own name decides."""
    if has_uncensored_keyword(f.folder) and has_tv_tag(f.folder):
        return own_kind(_stem(f.name))
    return own_kind(f"{f.folder} {_stem(f.name)}")


def kind_label(kind: EditionKind) -> Optional[str]:
    return {EditionKind.UNCENSORED: UNCENSORED_LABEL, EditionKind.TV: TV_LABEL}.get(EditionKind(kind))


def edition_label(name: str) -> Optional[str]:
    """The label a video is kept under: its last ``【…】``, else ``Uncensored``
    or ``TV`` when its name says only that, else None (a plain release)."""
    stem = _stem(name)
    match = _TRAILING_BRACKET.search(stem)
    if match:
        label = sanitize_path_component(match.group(1))
        if label != "_":
            return label
    return kind_label(own_kind(stem))


def classify(files: Sequence[EditionFile], context: str) -> dict[Hashable, EditionKind]:
    """The kind of each video of one episode; ``context`` is the torrent's name.

    A video's own name and folder decide first. When only the torrent names
    the uncensored cut, the videos that are not the TV cut are it. Sizes
    never decide a kind. A folder that names both editions decides nothing."""
    kinds = {f.key: _file_kind(f) for f in files}
    if has_uncensored_keyword(context) and any(k is EditionKind.TV for k in kinds.values()):
        return {
            key: EditionKind.UNCENSORED if kind is EditionKind.OTHER else kind
            for key, kind in kinds.items()
        }
    return kinds


def is_preview(size: Optional[int], largest: Optional[int]) -> bool:
    """A video of unknown size is never called a preview: a full episode
    whose size the cloud did not give must not lose to an 80 MB PV."""
    return size is not None and bool(largest) and size < PREVIEW_SHARE * largest


def pick_official(editions: Sequence[tuple[K, EditionKind, Optional[int]]]) -> K:
    """The video that takes the official name: never a preview; among the
    others an uncensored one first, then the largest, then the lowest key."""
    largest = max((item[2] or 0 for item in editions), default=0)
    full = [item for item in editions if not is_preview(item[2], largest)] or list(editions)
    best = min(
        full,
        key=lambda item: (EditionKind(item[1]) is not EditionKind.UNCENSORED, -(item[2] or 0), item[0]),
    )
    return best[0]


def labels_for(
    files: Sequence[EditionFile], kinds: Mapping[Hashable, EditionKind]
) -> dict[Hashable, str]:
    """A distinct label per video: its own, else its kind's, else
    ``Version N``; a label two videos share gets `` (N)``."""
    labels = {
        f.key: edition_label(f.name) or kind_label(kinds.get(f.key, EditionKind.OTHER)) or f"Version {i}"
        for i, f in enumerate(files, start=1)
    }
    counts: dict[str, int] = {}
    for f in files:
        label = labels[f.key]
        counts[label] = counts.get(label, 0) + 1
        if counts[label] > 1:
            labels[f.key] = f"{label} ({counts[label]})"
    return labels


def shelf_name(official_name: str, label: str, extension: str) -> str:
    """``Title S01E10 - TV.mp4``: a video kept in ``.versions``."""
    return f"{official_name} - {sanitize_path_component(label)}{extension}"


def free_shelf_name(official_name: str, label: str, extension: str, taken: frozenset[str]) -> str:
    """A ``.versions`` name no file in ``taken`` holds: ``label``, else
    ``label (2)``, ``label (3)`` …"""
    candidate, n = label, 1
    while (name := shelf_name(official_name, candidate, extension)) in taken:
        n += 1
        candidate = f"{label} ({n})"
    return name
