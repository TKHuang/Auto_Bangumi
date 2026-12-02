"""The Mikan page: season catalog, search and one bangumi's three-column
details, each joined with what AutoBangumi tracks (design §3 C, v3).

Parsed Mikan pages are cached in memory for a few minutes, keyed on the
account client's ``generation``, which a login, a logout, a cookie refresh,
a subscribe or an unsubscribe bumps. The local
status is never cached: each answer reads it again with a fixed number of
queries (``BangumiRepository.mikan_rules``, ``count_by_rss_ids``,
``TorrentRepository.visible_counts_of``), however many cards it holds.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import asdict
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

from sqlalchemy.ext.asyncio import AsyncSession

from module.mikan.account_client import MikanAccountClient, MikanAccountError
from module.mikan.catalog_parser import (
    SEASONS,
    BangumiPage,
    CatalogCard,
    CatalogPage,
    Episode,
    ExpandBangumi,
    SubgroupInfo,
    parse_bangumi_page,
    parse_catalog,
    parse_episode_table,
    parse_expand_bangumi,
    parse_search_cards,
)
from module.repositories.bangumi import BangumiRepository, MikanRuleRow
from module.repositories.torrent import TorrentRepository
from module.services.mikan_errors import ServiceError, remote_error
from module.services.shown import shown_now
from module.services.subscription import (
    SourceKind,
    classify_feed,
    mikan_unsubscribe_cards,
)

CATALOG_TTL = 600.0
SEARCH_TTL = 300.0
DETAIL_TTL = 300.0
MAX_SEARCH_RESULTS = 60
FULL_EPISODES_TAKE = 200
# Subgroups whose full episode table one detail reads (a show rarely has
# more; the rest keep the rows the page shows and "see more").
MAX_FULL_TABLES = 12
MAX_CACHED_PAGES = 256

_SEASON_ALIASES = {
    "spring": "春", "summer": "夏", "autumn": "秋", "fall": "秋", "winter": "冬",
    **{s: s for s in SEASONS},
}


class _TTLCache:
    """Parsed pages for a few minutes, at most ``MAX_CACHED_PAGES`` (the
    soonest to expire go first). One load per key at a time; a key's lock
    goes once nobody holds or waits for it, also when the load failed."""

    def __init__(self) -> None:
        self._items: dict[tuple, tuple[float, Any]] = {}
        self._locks: dict[tuple, asyncio.Lock] = {}
        self._waiting: dict[tuple, int] = {}

    async def get_or_load(self, key: tuple, ttl: float, load: Callable[[], Awaitable[Any]]) -> Any:
        hit = self._items.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        lock = self._locks.setdefault(key, asyncio.Lock())
        self._waiting[key] = self._waiting.get(key, 0) + 1
        try:
            async with lock:
                hit = self._items.get(key)
                if hit and hit[0] > time.monotonic():
                    return hit[1]
                value = await load()
                self._store(key, ttl, value)
                return value
        finally:
            self._waiting[key] -= 1
            if self._waiting[key] == 0:
                del self._waiting[key]
                self._locks.pop(key, None)

    def _store(self, key: tuple, ttl: float, value: Any) -> None:
        now = time.monotonic()
        for stale in [k for k, (expires, _) in self._items.items() if expires <= now]:
            del self._items[stale]
        while len(self._items) >= MAX_CACHED_PAGES:
            del self._items[min(self._items, key=lambda k: self._items[k][0])]
        self._items[key] = (now + ttl, value)

    def clear(self) -> None:
        self._items.clear()


_cache = _TTLCache()


def clear_cache() -> None:
    _cache.clear()


def poster_url(path: Optional[str]) -> Optional[str]:
    return f"/api/v1/mikan/poster?path={quote(path, safe='/')}" if path else None


def normalize_season(season: Optional[str]) -> Optional[str]:
    if season is None:
        return None
    return _SEASON_ALIASES.get(season.strip().lower()) or _SEASON_ALIASES.get(season.strip())


def _rule_json(row: MikanRuleRow, rss_counts: dict[int, int]) -> dict[str, Any]:
    others = max(rss_counts.get(row.rss_id, 0) - 1, 0) if row.rss_id is not None else 0
    kind = classify_feed(row.rss_aggregate, row.rss_url, others)
    return {
        "bangumi_id": row.bangumi_id,
        "subgroup_id": row.mikan_subgroup_id,
        "group_name": row.group_name,
        "active": not row.deleted and not row.pending_review,
        "deleted": bool(row.deleted),
        "pending_review": bool(row.pending_review),
        "unsubscribed": bool(row.unsubscribed),
        "source_type": kind.value,
        "rss_id": row.rss_id,
    }


async def _local_rules(session: AsyncSession, mikan_ids: list[int]) -> tuple[dict[int, list[dict[str, Any]]], list[MikanRuleRow]]:
    repo = BangumiRepository(session)
    rows = await repo.mikan_rules(mikan_ids) if mikan_ids else []
    rss_counts = await repo.count_by_rss_ids({r.rss_id for r in rows if r.rss_id is not None}) if rows else {}
    by_show: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        by_show.setdefault(row.mikan_bangumi_id, []).append(_rule_json(row, rss_counts))
    return by_show, rows


def _card_json(card: CatalogCard, rules: dict[int, list[dict[str, Any]]]) -> dict[str, Any]:
    return {
        "bangumi_id": card.bangumi_id,
        "title": card.title,
        "poster_path": card.poster_path,
        "poster_url": poster_url(card.poster_path),
        "update_date": card.update_date,
        "mikan_subscribed": card.mikan_subscribed,
        "ab_rules": rules.get(card.bangumi_id, []),
    }


def _state_key(account: MikanAccountClient) -> tuple:
    """Pages read logged in mark subscriptions; a new generation means
    the login or a subscription changed since."""
    return (account.snapshot().state == "logged_in", account.generation)


async def _fetch(account: MikanAccountClient, path: str, params: Optional[dict] = None) -> str:
    try:
        return await account.fetch_page(path, params)
    except MikanAccountError as exc:
        raise remote_error(exc) from None


async def catalog(
    session: AsyncSession, account: MikanAccountClient, year: Optional[int], season: Optional[str]
) -> dict[str, Any]:
    if (year is None) != (season is None):
        raise ServiceError(422, "invalid_season", "Give both year and season, or neither.", "年份与季度需同时提供。")
    authed = _state_key(account)
    home = await _cache.get_or_load(("home", authed), CATALOG_TTL, lambda: _home(account))
    if year is None:
        page = home
    else:
        normalized = normalize_season(season)
        if normalized is None or not (1990 <= year <= 2100):
            raise ServiceError(
                422, "invalid_season", "Season must be 春/夏/秋/冬 (or spring/summer/autumn/winter).",
                "季度需为 春/夏/秋/冬。",
            )
        if (year, normalized) == (home.year, home.season):
            page = home
        else:
            page = await _cache.get_or_load(
                ("season", year, normalized, authed), CATALOG_TTL,
                lambda: _coverflow(account, year, normalized),
            )
            page = CatalogPage(year=year, season=normalized, seasons=home.seasons, groups=page.groups)
    mikan_ids = sorted({card.bangumi_id for group in page.groups for card in group.cards})
    rules, _ = await _local_rules(session, mikan_ids)
    return {
        "year": page.year,
        "season": page.season,
        "seasons": [asdict(option) for option in page.seasons],
        "groups": [
            {
                "day_of_week": group.day_of_week,
                "label": group.label,
                "cards": [_card_json(card, rules) for card in group.cards],
            }
            for group in page.groups
        ],
    }


async def _home(account: MikanAccountClient):
    return parse_catalog(await _fetch(account, "/"))


async def _coverflow(account: MikanAccountClient, year: int, season: str):
    return parse_catalog(await _fetch(
        account, "/Home/BangumiCoverFlowByDayOfWeek", {"year": year, "seasonStr": season}
    ))


async def search(session: AsyncSession, account: MikanAccountClient, query: str) -> dict[str, Any]:
    query = (query or "").strip()
    if not query or len(query) > 100:
        raise ServiceError(422, "invalid_query", "Search words must be 1 to 100 characters.", "搜索关键字需为 1 到 100 个字。")
    cards = await _cache.get_or_load(
        ("search", query), SEARCH_TTL,
        lambda: _search(account, query),
    )
    rules, _ = await _local_rules(session, [card.bangumi_id for card in cards])
    return {"query": query, "results": [_card_json(card, rules) for card in cards]}


async def _search(account: MikanAccountClient, query: str) -> list[CatalogCard]:
    return parse_search_cards(await _fetch(account, "/Home/Search", {"searchstr": query}))[:MAX_SEARCH_RESULTS]


def _episode_json(episode: Episode, base: str) -> dict[str, Any]:
    return {
        "title": episode.title,
        "size": episode.size,
        "published_at": episode.published_at,
        "magnet": episode.magnet,
        "torrent_url": f"{base}{episode.torrent_path}" if episode.torrent_path else None,
        "episode_url": f"{base}{episode.episode_path}" if episode.episode_path else None,
        "info_hash": episode.info_hash,
    }


def _merge_subgroups(expand: ExpandBangumi, page: BangumiPage) -> list[SubgroupInfo]:
    from_expand = {s.subgroup_id: s for s in expand.subgroups}
    merged: list[SubgroupInfo] = []
    seen: set[int] = set()
    for sub in page.subgroups + expand.subgroups:
        if sub.subgroup_id in seen:
            continue
        seen.add(sub.subgroup_id)
        other = from_expand.get(sub.subgroup_id)
        subscribed = sub.mikan_subscribed or bool(other and other.mikan_subscribed)
        language = (other.language if other and other.mikan_subscribed else None)
        if language is None and subscribed:
            language = sub.language
        episodes = sub.episodes or (other.episodes if other else [])
        merged.append(SubgroupInfo(
            subgroup_id=sub.subgroup_id,
            name=sub.name or (other.name if other else ""),
            mikan_subscribed=subscribed,
            language=language,
            rss_path=sub.rss_path,
            updated_at=sub.updated_at or (other.updated_at if other else None),
            episodes=episodes,
            episodes_truncated=sub.episodes_truncated if sub.episodes else bool(other and other.episodes_truncated),
        ))
    return merged


async def _detail_pages(
    account: MikanAccountClient, mikan_bangumi_id: int, full_episodes: bool
) -> tuple[ExpandBangumi, BangumiPage, list[SubgroupInfo]]:
    expand_html, page_html = await asyncio.gather(
        _fetch(account, "/Home/ExpandBangumi", {"bangumiId": mikan_bangumi_id, "showSubscribed": "false"}),
        _fetch(account, f"/Home/Bangumi/{mikan_bangumi_id}"),
    )
    expand = parse_expand_bangumi(expand_html)
    page = parse_bangumi_page(page_html)
    if page.title is None and not page.subgroups and not expand.subgroups:
        raise ServiceError(404, "mikan_bangumi_not_found", "Mikan has no such bangumi.", "Mikan 上没有这部番剧。")
    subgroups = _merge_subgroups(expand, page)
    if full_episodes:
        truncated = [s for s in subgroups if s.episodes_truncated][:MAX_FULL_TABLES]
        tables = await asyncio.gather(*(
            _fetch(account, "/Home/ExpandEpisodeTable", {
                "bangumiId": mikan_bangumi_id, "subtitleGroupId": s.subgroup_id, "take": FULL_EPISODES_TAKE,
            })
            for s in truncated
        ))
        for sub, table in zip(truncated, tables):
            episodes = parse_episode_table(table)
            if episodes:
                sub.episodes = episodes
                sub.episodes_truncated = len(episodes) >= FULL_EPISODES_TAKE
    return expand, page, subgroups


async def detail(
    session: AsyncSession, account: MikanAccountClient, mikan_bangumi_id: int, full_episodes: bool = True
) -> dict[str, Any]:
    authed = _state_key(account)
    expand, page, subgroups = await _cache.get_or_load(
        ("detail", mikan_bangumi_id, authed, full_episodes), DETAIL_TTL,
        lambda: _detail_pages(account, mikan_bangumi_id, full_episodes),
    )
    base = account.base_url()
    rules, rows = await _local_rules(session, [mikan_bangumi_id])
    show_rules = rules.get(mikan_bangumi_id, [])
    counts = await TorrentRepository(session).visible_counts_of([r["bangumi_id"] for r in show_rules])
    by_subgroup: dict[int, dict[str, Any]] = {}
    for rule in show_rules:
        current = by_subgroup.get(rule["subgroup_id"])
        if current is None or _rank(rule) > _rank(current):
            by_subgroup[rule["subgroup_id"]] = rule
    poster = page.poster_path or expand.poster_path
    title = page.title or expand.title
    shown_of = {
        sub.subgroup_id: (await shown_now(
            session, cards=await mikan_unsubscribe_cards(session, mikan_bangumi_id, sub.subgroup_id),
        )).model_dump(mode="json")
        for sub in subgroups
    }
    return {
        "bangumi_id": mikan_bangumi_id,
        "title": title,
        "jp_title": expand.jp_title if expand.jp_title and expand.jp_title != title else None,
        "poster_path": poster,
        "poster_url": poster_url(poster),
        "air_day": page.air_day,
        "start_date": page.start_date,
        "official_url": page.official_url,
        "bgm_url": page.bgm_url,
        "mikan_url": f"{base}/Home/Bangumi/{mikan_bangumi_id}",
        "rss_url": f"{base}/RSS/Bangumi?bangumiId={mikan_bangumi_id}",
        "mikan_subscribed": any(s.mikan_subscribed for s in subgroups),
        "ab_rules": [{**rule, "owned_torrent_count": counts.get(rule["bangumi_id"], 0)} for rule in show_rules],
        "subgroups": [
            {
                **_subgroup_json(sub, mikan_bangumi_id, base, by_subgroup.get(sub.subgroup_id), counts),
                # What an unsubscribe of this subgroup acts on: send it back.
                "ab_shown": shown_of[sub.subgroup_id],
            }
            for sub in subgroups
        ],
    }


def _rank(rule: dict[str, Any]) -> tuple[bool, bool, bool]:
    """The rule a subgroup shows: an active one, else an undeleted one, else
    a disabled card before one the owner unsubscribed."""
    return rule["active"], not rule["deleted"], not rule["unsubscribed"]


def _subgroup_json(
    sub: SubgroupInfo, mikan_bangumi_id: int, base: str,
    rule: Optional[dict[str, Any]], counts: dict[int, int],
) -> dict[str, Any]:
    return {
        "subgroup_id": sub.subgroup_id,
        "name": sub.name,
        "updated_at": sub.updated_at,
        "mikan_subscribed": sub.mikan_subscribed,
        "language": sub.language,
        "rss_url": f"{base}/RSS/Bangumi?bangumiId={mikan_bangumi_id}&subgroupid={sub.subgroup_id}",
        "see_more_url": f"{base}/Home/Bangumi/{mikan_bangumi_id}#{sub.subgroup_id}",
        "episodes_truncated": sub.episodes_truncated,
        "episodes": [_episode_json(episode, base) for episode in sub.episodes],
        "ab_bangumi_id": rule["bangumi_id"] if rule else None,
        "ab_source_type": rule["source_type"] if rule else SourceKind.NONE.value,
        "ab_active": bool(rule and rule["active"]),
        "ab_unsubscribed": bool(rule and rule["unsubscribed"]),
        "ab_owned_torrent_count": counts.get(rule["bangumi_id"], 0) if rule else 0,
    }


async def episodes(
    account: MikanAccountClient, mikan_bangumi_id: int, subgroup_id: int, take: int = FULL_EPISODES_TAKE
) -> dict[str, Any]:
    take = max(1, min(take, 500))
    html = await _fetch(account, "/Home/ExpandEpisodeTable", {
        "bangumiId": mikan_bangumi_id, "subtitleGroupId": subgroup_id, "take": take,
    })
    base = account.base_url()
    rows = parse_episode_table(html)
    return {
        "bangumi_id": mikan_bangumi_id,
        "subgroup_id": subgroup_id,
        "episodes": [_episode_json(e, base) for e in rows],
        "episodes_truncated": len(rows) >= take,
    }
