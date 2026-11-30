"""Episode identity of a download file name."""

from __future__ import annotations

import os
import re

from module.domain.parser.title_parser import TitleParser


def episode_key_for_name(name: str) -> tuple[int, float | int] | None:
    """The (season, episode) a file or task name refers to, or None if it names none.

    A version mark after the episode (``S01E06v2``, left by renames before
    official names dropped it) names the same episode as ``S01E06``.
    """
    if not name:
        return None

    explicit_season_episode = re.search(
        r"\bS(\d+)E(\d+(?:\.\d+)?)(?:v\d+)?\b", name, re.IGNORECASE
    )
    if explicit_season_episode:
        episode_value = float(explicit_season_episode.group(2))
        episode: float | int = (
            int(episode_value) if episode_value.is_integer() else episode_value
        )
        return int(explicit_season_episode.group(1)), episode

    explicit_episode = re.search(
        r"\bEP(?:ISODE)?[\s._-]*(\d+(?:\.\d+)?)\b",
        name,
        re.IGNORECASE,
    )
    if explicit_episode:
        episode_value = float(explicit_episode.group(1))
        episode = (
            int(episode_value) if episode_value.is_integer() else episode_value
        )
        return 1, episode

    parsed = TitleParser.torrent_parser(name, torrent_name=name)
    if parsed and not parsed.is_movie and parsed.episode is not None:
        season = parsed.season or 1
        return int(season), parsed.episode

    # Fansub filenames can use a bare trailing episode number followed by
    # an edition label, e.g. ``Title 05【TV Ver.】.mp4``. Keep this fallback
    # deliberately narrow so resolution/year markers are not mistaken for
    # episodes while recovering files moved to a season root.
    basename = name.rsplit("/", 1)[-1]
    stem, _ = os.path.splitext(basename)
    bare_episode = re.search(
        r"\s(\d+(?:\.\d+)?)\s*(?:【[^】]+】|\[[^\]]+\])?\s*$",
        stem,
    )
    if not bare_episode:
        return None
    episode_value = float(bare_episode.group(1))
    episode: float | int = (
        int(episode_value) if episode_value.is_integer() else episode_value
    )
    return 1, episode
