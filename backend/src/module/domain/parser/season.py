"""The season a show title names."""

from module.domain.parser.analyser.bangumi_parser import BangumiParser


def season_from_title(title: str | None) -> int | None:
    """The season an explicit marker in ``title`` names (``第二季``, ``S2``,
    ``2nd Season``), or None without one.

    A Mikan show page is one season, so its title is the first source of a
    new series' season; the torrent name is the fallback. ``第3部分`` is a
    part, not a season, and gives None. Season 1 also gives None, so the
    caller's fallback decides.
    """
    if not title:
        return None
    try:
        parsed = BangumiParser().parse(title)
    except Exception:
        return None
    return parsed.season if parsed.season != 1 else None
