"""Parsers for the Mikan pages the WebUI's Mikan page shows (design §3 C, v3).

Each parser reads one page kind, as Mikan rendered it on 2026-12-01
(fixtures under ``tests/fixtures/mikan/``):

- ``/`` and ``/Home/BangumiCoverFlowByDayOfWeek``: the season list and the
  nine day groups of bangumi cards (``parse_catalog``).
- ``/Home/Search``: bangumi cards (``parse_search_cards``).
- ``/Home/ExpandBangumi``: the subgroups of one bangumi with their latest
  releases and what the account subscribed (``parse_expand_bangumi``).
- ``/Home/Bangumi/{id}``: the bangumi's details and every subgroup's
  release table (``parse_bangumi_page``); ``/Home/ExpandEpisodeTable`` is the
  same table for one subgroup (``parse_episode_table``).

Mikan marks a subscription with the ``active`` class on the subscribe
control (and ``js-subscribed`` on a subgroup row), the same classes its own
JavaScript toggles after a subscribe call.
"""
from __future__ import annotations

import html as html_module
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Optional
from urllib.parse import urlsplit

SEASONS = ("春", "夏", "秋", "冬")
DAY_LABELS = {
    0: "星期日", 1: "星期一", 2: "星期二", 3: "星期三", 4: "星期四",
    5: "星期五", 6: "星期六", 7: "剧场版", 8: "OVA",
}


@dataclass(frozen=True)
class SeasonOption:
    year: int
    season: str
    label: str


@dataclass(frozen=True)
class CatalogCard:
    bangumi_id: int
    title: str
    poster_path: Optional[str]
    update_date: Optional[str] = None
    mikan_subscribed: bool = False


@dataclass(frozen=True)
class DayGroup:
    day_of_week: int
    label: str
    cards: list[CatalogCard]


@dataclass(frozen=True)
class CatalogPage:
    year: Optional[int]
    season: Optional[str]
    seasons: list[SeasonOption]
    groups: list[DayGroup]


@dataclass(frozen=True)
class Episode:
    title: str
    size: Optional[str]
    published_at: Optional[str]
    magnet: Optional[str]
    torrent_path: Optional[str]
    episode_path: Optional[str]
    info_hash: Optional[str]


@dataclass
class SubgroupInfo:
    subgroup_id: int
    name: str
    mikan_subscribed: bool = False
    language: Optional[int] = None
    rss_path: Optional[str] = None
    updated_at: Optional[str] = None
    episodes: list[Episode] = field(default_factory=list)
    episodes_truncated: bool = False


@dataclass
class BangumiPage:
    title: Optional[str] = None
    poster_path: Optional[str] = None
    air_day: Optional[str] = None
    start_date: Optional[str] = None
    official_url: Optional[str] = None
    bgm_url: Optional[str] = None
    rss_path: Optional[str] = None
    subgroups: list[SubgroupInfo] = field(default_factory=list)


@dataclass
class ExpandBangumi:
    jp_title: Optional[str] = None
    title: Optional[str] = None
    poster_path: Optional[str] = None
    subgroups: list[SubgroupInfo] = field(default_factory=list)


def _text(fragment: Optional[str]) -> str:
    if not fragment:
        return ""
    return html_module.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def _attr(raw: Optional[str]) -> str:
    return html_module.unescape(raw or "").strip()


def web_url(raw: Optional[str]) -> Optional[str]:
    """An absolute http(s) link, else None: a page may not hand the WebUI a
    ``javascript:``, ``data:`` or any other link."""
    url = _attr(raw)
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    return url


_BGM_HOSTS = {"bgm.tv", "bangumi.tv", "chii.in"}


def bgm_url(raw: Optional[str]) -> Optional[str]:
    """A link to Bangumi 番组计划 (bgm.tv, bangumi.tv, chii.in), else None."""
    url = web_url(raw)
    host = (urlsplit(url).hostname or "").lower() if url else ""
    return url if host.removeprefix("www.") in _BGM_HOSTS else None


def site_path(raw: Optional[str]) -> Optional[str]:
    """A path on the Mikan site (``/...``, not ``//host``), else None."""
    path = _attr(raw)
    return path if path.startswith("/") and not path.startswith("//") and "\\" not in path else None


def poster_path_of(raw: Optional[str]) -> Optional[str]:
    """The site path of a poster, without Mikan's resize query string."""
    if not raw:
        return None
    path = _attr(raw).split("?", 1)[0]
    return path or None


def _classes(tag_open: str) -> set[str]:
    m = re.search(r'class="([^"]*)"', tag_open)
    return set(m.group(1).split()) if m else set()


# ------------------------------------------------------------------ catalog

_CURRENT_SEASON_RE = re.compile(
    r'class="sk-col date-text">\s*(\d{4})\s*([春夏秋冬])', re.UNICODE
)
_SEASON_ITEM_RE = re.compile(
    r'data-year="(\d{4})"\s+data-season="([^"]+)">([^<]*)<'
)
_GROUP_RE = re.compile(r'<div class="sk-bangumi" data-dayofweek="(\d+)">')
_GROUP_LABEL_RE = re.compile(r'<div id="data-row-\d+" class="row">([\s\S]*?)</div>')
_CARD_SPLIT_RE = re.compile(r"<li>")
_CARD_ID_RE = re.compile(r'data-bangumiid="(\d+)"')
_CARD_POSTER_RE = re.compile(r'data-src="([^"]*)"')
_CARD_DATE_RE = re.compile(r'class="date-text">([^<]*)<')
_CARD_TITLE_RE = re.compile(r'class="an-text"[^>]*title="([^"]*)"')
_SUBSCRIBE_TAG_RE = re.compile(r'<[^>]*\bjs-subscribe_bangumi\b[^>]*>')


def _parse_card(chunk: str) -> Optional[CatalogCard]:
    id_match = _CARD_ID_RE.search(chunk)
    title_match = _CARD_TITLE_RE.search(chunk)
    if not id_match or not title_match:
        return None
    poster = _CARD_POSTER_RE.search(chunk)
    date = _CARD_DATE_RE.search(chunk)
    subscribe = _SUBSCRIBE_TAG_RE.search(chunk)
    update_date = None
    if date:
        update_date = _attr(date.group(1)).replace("更新", "").strip() or None
    return CatalogCard(
        bangumi_id=int(id_match.group(1)),
        title=_attr(title_match.group(1)),
        poster_path=poster_path_of(poster.group(1) if poster else None),
        update_date=update_date,
        mikan_subscribed=bool(subscribe and "active" in _classes(subscribe.group(0))),
    )


def parse_day_groups(html: str) -> list[DayGroup]:
    html = html or ""
    starts = list(_GROUP_RE.finditer(html))
    groups = []
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(html)
        segment = html[m.end():end]
        day = int(m.group(1))
        label_match = _GROUP_LABEL_RE.search(segment)
        label = _text(label_match.group(1)) if label_match else ""
        cards = [
            card
            for chunk in _CARD_SPLIT_RE.split(segment)[1:]
            if (card := _parse_card(chunk)) is not None
        ]
        groups.append(DayGroup(day_of_week=day, label=label or DAY_LABELS.get(day, ""), cards=cards))
    return groups


def parse_catalog(html: str) -> CatalogPage:
    """A season page: ``/`` (with the season list) or a CoverFlow fragment."""
    html = html or ""
    seasons: list[SeasonOption] = []
    seen: set[tuple[int, str]] = set()
    for m in _SEASON_ITEM_RE.finditer(html):
        season = _attr(m.group(2))
        key = (int(m.group(1)), season)
        if season in SEASONS and key not in seen:
            seen.add(key)
            seasons.append(SeasonOption(year=key[0], season=season, label=f"{key[0]} {_attr(m.group(3))}"))
    current = _CURRENT_SEASON_RE.search(html_module.unescape(html[:200000]))
    return CatalogPage(
        year=int(current.group(1)) if current else None,
        season=current.group(2) if current else None,
        seasons=seasons,
        groups=parse_day_groups(html),
    )


_SEARCH_LIST_RE = re.compile(r'<ul class="list-inline an-ul"[\s\S]*?</ul>')
_SEARCH_ITEM_RE = re.compile(
    r'<a href="/Home/Bangumi/(\d+)"[\s\S]*?data-src="([^"]*)"[\s\S]*?class="an-text" title="([^"]*)"'
)


def parse_search_cards(html: str) -> list[CatalogCard]:
    """The bangumi a ``/Home/Search`` page lists, in page order."""
    block = _SEARCH_LIST_RE.search(html or "")
    if not block:
        return []
    return [
        CatalogCard(
            bangumi_id=int(m.group(1)),
            title=_attr(m.group(3)),
            poster_path=poster_path_of(m.group(2)),
        )
        for m in _SEARCH_ITEM_RE.finditer(block.group(0))
    ]


# ----------------------------------------------------------------- episodes

_HASH_RE = re.compile(r"/Home/Episode/([0-9a-fA-F]{40})")
_MAGNET_RE = re.compile(r'data-clipboard-text="(magnet:[^"]+)"')
_TORRENT_RE = re.compile(r'href="(/Download/[^"]+\.torrent)"')
_EPISODE_LINK_RE = re.compile(r'<a[^>]*href="(/Home/Episode/[^"]+)"[^>]*>([\s\S]*?)</a>')
_TD_RE = re.compile(r"<td[^>]*>([\s\S]*?)</td>")
_ROW_RE = re.compile(r"<tr>([\s\S]*?)</tr>")
_SIZE_SUFFIX_RE = re.compile(r"\s*\[(\d+(?:\.\d+)?\s*[KMGT]i?B)\]\s*$", re.IGNORECASE)
_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?\s*[KMGT]i?B$", re.IGNORECASE)
_DATE_RE = re.compile(r"^\d{4}/\d{2}/\d{2}(?: \d{2}:\d{2})?$")


def _episode_common(chunk: str) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    link = _EPISODE_LINK_RE.search(chunk)
    title = _text(link.group(2)) if link else ""
    episode_path = _attr(link.group(1)) if link else None
    hash_match = _HASH_RE.search(chunk)
    magnet = _MAGNET_RE.search(chunk)
    torrent = _TORRENT_RE.search(chunk)
    magnet_link = _attr(magnet.group(1)) if magnet else None
    return (
        title or None,
        site_path(episode_path),
        hash_match.group(1).lower() if hash_match else None,
        magnet_link if magnet_link and magnet_link.startswith("magnet:?") else None,
        site_path(torrent.group(1)) if torrent else None,
    )


def parse_episode_table(html: str) -> list[Episode]:
    """The rows of one ``episode-table`` (title, size, time, magnet, links)."""
    episodes = []
    for row in _ROW_RE.findall(html or ""):
        if "<th" in row:
            continue
        title, episode_path, info_hash, magnet, torrent = _episode_common(row)
        if not title:
            continue
        cells = [_text(c) for c in _TD_RE.findall(row)]
        size = next((c for c in cells if _SIZE_RE.match(c)), None)
        published = next((c for c in cells if _DATE_RE.match(c)), None)
        episodes.append(Episode(
            title=title, size=size, published_at=published, magnet=magnet,
            torrent_path=torrent, episode_path=episode_path, info_hash=info_hash,
        ))
    return episodes


_RES_ITEM_RE = re.compile(r"<li>([\s\S]*?)</li>")
_RES_DATE_RE = re.compile(r'class="sk-col res-date">([^<]*)<')


def _parse_expand_rows(segment: str) -> list[Episode]:
    episodes = []
    for item in _RES_ITEM_RE.findall(segment):
        title, episode_path, info_hash, magnet, torrent = _episode_common(item)
        if not title or not episode_path:
            continue
        size = None
        m = _SIZE_SUFFIX_RE.search(title)
        if m:
            size = m.group(1)
            title = title[: m.start()].rstrip()
        date = _RES_DATE_RE.search(item)
        episodes.append(Episode(
            title=title, size=size, published_at=_attr(date.group(1)) if date else None,
            magnet=magnet, torrent_path=torrent, episode_path=episode_path, info_hash=info_hash,
        ))
    return episodes


def _language(segment: str) -> Optional[int]:
    for tag in re.findall(r"<button[^>]*btn-language[^>]*>", segment):
        if "active" in _classes(tag):
            m = re.search(r'data-language="(\d)"', tag)
            if m:
                return int(m.group(1))
    return None


# ------------------------------------------------------------ ExpandBangumi

_EXPAND_SUBGROUP_RE = re.compile(
    r'<li class="([^"]*\bjs-expand_bangumi-subgroup\b[^"]*)" data-bangumisubgroupindex="(\d+)">'
)
_TAG_RES_NAME_RE = re.compile(r'class="sk-col tag-res-name" title="([^"]*)"')
_SUBGROUP_ID_RE = re.compile(r'data-subtitlegroupid="(\d+)"')
_TITLE_LINK_RE = re.compile(r'<a class="sk-col res-ul-title-text[^"]*"[^>]*title="([^"]*)"')
_RIGHT_FRAME_RE = re.compile(r'<div class="res-right-frame">([\s\S]*)', re.IGNORECASE)
_IMG_SRC_RE = re.compile(r'<img src="([^"]+)"')


def parse_expand_bangumi(html: str) -> ExpandBangumi:
    html = html or ""
    result = ExpandBangumi()
    right = _RIGHT_FRAME_RE.search(html)
    left_part = html[: right.start()] if right else html
    title_links = _TITLE_LINK_RE.findall(left_part)
    if title_links:
        result.jp_title = _attr(title_links[0]) or None
    if right:
        title = _TITLE_LINK_RE.search(right.group(1))
        if title:
            result.title = _attr(title.group(1)) or None
        img = _IMG_SRC_RE.search(right.group(1))
        result.poster_path = poster_path_of(img.group(1) if img else None)

    starts = list(_EXPAND_SUBGROUP_RE.finditer(html))
    for i, m in enumerate(starts):
        end_li = html.find("</li>", m.end())
        segment = html[m.end(): end_li if end_li != -1 else None]
        sid = _SUBGROUP_ID_RE.search(segment)
        name = _TAG_RES_NAME_RE.search(segment)
        if not sid or not name:
            continue
        subscribe = _SUBSCRIBE_TAG_RE.search(segment)
        subscribed = "js-subscribed" in m.group(1).split() or bool(
            subscribe and "active" in _classes(subscribe.group(0))
        )
        index = m.group(2)
        mid = re.search(
            rf'<div class="res-mid-frame js-expand_bangumi-subgroup-{index}-episodes"[\s\S]*?(?=<div class="res-mid-frame|<div class="res-right-frame"|$)',
            html,
        )
        episodes = _parse_expand_rows(mid.group(0)) if mid else []
        result.subgroups.append(SubgroupInfo(
            subgroup_id=int(sid.group(1)),
            name=_attr(name.group(1)),
            mikan_subscribed=subscribed,
            language=_language(segment) if subscribed else None,
            updated_at=episodes[0].published_at if episodes else None,
            episodes=episodes,
            episodes_truncated=bool(mid and "see-more" in mid.group(0)),
        ))
    return result


# -------------------------------------------------------------- Bangumi page

_PAGE_TITLE_RE = re.compile(r'<p class="bangumi-title">([\s\S]*?)<a[^>]*class="mikan-rss"')
_PAGE_POSTER_RE = re.compile(
    r'class="bangumi-poster"[^>]*background-image:\s*url\([\'"]?([^\'")]+)'
)
_PAGE_RSS_RE = re.compile(r'<p class="bangumi-title">[\s\S]*?href="(/RSS/Bangumi\?[^"]+)"')
_INFO_RE = re.compile(r'<p class="bangumi-info">([\s\S]*?)</p>')
_HREF_RE = re.compile(r'href="([^"]+)"')
_SUBGROUP_TEXT_RE = re.compile(r'<div class="subgroup-text" id="(\d+)">')
_PAGE_CONTROL_RE = re.compile(r"<(?:a|button)[^>]*\bjs-subscribe_bangumi_page\b[^>]*>")
_CONTROL_SHOW_RE = re.compile(r'data-bangumiid="(\d+)"')
_CONTROL_SUBGROUP_RE = re.compile(r'data-subtitlegroupid="(\d*)"')


def _info_value(raw: str) -> tuple[str, str, Optional[str]]:
    text = _text(raw)
    key, _, value = text.partition("：")
    href = _HREF_RE.search(raw)
    return key.strip(), value.strip(), _attr(href.group(1)) if href else None


class Subscription(StrEnum):
    """What Mikan has of a subgroup or of a whole show."""

    SUBSCRIBED = "subscribed"
    UNSUBSCRIBED = "unsubscribed"
    PARTLY = "partly"
    """Not the whole show, but a subgroup of it."""


def subscription_on_page(html: str, bangumi_id: int, subgroup_id: Optional[int]) -> Optional[Subscription]:
    """What a ``/Home/Bangumi/{id}`` page rendered logged in shows of the
    subgroup (None: the whole show, the button without a subgroup). None: the
    page does not say, it has no control for it."""
    controls: dict[str, bool] = {}
    for tag in _PAGE_CONTROL_RE.findall(html or ""):
        show, subgroup = _CONTROL_SHOW_RE.search(tag), _CONTROL_SUBGROUP_RE.search(tag)
        if show and subgroup and int(show.group(1)) == bangumi_id:
            controls[subgroup.group(1)] = "active" in _classes(tag)
    if str(subgroup_id or "") not in controls:
        return None
    marked = {sub.subgroup_id for sub in parse_bangumi_page(html).subgroups if sub.mikan_subscribed}
    if subgroup_id is not None:
        subscribed = controls[str(subgroup_id)] or subgroup_id in marked
        return Subscription.SUBSCRIBED if subscribed else Subscription.UNSUBSCRIBED
    if controls[""]:
        return Subscription.SUBSCRIBED
    return Subscription.PARTLY if marked or any(controls.values()) else Subscription.UNSUBSCRIBED


def parse_bangumi_page(html: str) -> BangumiPage:
    html = html or ""
    page = BangumiPage()
    title = _PAGE_TITLE_RE.search(html)
    if title:
        page.title = _text(title.group(1)) or None
    poster = _PAGE_POSTER_RE.search(html)
    page.poster_path = poster_path_of(poster.group(1) if poster else None)
    rss = _PAGE_RSS_RE.search(html)
    page.rss_path = _attr(rss.group(1)) if rss else None
    for raw in _INFO_RE.findall(html):
        key, value, href = _info_value(raw)
        if key.startswith("放送日期") and page.air_day is None:
            page.air_day = value or None
        elif key.startswith("放送开始") and page.start_date is None:
            page.start_date = value or None
        elif key.startswith("官方网站") and page.official_url is None:
            page.official_url = web_url(href)
        elif key.startswith("Bangumi") and page.bgm_url is None:
            page.bgm_url = bgm_url(href)

    starts = list(_SUBGROUP_TEXT_RE.finditer(html))
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(html)
        segment = html[m.end():end]
        header_end = segment.find('<div class="episode-table">')
        header = segment[:header_end] if header_end != -1 else segment
        name = re.search(r"<a[^>]*>([\s\S]*?)</a>", header)
        rss_link = re.search(r'href="(/RSS/Bangumi\?[^"]+)"', header)
        subscribe = re.search(r"<a[^>]*\bjs-subscribe_bangumi_page\b[^>]*>", header)
        badge = re.search(r'<span class="subscribed"([^>]*)>', header)
        subscribed = bool(subscribe and "active" in _classes(subscribe.group(0))) or bool(
            badge and "display:none" not in badge.group(1).replace(" ", "")
        )
        table_end = segment.find("</table>")
        table = segment[header_end:table_end] if header_end != -1 and table_end != -1 else ""
        episodes = parse_episode_table(table)
        page.subgroups.append(SubgroupInfo(
            subgroup_id=int(m.group(1)),
            name=_text(name.group(1)) if name else "",
            mikan_subscribed=subscribed,
            language=_language(header) if subscribed else None,
            rss_path=_attr(rss_link.group(1)) if rss_link else None,
            updated_at=episodes[0].published_at if episodes else None,
            episodes=episodes,
            episodes_truncated="js-expand-episode" in segment,
        ))
    return page
