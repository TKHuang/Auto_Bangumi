"""Which episode a file names and the name it gets in the library.

The renamer, the version swap, the startup backfill and the version center
all read an episode this one way, so a slot key and an official name come
out the same wherever they are computed.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Callable, Sequence
from typing import Optional, TypeVar

from module.domain.episode_versions import MOVIE_KEY, episode_slot_key
from module.domain.parser.analyser.torrent_parser import torrent_parser
from module.domain.value_objects import (
    EpisodeFile,
    EpisodeType,
    SubtitleFile,
    sanitize_path_component,
)

logger = logging.getLogger(__name__)

_Parsed = TypeVar("_Parsed", EpisodeFile, SubtitleFile)
_SLOT_KEY_RE = re.compile(r"(OVA|OAD|SP|E)(\d+(?:\.\d+)?)")


def apply_offset(ep: _Parsed, offset: int) -> Optional[_Parsed]:
    """Shift the parsed episode number by ``bangumi.offset``.

    Returns the same instance with episode mutated, or ``None`` when the
    offset would push the episode to a non-positive value (which would
    produce ``SxxE-1`` style filenames that no library scraper handles).

    Movies / specials (``is_movie=True`` or ``episode is None``) are
    passed through untouched because offsets only apply to numbered
    episodes.
    """
    if not offset:
        return ep
    if ep.is_movie or ep.episode is None:
        return ep
    new_ep = ep.episode + offset
    if new_ep <= 0:
        logger.warning(
            "[Naming] Skipping rename — offset %+d would produce "
            "non-positive episode %s for '%s'",
            offset, new_ep, ep.media_path,
        )
        return None
    ep.episode = new_ep
    return ep


def read_episode(
    media_path: str,
    torrent_names: Sequence[Optional[str]],
    season: int,
    offset: int,
    parse: Callable[..., Optional[EpisodeFile]] = torrent_parser,
) -> Optional[EpisodeFile]:
    """The episode ``media_path`` names, read with the first torrent name and,
    when that reads no episode, with the next; then shifted by ``offset``.
    A first name of None reads the file name alone. None when no name parses
    or the offset leaves no episode."""
    first, *rest = torrent_names or (None,)
    ep = None
    for name in [first, *(name for name in rest if name)]:
        try:
            found = parse(torrent_path=media_path, torrent_name=name, season=season)
        except ValueError as e:
            logger.warning(f"[Naming] Cannot parse {media_path!r}: {e}")
            continue
        if found is not None and (ep is None or (found.episode is not None and ep.episode is None)):
            ep = found
        if ep is not None and (ep.is_movie or ep.episode is not None):
            break
    if ep is None:
        return None
    return apply_offset(ep, offset)


def slot_key_of(ep: EpisodeFile) -> str:
    return episode_slot_key(ep.episode, ep.episode_type, ep.is_movie)


def is_slot_key(key: str) -> bool:
    return key == MOVIE_KEY or split_slot_key(key) is not None


def split_slot_key(key: str) -> Optional[tuple[str, float | int]]:
    """``("E", 6)`` for ``E06``, ``("SP", 1.5)`` for ``SP01.5``; None for ``MOVIE`` or no key."""
    match = _SLOT_KEY_RE.fullmatch(key)
    if match is None:
        return None
    value = float(match.group(2))
    return match.group(1), int(value) if value.is_integer() else value


def with_slot_key(ep: EpisodeFile, key: str) -> EpisodeFile:
    """``ep`` naming the episode ``key`` names (``E07``, ``SP01``, ``MOVIE``)."""
    if key == MOVIE_KEY:
        return ep.model_copy(update={"is_movie": True, "episode": None, "episode_type": None})
    prefix, number = split_slot_key(key)
    return ep.model_copy(update={
        "is_movie": False,
        "episode": number,
        "episode_type": None if prefix == "E" else EpisodeType(prefix),
    })


def official_stem(ep: EpisodeFile, title: str, method: str) -> str:
    """The official name of ``ep`` without its extension (``Title S01E06``)."""
    return posixpath.splitext(posixpath.basename(rename_path(ep, title, method)))[0]


def rename_path(
    file_info: EpisodeFile | SubtitleFile,
    bangumi_name: str,
    method: str,
) -> str:
    is_subtitle = isinstance(file_info, SubtitleFile)
    bangumi_name = bangumi_name.strip()
    parsed_title = (file_info.title or "").strip()

    def safe_name(name: str) -> str:
        return sanitize_path_component(name)

    if file_info.is_movie or file_info.episode is None:
        if method == "none" or method == "subtitle_none":
            return file_info.media_path
        elif method == "pn" or method == "subtitle_pn":
            base_name = safe_name(parsed_title)
            if is_subtitle:
                return f"{base_name}.{file_info.language}{file_info.suffix}"
            return f"{base_name}{file_info.suffix}"
        elif method == "advance" or method == "subtitle_advance":
            base_name = safe_name(bangumi_name)
            if is_subtitle:
                return f"{base_name}.{file_info.language}{file_info.suffix}"
            return f"{base_name}{file_info.suffix}"
        elif method == "normal" or method == "subtitle_normal":
            logger.warning("[Naming] Normal rename method is deprecated.")
            return file_info.media_path
        else:
            logger.error(f"[Naming] Unknown rename method: {method}")
            return file_info.media_path

    season = f"0{file_info.season}" if file_info.season < 10 else file_info.season
    ep_value = file_info.episode
    if ep_value == int(ep_value):
        ep_value = int(ep_value)
    episode = f"0{ep_value}" if ep_value < 10 else ep_value

    if file_info.episode_type is not None:
        ep_type = file_info.episode_type.value
        if method == "none" or method == "subtitle_none":
            return file_info.media_path
        elif method == "pn" or method == "subtitle_pn":
            base_name = safe_name(f"{parsed_title} {ep_type} {episode}")
            if is_subtitle:
                return f"{base_name}.{file_info.language}{file_info.suffix}"
            return f"{base_name}{file_info.suffix}"
        elif method == "advance" or method == "subtitle_advance":
            base_name = safe_name(f"{bangumi_name} {ep_type} {episode}")
            if is_subtitle:
                return f"{base_name}.{file_info.language}{file_info.suffix}"
            return f"{base_name}{file_info.suffix}"
        elif method == "normal" or method == "subtitle_normal":
            logger.warning("[Naming] Normal rename method is deprecated.")
            return file_info.media_path
        else:
            logger.error(f"[Naming] Unknown rename method: {method}")
            return file_info.media_path

    if method == "none" or method == "subtitle_none":
        return file_info.media_path
    elif method == "pn" or method == "subtitle_pn":
        base_name = safe_name(f"{parsed_title} S{season}E{episode}")
        if is_subtitle:
            return f"{base_name}.{file_info.language}{file_info.suffix}"
        return f"{base_name}{file_info.suffix}"
    elif method == "advance" or method == "subtitle_advance":
        base_name = safe_name(f"{bangumi_name} S{season}E{episode}")
        if is_subtitle:
            return f"{base_name}.{file_info.language}{file_info.suffix}"
        return f"{base_name}{file_info.suffix}"
    elif method == "normal" or method == "subtitle_normal":
        logger.warning("[Naming] Normal rename method is deprecated.")
        return file_info.media_path
    else:
        logger.error(f"[Naming] Unknown rename method: {method}")
        return file_info.media_path
