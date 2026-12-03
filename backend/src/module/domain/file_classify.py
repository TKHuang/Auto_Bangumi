"""Which seen file is which manifest entry, and which episode each video is.

``match_manifest`` pairs files only by path: the exact path, the path with
each component cleaned the way names are cleaned, or the same path saved
with no extension (PikPak saves some single files so). It never pairs by
size and folder depth alone: a file no path names is reported in
``unmatched_files`` for the owner.

``classify_attempt`` gives a video an episode only when every source that
names one agrees: its file name, its folder and the torrent's title. Any
disagreement leaves the video without a slot and the attempt
``ambiguous_episode``.
"""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Optional, Union

from module.domain.editions import (
    EditionFile,
    EditionKind,
    classify,
    is_preview,
    labels_for,
)
from module.domain.ledger_states import REQUIRED_KINDS, AttemptProblem, FileKind
from module.domain.media_types import known_extension
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.domain.value_objects import sanitize_path_component

Episode = Union[int, float]
Parse = Callable[[str], Optional[tuple[int, Episode]]]

_BATCH = re.compile(r"(?<![\w.])\d{1,4}\s*[-~～]\s*\d{1,4}(?![\w.])|合集|全集|batch", re.IGNORECASE)
_SEASON_FOLDER = re.compile(r"^\s*(?:season\s*\d+|s\d+|第[一二三四五六七八九十\d]+季)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class SeenFile:
    """A file the cloud listed under the attempt's inbox folder."""

    rel_path: str
    size: Optional[int]


@dataclass(frozen=True)
class ManifestMatch:
    matched: tuple[tuple[str, ManifestFile], ...]
    unmatched_files: tuple[str, ...]
    missing_required: tuple[ManifestFile, ...]
    missing_optional: tuple[ManifestFile, ...]

    @property
    def problem(self) -> Optional[AttemptProblem]:
        return AttemptProblem.UNMATCHED_FILES if self.unmatched_files else None


def _clean(path: str) -> str:
    return "/".join(sanitize_path_component(part) for part in path.split("/"))


def _without_extension(path: str) -> str:
    extension = known_extension(path)
    return path[: -len(extension)] if extension else path


_TIERS: tuple[tuple[Callable[[str], str], Callable[[str], Optional[str]]], ...] = (
    (lambda entry: entry, lambda seen: seen),
    (_clean, _clean),
    (
        lambda entry: _clean(_without_extension(entry)),
        lambda seen: None if known_extension(seen) else _clean(seen),
    ),
)
"""Each tier: the key of a manifest path, the key of a seen path (None: the
tier does not apply). The extensionless tier applies only to a seen file
with no known extension."""


def match_manifest(manifest: Manifest, seen: Iterable[SeenFile]) -> ManifestMatch:
    """Pair each seen file with the manifest entry its path names. A key that
    two entries or two files share pairs nothing, and a known size that
    differs refuses the pair."""
    entries = {entry.index: entry for entry in manifest.files}
    files = {f.rel_path: f for f in seen}
    matched: list[tuple[str, ManifestFile]] = []
    for entry_key, seen_key in _TIERS:
        by_entry: dict[str, list[ManifestFile]] = defaultdict(list)
        for entry in entries.values():
            by_entry[entry_key(entry.rel_path)].append(entry)
        by_seen: dict[str, list[SeenFile]] = defaultdict(list)
        for f in files.values():
            key = seen_key(f.rel_path)
            if key is not None:
                by_seen[key].append(f)
        for key, candidates in by_seen.items():
            options = by_entry.get(key, [])
            if len(candidates) != 1 or len(options) != 1:
                continue
            f, entry = candidates[0], options[0]
            if f.size is not None and f.size != entry.size:
                continue
            matched.append((f.rel_path, entry))
            del files[f.rel_path]
            del entries[entry.index]
    missing = sorted(entries.values(), key=lambda e: e.index)
    return ManifestMatch(
        matched=tuple(sorted(matched, key=lambda pair: pair[1].index)),
        unmatched_files=tuple(sorted(files)),
        missing_required=tuple(e for e in missing if e.kind in REQUIRED_KINDS),
        missing_optional=tuple(e for e in missing if e.kind not in REQUIRED_KINDS),
    )


@dataclass(frozen=True)
class AttemptFile:
    """A ledger file of one attempt, as the classifier needs it."""

    file_ref: int
    rel_path: str
    size: Optional[int]
    kind: FileKind


@dataclass(frozen=True)
class EpisodeVerdict:
    file_ref: int
    kind: FileKind
    episode: Optional[Episode]
    slot_id: Optional[int]
    conflict: Optional[str] = None
    extra: bool = False
    edition: Optional[EditionKind] = None
    label: Optional[str] = None


@dataclass(frozen=True)
class Classification:
    verdicts: tuple[EpisodeVerdict, ...]
    problem: Optional[AttemptProblem]

    def videos_of(self, slot_id: int) -> tuple[EpisodeVerdict, ...]:
        return tuple(v for v in self.verdicts if v.kind is FileKind.VIDEO and v.slot_id == slot_id)

    def subtitles_of(self, slot_id: int) -> tuple[EpisodeVerdict, ...]:
        return tuple(v for v in self.verdicts if v.kind is FileKind.SUBTITLE and v.slot_id == slot_id)


def _default_parse(name: str) -> Optional[tuple[int, Episode]]:
    """The episode parser reads only a video file name, so a title, a folder
    or a subtitle is read as the video of the same stem."""
    from module.domain.parser.episode import episode_key_for_name

    return episode_key_for_name(_without_extension(name) + ".mp4")


def _episode(parse: Parse, text: str) -> Optional[Episode]:
    if not text or _BATCH.search(text):
        return None
    found = parse(text)
    return found[1] if found else None


def _evidence(f: AttemptFile, title: str, parse: Parse) -> dict[str, Episode]:
    folder = posixpath.basename(posixpath.dirname(f.rel_path))
    sources = {
        "file name": _episode(parse, posixpath.basename(f.rel_path)),
        "folder": None if _SEASON_FOLDER.match(folder) else _episode(parse, folder),
        "torrent title": _episode(parse, title),
    }
    return {source: value for source, value in sources.items() if value is not None}


def _verdict(f: AttemptFile, title: str, parse: Parse, slots: Mapping[Episode, int]) -> EpisodeVerdict:
    evidence = _evidence(f, title, parse)
    if len(set(evidence.values())) > 1:
        said = ", ".join(f"{source} says {value}" for source, value in evidence.items())
        return EpisodeVerdict(f.file_ref, f.kind, None, None, conflict=said)
    episode = next(iter(evidence.values()), None)
    slot_id = slots.get(episode) if episode is not None else None
    return EpisodeVerdict(f.file_ref, f.kind, episode, slot_id)


def _editions(videos: list[tuple[AttemptFile, EpisodeVerdict]], title: str) -> list[EpisodeVerdict]:
    """Mark previews as extras and give each video of a multi-video episode
    its edition; full videos no edition tells apart are a conflict."""
    largest = max((f.size or 0 for f, _ in videos), default=0)
    full = [(f, v) for f, v in videos if not is_preview(f.size, largest)]
    out = [
        EpisodeVerdict(v.file_ref, v.kind, v.episode, v.slot_id, extra=True)
        for f, v in videos
        if is_preview(f.size, largest)
    ]
    if len(full) == 1:
        return out + [full[0][1]]
    entries = [
        EditionFile(f.file_ref, posixpath.basename(f.rel_path), f.size, posixpath.dirname(f.rel_path))
        for f, _ in full
    ]
    kinds = classify(entries, title)
    if len(set(kinds.values())) != len(full):
        detail = f"{len(full)} videos of episode {full[0][1].episode} and no edition tells them apart"
        return out + [
            EpisodeVerdict(v.file_ref, v.kind, None, None, conflict=detail) for _, v in full
        ]
    labels = labels_for(entries, kinds)
    return out + [
        EpisodeVerdict(
            v.file_ref, v.kind, v.episode, v.slot_id, edition=kinds[v.file_ref], label=labels[v.file_ref]
        )
        for _, v in full
    ]


def classify_attempt(
    files: Sequence[AttemptFile],
    torrent_title: str,
    slots: Mapping[Episode, int],
    parse: Parse = _default_parse,
) -> Classification:
    """One verdict per video and subtitle of an attempt. ``slots`` maps an
    episode number to its slot id. The attempt is ``ambiguous_episode`` when
    any video's sources disagree; ``no_media`` (``no_extension`` when a file
    is still of unknown kind) when it holds no video."""
    by_episode: dict[Episode, list[tuple[AttemptFile, EpisodeVerdict]]] = defaultdict(list)
    verdicts: list[EpisodeVerdict] = []
    for f in files:
        if f.kind not in (FileKind.VIDEO, FileKind.SUBTITLE):
            continue
        verdict = _verdict(f, torrent_title, parse, slots)
        if f.kind is FileKind.VIDEO and verdict.episode is not None:
            by_episode[verdict.episode].append((f, verdict))
        else:
            verdicts.append(verdict)
    for videos in by_episode.values():
        verdicts.extend(_editions(videos, torrent_title))
    verdicts.sort(key=lambda v: v.file_ref)
    problem: Optional[AttemptProblem] = None
    if any(v.kind is FileKind.VIDEO and v.conflict for v in verdicts):
        problem = AttemptProblem.AMBIGUOUS_EPISODE
    elif not any(f.kind is FileKind.VIDEO for f in files):
        unknown = any(f.kind is FileKind.UNKNOWN for f in files)
        problem = AttemptProblem.NO_EXTENSION if unknown else AttemptProblem.NO_MEDIA
    return Classification(tuple(verdicts), problem)
