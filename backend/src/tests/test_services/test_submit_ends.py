"""What a committed decision still owes is stored with it, and an answer tells
no more than is known.

A card owes the first read of its own feed (``Bangumi.read_owed``), a torrent
waits, is sent or is held (``services/download_submit.py``), and whatever dies
or times out in between, a refresh and two ticks finish both. The real routes,
services, refresh and adapter run over ``FakeClient``; a feed is what ``Site``
lists."""

from __future__ import annotations

import asyncio
import contextvars
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from module.api.middleware.auth import get_current_user
from module.api.v1 import bangumi as bangumi_api
from module.api.v1 import merge as merge_api
from module.api.v1 import rss as rss_api
from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.database.engine import get_db_session
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import SlotMember
from module.domain.models.owed import DownloaderAdd, DownloaderRemoval
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.network.request_contents import RequestContent
from module.network.request_url import RequestURL
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs import rename, rss_refresh
from module.services import rss_engine, torrent_manifest
from module.services.bangumi_merge import merge_and_commit
from module.services.download_removal import finish_removal, leave_out, remove_put_away
from tests.fake_qbittorrent import make_torrent
from tests.test_services import test_downloader_removal as removal
from tests.test_services.test_downloader_removal import (
    FEED,
    LIBRARY,
    LOST,
    SEASON,
    Desk,
    Died,
)
from tests.test_services.test_submit_rows_first import FEED as MIKAN_FEED
from tests.test_services.test_submit_rows_first import card, long_after, release

desk, fails = removal.desk, removal.fails

pytestmark = pytest.mark.asyncio

AGGREGATE = "https://mikan.invalid/RSS/MyBangumi?token=t"


class Site:
    """What each feed lists now, and what each link to a ``.torrent`` gives.
    ``down`` is raised by the next reads of a feed, as many as ``times``."""

    def __init__(self):
        self.feeds: dict[str, list] = {}
        self.files: dict[str, bytes] = {}
        self.down: BaseException | None = None
        self.times = 0
        self.asked: list[str] = []

    def fail(self, error: BaseException, times: int = 1) -> None:
        self.down, self.times = error, times

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get_torrents(self, url: str, _filter: str | None = None) -> list:
        self.asked.append(url)
        if self.times and url != AGGREGATE:
            self.times -= 1
            raise self.down
        return list(self.feeds.get(url, []))

    async def file(self, url: str, _info_hash: str) -> bytes:
        self.asked.append(url)
        if url not in self.files:
            raise httpx.ConnectError("no answer")
        return self.files[url]


@asynccontextmanager
async def _names_no_show(_session):
    """Mikan names the show of no torrent: what a refresh reads waits there."""
    yield SimpleNamespace(resolve=AsyncMock(return_value=None))


@pytest.fixture
def site(desk, monkeypatch):
    site = Site()
    monkeypatch.setattr(rss_refresh, "open_mikan_resolver", _names_no_show)
    monkeypatch.setattr(rss_engine, "RequestContent", lambda: site)
    monkeypatch.setattr(torrent_manifest, "http_fetcher", site.file)
    monkeypatch.setattr(rss_refresh, "AsyncSessionLocal", desk.sessions)
    monkeypatch.setattr(settings.bangumi_manage, "eps_complete", False)
    return site


@pytest.fixture
async def api(desk):
    app = FastAPI()
    for router in (rss_api.router, bangumi_api.router, merge_api.router):
        app.include_router(router, prefix="/api/v1")

    async def own_session():
        async with desk.sessions() as session:
            yield session

    app.dependency_overrides[get_current_user] = lambda: "owner"
    app.dependency_overrides[get_db_session] = own_session
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api/v1") as client:
        yield client


async def refresh_all() -> None:
    with checked_entry("scheduled: refresh"):
        assert (await rss_refresh.run_refresh_once()).ok


async def later(desk: Desk) -> None:
    """Two ticks and a refresh, long after."""
    await long_after(desk)
    await desk.tick()
    await refresh_all()
    await desk.tick()


async def listed(api, card_id: int) -> dict[str, str]:
    """The card's Torrents list: name and status."""
    rows = (await api.get(f"/bangumi/torrent/{card_id}")).json()
    return {row["name"]: row["status"] for row in rows}


def adds(desk: Desk) -> list:
    return [call for call in desk.client.calls if call[0] == "add"]


async def refused_nothing_changed(desk: Desk, before) -> None:
    assert [(t.id, t.downloaded, t.state, t.picked) for t in await desk.rows(Torrent)] == before
    assert await desk.rows(DownloaderRemoval) == []


# ------------------------------------ 1 and 6: a subscribe is committed first


async def aggregate_show(desk: Desk, site: Site) -> int:
    """Two old episodes of a card an aggregate feed brought; that feed lists
    them no more, the card's own feed does."""
    old = await desk.show(1, 2, feed=True)
    async with desk.sessions() as session, serialized(session):
        await session.execute(update(RSSItem).values(url=AGGREGATE, aggregate=True))
        await session.commit()
    site.feeds[FEED] = [SimpleNamespace(name=t.name, url=t.url, homepage="", hash=t.hash)
                        for t in await desk.rows(Torrent)]
    return old


async def recreate(
    desk: Desk, api, how: str, *, files: bool = True, filter: str = "", link: str = FEED
) -> httpx.Response:
    feed = await desk.one(RSSItem)
    shown = (await api.get("/rss/targets", params={"rss_id": feed.id, "change": "recreate"})).json()["shown"]
    data = {"official_title": "Show", "title_raw": "Show", "season": 1, "group_name": "G", "filter": filter,
            "rss_link": link, "rss_id": feed.id}
    rss = {"id": feed.id, "url": feed.url, "name": "Show", "aggregate": True, "parser": "mikan"}
    body = {"rss": rss, "shown": shown} | ({"data": data} if how == "subscribe" else {"bangumi_list": [data]})
    path = "/rss/subscribe" if how == "subscribe" else "/rss/subscribe/batch"
    with checked_entry(f"api: {how}"):
        return await api.post(path, params={"file": files}, json=body)


HOW = ["subscribe", "batch"]
CALLS = {
    "deleting the old files": dict(method="torrents_delete"),
    "after the old files went": dict(method="torrents_delete", landed=True),
    "the add": dict(method="torrents_add"),
    "after the add": dict(method="torrents_add", landed=True),
    "reading the add back": dict(method="torrents_info", after="torrents_add"),
}


@pytest.mark.parametrize("how", HOW)
class TestARecreateOfAnAggregateFeed:
    async def _all_back(self, desk, api, old) -> None:
        (new,) = await desk.rows(Bangumi)
        assert new.id != old
        await desk.agree()
        assert set((await listed(api, new.id)).values()) == {"stalledUP"}
        assert desk.files() == ["Show S01E01.mkv", "Show S01E02.mkv"]

    async def test_that_dies_before_the_cards_feed_is_read_gets_its_episodes_back(self, desk, site, api, how):
        old = await aggregate_show(desk, site)
        site.fail(Died())
        with pytest.raises(Died):
            await recreate(desk, api, how)
        assert desk.files() == [] and await desk.rows(Torrent) == []

        await later(desk)
        await self._all_back(desk, api, old)

    async def test_whose_feed_read_times_out_says_what_is_saved_and_goes_on(self, desk, site, api, how):
        old = await aggregate_show(desk, site)
        site.fail(TimeoutError())
        answer = await recreate(desk, api, how)

        said = answer.json()
        assert answer.status_code == 200, said
        assert "ubscribed" in said["msg_en"] and "Failed" not in said["msg_en"]
        assert "could not be read yet" in said["msg_en"] and "订阅源" in said["msg_zh"]
        assert said["data"]["unread"] == 1

        await later(desk)
        await self._all_back(desk, api, old)

    async def test_whose_feed_gives_no_answer_is_not_called_empty(self, desk, site, api, monkeypatch, how):
        old = await aggregate_show(desk, site)
        monkeypatch.setattr(RequestURL, "get_url", lambda *_args, **_kwargs: None)
        with patch.object(rss_engine, "RequestContent", RequestContent):
            said = (await recreate(desk, api, how)).json()
            assert "could not be read yet" in said["msg_en"], said
            (feed,) = await desk.rows(RSSItem)
            assert (feed.last_status, "could not be read" in feed.last_error) == ("Error", True)
        await later(desk)
        await self._all_back(desk, api, old)

    @pytest.mark.parametrize("page", [
        b"<html><body>Unavailable</body></html>", b"<error><code>503</code></error>", b'<rss version="2.0"/>'])
    async def test_whose_feed_gives_a_page_that_is_no_feed_is_not_called_empty(
            self, desk, site, api, monkeypatch, how, page):
        """A page a site shows while it is down parses as XML too."""
        old = await aggregate_show(desk, site)
        monkeypatch.setattr(RequestURL, "get_url", lambda *_args, **_kwargs: SimpleNamespace(content=page, headers={}))
        with patch.object(rss_engine, "RequestContent", RequestContent):
            said = (await recreate(desk, api, how)).json()
        assert "could not be read yet" in said["msg_en"] and "暂时无法读取" in said["msg_zh"], said
        assert (await desk.one(Bangumi)).read_owed
        await later(desk)
        await self._all_back(desk, api, old)

    async def test_gets_the_releases_its_feed_lists_under_another_title(self, desk, site, api, how):
        """The card's feed is of its show and subgroup alone."""
        old = await aggregate_show(desk, site)
        site.feeds[MIKAN_FEED] = site.feeds.pop(FEED)
        site.feeds[MIKAN_FEED][1].name = "[G] Another Title - 02 [1080p].mkv"
        await recreate(desk, api, how, link=MIKAN_FEED)
        await later(desk)
        assert (await desk.one(Bangumi)).id != old
        await desk.agree()
        assert len(desk.files()) == 2

    async def test_whose_download_stops_after_the_feed_was_read_owes_no_read(
            self, desk, site, api, monkeypatch, how):
        old = await aggregate_show(desk, site)
        with patch.object(TorrentRepository, "mark_sending", side_effect=RuntimeError("database is locked")):
            said = (await recreate(desk, api, how)).json()
            assert "stopped on an error" in said["msg_en"] and "unread" not in said.get("data", {}), said
        assert (await desk.one(RSSItem)).last_status == "Success"
        await later(desk)
        await self._all_back(desk, api, old)

    async def test_whose_feed_stays_down_goes_on_when_it_answers(self, desk, site, api, how):
        old = await aggregate_show(desk, site)
        site.fail(TimeoutError(), times=3)
        await recreate(desk, api, how)
        await later(desk)
        await later(desk)
        assert await desk.rows(Torrent) == []
        cards = (await api.get("/bangumi/get/all")).json()
        assert [c["read_owed"] for c in cards] == [True]

        await later(desk)
        await self._all_back(desk, api, old)
        assert ["read_owed" in c for c in (await api.get("/bangumi/get/all")).json()] == [False]

    async def test_that_also_still_owes_the_removal_says_both(self, desk, site, api, fails, how):
        old = await aggregate_show(desk, site)
        fails("torrents_delete", LOST)
        site.fail(TimeoutError())
        said = (await recreate(desk, api, how)).json()
        assert "could not be read yet" in said["msg_en"] and "2 torrents and their files are gone" in said["msg_en"]
        assert {"unread", "left"} <= set(said["data"])

        await later(desk)
        await self._all_back(desk, api, old)

    @pytest.mark.parametrize("call", CALLS)
    @pytest.mark.parametrize("ends", ["dies", "times out"])
    async def test_ends_whole_whatever_call_fails(self, desk, site, api, fails, how, call, ends):
        old = await aggregate_show(desk, site)
        fails(error=Died() if ends == "dies" else LOST, **CALLS[call])
        if ends == "dies":
            with pytest.raises(Died):
                await recreate(desk, api, how)
        else:
            answer = await recreate(desk, api, how)
            assert answer.status_code == 200 and "Failed" not in answer.json()["msg_en"]

        await later(desk)
        await self._all_back(desk, api, old)

    async def test_whose_filter_leaves_nothing_waits_for_review_also_when_a_refresh_reads_it(
            self, desk, site, api, how):
        await aggregate_show(desk, site)
        site.fail(TimeoutError())
        await recreate(desk, api, how, filter="1080p")
        await later(desk)
        new = await desk.one(Bangumi)
        assert (new.pending_review, new.global_filter_matches) == (True, "1080p")
        assert adds(desk)[2:] == []

    async def test_a_card_whose_filter_leaves_nothing_is_saved_and_says_so(self, desk, site, api, how):
        await aggregate_show(desk, site)
        answer = await recreate(desk, api, how, filter="1080p")
        assert answer.status_code == 200 and "review" in answer.json()["msg_en"], answer.json()
        assert (await desk.one(Bangumi)).pending_review

    async def test_a_card_disabled_meanwhile_is_read_once_it_is_on_again(self, desk, site, api, how):
        await aggregate_show(desk, site)
        site.fail(TimeoutError())
        await recreate(desk, api, how)
        new = await desk.one(Bangumi)
        assert (await desk.act("disable_rule", new.id, False)).status
        asked = len(site.asked)
        await later(desk)
        assert FEED not in site.asked[asked:] and await desk.rows(Torrent) == []

        assert (await desk.enable(new.id)).status
        await later(desk)
        await desk.agree()
        assert len(await desk.rows(Torrent)) == 2


async def test_a_batch_that_saves_no_card_deletes_none(desk, site, api):
    old = await aggregate_show(desk, site)
    with patch("module.services.collector.resolve_series_for_rss", side_effect=RuntimeError("resolver down")):
        answer = await recreate(desk, api, "batch")
    assert answer.status_code == 500 and "nothing was changed" in answer.json()["msg_en"]
    assert (await desk.one(Bangumi)).id == old
    await desk.agree()
    assert len(desk.files()) == 2


async def test_a_card_in_a_disabled_feed_still_gets_what_its_subscribe_owes(desk, site, api):
    old = await aggregate_show(desk, site)
    site.fail(TimeoutError())
    await recreate(desk, api, "subscribe")
    async with desk.sessions() as session, serialized(session):
        await session.execute(update(RSSItem).values(enabled=False))
        await session.commit()
    await later(desk)
    await desk.agree()
    assert (await desk.one(Bangumi)).id != old and len(desk.files()) == 2
    assert (await desk.one(RSSItem)).last_status == "Success", "no refresh reads a disabled feed"


@pytest.mark.parametrize("ends", ["dies", "times out"])
async def test_an_activation_is_told_and_its_feed_read_later(desk, site, api, ends):
    known, new = release(desk, 1), release(desk, 2)
    card_id = await card(desk, pending_review=True)
    await desk.add(Torrent(bangumi_id=card_id, name=known.name, url=known.url, hash=known.hash))
    feed_url = (await desk.one(Bangumi)).rss_link
    site.feeds[feed_url] = [known, new]
    site.fail(Died() if ends == "dies" else TimeoutError())
    with checked_entry("api: activate"):
        if ends == "dies":
            with pytest.raises(Died):
                await api.post(f"/bangumi/{card_id}/activate", json={"filter": ""})
        else:
            answer = await api.post(f"/bangumi/{card_id}/activate", json={"filter": ""})
            said = answer.json()
            assert answer.status_code == 200 and said["msg_en"].startswith("Bangumi activated")
            assert "could not be read yet" in said["msg_en"] and said["data"] == {"unread": 1}
            # What was listed for the review needs no feed.
            assert set(desk.client.torrents) == {known.hash}

    await later(desk)
    await desk.agree()
    assert set(desk.client.torrents) == {known.hash, new.hash}


async def test_an_activation_whose_filter_leaves_nothing_stays_active_when_read_later(desk, site, api):
    small = release(desk, 1)
    card_id = await card(desk, pending_review=True)
    site.feeds[(await desk.one(Bangumi)).rss_link] = [small]
    site.fail(TimeoutError())
    with checked_entry("api: activate"):
        await api.post(f"/bangumi/{card_id}/activate", json={"filter": "1080p"})
    await later(desk)
    asked = len(site.asked)
    await later(desk)
    row = await desk.one(Bangumi)
    assert not row.pending_review and desk.client.torrents == {}
    assert site.asked[asked:].count(row.rss_link) == 1, "only the feed itself is read again"


async def _added_but_unread(desk, site, api):
    """A new feed whose first read got no answer; the torrent it lists."""
    first = release(desk, 1)
    site.feeds[FEED] = [first]
    site.fail(TimeoutError())
    from module.models import BangumiCandidate

    parsed = BangumiCandidate(official_title="Show", title_raw="Show", season=1, group_name="G", filter="",
                              rss_link=FEED)

    async def link_to_data(*_args):
        return parsed

    with patch.object(rss_api.analyser, "link_to_data", link_to_data), checked_entry("api: add"):
        answer = await api.post("/rss/add", json={"url": FEED, "name": "Show", "aggregate": False})
    assert answer.status_code == 200 and "RSS added" in answer.json()["msg_en"]
    assert "could not be read yet" in answer.json()["msg_en"]
    return first


async def test_a_new_feed_whose_first_read_fails_is_added_and_read_later(desk, site, api):
    first = await _added_but_unread(desk, site, api)

    await later(desk)
    await desk.agree()
    assert set(desk.client.torrents) == {first.hash}


async def test_a_feed_the_owner_disabled_waits_with_the_first_read_it_owes(desk, site, api):
    first = await _added_but_unread(desk, site, api)
    feed = await desk.one(RSSItem)
    with checked_entry("api: disable"):
        assert (await api.patch(f"/rss/disable/{feed.id}")).status_code == 200
    asked = len(site.asked)

    await later(desk)
    assert FEED not in site.asked[asked:] and desk.client.torrents == {}
    assert (await desk.one(Bangumi)).read_owed and await desk.rows(Torrent) == []

    with checked_entry("api: enable"):
        assert (await api.post("/rss/enable/many", json=[feed.id])).status_code == 200
    await later(desk)
    await desk.agree()
    assert set(desk.client.torrents) == {first.hash}


async def test_a_disabled_feed_the_owner_refreshes_gets_its_first_read(desk, site, api):
    await _added_but_unread(desk, site, api)
    feed = await desk.one(RSSItem)
    with checked_entry("api: disable"):
        await api.patch(f"/rss/disable/{feed.id}")

    with checked_entry("api: refresh"):
        assert (await api.post(f"/rss/refresh/{feed.id}")).status_code == 200

    assert (await desk.one(Bangumi)).read_owed is None
    assert len(await desk.rows(Torrent)) == 1


# -------------------------------------------------- 2: download it again


class TestDownloadAgainAsksBeforeItDeletes:
    @pytest.mark.parametrize("why", ["waits for review", "has no link", "is inactive"])
    async def test_what_nothing_would_send_keeps_its_file(self, desk, site, api, why):
        card_id = await desk.show(1)
        async with desk.sessions() as session, serialized(session):
            if why == "has no link":
                await session.execute(update(Torrent).values(url=""))
            else:
                values = {"pending_review": True} if why == "waits for review" else {"active": False}
                await session.execute(update(Bangumi).values(**values))
            await session.commit()
        (row,) = await desk.rows(Torrent)
        before = [(row.id, row.downloaded, row.state, row.picked)]
        files, held = desk.files(), set(desk.client.torrents)

        with checked_entry("api: download"):
            answer = await api.post("/bangumi/torrent/download", params={"torrent_id": row.id})

        assert answer.status_code == 400 and "nothing was changed" in answer.json()["msg_en"], answer.json()
        await refused_nothing_changed(desk, before)
        await later(desk)
        assert (desk.files(), set(desk.client.torrents)) == (files, held)
        assert list((await listed(api, card_id)).values()) == ["stalledUP"]

    async def test_one_sent_and_not_fetched_yet_is_not_called_added(self, desk, site, api):
        await desk.show(1)
        (row,) = await desk.rows(Torrent)
        served = desk.client.served.pop(row.url)
        with checked_entry("api: download"):
            answer = await api.post("/bangumi/torrent/download", params={"torrent_id": row.id})
        assert answer.status_code == 200 and "Successfully" not in answer.json()["msg_en"]
        assert "not confirmed" in answer.json()["msg_en"] and "还没有确认" in answer.json()["msg_zh"]

        desk.client.served[row.url] = served
        await later(desk)
        await desk.agree()


# ------------------------------------ 9: another mind while qBittorrent answers


class TestAnotherMindWhileItIsSent:
    """A disable, a deselect and an edit land while the downloader is asked. A
    delete waits until the send has ended, also one that keeps the files."""

    async def _change(self, desk: Desk, api, what: str, card_id: int) -> None:
        if what in ("disable", "delete"):
            version = (await api.get(f"/bangumi/get/{card_id}")).json()["version"]
            answer = await api.request("DELETE", f"/bangumi/{what}/{card_id}", params={"file": False},
                                       json={"shown": {"cards": {str(card_id): version}}})
            assert answer.status_code == 200, answer.json()
            return
        async with desk.sessions() as session, serialized(session):
            if what == "leave out":
                hashes = [t.hash for t in (await session.execute(select(Torrent))).scalars()]
                await leave_out(session, hashes, card_id, rss_id=None)
            else:
                await session.execute(update(Bangumi).values(path_override="/downloads/Mine"))
            await session.commit()

    async def _refresh(self, monkeypatch, desk, api, call: str, what: str, card_id: int, *,
                       landed: bool = False) -> None:
        """A refresh; ``what`` is another request, made while ``call`` runs."""
        real, made = getattr(desk.qb, call), []

        async def other() -> None:
            with checked_entry(f"api: {what}"):
                await self._change(desk, api, what, card_id)

        async def ask() -> None:
            made.append(asyncio.create_task(other(), context=contextvars.Context()))
            if what != "delete":
                await made[0]

        async def answers(*args, **kwargs):
            now = not made
            if now and not landed:
                await ask()
            result = await real(*args, **kwargs)
            if now and landed:
                await ask()
            return result
        monkeypatch.setattr(desk.qb, call, answers)
        await refresh_all()
        await made[0]

    async def _waiting(self, desk) -> tuple[int, SimpleNamespace]:
        wanted = release(desk, 1)
        card_id = await card(desk)
        await desk.add(Torrent(bangumi_id=card_id, name=wanted.name, url=wanted.url, hash=wanted.hash))
        return card_id, wanted

    @pytest.mark.parametrize("what", ["disable", "leave out"])
    async def test_before_it_was_sent_sends_nothing(self, desk, site, api, monkeypatch, what):
        card_id, wanted = await self._waiting(desk)
        await self._refresh(monkeypatch, desk, api, "held_hashes", what, card_id)
        assert adds(desk) == []
        await later(desk)
        assert adds(desk) == [] and desk.client.torrents == {}
        if what == "leave out":
            assert (await desk.one(Torrent)).state is TorrentState.EXCLUDED
        if what == "disable":
            await desk.enable(card_id)
            await later(desk)
            assert set(desk.client.torrents) == {wanted.hash}

    @pytest.mark.parametrize("sent_again", [False, True], ids=["before it was sent again", "after that was refused"])
    @pytest.mark.parametrize("what", ["disable", "delete", "leave out"])
    async def test_a_first_add_that_lands_late_is_still_removed(
            self, desk, site, api, monkeypatch, what, sent_again):
        """It is still fetching when its files are asked away and the card
        comes back: only a card that wants it makes that fetch wanted."""
        card_id, wanted = await self._waiting(desk)
        served = desk.client.served.pop(wanted.url)
        await refresh_all()
        assert (await desk.act("disable_rule", card_id)).status and (await desk.enable(card_id)).status
        if sent_again:
            with patch.object(desk.qb, "add_torrent", AsyncMock(return_value=False)):
                await refresh_all()
            await self._change(desk, api, what, card_id)
        else:
            await self._refresh(monkeypatch, desk, api, "held_hashes", what, card_id)
            assert len(adds(desk)) == (2 if what == "delete" else 1)
        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        assert desk.client.torrents == {} and desk.files() == []

    async def test_a_first_add_that_lands_after_download_again_was_refused_is_removed(self, desk, site, api):
        _, wanted = await self._waiting(desk)
        served = desk.client.served.pop(wanted.url)
        await refresh_all()
        (row,) = await desk.rows(Torrent)
        with patch.object(desk.qb, "add_torrent", AsyncMock(return_value=False)), checked_entry("api: download"):
            await api.post("/bangumi/torrent/download", params={"torrent_id": row.id})
        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        assert desk.client.torrents == {} and desk.files() == []
        await later(desk)
        await desk.agree()
        assert set(desk.client.torrents) == {wanted.hash}

    async def _sent_again_while_the_first_add_fetches(self, desk) -> tuple[int, SimpleNamespace, object]:
        """The files of a release still fetching were asked away and its card
        is on again; what it gives lands once the test serves it."""
        card_id, wanted = await self._waiting(desk)
        served = desk.client.served.pop(wanted.url)
        await refresh_all()
        assert (await desk.act("disable_rule", card_id)).status and (await desk.enable(card_id)).status
        return card_id, wanted, served

    async def test_a_first_add_is_removed_when_the_new_one_was_refused_and_nothing_answers_after(
            self, desk, site, api, monkeypatch, fails):
        card_id, wanted, served = await self._sent_again_while_the_first_add_fetches(desk)
        real = desk.client.torrents_add
        monkeypatch.setattr(desk.client, "torrents_add", lambda **_: "Fails.")
        fails("torrents_info", LOST, after="torrents_add")
        await refresh_all()
        monkeypatch.setattr(desk.client, "torrents_add", real)
        await self._change(desk, api, "disable", card_id)

        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        await desk.tick()
        assert desk.client.torrents == {} and desk.files() == []

    async def test_a_new_add_refused_because_the_first_one_landed_keeps_that_download(
            self, desk, site, api, monkeypatch):
        """Between the look and the add."""
        _, wanted, served = await self._sent_again_while_the_first_add_fetches(desk)

        def there_already(**_):
            desk.client.served[wanted.url] = served
            desk.client.hold(wanted.url, SEASON)
            return "Fails."
        monkeypatch.setattr(desk.client, "torrents_add", there_already)
        await refresh_all()
        await desk.agree()
        assert set(desk.client.torrents) == {wanted.hash}
        await desk.tick()
        assert desk.files() == ["Show S01E01.mkv"]

    @pytest.mark.parametrize("call", ["torrents_add", "torrents_info"])
    @pytest.mark.parametrize("ends", ["dies", "gets no answer"])
    async def test_what_a_first_add_may_bring_is_known_until_the_new_one_arrived(
            self, desk, site, api, fails, call, ends):
        card_id, wanted, served = await self._sent_again_while_the_first_add_fetches(desk)
        fails(call, Died() if ends == "dies" else LOST, after="" if call == "torrents_add" else "torrents_add")
        if ends == "dies":
            with pytest.raises(Died):
                await refresh_all()
        else:
            await refresh_all()
        assert await desk.rows(DownloaderRemoval) and await desk.rows(DownloaderAdd)

        # It is what the card waits for, whichever add brings it.
        await desk.tick()
        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        await desk.agree()
        assert set(desk.client.torrents) == {wanted.hash} and desk.files() == ["Show S01E01.mkv"]

    @pytest.mark.parametrize("what", ["delete_rule", "disable_rule"])
    async def test_a_first_add_that_lands_after_the_second_one_goes_with_the_card(self, desk, site, api, what):
        """That one add arrived does not say that no other is on its way."""
        card_id, wanted = await self._waiting(desk)
        served = desk.client.served.pop(wanted.url)
        await refresh_all()
        desk.client.served[wanted.url] = served
        with checked_entry("api: download"):
            await api.post("/bangumi/torrent/download", params={"torrent_id": (await desk.one(Torrent)).id})
        assert (await desk.one(Torrent)).downloaded and len(adds(desk)) == 2
        await desk.tick()

        answer = await desk.act(what, card_id)
        assert answer.status and desk.client.torrents == {}
        assert "may still arrive" in answer.msg_en and "可能" in answer.msg_zh

        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        assert desk.client.torrents == {} and desk.files() == []
        await long_after(desk)
        await desk.tick()
        await desk.agree()

    async def test_what_was_perhaps_never_sent_is_not_called_sent(self, desk, site, api, fails):
        """The turn before the add writes it, and AutoBangumi ended there."""
        card_id, _ = await self._waiting(desk)
        fails("torrents_add", Died())
        with pytest.raises(Died):
            await refresh_all()
        assert adds(desk) == []

        answer = await desk.act("delete_rule", card_id)
        assert "may still arrive" in answer.msg_en and "可能" in answer.msg_zh
        assert "was sent" not in answer.msg_en and "已送往" not in answer.msg_zh

    async def test_the_one_add_that_arrived_leaves_nothing_to_wait_for(self, desk, site, api):
        card_id, _ = await self._waiting(desk)
        await refresh_all()
        answer = await desk.act("delete_rule", card_id)
        assert answer.msg_en.endswith("The downloads are removed.")
        await desk.agree()

    async def test_a_download_that_waited_through_a_disable_is_named_once_it_comes(self, desk, site, api):
        """Its files were asked away before it had any."""
        card_id, _ = await self._waiting(desk)
        assert (await desk.act("disable_rule", card_id)).status and (await desk.enable(card_id)).status
        await refresh_all()
        await desk.tick()
        row = await desk.one(Torrent)
        assert row.downloaded and row.renamed_at is not None and desk.files() == ["Show S01E01.mkv"]

    async def test_a_folder_changed_before_it_was_sent_is_the_one_it_goes_to(self, desk, site, api, monkeypatch):
        card_id, _ = await self._waiting(desk)
        await self._refresh(monkeypatch, desk, api, "held_hashes", "move", card_id)
        assert [call[2] for call in adds(desk)] == ["/downloads/Mine"]
        assert (await desk.one(Torrent)).pikpak_cloud_path == "/downloads/Mine"

    @pytest.mark.parametrize("landed", [False, True], ids=["before it lands", "after it landed"])
    @pytest.mark.parametrize("what, fetched", [("delete", "later"), ("leave out", "at once"), ("leave out", "later")])
    async def test_while_the_add_runs_leaves_no_torrent_without_a_card(
            self, desk, site, api, monkeypatch, what, fetched, landed):
        card_id, wanted = await self._waiting(desk)
        served = desk.client.served.pop(wanted.url) if fetched == "later" else None
        await self._refresh(monkeypatch, desk, api, "add_torrent", what, card_id, landed=landed)
        assert len(adds(desk)) == 1
        if served is not None:
            await desk.tick()
            desk.client.served[wanted.url] = served
            desk.client.hold(wanted.url, SEASON)
        await desk.tick()

        assert desk.client.torrents == {} and desk.files() == []
        assert {t.state for t in await desk.rows(Torrent)} <= {TorrentState.EXCLUDED}
        await later(desk)
        assert len(adds(desk)) == 1

    @pytest.mark.parametrize("landed", [False, True], ids=["before it lands", "after it landed"])
    async def test_a_card_disabled_while_the_add_runs_keeps_the_download(
            self, desk, site, api, monkeypatch, landed):
        card_id, wanted = await self._waiting(desk)
        await self._refresh(monkeypatch, desk, api, "add_torrent", "disable", card_id, landed=landed)
        await later(desk)
        await desk.agree()
        assert set(desk.client.torrents) == {wanted.hash} and (await desk.one(Bangumi)).deleted

    async def test_a_torrent_another_card_has_too_stays_when_one_is_deleted(self, desk, site, api, monkeypatch):
        card_id, wanted = await self._waiting(desk)
        async with desk.sessions() as session, serialized(session):
            one = await session.get(Bangumi, card_id)
            other = Bangumi(series_id=one.series_id, group_name="B", filter="", mikan_subgroup_id=7)
            session.add(other)
            await session.flush()
            session.add(Torrent(bangumi_id=other.id, name=wanted.name, url=wanted.url, hash=wanted.hash))
            await session.commit()
        await self._refresh(monkeypatch, desk, api, "add_torrent", "delete", card_id)
        await later(desk)
        await desk.agree()
        assert set(desk.client.torrents) == {wanted.hash}

    @pytest.mark.parametrize("call", ["held_hashes", "add_torrent"])
    async def test_a_delete_asked_while_it_is_sent_keeps_the_files_as_one_after_it_does(
            self, desk, site, api, monkeypatch, call):
        card_id, wanted = await self._waiting(desk)
        await self._refresh(monkeypatch, desk, api, call, "delete", card_id)
        await later(desk)
        assert await desk.rows(Bangumi) == [] and set(desk.client.torrents) == {wanted.hash}
        assert len(adds(desk)) == 1

    async def test_a_download_seen_there_stays_when_its_card_goes_without_its_files(self, desk, site, api):
        card_id = await desk.show(1)
        await self._change(desk, api, "delete", card_id)
        await later(desk)
        assert len(desk.files()) == 1 and len(desk.client.torrents) == 1


# ------------------------------------------------------ 4: a merge


class TestAMergeCarriesThePick:
    async def _two(self, desk, *, other_show: bool = False) -> tuple[int, int, SimpleNamespace]:
        """Cards A (its filter rejects the release) and B (the owner picked
        it), of one show or of two."""
        small = release(desk, 1)
        winner = await card(desk, filter="1080p", mikan_subgroup_id=1)
        async with desk.sessions() as session, serialized(session):
            other = await session.get(Bangumi, winner)
            series_id = other.series_id
            if other_show:
                series = Series(canonical_title="Alias", normalized_title="alias", season=1,
                                root_path=f"{LIBRARY}/Alias")
                session.add(series)
                await session.flush()
                series_id = series.id
            row = Bangumi(series_id=series_id, group_name="B", filter="1080p", rss_link=other.rss_link,
                          rss_id=other.rss_id, mikan_subgroup_id=2)
            session.add(row)
            await session.flush()
            for card_id, picked in ((winner, False), (row.id, True)):
                session.add(Torrent(bangumi_id=card_id, name=small.name, url=small.url, hash=small.hash,
                                    picked=picked))
            await session.commit()
            return winner, row.id, small

    async def _merge(self, api, winner: int, loser: int) -> int:
        with checked_entry("api: merge"):
            answer = await api.post("/bangumi/merge", json={"winner_id": winner, "loser_id": loser})
        assert answer.status_code == 200, answer.json()
        await self._woken()
        return answer.json()["history_id"]

    async def _woken(self) -> None:
        """The settle a merge wakes has ended: a tick skips itself while that
        holds the rename lock."""
        await asyncio.gather(*rename._wake_tasks)

    async def test_a_picked_release_is_still_downloaded_after_the_merge(self, desk, site, api):
        winner, loser, small = await self._two(desk)
        await self._merge(api, winner, loser)
        await later(desk)
        await desk.agree()
        assert set(desk.client.torrents) == {small.hash}
        assert list(await listed(api, winner)) == [small.name]

    @pytest.mark.parametrize("own", [False, True], ids=["the merge's", "its own"])
    async def test_an_undo_takes_back_only_what_the_merge_added(self, desk, site, api, own):
        winner, loser, _ = await self._two(desk)
        if own:
            async with desk.sessions() as session, serialized(session):
                await session.execute(update(Torrent).values(picked=True))
                await session.commit()
        history = await self._merge(api, winner, loser)
        with checked_entry("api: undo"):
            assert (await api.post(f"/merge-history/{history}/undo")).status_code == 200
        assert {t.bangumi_id: t.picked for t in await desk.rows(Torrent)} == {winner: own, loser: True}

    async def test_a_release_the_owner_left_out_of_the_kept_card_stays_out(self, desk, site, api):
        winner, loser, _ = await self._two(desk)
        async with desk.sessions() as session, serialized(session):
            await session.execute(update(Torrent).where(Torrent.bangumi_id == winner)
                                  .values(state=TorrentState.EXCLUDED, downloaded=True))
            await session.commit()
        await self._merge(api, winner, loser)
        await later(desk)
        assert desk.client.torrents == {} and not (await desk.one(Torrent)).picked

    async def _undo(self, api, history: int) -> None:
        with checked_entry("api: undo"):
            assert (await api.post(f"/merge-history/{history}/undo")).status_code == 200
        await self._woken()

    @pytest.mark.parametrize("left_out", [False, True], ids=["it waits", "the owner left it out"])
    async def test_a_download_on_its_way_goes_with_the_kept_card(self, desk, site, api, left_out):
        """Only the card that goes had sent the release."""
        winner, loser, wanted = await self._two(desk)
        served = desk.client.served.pop(wanted.url)
        await refresh_all()
        if left_out:
            async with desk.sessions() as session, serialized(session):
                await leave_out(session, [wanted.hash], winner, rss_id=None)
                await session.commit()
        await self._merge(api, winner, loser)
        if not left_out:
            assert (await desk.act("delete_rule", winner)).status
        assert await desk.rows(DownloaderRemoval) and await desk.rows(DownloaderAdd)

        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        assert desk.client.torrents == {} and desk.files() == []

    async def test_a_download_on_its_way_is_the_kept_cards_once_it_lands(self, desk, site, api):
        winner, loser, wanted = await self._two(desk)
        served = desk.client.served.pop(wanted.url)
        await refresh_all()
        await self._merge(api, winner, loser)
        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        await desk.agree()
        assert len(adds(desk)) == 1 and desk.files() == ["Show S01E01.mkv"]
        assert (await desk.one(Torrent)).bangumi_id == winner

    async def test_a_download_that_is_there_is_the_kept_cards(self, desk, site, api):
        winner, loser, _ = await self._two(desk, other_show=True)
        await refresh_all()
        await desk.tick()
        assert (await desk.one(Torrent, Torrent.bangumi_id == loser)).renamed_at is not None
        assert len(desk.files(f"{LIBRARY}/Alias/Season 1")) == 1 and desk.files() == []

        history = await self._merge(api, winner, loser)
        await desk.tick()
        await desk.agree()
        row = await desk.one(Torrent)
        assert (row.bangumi_id, row.downloaded, row.renamed_at is None) == (winner, True, False)
        assert len(desk.files()) == 1 and desk.files(f"{LIBRARY}/Alias/Season 1") == []

        await self._undo(api, history)
        await desk.tick()
        rows = {t.bangumi_id: t for t in await desk.rows(Torrent)}
        assert {card: (t.downloaded, t.renamed_at is None) for card, t in rows.items()} == {
            winner: (False, True), loser: (True, False)}
        assert len(desk.files(f"{LIBRARY}/Alias/Season 1")) == 1 and desk.files() == []
        assert rows[loser].rename_status is RenameStatus.DONE

    async def test_an_undo_gives_a_download_on_its_way_back(self, desk, site, api):
        winner, loser, wanted = await self._two(desk)
        served = desk.client.served.pop(wanted.url)
        await refresh_all()
        await self._undo(api, await self._merge(api, winner, loser))
        rows = {t.bangumi_id: (t.state, t.pikpak_cloud_path) for t in await desk.rows(Torrent)}
        assert rows == {winner: (TorrentState.PENDING, None), loser: (TorrentState.DOWNLOADING, SEASON)}

        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        assert (await desk.one(Torrent, Torrent.bangumi_id == loser)).downloaded

    async def test_an_undo_gives_back_a_download_that_landed_meanwhile(self, desk, site, api):
        winner, loser, wanted = await self._two(desk, other_show=True)
        served = desk.client.served.pop(wanted.url)
        await refresh_all()
        history = await self._merge(api, winner, loser)
        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, f"{LIBRARY}/Alias/Season 1")
        await desk.tick()
        assert (await desk.one(Torrent)).downloaded and desk.files() != []

        await self._undo(api, history)
        await desk.tick()
        assert {t.bangumi_id: t.downloaded for t in await desk.rows(Torrent)} == {winner: False, loser: True}
        await desk.agree()

    async def test_an_undo_gives_back_no_download_that_went_meanwhile(self, desk, site, api):
        winner, loser, wanted = await self._two(desk)
        await refresh_all()
        await desk.tick()
        history = await self._merge(api, winner, loser)
        assert (await desk.act("disable_rule", winner)).status
        await desk.tick()
        assert desk.client.torrents == {}

        await self._undo(api, history)
        assert [t.downloaded for t in await desk.rows(Torrent)] == [False, False]
        await later(desk)
        assert set(desk.client.torrents) == {wanted.hash} and desk.files() == ["Show S01E01.mkv"]
        assert (await desk.one(Torrent, Torrent.bangumi_id == loser)).downloaded


# --------------------------------------- 5, 7 and 8: a collect, saved or not


async def collect(desk: Desk, api, *releases, saved: bool) -> httpx.Response:
    data = {"official_title": "Show", "title_raw": "Show", "season": 1, "filter": "", "save_path": SEASON}
    if saved:
        row = (await desk.rows(Bangumi))[0] if await desk.rows(Bangumi) else None
        if row is None:
            await card(desk)
            row = await desk.one(Bangumi)
        data |= {"id": row.id, "version": row.version}
    search = MagicMock()
    search.return_value.__enter__.return_value.search_season.return_value = list(releases)
    with patch("module.searcher.SearchTorrent", search), checked_entry("api: collect"):
        answer = await api.post("/rss/collect", json=data)
    answer.extensions["search"] = search
    return answer


SAVED = pytest.mark.parametrize("saved", [True, False], ids=["a saved show", "a show not saved"])


@SAVED
class TestACollect:
    async def test_is_not_completed_before_the_downloader_has_it(self, desk, site, api, saved):
        wanted = release(desk, 1, served=False)
        answer = await collect(desk, api, wanted, saved=saved)
        said = answer.json()
        assert answer.status_code == 200 and "completed" not in said["msg_en"] and "完成" not in said["msg_zh"]
        assert said["data"] == {"waiting": 1}

        desk.client.serve(wanted.url, [(wanted.name, wanted.name.encode())])
        await later(desk)
        assert {h: t.folder for h, t in desk.client.torrents.items()} == {wanted.hash: SEASON}
        assert (await desk.one(Torrent)).downloaded
        assert "already in download client" in (await collect(desk, api, wanted, saved=saved)).json()["msg_en"] or (
            await desk.one(Torrent)).downloaded

    @pytest.mark.parametrize("call", [c for c in CALLS if "old files" not in c])
    @pytest.mark.parametrize("ends", ["dies", "times out", "is refused"])
    async def test_ends_held_whatever_call_fails(self, desk, site, api, fails, monkeypatch, saved, call, ends):
        wanted = release(desk, 1), release(desk, 2)
        if ends == "is refused":
            real, left = desk.client.torrents_add, [1]

            def once(**kwargs):
                if left[0]:
                    left[0] = 0
                    return "Fails."
                return real(**kwargs)
            monkeypatch.setattr(desk.client, "torrents_add", once)
        else:
            fails(error=Died() if ends == "dies" else LOST, **CALLS[call])
        if ends == "dies":
            with pytest.raises(Died):
                await collect(desk, api, *wanted, saved=saved)
        else:
            said = (await collect(desk, api, *wanted, saved=saved)).json()
            assert "completed" not in said["msg_en"]
            # Only the first was refused, or its answer lost and it was read
            # back there; no answer ends the send.
            one = ends == "is refused" or call == "after the add"
            assert said["data"] == {"waiting": 1 if one else 2}

        await later(desk)
        assert {h: t.folder for h, t in desk.client.torrents.items()} == {r.hash: SEASON for r in wanted}
        assert [t.downloaded for t in await desk.rows(Torrent)] == [True, True]

    async def test_a_search_that_times_out_says_nothing_changed(self, desk, site, api, saved):
        search = MagicMock()
        search.return_value.__enter__.return_value.search_season.side_effect = TimeoutError()
        data = {"official_title": "Show", "title_raw": "Show", "season": 1, "filter": ""}
        if saved:
            await card(desk)
            row = await desk.one(Bangumi)
            data |= {"id": row.id, "version": row.version}
        with patch("module.searcher.SearchTorrent", search), checked_entry("api: collect"):
            answer = await api.post("/rss/collect", json=data)
        assert answer.status_code == 502 and "nothing was changed" in answer.json()["msg_en"]
        assert await desk.rows(Torrent) == []

    async def test_a_link_with_no_hash_is_downloaded_only_once_it_is_seen_there(self, desk, site, api, saved):
        name, url = "[G] Show - 01 [1080p].mkv", "https://nyaa.invalid/download/1.torrent"
        site.files[url], info_hash = make_torrent([(name, name.encode())])
        plain = SimpleNamespace(name=name, url=url, homepage="", hash=None)
        said = (await collect(desk, api, plain, saved=saved)).json()
        assert "completed" not in said["msg_en"] and said["data"] == {"waiting": 1}
        await later(desk)
        assert desk.client.torrents == {}
        row = await desk.one(Torrent)
        assert (row.hash, row.downloaded) == (info_hash, False)

        desk.client.serve(url, [(name, name.encode())])
        await later(desk)
        assert set(desk.client.torrents) == {info_hash} and (await desk.one(Torrent)).downloaded
        await collect(desk, api, plain, saved=saved)
        assert len(await desk.rows(Torrent)) == 1, "one release, one row"

    async def test_a_link_whose_torrent_cannot_be_read_is_not_sent_and_says_so(self, desk, site, api, saved):
        name, url = "[G] Show - 01 [1080p].mkv", "https://nyaa.invalid/download/1.torrent"
        desk.client.serve(url, [(name, name.encode())])
        plain = SimpleNamespace(name=name, url=url, homepage="", hash=None)
        said = (await collect(desk, api, plain, saved=saved)).json()
        assert "cannot tell which" in said["msg_en"] and "无法确认" in said["msg_zh"]
        await later(desk)
        assert adds(desk) == [] and not (await desk.one(Torrent)).downloaded

        site.files[url], info_hash = make_torrent([(name, name.encode())])
        await later(desk)
        assert set(desk.client.torrents) == {info_hash} and (await desk.one(Torrent)).downloaded


class TestEachTorrentHasAnAnswerOfItsOwn:
    async def test_one_refused_link_makes_no_other_one_unsent(self, desk, site, api):
        """From 5.2 on qBittorrent counts what it refused of an add and does
        not say which."""
        desk.client.version = "5.3.2"
        slow, bad = release(desk, 1), release(desk, 2)
        served = desk.client.served.pop(slow.url)
        bad.url = "ftp://example.test/bad.torrent"
        await collect(desk, api, slow, bad, saved=True)
        assert {t.url: t.state for t in await desk.rows(Torrent)} == {
            slow.url: TorrentState.DOWNLOADING, bad.url: TorrentState.PENDING}

        assert (await desk.act("delete_rule", (await desk.one(Bangumi)).id)).status
        desk.client.served[slow.url] = served
        desk.client.hold(slow.url, SEASON)
        await desk.tick()
        assert desk.client.torrents == {} and desk.files() == []

    async def test_a_season_is_one_add_per_torrent_and_two_looks(self, desk, site, api):
        season = [release(desk, episode) for episode in range(1, 25)]
        asked = _counted(desk)
        said = (await collect(desk, api, *season, saved=True)).json()
        assert "completed" in said["msg_en"]
        assert [call[1] for call in adds(desk)] == [(r.url,) for r in season]
        assert asked == {"torrents_add": 24, "torrents_info": 2}

    async def test_an_outage_in_a_season_costs_one_add_and_one_look(self, desk, site, api, fails):
        season = [release(desk, episode) for episode in range(1, 25)]
        asked = _counted(desk, dies_after=9)
        said = (await collect(desk, api, *season, saved=True)).json()
        assert said["data"] == {"waiting": 24} and "not confirmed 24 torrents" in said["msg_en"]
        # The list, nine adds, one with no answer, and one look after it.
        assert asked == {"torrents_add": 10, "torrents_info": 2}
        states = [t.state for t in await desk.rows(Torrent)]
        assert (states.count(TorrentState.DOWNLOADING), states.count(TorrentState.PENDING)) == (10, 14)

    async def test_a_refresh_during_an_outage_asks_once_not_once_per_torrent(self, desk, site, api):
        season = [release(desk, episode) for episode in range(1, 25)]
        card_id = await card(desk)
        for r in season:
            await desk.add(Torrent(bangumi_id=card_id, name=r.name, url=r.url, hash=r.hash))
        asked = _counted(desk, dies_after=0)
        await refresh_all()
        assert asked == {"torrents_info": 1}
        assert {t.state for t in await desk.rows(Torrent)} == {TorrentState.PENDING}


def _counted(desk: Desk, *, dies_after: int | None = None) -> dict[str, int]:
    """How often the client is asked, by method. ``dies_after``: it answers no
    call any more once it took that many adds."""
    asked: dict[str, int] = {}

    def count(method: str):
        real = getattr(desk.client, method)

        def call(*args, **kwargs):
            asked[method] = asked.get(method, 0) + 1
            if dies_after is not None and len(adds(desk)) >= dies_after:
                raise LOST
            return real(*args, **kwargs)
        return call
    for method in ("torrents_add", "torrents_info", "torrents_delete"):
        setattr(desk.client, method, count(method))
    return asked


class TestACardTakesOverWhatWasCollectedWithoutIt:
    """One torrent, one row: the card's, once the card has it."""

    async def _gone_with_the_card(self, desk) -> None:
        assert (await desk.act("delete_rule", (await desk.one(Bangumi)).id)).status
        await desk.tick()
        assert desk.client.torrents == {} and desk.files() == []
        assert await desk.rows(Torrent) == [], "no row calls a file downloaded that is gone"

    async def test_when_it_gets_the_same_torrent(self, desk, site, api):
        wanted = release(desk, 1)
        await collect(desk, api, wanted, saved=False)
        said = (await collect(desk, api, wanted, saved=True)).json()
        assert "already in download client" in said["msg_en"], said
        row = await desk.one(Torrent)
        assert (row.bangumi_id, row.downloaded, row.pikpak_cloud_path) == (
            (await desk.one(Bangumi)).id, True, SEASON)
        await desk.tick()
        await desk.agree()
        assert desk.files() == ["Show S01E01.mkv"]
        await self._gone_with_the_card(desk)

    async def test_when_it_was_still_on_its_way(self, desk, site, api):
        wanted = release(desk, 1)
        served = desk.client.served.pop(wanted.url)
        await collect(desk, api, wanted, saved=False)
        await collect(desk, api, wanted, saved=True)
        desk.client.served[wanted.url] = served
        desk.client.hold(wanted.url, SEASON)
        await desk.tick()
        await desk.agree()
        assert (await desk.one(Torrent)).bangumi_id == (await desk.one(Bangumi)).id
        await self._gone_with_the_card(desk)

    async def test_when_the_card_had_it_first(self, desk, site, api):
        wanted = release(desk, 1)
        await collect(desk, api, wanted, saved=True)
        said = (await collect(desk, api, wanted, saved=False)).json()
        assert "already in download client" in said["msg_en"], said
        await self._gone_with_the_card(desk)

    @pytest.mark.parametrize("named", [True, False], ids=["a link that names it", "a plain link"])
    async def test_what_a_card_has_stays_its_one_row(self, desk, site, api, named):
        """A collect of a show not saved, of a release the card has already."""
        wanted = release(desk, 1)
        await collect(desk, api, wanted, saved=True)
        if not named:
            url = "https://nyaa.invalid/download/1.torrent"
            site.files[url], info_hash = make_torrent([(wanted.name, wanted.name.encode())])
            assert info_hash == wanted.hash
            wanted = SimpleNamespace(name=wanted.name, url=url, homepage="", hash=None)
        said = (await collect(desk, api, wanted, saved=False)).json()

        row = await desk.one(Torrent)
        assert (row.bangumi_id, row.downloaded) == ((await desk.one(Bangumi)).id, True)
        assert len(adds(desk)) == 1
        assert "on a saved card already" in said["msg_en"] and "已保存的番剧卡片" in said["msg_zh"], said
        assert "already in download client" in said["msg_en"]
        await later(desk)
        await desk.agree()
        await self._gone_with_the_card(desk)

    async def _asked_for_by_a_card(self, desk, api, *, link: str | None = None) -> SimpleNamespace:
        """A card sent a release whose link gives nothing. The same one with a
        link that does (``link``, else the card's own from now on)."""
        wanted = release(desk, 1)
        served = desk.client.served.pop(wanted.url)
        await collect(desk, api, wanted, saved=True)
        assert desk.client.torrents == {}
        wanted.url = link or wanted.url
        desk.client.served[wanted.url] = served
        return wanted

    @pytest.mark.parametrize("enabled", [True, False], ids=["the card is on", "the card is off"])
    async def test_what_a_card_only_waits_for_is_collected_by_its_own_link(self, desk, site, api, enabled):
        """The card's row stood for it: the link that works was dropped, and
        the one that gives nothing sent again for ever, or, of a card that is
        off, never."""
        wanted = await self._asked_for_by_a_card(desk, api, link="https://example.test/works.torrent")
        if not enabled:
            assert (await desk.act("disable_rule", (await desk.one(Bangumi)).id, False)).status
        said = (await collect(desk, api, wanted, saved=False)).json()

        assert set(desk.client.torrents) == {wanted.hash}
        row = await desk.one(Torrent)
        assert (row.bangumi_id, row.downloaded) == ((await desk.one(Bangumi)).id, True)
        assert "on a saved card already" in said["msg_en"], said
        await later(desk)
        await desk.agree()
        await self._gone_with_the_card(desk)

    async def test_the_collect_goes_on_when_its_link_gives_nothing_at_first(self, desk, site, api):
        wanted = await self._asked_for_by_a_card(desk, api, link="https://example.test/late.torrent")
        served = desk.client.served.pop(wanted.url)
        assert (await desk.act("disable_rule", (await desk.one(Bangumi)).id, False)).status
        said = (await collect(desk, api, wanted, saved=False)).json()
        assert "has not confirmed 1 torrents yet" in said["msg_en"], said
        assert "on a saved card already" not in said["msg_en"], said

        desk.client.served[wanted.url] = served
        await later(desk)
        await later(desk)
        assert set(desk.client.torrents) == {wanted.hash}

    @pytest.mark.parametrize("act, args", [("delete_rule", (True,)), ("disable_rule", (True,))],
                             ids=["deleted", "disabled with files"])
    async def test_a_card_that_never_had_it_leaves_it_to_the_collect(self, desk, site, api, act, args):
        """Both are on their way when the card goes: what it gives up is the
        collect's alone."""
        wanted = await self._asked_for_by_a_card(desk, api, link="https://example.test/late.torrent")
        served = desk.client.served.pop(wanted.url)
        await collect(desk, api, wanted, saved=False)
        assert (await desk.act(act, (await desk.one(Bangumi)).id, *args)).status

        desk.client.served[wanted.url] = served
        await later(desk)
        await later(desk)
        assert set(desk.client.torrents) == {wanted.hash}
        assert [t.bangumi_id for t in await desk.rows(Torrent, Torrent.downloaded.is_(True))] == [None]

    async def test_a_release_the_card_put_away_is_collected(self, desk, site, api):
        """The card's row says that nothing sends it again, not that it is there."""
        wanted = release(desk, 1)
        await collect(desk, api, wanted, saved=True)
        await desk.tick()
        async with desk.sessions() as session, serialized(session):
            owed = await remove_put_away(session, await session.get(Torrent, (await desk.one(Torrent)).id))
            await session.commit()
        async with desk.sessions() as session:
            await finish_removal(session, desk.qb, owed)
        assert desk.client.torrents == {}

        await collect(desk, api, wanted, saved=False)
        assert set(desk.client.torrents) == {wanted.hash}
        assert {t.bangumi_id is None for t in await desk.rows(Torrent)} == {True, False}

        # It is none of the card's, which goes without it.
        assert (await desk.act("delete_rule", (await desk.one(Bangumi)).id)).status
        await later(desk)
        assert set(desk.client.torrents) == {wanted.hash} and len(desk.files()) == 1

    async def test_nor_does_it_come_to_the_card_that_card_is_merged_into(self, desk, site, api, monkeypatch):
        """That it was put away was written on its episode alone, which the
        merge takes it out of: the card took the collect and its file along."""
        monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")
        loser, winner = await desk.show(1), await desk.show(title="Alias")
        wanted = release(desk, 1, group="Other")
        await desk.add(Torrent(bangumi_id=loser, name=wanted.name, url=wanted.url, hash=wanted.hash))
        await desk.download()
        held = await desk.one(SlotMember, SlotMember.hold_reason.is_not(None))
        assert (await desk.keep_current(held.slot_id, held.id)).status_code == 200
        await collect(desk, api, wanted, saved=False)
        async with desk.sessions() as s:
            await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
        await later(desk)

        assert (await desk.act("delete_rule", winner)).status
        await later(desk)
        assert set(desk.client.torrents) == {wanted.hash}
        assert [t.bangumi_id for t in await desk.rows(Torrent)] == [None]

    async def test_the_card_knows_the_folder_the_collect_sent_it_to(self, desk, site, api):
        """Either send may bring it. The card named its own folder alone, and
        left the torrent as the owner's once it had no category."""
        card_id = await desk.show(title="Elsewhere")
        wanted = await self._asked_for_by_a_card(desk, api, link="https://example.test/works.torrent")
        assert (await desk.act("disable_rule", card_id, False)).status
        await collect(desk, api, wanted, saved=False)
        desk.client.torrents[wanted.hash].category = ""

        assert (await desk.act("delete_rule", card_id)).status
        await later(desk)
        assert desk.client.torrents == {}

    async def test_but_not_while_the_card_never_had_it(self, desk, site, api):
        """The card is off, so only the collect downloaded the release."""
        wanted = release(desk, 1)
        card_id = await card(desk)
        await desk.add(Torrent(bangumi_id=card_id, name=wanted.name, url=wanted.url, hash=wanted.hash))
        assert (await desk.act("disable_rule", card_id, False)).status
        await collect(desk, api, wanted, saved=False)
        assert set(desk.client.torrents) == {wanted.hash}

        assert (await desk.act("delete_rule", card_id)).status
        await desk.tick()
        assert set(desk.client.torrents) == {wanted.hash}
        assert (await desk.one(Torrent)).bangumi_id is None


async def test_the_same_torrent_under_a_plain_link_is_one_row(desk, site, api):
    name, url = "[G] Show - 01 [1080p].mkv", "https://nyaa.invalid/download/1.torrent"
    known = release(desk, 1)
    assert name == known.name
    site.files[url], info_hash = make_torrent([(name, name.encode())])
    assert info_hash == known.hash
    plain = SimpleNamespace(name=name, url=url, homepage="", hash=None)
    said = (await collect(desk, api, known, plain, saved=True)).json()
    assert "completed" in said["msg_en"], said
    row = await desk.one(Torrent)
    assert (row.url, row.downloaded) == (known.url, True)


async def test_downloading_a_link_with_no_hash_again_replaces_what_is_held(desk, site, api):
    """A row an older program marked downloaded on "Ok."."""
    name, url = "[G] Show - 01 [1080p].mkv", "https://nyaa.invalid/download/1.torrent"
    card_id = await card(desk)
    row_id = await desk.add(Torrent(bangumi_id=card_id, name=name, url=url, hash=None, downloaded=True))
    with checked_entry("api: download"):
        answer = await api.post("/bangumi/torrent/download", params={"torrent_id": row_id})
    assert answer.status_code == 502 and "nothing was changed" in answer.json()["msg_en"]
    assert (await desk.one(Torrent)).downloaded and adds(desk) == []

    site.files[url], info_hash = make_torrent([(name, name.encode())])
    desk.client.serve(url, [(name, name.encode())])
    with checked_entry("api: download"):
        answer = await api.post("/bangumi/torrent/download", params={"torrent_id": row_id})
    assert answer.status_code == 200, answer.json()
    await later(desk)
    await desk.agree()
    assert set(desk.client.torrents) == {info_hash}


async def test_with_pikpak_a_show_not_saved_is_refused_before_anything_is_stored(desk, site, api, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    answer = await collect(desk, api, release(desk, 1), saved=False)
    said = answer.json()
    assert answer.status_code == 400 and "Subscribe" in said["msg_en"] and "请先订阅" in said["msg_zh"]
    answer.extensions["search"].assert_not_called()
    assert await desk.rows(Torrent) == [] and adds(desk) == []


async def test_a_magnet_names_its_torrent_in_either_spelling():
    import base64

    from module.domain.torrent_manifest import info_hash_in

    info_hash = "0123456789abcdef0123456789abcdef01234567"
    base32 = base64.b32encode(bytes.fromhex(info_hash)).decode()
    for link in (f"magnet:?xt=urn:btih:{info_hash.upper()}&tr=x", f"magnet:?xt=urn:btih:{base32}&dn=y",
                 f"https://mikanani.me/Download/20260101/{info_hash}.torrent"):
        assert info_hash_in(link) == info_hash
    for link in ("https://nyaa.si/download/1.torrent", "magnet:?xt=urn:btmh:1220abcd", ""):
        assert info_hash_in(link) is None


async def test_the_folder_of_a_collect_is_the_rows_until_it_is_held(desk, site, api, fails):
    """A sent row that never arrived used to lose its folder."""
    wanted = release(desk, 1, served=False)
    await collect(desk, api, wanted, saved=False)
    for _ in range(2):
        await later(desk)
        (folder,) = await _folders(desk)
        assert folder == SEASON == f"{LIBRARY}/Show/Season 1"
    assert len(adds(desk)) >= 2


async def _folders(desk: Desk) -> list:
    async with desk.sessions() as session:
        return list((await session.execute(select(Torrent.pikpak_cloud_path))).scalars())
