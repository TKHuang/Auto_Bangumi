"""Jellyfin and Bangumi access for the optional episode title repair.

Jellyfin has no partial update: ``POST /Items/{id}`` overwrites the item from
the whole DTO it is sent, so a rename sends back the DTO it just read with
only ``Name`` changed. Every failure is an ``httpx.HTTPError`` or a
``ValueError``, and nothing here logs.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
from opencc import OpenCC

from module.conf import settings
from module.network.proxy import proxy_url

_BANGUMI_URL = "https://api.bgm.tv"
_BANGUMI_PAGE = 100
_JELLYFIN_PAGE = 200
_TIMEOUT = 30.0
# Jellyfin 12 refuses the legacy X-Emby-Token header.
_AUTHORIZATION = (
    'MediaBrowser Client="AutoBangumi", Device="AutoBangumi", '
    'DeviceId="AutoBangumi", Version="1.0", Token="{}"'
)

# Fields a full item DTO always carries and an update would wipe if absent.
_UPDATE_FIELDS = {"Genres", "LockData", "LockedFields", "ProviderIds", "Tags"}

_PLACEHOLDER = re.compile(
    r"第\s*[\d〇零一二三四五六七八九十百]+(?:\.\d+)?\s*[集話话]"
    r"|(?:episode|ep)\s*\.?\s*\d+(?:\.\d+)?"
    r"|(?:.*[\s._\-\]])?s\d{1,3}\s*e\d{1,4}(?:\.\d)?(?:v\d)?",
    re.IGNORECASE,
)
# S01E12.5, which Jellyfin numbers as episode 12.
_HALF_EPISODE = re.compile(r"s\d+e\d+\.\d(?![0-9a-z])", re.IGNORECASE)

_to_traditional = OpenCC("s2tw")


def needs_title(episode: dict) -> bool:
    """Whether the episode's name is unlocked and empty or only its number."""
    return not _is_locked(episode) and _is_placeholder(episode.get("Name") or "")


def _is_locked(item: dict) -> bool:
    return bool(item.get("LockData")) or "Name" in (item.get("LockedFields") or [])


def _is_placeholder(name: str) -> bool:
    name = unicodedata.normalize("NFKC", name).strip()
    return not name or _PLACEHOLDER.fullmatch(name) is not None


def _guid(value: Any) -> str:
    """A Jellyfin id, safe to put in a URL path."""
    try:
        return uuid.UUID(value).hex
    except AttributeError, TypeError, ValueError:
        raise ValueError("Invalid Jellyfin item id") from None


def _bangumi_id(item: dict) -> int | None:
    value = str((item.get("ProviderIds") or {}).get("Bangumi") or "")
    if value.isascii() and value.isdigit():
        return int(value) or None
    return None


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Unexpected response: not an object")
    return value


def _objects(value: Any) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise ValueError("Unexpected response: not a list of objects")
    return value


def _count(value: Any) -> int:
    if not isinstance(value, int):
        raise ValueError("Unexpected response: no total count")
    return value


async def _get(http: httpx.AsyncClient, path: str, **params: Any) -> Any:
    response = await http.get(path, params=params)
    response.raise_for_status()
    return response.json()


def _match(
    listed: list[dict], episode_id: int | None, season: Any, number: Any
) -> dict | None:
    """The one Bangumi episode that is surely this one, else None."""
    if episode_id is not None:
        return next((e for e in listed if e.get("id") == episode_id), None)
    # Season 0 (specials) has no numbering shared with Bangumi.
    if not all(isinstance(n, int) and n > 0 for n in (season, number)):
        return None
    # ``ep`` counts within the subject, ``sort`` may continue from the season
    # before. A number that names two different episodes is not safe.
    found = [
        e
        for e in listed
        if e.get("type") == 0 and number in (e.get("ep"), e.get("sort"))
    ]
    return found[0] if len(found) == 1 else None


def _title(match: dict, traditional: bool) -> str | None:
    """The Chinese name, else the Japanese one (never script-converted)."""
    for key in ("name_cn", "name"):
        title = str(match.get(key) or "").strip()
        if not _is_placeholder(title):
            if traditional and key == "name_cn":
                return _to_traditional.convert(title)
            return title
    return None


class JellyfinClient:
    """One repair run. Lookups made by ``resolve``, failed ones too, are kept
    until the client closes."""

    def __init__(
        self,
        url: str,
        api_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        try:
            parsed = httpx.URL(url.strip().rstrip("/"))
        except httpx.InvalidURL:
            raise ValueError("Invalid Jellyfin URL") from None
        if parsed.scheme not in ("http", "https") or not parsed.host:
            raise ValueError("Jellyfin URL must be http(s)://host[:port][/path]")
        if parsed.userinfo or parsed.query or parsed.fragment:
            # Error messages quote request URLs, so no secret may be in one.
            raise ValueError("Jellyfin URL must not carry credentials or a query")
        # Checked here because an illegal header's error quotes its value.
        if not re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]+", api_key):
            raise ValueError("Invalid Jellyfin API key")
        self._url = parsed
        self._api_key = api_key
        self._transport = transport
        self._user_id: str | None = None
        self._cache: dict[tuple[str, Any], asyncio.Future] = {}

    async def __aenter__(self) -> JellyfinClient:
        self._jellyfin = httpx.AsyncClient(
            base_url=self._url,
            headers={"Authorization": _AUTHORIZATION.format(self._api_key)},
            timeout=_TIMEOUT,
            transport=self._transport,
        )
        self._bangumi = httpx.AsyncClient(
            base_url=_BANGUMI_URL,
            headers={"User-Agent": "AutoBangumi"},
            timeout=_TIMEOUT,
            proxy=None if self._transport else proxy_url(settings.proxy),
            transport=self._transport,
        )
        return self

    async def __aexit__(self, *exc) -> None:
        for task in self._cache.values():
            task.cancel()
        await asyncio.gather(*self._cache.values(), return_exceptions=True)
        self._cache.clear()
        await self._jellyfin.aclose()
        await self._bangumi.aclose()

    async def libraries(self) -> list[dict]:
        """The TV show libraries as ``{"id", "name"}``."""
        folders = _objects(await _get(self._jellyfin, "/Library/VirtualFolders"))
        return [
            {"id": _guid(f.get("ItemId")), "name": str(f.get("Name") or "")}
            for f in folders
            if f.get("CollectionType") == "tvshows"
        ]

    async def episodes(self, library_id: str) -> AsyncIterator[dict]:
        """Every episode file of a library, as Jellyfin's DTO."""
        params = {
            "parentId": _guid(library_id),
            "recursive": "true",
            "includeItemTypes": "Episode",
            "isMissing": "false",
            "fields": "Path,ProviderIds,Settings",
            "sortBy": "DateCreated,SortName",
            "enableImages": "false",
            "enableUserData": "false",
            "limit": _JELLYFIN_PAGE,
        }
        start = 0
        while True:
            page = _object(
                await _get(self._jellyfin, "/Items", **params, startIndex=start)
            )
            items = _objects(page.get("Items"))
            for item in items:
                yield item
            start += len(items)
            if not items or start >= _count(page.get("TotalRecordCount")):
                return

    async def item(self, item_id: str) -> dict:
        """The item's full DTO, read now."""
        item_id = _guid(item_id)
        # Jellyfin refuses this route without a user, and an API key has none.
        user_id = self._user_id or await self._administrator()
        return _object(await _get(self._jellyfin, f"/Items/{item_id}", userId=user_id))

    async def _administrator(self) -> str:
        for user in _objects(await _get(self._jellyfin, "/Users")):
            policy = user.get("Policy") or {}
            if policy.get("IsAdministrator") and not policy.get("IsDisabled"):
                self._user_id = _guid(user.get("Id"))
                return self._user_id
        raise ValueError("Jellyfin has no enabled administrator")

    async def resolve(self, episode: dict, traditional: bool) -> str | None:
        """The episode's Bangumi title, or None when no match is certain."""
        number = episode.get("IndexNumber")
        if (
            episode.get("Type") != "Episode"
            # One file holding several episodes has no single title.
            or episode.get("IndexNumberEnd") not in (None, number)
            or _HALF_EPISODE.search(episode.get("Path") or "")
        ):
            return None
        episode_id = _bangumi_id(episode)
        subject_id = await self._subject_id(episode, episode_id)
        if subject_id is None:
            return None
        listed = await self._cached(
            ("subject", subject_id), lambda: self._subject_episodes(subject_id)
        )
        match = _match(listed, episode_id, episode.get("ParentIndexNumber"), number)
        return None if match is None else _title(match, traditional)

    async def _subject_id(self, episode: dict, episode_id: int | None) -> int | None:
        """The Bangumi subject whose episode list holds this episode.

        A series' id names its first season. It stands in for another season
        only when the episode's own id can confirm the match.
        """
        own = await self._parent_subject(episode.get("SeasonId"))
        anchored = episode_id is not None or episode.get("ParentIndexNumber") == 1
        if own and anchored:
            return own
        series = await self._parent_subject(episode.get("SeriesId"))
        if own:
            # A later season carrying the series' id was never identified.
            return own if own != series else None
        return series if anchored else None

    async def _parent_subject(self, item_id: str | None) -> int | None:
        if not item_id:
            return None
        parent = await self._cached(("item", item_id), lambda: self.item(item_id))
        return _bangumi_id(parent)

    async def _subject_episodes(self, subject_id: int) -> list[dict]:
        found: list[dict] = []
        while True:
            page = _object(
                await _get(
                    self._bangumi,
                    "/v0/episodes",
                    subject_id=subject_id,
                    limit=_BANGUMI_PAGE,
                    offset=len(found),
                )
            )
            data = _objects(page.get("data"))
            found += data
            if not data or len(found) >= _count(page.get("total")):
                return found

    async def _cached(
        self, key: tuple[str, Any], load: Callable[[], Awaitable[Any]]
    ) -> Any:
        task = self._cache.get(key)
        if task is None:
            task = self._cache[key] = asyncio.ensure_future(load())
        # One cancelled caller must not cancel the lookup others share.
        return await asyncio.shield(task)

    async def rename(self, item_id: str, expected: str, title: str) -> bool:
        """Set an episode's name if it is unlocked and still ``expected``.

        Undo is ``rename(item_id, title, expected)``. Returns whether the item
        now reads ``title``. Jellyfin has no conditional update, so an edit
        made between the read and the write is lost.
        """
        current = await self.item(item_id)
        if (
            current.get("Type") != "Episode"
            or _is_locked(current)
            or (current.get("Name") or "") != expected
        ):
            return False
        if expected == title:
            return True
        if not _UPDATE_FIELDS <= current.keys():
            raise ValueError("Jellyfin returned incomplete metadata")
        # Left out, People stays as it is; sent back, Jellyfin rebuilds it.
        current.pop("People", None)
        # Jellyfin 12.4 cannot deserialize its own read-only TrickplayInfoDto.
        current.pop("Trickplay", None)
        current["Name"] = title
        response = await self._jellyfin.post(f"/Items/{_guid(item_id)}", json=current)
        response.raise_for_status()
        return ((await self.item(item_id)).get("Name") or "") == title
