"""Which seen file is which manifest entry, and which episode each video is.

``match_manifest`` pairs files only by path: the exact path, the path with
each component cleaned the way names are cleaned, or the same path saved
with no extension (PikPak saves some single files so). It never pairs by
size and folder depth alone: a file no path names is reported in
``unmatched_files`` for the owner, and so are two different files listed
under one path.

``own_files`` is the one rule for whose an unrecorded file is: the
download's own when it is under the task's root and is the one file of a
manifest entry the ledger holds no file of yet (``entries_of``: its path
names the entry, or its name is the info-hash and its size that of no other
entry); with no manifest, the one file the task names as its root. Every
other file is the owner's. What a page lists, what it counts, what an answer
trashes and what the ledger records all ask it
(``services/attempt_note.py`` ``unrecorded_own``).

``classify_attempt`` gives a video an episode only when every source that
names one agrees: its file name, every folder above it and the torrent's
title, on the episode and on the season wherever one is written out
(``S02E11``, ``Season 2``, ``2nd Season``, ``第二季``), and the season of the
slots when the caller gives it. A source with no season written (``EP11``)
says nothing about the season. Every source is read after NFKC (full-width
``Ｓ０２Ｅ１１`` is ``S02E11``) and with its dates (``2026-12-03``) taken out,
so a date is never a batch range. A folder names an episode only with a
written episode mark (``S01E11``, ``EP11``, ``E11``, ``第11話``, `` - 11``,
``[11]``): a bare trailing number in a folder (``Show 2026``, ``86``) is the
show's name or year. Any disagreement, a video no source gives an episode,
videos of one episode that write different seasons, or several videos of one
episode whose sizes are not all known leaves those videos without a slot and
the attempt ``ambiguous_episode``.

A special (``SP01``, ``OVA 02``, ``OAD01``) is never the regular episode of
its number: its episode is a ``Special``, which agrees only with the same
special, so ``Show SP 01`` and ``Show - 01`` take different slots.

A subtitle of an episode follows the video it is of (``video_ref``): the
video of its own stem (``Show - 03 [TV].tc.ass`` is of ``Show - 03
[TV].mkv``), else the one video of the edition its name writes
(``[TV]``, ``[Uncensored]``). When the episode's videos sit in different
folders, a subtitle inside the folder of some of them and not all (in it,
or deeper: ``TV/Subs/``) is of the one full video nearest above it; of
several, it is of their one edition, and with none it is a ``conflict``
(never the episode's). Else a folder of its own path below the videos'
common folder that writes an edition (``Subs/TV/``) gives it that edition.
A subtitle none of these ties to a video or an edition is the episode's
(``video_ref`` None, ``edition`` None): only one in a folder every video
shares (the torrent's root) or in none of theirs, and whose own name and
folders below the common one write no edition.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Optional, Union

from module.domain.editions import (
    EditionFile,
    EditionKind,
    classify,
    is_preview,
    labels_for,
    names_both_editions,
    own_kind,
)
from module.domain.episode_naming import offset_number
from module.domain.ledger_states import REQUIRED_KINDS, AttemptProblem, FileKind
from module.domain.media_types import known_extension, subtitle_suffix
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.domain.value_objects import EpisodeType, sanitize_path_component


@dataclass(frozen=True)
class Special:
    """A special episode: ``kind`` is ``SP``, ``OVA`` or ``OAD``."""

    kind: str
    number: Union[int, float]

    def __str__(self) -> str:
        number = int(self.number) if float(self.number).is_integer() else self.number
        return f"{self.kind}{number}"


Episode = Union[int, float, Special]


def counted(episode: Episode, offset: int) -> tuple[Optional[float], Optional[EpisodeType]]:
    """The number and the kind of ``episode`` with the rule's offset counted
    in (``offset_number``); no number when a regular episode is 0 or below."""
    if isinstance(episode, Special):
        kind = EpisodeType(episode.kind)
        return offset_number(episode.number, kind, offset), kind
    return offset_number(episode, None, offset) or None, None


Parse = Callable[[str], Optional[tuple[int, Episode]]]

_BATCH = re.compile(r"(?<![\w.])\d{1,4}\s*[-~～]\s*\d{1,4}(?![\w.])|合集|全集|batch", re.IGNORECASE)
_SEASON_FOLDER = re.compile(r"^\s*(?:season\s*\d+|s\d+|第[一二三四五六七八九十\d]+季)\s*$", re.IGNORECASE)
_SEASON = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,3})(?=E\d|[^A-Za-z0-9]|$)"
    r"|(?<![A-Za-z])Season[\s._-]*(\d{1,3})(?!\d)"
    r"|(?<!\d)(\d{1,2})(?:st|nd|rd|th)[\s._-]*Season(?![A-Za-z])"
    r"|第([一二三四五六七八九十\d]{1,3})季",
    re.IGNORECASE,
)
_CHINESE_DIGITS = {c: n for n, c in enumerate("一二三四五六七八九", start=1)}
_DATE = re.compile(
    r"(?<![A-Za-z0-9])(?:19|20)\d{2}"
    r"(?:([-./_])\d{1,2}\1\d{1,2}|年\d{1,2}月(?:\d{1,2}日?)?|[-./_](?:0?[1-9]|1[0-2]))(?!\d)"
)
_EPISODE_MARK = re.compile(
    r"(?<![A-Za-z0-9])S\d{1,3}E(\d{1,4}(?:\.\d+)?)(?![\d.]*\d)"
    r"|(?<![A-Za-z0-9])E(?:P|PISODE)?[\s._-]*(\d{1,4}(?:\.\d+)?)(?:v\d+)?(?![\d.]*\d)"
    r"|第\s*(\d{1,4})\s*[話话集]"
    r"|\s-\s*(\d{1,4}(?:\.\d+)?)(?:v\d+)?(?=\s|$|[\[(【])"
    r"|\[(\d{1,3})(?:v\d+)?\]",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SeenFile:
    """A file the cloud listed under the attempt's inbox folder."""

    rel_path: str
    size: Optional[int]
    file_id: Optional[str] = None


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
    differs refuses the pair. A file listed twice is one file; two different
    files under one path pair nothing and are both unmatched."""
    entries = {entry.index: entry for entry in manifest.files}
    files: dict[str, SeenFile] = {}
    clashing: dict[str, set[SeenFile]] = defaultdict(set)
    for f in seen:
        known = files.get(f.rel_path)
        if known is not None and known != f:
            clashing[f.rel_path] |= {known, f}
        files.setdefault(f.rel_path, f)
    for path in clashing:
        del files[path]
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
        unmatched_files=tuple(sorted([*files, *(path for path, fs in clashing.items() for _ in fs)])),
        missing_required=tuple(e for e in missing if e.kind in REQUIRED_KINDS),
        missing_optional=tuple(e for e in missing if e.kind not in REQUIRED_KINDS),
    )


def entries_of(manifest: Manifest, info_hash: str, files: Iterable[SeenFile]) -> dict[str, ManifestFile]:
    """By cloud file ID: the manifest entry each of ``files`` is. Its path
    names it (``match_manifest``); else its name is the info-hash (how PikPak
    names a file it has no cached copy of) and its size that of exactly one
    entry, which no path and no other such file takes."""
    known = {f.file_id: f for f in files if f.file_id is not None}
    by_path = {f.rel_path: file_id for file_id, f in known.items()}
    found = {by_path[path]: entry for path, entry in match_manifest(manifest, known.values()).matched}
    named = {entry.index for entry in found.values()}
    of_size: dict[int, list[str]] = defaultdict(list)
    for file_id, f in known.items():
        if (file_id not in found and f.size is not None
                and posixpath.basename(f.rel_path).lower() == info_hash.lower()):
            of_size[f.size].append(file_id)
    for size, claimed in of_size.items():
        entries = [entry for entry in manifest.files if entry.size == size]
        if len(claimed) == len(entries) == 1 and entries[0].index not in named:
            found[claimed[0]] = entries[0]
    return found


def own_files(manifest: Optional[Manifest], info_hash: str, files: Iterable[SeenFile], *, taken: Collection[int],
              root_id: Optional[str]) -> dict[str, Optional[ManifestFile]]:
    """By cloud file ID: which of the unrecorded ``files`` are the
    download's own, each with its manifest entry. ``files``: every one a look
    read under the task's root ``root_id``, those that left it since too, so
    another file never takes the place of one that is gone; ``taken``: the
    entries the ledger ever recorded a file of. With no manifest nothing names
    an entry, and only the root itself, a file the task made, is proven."""
    if manifest is None:
        return {f.file_id: None for f in files if root_id is not None and f.file_id == root_id}
    return {file_id: entry for file_id, entry in entries_of(manifest, info_hash, files).items()
            if entry.index not in taken}


@dataclass(frozen=True)
class AttemptFile:
    """A ledger file of one attempt, as the classifier needs it. ``kind`` is
    a ``FileKind`` even when handed as its value."""

    file_ref: int
    rel_path: str
    size: Optional[int]
    kind: FileKind

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", FileKind(self.kind))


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
    season: Optional[int] = None
    video_ref: Optional[int] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", FileKind(self.kind))
        if self.edition is not None:
            object.__setattr__(self, "edition", EditionKind(self.edition))


@dataclass(frozen=True)
class Classification:
    verdicts: tuple[EpisodeVerdict, ...]
    problem: Optional[AttemptProblem]

    def __post_init__(self) -> None:
        if self.problem is not None:
            object.__setattr__(self, "problem", AttemptProblem(self.problem))

    def videos_of(self, slot_id: int) -> tuple[EpisodeVerdict, ...]:
        return tuple(v for v in self.verdicts if v.kind is FileKind.VIDEO and v.slot_id == slot_id)

    def subtitles_of(self, slot_id: int) -> tuple[EpisodeVerdict, ...]:
        return tuple(v for v in self.verdicts if v.kind is FileKind.SUBTITLE and v.slot_id == slot_id)


def _default_parse(name: str) -> Optional[tuple[int, Episode]]:
    """The episode parser reads only a video file name, so a title, a folder
    or a subtitle is read as the video of the same stem. A name the title
    parser reads as a special (``SP 01``) names that ``Special``."""
    from module.domain.parser.episode import episode_key_for_name
    from module.domain.parser.title_parser import TitleParser

    video = _without_extension(name) + ".mp4"
    found = episode_key_for_name(video)
    if found is None:
        return None
    parsed = TitleParser.torrent_parser(video, torrent_name=video)
    if (parsed is not None and parsed.episode_type is not None and parsed.episode is not None
            and float(parsed.episode) == float(found[1])):
        return found[0], Special(parsed.episode_type.value, found[1])
    return found


def episode_number(episode: Episode) -> Union[int, float]:
    return episode.number if isinstance(episode, Special) else episode


def _episode(parse: Parse, text: str) -> Optional[Episode]:
    if not text or _BATCH.search(text):
        return None
    found = parse(text)
    return found[1] if found else None


def _folder_episode(parse: Parse, folder: str) -> Optional[Episode]:
    """The episode a folder writes with an episode mark; a folder with no mark,
    or with marks of several episodes the parser does not pick from, names
    none."""
    if _SEASON_FOLDER.match(folder) or _BATCH.search(folder):
        return None
    marked = {float(next(g for g in m.groups() if g)) for m in _EPISODE_MARK.finditer(folder)}
    if not marked:
        return None
    found = parse(folder)
    if found is not None and float(episode_number(found[1])) in marked:
        return found[1]
    if len(marked) == 1:
        value = marked.pop()
        return int(value) if value.is_integer() else value
    return None


def _normalize(text: str) -> str:
    """NFKC with dates taken out; a slash NFKC makes (``／``) stays full-width
    so a name never gains a path separator."""
    return _DATE.sub(" ", unicodedata.normalize("NFKC", text or "")).replace("/", "／")


def _season_number(text: str) -> int:
    if text.isdigit():
        return int(text)
    tens, _, ones = text.rpartition("十")
    if "十" not in text:
        return _CHINESE_DIGITS.get(text, 0)
    return (_CHINESE_DIGITS.get(tens, 0) if tens else 1) * 10 + _CHINESE_DIGITS.get(ones, 0)


def _seasons(text: str) -> set[int]:
    """Every season ``text`` writes out; none for ``EP11`` or ``- 11``."""
    return {_season_number(next(g for g in m.groups() if g)) for m in _SEASON.finditer(text or "")}


def _evidence(f: AttemptFile, title: str, parse: Parse) -> list[tuple[str, set[int], Optional[Episode]]]:
    """(source, seasons it writes, episode it names) for the file name, each
    folder above the file (a Season folder names only its season) and the
    torrent title."""
    *folders, name = (_normalize(part) for part in f.rel_path.split("/"))
    title = _normalize(title)
    out = [("file name", _seasons(name), _episode(parse, name))]
    for folder in folders:
        if folder.strip():
            out.append((f"folder {folder!r}", _seasons(folder), _folder_episode(parse, folder)))
    out.append(("torrent title", _seasons(title), _episode(parse, title)))
    return out


def named_episodes(f: AttemptFile, torrent_title: str) -> set[Episode]:
    """Every episode a source names for the file, also when they disagree or
    the classifier cannot tell its copies apart."""
    return {episode for _, _, episode in _evidence(f, torrent_title, _default_parse) if episode is not None}


def _verdict(
    f: AttemptFile, title: str, parse: Parse, slots: Mapping[Episode, int], season: Optional[int]
) -> EpisodeVerdict:
    evidence = _evidence(f, title, parse)
    episodes = {episode for _, _, episode in evidence if episode is not None}
    seasons = set().union(*(said for _, said, _ in evidence))
    clash = len(episodes) > 1 or len(seasons) > 1 or (season is not None and bool(seasons - {season}))
    if clash:
        said = [
            f"{source} says " + " ".join([*(f"S{n}" for n in sorted(named)), *([str(e)] if e is not None else [])])
            for source, named, e in evidence if named or e is not None
        ]
        if season is not None:
            said.append(f"the slots are S{season}")
        return EpisodeVerdict(f.file_ref, f.kind, None, None, conflict=", ".join(said))
    episode = next(iter(episodes), None)
    known_season = next(iter(seasons), None)
    if episode is None:
        if f.kind is FileKind.VIDEO:
            return EpisodeVerdict(f.file_ref, f.kind, None, None, conflict="no source names its episode",
                                  season=known_season)
        return EpisodeVerdict(f.file_ref, f.kind, None, None, season=known_season)
    return EpisodeVerdict(f.file_ref, f.kind, episode, slots.get(episode), season=known_season)


def _unsure(videos: list[tuple[AttemptFile, EpisodeVerdict]], detail: str) -> list[EpisodeVerdict]:
    return [EpisodeVerdict(v.file_ref, v.kind, None, None, conflict=detail, season=v.season) for _, v in videos]


def _editions(videos: list[tuple[AttemptFile, EpisodeVerdict]], title: str) -> list[EpisodeVerdict]:
    """Mark previews as extras and give each video of a multi-video episode
    its edition; full videos no edition tells apart are a conflict, and so
    are several videos when a size is unknown (a full video of unknown size
    must not lose to a preview) or when one's own name writes both editions."""
    if len(videos) > 1 and any(f.size is None for f, _ in videos):
        return _unsure(videos, f"{len(videos)} videos of episode {videos[0][1].episode} and a size unknown")
    largest = max((f.size or 0 for f, _ in videos), default=0)
    full = [(f, v) for f, v in videos if not is_preview(f.size, largest)]
    out = [
        EpisodeVerdict(v.file_ref, v.kind, v.episode, v.slot_id, extra=True, season=v.season)
        for f, v in videos
        if is_preview(f.size, largest)
    ]
    if len(full) == 1:
        return out + [full[0][1]]
    if any(names_both_editions(posixpath.basename(f.rel_path)) for f, _ in full):
        return out + _unsure(full, f"{len(full)} videos of episode {full[0][1].episode} and one names both editions")
    entries = [
        EditionFile(f.file_ref, posixpath.basename(f.rel_path), f.size, posixpath.dirname(f.rel_path))
        for f, _ in full
    ]
    kinds = classify(entries, title)
    if len(set(kinds.values())) != len(full):
        detail = f"{len(full)} videos of episode {full[0][1].episode} and no edition tells them apart"
        return out + _unsure(full, detail)
    labels = labels_for(entries, kinds)
    return out + [
        EpisodeVerdict(
            v.file_ref, v.kind, v.episode, v.slot_id, edition=kinds[v.file_ref], label=labels[v.file_ref],
            season=v.season,
        )
        for _, v in full
    ]


def _subtitle_stem(name: str) -> str:
    return unicodedata.normalize("NFKC", name[: len(name) - len(subtitle_suffix(name))]).casefold()


def _video_stem(name: str) -> str:
    return unicodedata.normalize("NFKC", _without_extension(name)).casefold()


def _folder_parts(folder: str) -> tuple[str, ...]:
    return tuple(part for part in folder.split("/") if part)


def _common_parts(paths: Iterable[tuple[str, ...]]) -> tuple[str, ...]:
    paths = list(paths)
    common = paths[0] if paths else ()
    for parts in paths[1:]:
        size = next((i for i, (a, b) in enumerate(zip(common, parts)) if a != b), min(len(common), len(parts)))
        common = common[:size]
    return common


def _folder_tie(
    folder: tuple[str, ...], videos: Sequence[tuple[AttemptFile, EpisodeVerdict]]
) -> tuple[Optional[int], Optional[EditionKind], Optional[str]]:
    """What the subtitle's folder ``folder`` ties it to when the episode's
    videos sit in different folders: ``(video_ref, edition, conflict)``.
    The folder every video sits in or below (their common ancestor, the
    torrent's root when one video is there) is shared: a video in it has no
    folder of its own, so only a video in a folder below it ties a subtitle
    by folder."""
    dirs = {v.file_ref: _folder_parts(posixpath.dirname(v.rel_path)) for v, _ in videos}
    if len(set(dirs.values())) < 2:
        return None, None, None
    common = _common_parts(dirs.values())
    above = [(v, d) for v, d in videos
             if len(dirs[v.file_ref]) > len(common) and folder[: len(dirs[v.file_ref])] == dirs[v.file_ref]]
    if above and len(above) < len(videos):
        depth = max(len(dirs[v.file_ref]) for v, _ in above)
        nearest = [(v, d) for v, d in above if len(dirs[v.file_ref]) == depth]
        full = [(v, d) for v, d in nearest if not d.extra] or nearest
        if len(full) == 1:
            return full[0][0].file_ref, None, None
        kinds = {d.edition for _, d in full}
        if len(kinds) == 1 and None not in kinds and EditionKind.OTHER not in kinds:
            return None, kinds.pop(), None
        return None, None, f"in the folder of {len(full)} videos of the episode and not of the others"
    shared = len(_common_parts([common, folder]))
    marks = {own_kind(part) for part in folder[shared:]} - {EditionKind.OTHER}
    if len(marks) > 1:
        return None, None, "its folders write more than one edition"
    return None, next(iter(marks), None), None


def _subtitle_owner(
    f: AttemptFile, verdict: EpisodeVerdict, videos: Sequence[tuple[AttemptFile, EpisodeVerdict]]
) -> EpisodeVerdict:
    """The subtitle's verdict with the video of its episode it is of
    (``video_ref``), the edition its name or its own folders write
    (``edition``), or why it is neither of one video nor the episode's
    (``conflict``)."""
    folder, name = posixpath.split(f.rel_path)
    stem = _subtitle_stem(name)
    written = own_kind(stem)
    edition = None if written is EditionKind.OTHER else written
    conflict = verdict.conflict

    def one(found: list[tuple[AttemptFile, EpisodeVerdict]]) -> Optional[int]:
        return found[0][1].file_ref if len(found) == 1 else None

    owner = one([(v, d) for v, d in videos if _video_stem(posixpath.basename(v.rel_path)) == stem])
    if owner is None and edition is None:
        owner, edition, tied = _folder_tie(_folder_parts(folder), videos)
        conflict = conflict or tied
    if owner is None and edition is not None:
        owner = one([(v, d) for v, d in videos if d.edition is edition])
    return EpisodeVerdict(verdict.file_ref, verdict.kind, verdict.episode, verdict.slot_id, conflict,
                          season=verdict.season, edition=edition, video_ref=owner)


def attempt_classifier(
    files: Sequence[AttemptFile],
    torrent_title: str,
    *,
    season: Optional[int] = None,
    assigned_episode: Optional[float] = None,
) -> Callable[[Mapping[Episode, int]], Classification]:
    """``classify_attempt`` of an attempt for a slot map, as tidy reads it.
    With the owner's assigned episode every file is read by its own name
    only (no folder, no title), as that episode, on no season the names
    might disagree on."""
    if assigned_episode is None:
        return lambda slots: classify_attempt(files, torrent_title, slots, season=season)
    episode = int(assigned_episode) if float(assigned_episode).is_integer() else assigned_episode
    named = [AttemptFile(f.file_ref, posixpath.basename(f.rel_path), f.size, f.kind) for f in files]
    return lambda slots: classify_attempt(named, "", slots, lambda _text: (season, episode))


def subtitle_verdict(
    classify: Callable[[Mapping[Episode, int]], Classification], subtitle_ref: int, video_slots: Mapping[int, int]
) -> Optional[EpisodeVerdict]:
    """The subtitle's verdict as the attempt's first tidy gave it: its
    episode's slot (``slot_id``, from the slots its videos took,
    ``video_slots``), the video of that episode it is of (``video_ref``) and
    the edition it writes. A subtitle of another episode never ties to this
    one's videos."""
    slots: dict[Episode, int] = {}
    for v in classify({}).verdicts:
        if v.kind is FileKind.VIDEO and v.episode is not None and v.file_ref in video_slots:
            slots.setdefault(v.episode, video_slots[v.file_ref])
    return next((v for v in classify(slots).verdicts if v.file_ref == subtitle_ref), None)


def classify_attempt(
    files: Sequence[AttemptFile],
    torrent_title: str,
    slots: Mapping[Episode, int],
    parse: Parse = _default_parse,
    *,
    season: Optional[int] = None,
) -> Classification:
    """One verdict per video and subtitle of an attempt. ``slots`` maps an
    episode number to its slot id; ``season`` is those slots' season, when
    known. The attempt is ``ambiguous_episode`` when any video's sources
    disagree or name no episode; ``no_extension`` while a file is still of
    unknown kind; ``no_media`` when it holds no video."""
    by_episode: dict[Episode, list[tuple[AttemptFile, EpisodeVerdict]]] = defaultdict(list)
    verdicts: list[EpisodeVerdict] = []
    subtitles: list[tuple[AttemptFile, EpisodeVerdict]] = []
    for f in files:
        if f.kind not in (FileKind.VIDEO, FileKind.SUBTITLE):
            continue
        verdict = _verdict(f, torrent_title, parse, slots, season)
        if f.kind is FileKind.VIDEO and verdict.episode is not None:
            by_episode[verdict.episode].append((f, verdict))
        elif f.kind is FileKind.SUBTITLE and verdict.episode is not None:
            subtitles.append((f, verdict))
        else:
            verdicts.append(verdict)
    videos_by_ref = {f.file_ref: f for videos in by_episode.values() for f, _ in videos}
    for episode, videos in by_episode.items():
        seasons = sorted({v.season for _, v in videos if v.season is not None})
        if len(seasons) > 1:
            said = " and ".join(f"S{n}" for n in seasons)
            verdicts.extend(_unsure(videos, f"videos of episode {episode} write seasons {said}"))
            continue
        verdicts.extend(_editions(videos, torrent_title))
    placed = defaultdict(list)
    for v in verdicts:
        if v.kind is FileKind.VIDEO and v.episode is not None and not v.conflict:
            placed[v.episode].append((videos_by_ref[v.file_ref], v))
    verdicts.extend(_subtitle_owner(f, v, placed.get(v.episode, ())) for f, v in subtitles)
    verdicts.sort(key=lambda v: v.file_ref)
    problem: Optional[AttemptProblem] = None
    if any(v.kind is FileKind.VIDEO and v.conflict for v in verdicts):
        problem = AttemptProblem.AMBIGUOUS_EPISODE
    elif any(f.kind is FileKind.UNKNOWN for f in files):
        problem = AttemptProblem.NO_EXTENSION
    elif not any(f.kind is FileKind.VIDEO for f in files):
        problem = AttemptProblem.NO_MEDIA
    return Classification(tuple(verdicts), problem)
