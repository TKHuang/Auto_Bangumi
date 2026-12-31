"""Which name each file of a show gets in its Season folder, and in which order
the files take them (qBittorrent). Pure: no session, no downloader.

A name is told from the names the release group gave the files (the
``.torrent``), never from what a file is called now: a file named before for
another title, season or offset reads the same as one never named.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from module.domain.episode_naming import (
    apply_offset,
    official_stem,
    read_episode,
    rename_path,
    slot_key_of,
    with_slot_key,
)
from module.domain.episode_versions import NAMING_METHODS
from module.domain.models.torrent import RenameError
from module.domain.parser.analyser.bangumi_parser import BangumiParser
from module.domain.parser.analyser.torrent_parser import torrent_parser
from module.domain.relocate import slot_name
from module.domain.value_objects import (
    MEDIA_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    EpisodeFile,
    sanitize_path_component,
)

logger = logging.getLogger(__name__)

FileRef = tuple[str, int]
"""A file: the info-hash of its torrent and its index in the ``.torrent``."""

_EDITION = re.compile(r"【([^【】]+)】$")


def one_form(path: str) -> str:
    """A path of qBittorrent's machine with ``/``: on Windows it answers with
    backslashes, and its owner types them."""
    return path.replace("\\", "/")


def is_relative(path: str) -> bool:
    """Whether qBittorrent reads this path from its own default folder."""
    form = one_form(path)
    return not form.startswith("/") and ":" not in form.split("/")[0]


def disk_folder(path: str) -> str:
    """The folder ``path`` names on qBittorrent's machine, in one form: spaces
    around the whole path are cut off, as qBittorrent does, and there is no
    ``.``, ``..``, empty part or slash at the end. Spaces around a folder in it
    are part of its name, unlike in PikPak (``folder_key``): ``Show`` and
    `` Show`` are two."""
    form = posixpath.normpath(one_form(path).strip())
    return f"/{form.lstrip('/')}" if form.startswith("/") else form


def same_folder(one: str, other: str) -> bool:
    """Whether two folders are one. qBittorrent reports them from the root;
    one the settings give relative to its default folder is made whole first
    (``whole_folders`` of the downloader)."""
    return disk_folder(one) == disk_folder(other)


def folder_holds(folder: str, path: str) -> bool:
    """Whether ``path`` is ``folder`` or below it, both from the root."""
    outer, inner = disk_folder(folder), disk_folder(path)
    return inner == outer or inner.startswith(f"{outer.rstrip('/')}/")


def is_video(path: str) -> bool:
    return path.lower().endswith(MEDIA_EXTENSIONS)


def is_subtitle(path: str) -> bool:
    return path.lower().endswith(SUBTITLE_EXTENSIONS)


@dataclass(frozen=True)
class NamingRule:
    """What a card says of its files' names."""

    title: str
    season: int
    offset: int
    method: str


@dataclass(frozen=True)
class TorrentNames:
    """The names one torrent's files get."""

    names: Mapping[int, str] = field(default_factory=dict)
    """By index, for each file that gets one; the others keep theirs."""
    videos: tuple[int, ...] = ()
    """The videos among its files."""
    episode: Optional[EpisodeFile] = None
    """What its only video is; None for a pack."""
    error: Optional[RenameError] = None
    """Why some of its files get no name."""
    clash: Optional[str] = None
    """A name several of its own videos would get, with nothing to tell them
    apart: then none of them gets a name."""

    @property
    def count(self) -> int:
        """How many videos have their name once the plan is done."""
        return sum(index in self.names for index in self.videos) or len(self.videos)


def _read(path: str, rule: NamingRule, *, name: Optional[str] = None, subtitle: bool = False) -> Any:
    """The ``EpisodeFile`` or ``SubtitleFile`` a path reads as; None for none."""
    try:
        return apply_offset(torrent_parser(torrent_path=path, torrent_name=name, season=rule.season,
                                           file_type="subtitle" if subtitle else "media"), rule.offset)
    except ValueError as e:
        logger.warning("[Naming] Cannot parse %r: %s", path, e)
        return None


def _edition(path: str) -> Optional[str]:
    """The ``【edition】`` the release group put at the end of a file name."""
    found = _EDITION.search(posixpath.splitext(posixpath.basename(path))[0])
    label = sanitize_path_component(found.group(1)) if found else "_"
    return None if label == "_" else label


def name_files(files: Mapping[int, str], torrent_name: Optional[str], rule: NamingRule,
               known: Optional[str] = None, title: Optional[str] = None) -> TorrentNames:
    """The names of a torrent whose ``.torrent`` lists ``files`` (index ->
    path). An only video whose own name tells no episode is read by the name
    of the torrent's folder, then by ``torrent_name``, its name in the feed.
    ``known``: the slot key of the episode its only video is already known to
    be, whatever its names read as; ``title``: the one that episode's name
    has already, for ``pn``. The videos in folders below that one are
    menus and extras of it (``_extras``) and keep their names, with all that is
    beside them."""
    videos = tuple(i for i in sorted(files) if is_video(files[i]))
    extras: set[str] = set()
    if known and len(videos) > 1 and (below := _extras(files, videos, rule, known)):
        extras = {posixpath.dirname(files[i]) for i in below}
        videos = tuple(i for i in videos if i not in below)
    error = None if videos else RenameError.NO_MEDIA
    if rule.method not in NAMING_METHODS:
        return TorrentNames(videos=videos, error=error)
    names: dict[int, str] = {}
    episode = None
    known, title = (known, title) if len(videos) == 1 else (None, None)
    # An episode that is known has the offset in it already.
    reading = replace(rule, offset=0) if known else rule
    root = next(iter(files.values())).split("/")[0] if files else None
    if len(videos) == 1:
        episode = read_episode(files[videos[0]], (None, root, torrent_name), rule.season, reading.offset)
        if episode is None:
            return TorrentNames(videos=videos, error=RenameError.UNPARSED)
        if known:
            episode = with_slot_key(episode, known)
        if title:
            episode = episode.model_copy(update={"title": title})
        names[videos[0]] = rename_path(episode, rule.title, rule.method)
    elif videos:
        pack, clash = _name_pack({i: files[i] for i in videos}, root, rule)
        if clash is not None:
            return TorrentNames(videos=videos, clash=clash)
        if not pack:
            return TorrentNames(videos=videos, error=RenameError.UNPARSED)
        names |= pack
    for index in sorted(files):
        if not is_subtitle(files[index]) or posixpath.dirname(files[index]) in extras:
            continue
        read = _read(files[index], reading, subtitle=True)
        if read is not None and known:
            read = with_slot_key(read, known)
        if read is not None and title:
            read = read.model_copy(update={"title": title})
        if read is None:
            error = error or RenameError.SUBTITLE
        else:
            names[index] = rename_path(read, rule.title, f"subtitle_{rule.method}")
    return TorrentNames(names, videos, episode, error)


def _extras(files: Mapping[int, str], videos: Collection[int], rule: NamingRule, known: str) -> set[int]:
    """The videos of a release of the one episode ``known`` that lie in
    folders below its video. None when several lie side by side at the top, or
    when one below reads as that episode: then nothing tells which it is."""
    depth = min(files[i].count("/") for i in videos)
    below = {i for i in videos if files[i].count("/") > depth}
    if len(videos) - len(below) != 1:
        return set()
    reads = (read_episode(posixpath.basename(files[i]), (None,), rule.season, rule.offset) for i in below)
    return set() if any(read is not None and slot_key_of(read) == known for read in reads) else below


def name_unseen(torrent_name: str, rule: NamingRule) -> Optional[str]:
    """The name (no extension) the only video of a torrent gets, read from
    the torrent's name alone: its files cannot be listed any more. None for a
    release of several episodes."""
    if BangumiParser().parse(torrent_name).episode_end is not None:
        return None
    episode = read_episode(f"{torrent_name}.mkv", (None, torrent_name), rule.season, rule.offset)
    return official_stem(episode, rule.title, rule.method) if episode is not None else None


def title_in(name: str, place: tuple[int, str]) -> Optional[str]:
    """The title in the official name of the episode at ``place``, its
    ``(season, slot key)``; None when the name is not of that place."""
    ending = slot_name("x", *place)[1:]
    return name[:len(name) - len(ending)] if name.endswith(ending) else None


def name_after_edit(name: str, old: tuple[int, str], title: str, new: tuple[int, str], method: str) -> str:
    """The official name of an episode once its show is called ``title`` and
    its ``(season, slot key)`` went from ``old`` to ``new``. ``pn`` keeps the
    title the release group gave."""
    if method != "pn":
        return slot_name(title, *new)
    given = title_in(name, old)
    return name if given is None else given + slot_name("x", *new)[1:]


def _name_pack(videos: Mapping[int, str], root: Optional[str], rule: NamingRule
               ) -> tuple[dict[int, str], Optional[str]]:
    """The names of a pack's videos, or the name two of them cannot share. A
    video that reads as no episode keeps its name. Several cuts of one episode
    keep the label their group gave each."""
    names: dict[int, str] = {}
    for index, path in videos.items():
        read = _read(path, rule)
        if read is not None:
            names[index] = rename_path(read, rule.title, rule.method)
    for name in [n for n, count in _counted(names).items() if count > 1]:
        for index in [i for i, n in names.items() if n == name]:
            label = _edition(videos[index])
            read = _read(videos[index], rule, name=root) if label else None
            if read is None:
                return {}, name
            stem, extension = posixpath.splitext(rename_path(read, rule.title, rule.method))
            names[index] = f"{stem} - {label}{extension}"
    shared = next((n for n, count in _counted(names).items() if count > 1), None)
    return ({}, shared) if shared else (names, None)


def _counted(names: Mapping[int, str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in names.values():
        counts[name] = counts.get(name, 0) + 1
    return counts


@dataclass(frozen=True)
class Rename:
    file: FileRef
    old: str
    new: str


@dataclass(frozen=True)
class NamePlan:
    renames: tuple[Rename, ...]
    """In the order to do them: each name is free when it is taken, as long as
    the renames before it were done."""
    conflicts: Mapping[FileRef, str]
    """The files that cannot have their name, held by one that does not move."""
    waits: frozenset[FileRef]
    """The files whose name is held by one that is renamed or lands later."""


def own_name(file: FileRef) -> str:
    """The name a file has in between, when files trade names in a circle."""
    return f"{file[0]}-{file[1]}.renaming"


def plan_names(current: Mapping[FileRef, str], wanted: Mapping[FileRef, str], *, videos: Collection[FileRef],
               kept: Collection[str] = (), later: Collection[str] = ()) -> NamePlan:
    """How the files of one folder get the names ``wanted``, from the names
    they have now (``current``, of the same files). ``kept`` are the names of
    files that stay as they are, ``later`` those of files that are renamed or
    land there another time. Of two files that want one name the first gets it.
    A subtitle follows the ``videos`` of its torrent: while one of them cannot
    be named, it keeps its name."""
    moving = {file: name for file, name in wanted.items() if current[file] != name}
    conflicts: dict[FileRef, str] = {}
    waits: set[FileRef] = set()
    held = set(kept) | {current[file] for file in wanted if file not in moving}
    busy = set(later)
    first: dict[str, FileRef] = {}
    for file, name in moving.items():
        first.setdefault(name, file)

    def stays(file: FileRef, names: set[str]) -> None:
        del moving[file]
        names.add(current[file])

    settled = False
    while not settled:
        settled = True
        for file, name in list(moving.items()):
            own_videos = {v for v in videos if v[0] == file[0]} if file not in videos else set()
            if name in held or first[name] != file:
                conflicts[file] = name
                stays(file, held)
            elif own_videos & conflicts.keys():
                stays(file, held)
            elif name in busy or own_videos & waits:
                waits.add(file)
                stays(file, busy)
            else:
                continue
            settled = False

    renames: list[Rename] = []
    now = {current[file]: file for file in moving}
    while moving:
        ready = [file for file, name in moving.items() if name not in now]
        if not ready:
            file = next(iter(moving))
            old = next(name for name, holder in now.items() if holder == file)
            renames.append(Rename(file, old, own_name(file)))
            del now[old]
            now[own_name(file)] = file
            continue
        for file in ready:
            old = next(name for name, holder in now.items() if holder == file)
            renames.append(Rename(file, old, moving.pop(file)))
            del now[old]
    return NamePlan(tuple(renames), conflicts, frozenset(waits))
