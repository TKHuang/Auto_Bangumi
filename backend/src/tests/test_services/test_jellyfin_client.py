"""The Jellyfin episode title repair: what it matches and what it writes."""

import json

import httpx
import pytest

from module.services.jellyfin_client import JellyfinClient, needs_title

SERIES = "1" * 32
SEASON = "2" * 32
EPISODE = "3" * 32
ADMIN = "4" * 32
LIBRARY = "5" * 32


class Server:
    """Jellyfin and Bangumi behind one mock transport."""

    def __init__(self, items=None, subjects=None, page=100):
        self.items = items or {}
        self.subjects = subjects or {}
        self.page = page
        self.posted = []
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, query = request.url.path, request.url.params
        if request.url.host == "api.bgm.tv":
            listed = self.subjects.get(int(query["subject_id"]))
            if listed is None:
                return httpx.Response(502)
            offset = int(query["offset"])
            data = listed[offset : offset + self.page]
            return httpx.Response(200, json={"data": data, "total": len(listed)})
        if path == "/Users":
            admin = {"Id": ADMIN, "Policy": {"IsAdministrator": True}}
            return httpx.Response(200, json=[{"Id": "6" * 32}, admin])
        item_id = path.rsplit("/", 1)[-1]
        if request.method == "POST":
            body = json.loads(request.content)
            self.posted.append(body)
            self.items[item_id] = self.items[item_id] | body
            return httpx.Response(204)
        assert query["userId"] == ADMIN
        return httpx.Response(200, json=self.items[item_id])

    def client(self):
        return JellyfinClient(
            "http://jellyfin:8096", "key", transport=httpx.MockTransport(self)
        )

    def bangumi_calls(self):
        return [r for r in self.requests if r.url.host == "api.bgm.tv"]


def parents(season=None, series=None):
    def ids(value):
        return {"ProviderIds": {"Bangumi": str(value)} if value else {}}

    return {SEASON: ids(season), SERIES: ids(series)}


def episode(number=1, season=1, **extra):
    return {
        "Type": "Episode",
        "IndexNumber": number,
        "ParentIndexNumber": season,
        "SeasonId": SEASON,
        "SeriesId": SERIES,
        **extra,
    }


def listed(number, name_cn="", name="", *, sort=None, kind=0, id=None):
    return {
        "id": id or 1000 + number,
        "type": kind,
        "ep": number,
        "sort": sort or number,
        "name_cn": name_cn,
        "name": name,
    }


@pytest.mark.parametrize(
    "name",
    [
        "",
        None,
        "第 12 集",
        "第12話",
        "第十二话",
        "Episode 12",
        "S01E12",
        "葬送のフリーレン S01E12",
        "[Group] Sousou no Frieren - S01E12",
    ],
)
def test_needs_title_for_placeholders(name):
    assert needs_title({"Name": name})


@pytest.mark.parametrize(
    "item",
    [
        {"Name": "冒险结束"},
        {"Name": "第12集 最后的冒险"},
        {"Name": "Episode 12: The End"},
        {"Name": "Class1E2"},
        {"Name": "第12話", "LockData": True},
        {"Name": "第12話", "LockedFields": ["Name"]},
    ],
)
def test_needs_title_protects_real_and_locked_titles(item):
    assert not needs_title(item)


@pytest.mark.parametrize(
    "url, key",
    [
        ("jellyfin:8096", "key"),
        ("http://user:secret@jellyfin", "key"),
        ("http://jellyfin", 'se"cret'),
        ("http://jellyfin", "secret\n"),
    ],
)
def test_unsafe_settings_are_refused_without_echoing_them(url, key):
    with pytest.raises(ValueError) as error:
        JellyfinClient(url, key)
    assert "secret" not in str(error.value)


async def test_libraries_are_the_show_libraries_and_keep_a_url_prefix():
    def handler(request):
        assert request.url.path == "/jf/Library/VirtualFolders"
        assert request.headers["authorization"] == (
            'MediaBrowser Client="AutoBangumi", Device="AutoBangumi", '
            'DeviceId="AutoBangumi", Version="1.0", Token="key"'
        )
        return httpx.Response(
            200,
            json=[
                {"ItemId": LIBRARY, "Name": "Anime", "CollectionType": "tvshows"},
                {"ItemId": EPISODE, "Name": "Films", "CollectionType": "movies"},
            ],
        )

    transport = httpx.MockTransport(handler)
    async with JellyfinClient("http://h/jf/", "key", transport=transport) as client:
        assert await client.libraries() == [{"id": LIBRARY, "name": "Anime"}]


async def test_episodes_reads_every_page():
    rows = [{"Id": str(n)} for n in range(3)]

    def handler(request):
        start = int(request.url.params["startIndex"])
        page = rows[start : start + 2]
        return httpx.Response(200, json={"Items": page, "TotalRecordCount": 3})

    transport = httpx.MockTransport(handler)
    async with JellyfinClient("http://h", "key", transport=transport) as client:
        assert [e async for e in client.episodes(LIBRARY)] == rows


async def test_resolve_pages_the_subject_once_and_keeps_the_key_from_bangumi():
    subjects = {7: [listed(n, f"标题{n}") for n in range(1, 4)]}
    server = Server(parents(season=7), subjects, page=2)
    async with server.client() as client:
        assert await client.resolve(episode(3), False) == "标题3"
        assert await client.resolve(episode(1), False) == "标题1"
    assert [r.url.params["offset"] for r in server.bangumi_calls()] == ["0", "2"]
    assert all("authorization" not in r.headers for r in server.bangumi_calls())


async def test_resolve_remembers_a_failed_subject():
    server = Server(parents(season=7))
    async with server.client() as client:
        for number in (1, 2):
            with pytest.raises(httpx.HTTPError):
                await client.resolve(episode(number), False)
    assert len(server.bangumi_calls()) == 1


async def test_only_the_chinese_title_is_converted():
    subjects = {7: [listed(1, "发现"), listed(2, name="発見の旅")]}
    server = Server(parents(season=7), subjects)
    async with server.client() as client:
        assert await client.resolve(episode(1), True) == "發現"
        assert await client.resolve(episode(2), True) == "発見の旅"


@pytest.mark.parametrize(
    "ids, target, title",
    [
        # The series' id names season 1 only.
        ({"series": 7}, episode(1), "标题"),
        ({"series": 7}, episode(1, season=2), None),
        ({"season": 7, "series": 7}, episode(1, season=2), None),
        # Specials, multi-episode files and half episodes need more than a number.
        ({"season": 7}, episode(1, season=0), None),
        ({"season": 7}, episode(1, IndexNumberEnd=2), None),
        ({"season": 7}, episode(1, Path="/a/Show S01E01.5.mkv"), None),
        ({"season": 7}, episode(1, Path="/a/Show.S01E01.1080p.mkv"), "标题"),
        ({"season": 7}, episode(9), None),
        ({"season": 7}, episode(1, Type="Season"), None),
    ],
)
async def test_resolve_refuses_uncertain_matches(ids, target, title):
    server = Server(parents(**ids), {7: [listed(1, "标题")]})
    async with server.client() as client:
        assert await client.resolve(target, False) == title


async def test_an_episode_id_matches_a_special_and_a_wrong_one_does_not():
    subjects = {7: [listed(1, "正片"), listed(2, "特别篇", kind=1, id=55)]}
    server = Server(parents(series=7), subjects)
    async with server.client() as client:
        special = episode(1, season=0, ProviderIds={"Bangumi": "55"})
        assert await client.resolve(special, False) == "特别篇"
        stale = episode(1, ProviderIds={"Bangumi": "99"})
        assert await client.resolve(stale, False) is None


async def test_a_number_naming_two_episodes_is_refused():
    subjects = {7: [listed(n, f"标题{n}", sort=n + 2) for n in range(1, 5)]}
    server = Server(parents(season=7), subjects)
    async with server.client() as client:
        assert await client.resolve(episode(3, season=2), False) is None
        assert await client.resolve(episode(2, season=2), False) == "标题2"
        assert await client.resolve(episode(6, season=2), False) == "标题4"


def full_dto(**extra):
    return {
        "Id": EPISODE,
        "Type": "Episode",
        "Name": "",
        "Overview": "kept",
        "People": [{"Name": "someone"}],
        "Genres": ["Anime"],
        "Tags": [],
        "ProviderIds": {"Tmdb": "1"},
        "LockData": False,
        "LockedFields": [],
        **extra,
    }


async def test_rename_writes_only_the_name_and_can_be_undone():
    original = full_dto(Trickplay={EPISODE: {"320": {"Width": 320}}})
    server = Server({EPISODE: dict(original)})
    async with server.client() as client:
        assert await client.rename(EPISODE, "", "冒险结束")
        assert await client.rename(EPISODE, "冒险结束", "")
    sent = {k: v for k, v in original.items() if k not in ("People", "Trickplay")}
    assert server.posted == [sent | {"Name": "冒险结束"}, sent]


@pytest.mark.parametrize(
    "current",
    [
        {"Name": "edited by hand"},
        {"LockData": True},
        {"LockedFields": ["Name"]},
        {"Type": "Season"},
    ],
)
async def test_rename_leaves_locked_or_changed_items_alone(current):
    server = Server({EPISODE: full_dto(**current)})
    async with server.client() as client:
        assert not await client.rename(EPISODE, "", "title")
    assert not server.posted


async def test_rename_refuses_to_post_partial_metadata():
    partial = full_dto()
    del partial["ProviderIds"]
    server = Server({EPISODE: partial})
    async with server.client() as client:
        with pytest.raises(ValueError):
            await client.rename(EPISODE, "", "title")
    assert not server.posted
