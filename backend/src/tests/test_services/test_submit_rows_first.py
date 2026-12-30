"""Every way to download writes its rows first, then sends
(``services/download_submit.py``). Whatever the downloader does after that, a
wanted torrent ends held or waiting to be sent, and qBittorrent holds no
torrent without a row. An owner's pick survives all of it.

The real services and the real adapter run over ``FakeClient``; a tick is the
rename job."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from module.api.middleware.auth import get_current_user
from module.api.v1 import bangumi as bangumi_api
from module.concurrency.mutation import checked_entry, serialized
from module.database.engine import get_db_session
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import MemberFileState, SlotMember
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.models import BangumiCandidate
from module.repositories.rss import RSSRepository
from module.scheduler.jobs import rss_refresh
from module.services import bangumi_download, bangumi_rules
from module.services.collector import SeasonCollectorService
from module.services.shown import Shown
from tests.fake_qbittorrent import make_torrent
from tests.shown_helpers import shown_of
from tests.test_services import test_downloader_removal as removal
from tests.test_services.test_downloader_removal import LIBRARY, LOST, Desk, Died

desk, fails = removal.desk, removal.fails

pytestmark = pytest.mark.asyncio

FEED = "https://mikanani.me/RSS/Bangumi?bangumiId=1&subgroupid=2"
"""A season feed, as a backfill needs; every read of it is patched."""


def release(desk: Desk, episode: int, *, group: str = "G", served: bool = True) -> SimpleNamespace:
    """A release as the feed lists it."""
    name = f"[{group}] Show - {episode:02} [1080p].mkv"
    url = f"https://example.test/{group}-{episode}.torrent"
    files = [(name, name.encode())]
    info_hash = desk.client.serve(url, files) if served else make_torrent(files)[1]
    return SimpleNamespace(name=name, url=url, homepage="", hash=info_hash)


def listing(*releases, unread: bool = False):
    """The card's feed, as ``download_bangumi`` reads it."""
    content = patch("module.services.rss_engine.RequestContent", **({"side_effect": TimeoutError()} if unread else {}))
    mock = content.start()
    if not unread:
        mock.return_value.__enter__.return_value.get_torrents.return_value = list(releases)
    return content


async def card(desk: Desk, *, filter: str = "", **columns) -> int:
    """A card with a feed and no torrent yet."""
    async with desk.sessions() as session:
        series = Series(canonical_title="Show", normalized_title="show", season=1, root_path=f"{LIBRARY}/Show")
        source = RSSItem(url=FEED, name="Show")
        session.add_all([series, source])
        await session.flush()
        row = Bangumi(series_id=series.id, group_name="G", filter=filter, rss_link=FEED, rss_id=source.id,
                      **columns)
        session.add(row)
        await session.commit()
        return row.id


async def rows(desk: Desk) -> dict[str, Torrent]:
    return {t.hash: t for t in await desk.rows(Torrent) if t.state is not TorrentState.EXCLUDED}


async def long_after(desk: Desk) -> None:
    """What was sent was sent long ago."""
    async with desk.sessions() as session:
        await session.execute(update(Torrent).values(updated_at=datetime(2026, 1, 1)))
        await session.commit()


async def heal(desk: Desk) -> None:
    """The downloader answers again; two ticks and a refresh."""
    await long_after(desk)
    await desk.tick()
    await desk.refresh()
    await desk.tick()


async def agree(desk: Desk, *wanted: SimpleNamespace) -> None:
    """Every wanted release is held and downloaded; qBittorrent holds no
    torrent without a row."""
    stored = await rows(desk)
    assert set(desk.client.torrents) <= set(stored)
    assert {r.hash for r in wanted} == set(desk.client.torrents) == {h for h, t in stored.items() if t.downloaded}


async def backfill(desk: Desk, *releases):
    card_id = await card(desk)
    feed = listing(*releases)
    try:
        async with desk.sessions() as session:
            with checked_entry("api: backfill"):
                return await bangumi_download.backfill_from_source(session, card_id)
    finally:
        feed.stop()


async def activate(desk: Desk, *releases):
    card_id = await card(desk, pending_review=True)
    async with desk.sessions() as session, serialized(session):
        for r in releases:
            session.add(Torrent(bangumi_id=card_id, name=r.name, url=r.url, hash=r.hash))
        await session.commit()
    feed = listing(*releases)
    try:
        async with desk.sessions() as session:
            with checked_entry("api: activate"):
                return await bangumi_download.activate_pending(session, card_id, "", None, None)
    finally:
        feed.stop()


async def subscribe(desk: Desk, *releases, included=(), unread: bool = False):
    data = BangumiCandidate(official_title="Show", title_raw="Show", season=1, group_name="G",
                            filter="720p", rss_link=FEED)
    feed = listing(*releases, unread=unread)
    try:
        async with desk.sessions() as session:
            with checked_entry("api: subscribe"):
                return await SeasonCollectorService.subscribe_season(
                    session, desk.qb, data, included_hashes=list(included), shown=Shown())
    finally:
        feed.stop()


async def collect(desk: Desk, *releases):
    card_id = await card(desk)
    async with desk.sessions() as session:
        row = await session.get(Bangumi, card_id)
        data = BangumiCandidate(id=card_id, official_title="Show", title_raw="Show", season=1, rss_link=FEED,
                                rss_id=row.rss_id, version=row.version)
    with patch("module.searcher.SearchTorrent") as search:
        search.return_value.__enter__.return_value.search_season.return_value = list(releases)
        async with desk.sessions() as session:
            with checked_entry("api: collect"):
                return await SeasonCollectorService.collect_season(session, desk.qb, data)


async def refresh(desk: Desk, *releases):
    card_id = await card(desk)
    async with desk.sessions() as session, serialized(session):
        for r in releases:
            session.add(Torrent(bangumi_id=card_id, name=r.name, url=r.url, hash=r.hash))
        await session.commit()
    await desk.refresh()


ACTIONS = {"backfill": backfill, "activate": activate, "subscribe": subscribe, "collect": collect,
           "refresh": refresh}

MOMENTS = {
    "the list is unread": dict(method="torrents_info", error=LOST),
    "the add is lost on the way": dict(method="torrents_add", error=LOST),
    "the answer of the add is lost": dict(method="torrents_add", error=LOST, landed=True),
    "the process dies before the add": dict(method="torrents_add", error=Died()),
    "the process dies after the add": dict(method="torrents_add", error=Died(), landed=True),
    "the process dies reading back": dict(method="torrents_info", error=Died(), after="torrents_add"),
    "the answer of the read back is lost": dict(method="torrents_info", error=LOST, after="torrents_add"),
}


class TestWhateverTheDownloaderDoes:
    """P12, P14 and P16."""

    @pytest.mark.parametrize("action", ACTIONS)
    @pytest.mark.parametrize("moment", MOMENTS)
    async def test_every_wanted_torrent_ends_held(self, desk, fails, action, moment):
        releases = release(desk, 1), release(desk, 2)
        fails(**MOMENTS[moment])
        try:
            await ACTIONS[action](desk, *releases)
        except Died:
            pass
        # Rows first: nothing is in qBittorrent that no row names.
        assert set(desk.client.torrents) <= set(await rows(desk))
        assert {r.hash for r in releases} <= set(await rows(desk))

        await heal(desk)
        await agree(desk, *releases)

    @pytest.mark.parametrize("action", ACTIONS)
    async def test_a_refused_add_waits_and_is_sent_again(self, desk, monkeypatch, action):
        releases = release(desk, 1), release(desk, 2)
        real = desk.client.torrents_add
        monkeypatch.setattr(desk.client, "torrents_add", lambda **_: "Fails.")
        await ACTIONS[action](desk, *releases)
        assert [t.downloaded for t in (await rows(desk)).values()] == [False, False]
        assert [t.state for t in (await rows(desk)).values()] == [TorrentState.PENDING] * 2

        monkeypatch.setattr(desk.client, "torrents_add", real)
        await desk.refresh()
        await agree(desk, *releases)

    async def test_an_answer_never_counts_a_card_whose_torrents_wait(self, desk, monkeypatch):
        releases = release(desk, 1), release(desk, 2)
        monkeypatch.setattr(desk.client, "torrents_add", lambda **_: "Fails.")
        data = BangumiCandidate(official_title="Show", title_raw="Show", season=1, group_name="G",
                                filter="", rss_link=FEED)
        feed = listing(*releases)
        try:
            async with desk.sessions() as session:
                feed_row = await RSSRepository(session).create({"url": FEED, "name": "Show"})
                await session.commit()
                shown = await shown_of(session, feeds=[feed_row.id])
                with checked_entry("api: batch"):
                    answer = await SeasonCollectorService.subscribe_batch(
                        session, desk.qb, [data], feed_row.id, shown=shown)
        finally:
            feed.stop()
        assert answer.status and "Successfully subscribed" not in answer.msg_en
        assert "not confirmed 2 torrents" in answer.msg_en and "2 个种子" in answer.msg_zh
        assert answer.data == {"waiting": 2}

    async def test_an_answer_never_counts_a_card_that_got_nothing(self, desk):
        """P12: the feed lists nothing for it."""
        data = BangumiCandidate(official_title="Show", title_raw="Show", season=1, group_name="G",
                                filter="", rss_link=FEED)
        feed = listing()
        try:
            async with desk.sessions() as session:
                feed_row = await RSSRepository(session).create({"url": FEED, "name": "Show"})
                await session.commit()
                shown = await shown_of(session, feeds=[feed_row.id])
                with checked_entry("api: batch"):
                    answer = await SeasonCollectorService.subscribe_batch(
                        session, desk.qb, [data], feed_row.id, shown=shown)
        finally:
            feed.stop()
        assert "Successfully subscribed" not in answer.msg_en and "nothing downloaded: Show" in answer.msg_en
        assert "没有下载任何内容：Show" in answer.msg_zh
        assert not (await desk.one(Bangumi)).eps_collect

    async def test_a_url_that_is_never_fetched_is_sent_again_after_the_grace(self, desk):
        """P14: up to 5.1 qBittorrent answers "Ok." before it fetches."""
        wanted = release(desk, 1, served=False)
        await backfill(desk, wanted)
        (row,) = (await rows(desk)).values()
        assert not row.downloaded and desk.client.torrents == {}
        sent = [c for c in desk.client.calls if c[0] == "add"]

        await desk.refresh()
        await desk.tick()
        assert [c for c in desk.client.calls if c[0] == "add"] == sent  # still on the way

        desk.client.serve(wanted.url, [(wanted.name, wanted.name.encode())])
        await heal(desk)
        assert len([c for c in desk.client.calls if c[0] == "add"]) == 2
        (row,) = (await rows(desk)).values()
        assert row.downloaded and list(desk.client.torrents) == [row.hash]

    async def test_a_torrent_already_held_is_not_sent_again(self, desk):
        wanted = release(desk, 1)
        desk.client.hold(wanted.url, f"{LIBRARY}/Show/Season 1")
        await backfill(desk, wanted)
        assert [c for c in desk.client.calls if c[0] == "add"] == []
        await agree(desk, wanted)


class TestAPickSurvives:
    """P12: a torrent the owner chose by hand is dropped by no filter."""

    def chosen(self, desk) -> tuple[SimpleNamespace, SimpleNamespace]:
        plain = release(desk, 1)
        small = SimpleNamespace(name="[G] Show - 02 [720p].mkv", url="https://example.test/720.torrent",
                                homepage="", hash=desk.client.serve("https://example.test/720.torrent",
                                                                    [("s.mkv", b"s")]))
        return plain, small

    async def test_a_subscribe_pick_through_a_refused_add(self, desk, monkeypatch):
        plain, small = self.chosen(desk)
        real = desk.client.torrents_add
        monkeypatch.setattr(desk.client, "torrents_add", lambda **_: "Fails.")
        await subscribe(desk, plain, small, included=[small.hash])
        monkeypatch.setattr(desk.client, "torrents_add", real)
        await desk.refresh()
        await agree(desk, plain, small)

    async def test_an_activation_pick_when_the_feed_cannot_be_read(self, desk):
        plain, small = self.chosen(desk)
        card_id = await card(desk, pending_review=True)
        async with desk.sessions() as session, serialized(session):
            for r in (plain, small):
                session.add(Torrent(bangumi_id=card_id, name=r.name, url=r.url, hash=r.hash))
            await session.commit()
        feed = listing(unread=True)
        try:
            async with desk.sessions() as session:
                with checked_entry("api: activate"), pytest.raises(TimeoutError):
                    await bangumi_download.activate_pending(session, card_id, "720p", [small.hash], None)
        finally:
            feed.stop()
        await desk.refresh()
        await agree(desk, plain, small)

    async def test_a_pick_of_a_release_no_row_holds_yet(self, desk):
        plain, small = self.chosen(desk)
        with pytest.raises(TimeoutError):
            await subscribe(desk, plain, small, included=[small.hash], unread=True)
        # The feed is read later, by the refresh.
        card_id = (await desk.one(Bangumi)).id
        feed = listing(plain, small)
        try:
            async with desk.sessions() as session:
                with checked_entry("api: backfill"):
                    await bangumi_download.backfill_from_source(session, card_id)
        finally:
            feed.stop()
        await desk.refresh()
        await agree(desk, plain, small)

    async def test_download_on_a_filtered_one_through_a_refused_add(self, desk, monkeypatch):
        small = self.chosen(desk)[1]
        card_id = await card(desk, filter="720p")
        async with desk.sessions() as session, serialized(session):
            session.add(Torrent(bangumi_id=card_id, name=small.name, url=small.url, hash=small.hash))
            await session.commit()
        (row,) = (await rows(desk)).values()
        real = desk.client.torrents_add
        monkeypatch.setattr(desk.client, "torrents_add", lambda **_: "Fails.")
        answer = await desk.download_again(row.id)
        assert answer.status_code == 502 and "next RSS refresh" in answer.msg_en
        monkeypatch.setattr(desk.client, "torrents_add", real)
        await desk.refresh()
        await agree(desk, small)

    async def test_disable_with_files_or_deselect_clears_it(self, desk):
        plain, small = self.chosen(desk)
        await subscribe(desk, plain, small, included=[small.hash])
        card_id = (await desk.one(Bangumi)).id
        assert (await desk.one(Torrent, Torrent.hash == small.hash)).picked
        async with desk.sessions() as session:
            shown = await shown_of(session, cards=[card_id])
            with checked_entry("api: disable"):
                await bangumi_rules.disable_rule(session, card_id, True, shown)
        assert not (await desk.one(Torrent, Torrent.hash == small.hash)).picked


@pytest.mark.parametrize("answered", [True, False], ids=["confirmed", "named before it was confirmed"])
async def test_a_release_that_was_put_away_is_never_sent_again(desk, fails, answered):
    """Its row stays downloaded and qBittorrent has it no more."""
    wanted = release(desk, 1)
    if not answered:
        fails("torrents_add", LOST, landed=True)
    await backfill(desk, wanted)
    await desk.tick()
    (row,) = (await rows(desk)).values()
    assert (row.downloaded, row.state) == (True, TorrentState.PENDING)

    desk.client.torrents.clear()
    desk.client.disk.clear()
    async with desk.sessions() as session, serialized(session):
        await session.execute(update(SlotMember).values(file_state=MemberFileState.TRASHED))
        await session.commit()
    sent = [c for c in desk.client.calls if c[0] == "add"]

    await heal(desk)
    await heal(desk)
    assert [c for c in desk.client.calls if c[0] == "add"] == sent


@pytest.mark.parametrize("one_feed", [False, True], ids=["every feed", "one feed"])
@pytest.mark.parametrize("feed", ["no feed is read", "the fetch fails"])
async def test_a_refresh_sends_what_waits_whatever_the_feeds_do(desk, monkeypatch, one_feed, feed):
    wanted = release(desk, 1)
    card_id = await card(desk)
    async with desk.sessions() as session, serialized(session):
        session.add(Torrent(bangumi_id=card_id, name=wanted.name, url=wanted.url, hash=wanted.hash))
        source = (await session.execute(select(RSSItem))).scalar_one()
        source.enabled = feed == "the fetch fails"
        await session.commit()
    monkeypatch.setattr(rss_refresh, "AsyncSessionLocal", desk.sessions)
    # A refresh of one feed: of one that is gone when "no feed is read".
    rss_id = None if not one_feed else source.id if feed == "the fetch fails" else source.id + 1

    with patch.object(rss_refresh.RSSEngine, "parse_rss_feed", side_effect=TimeoutError()):
        with checked_entry("api: refresh"):
            assert (await rss_refresh.run_refresh_once(rss_id)).ok

    await agree(desk, wanted)


async def test_a_lost_answer_to_a_download_is_no_server_error(desk, fails):
    await desk.show(1)
    torrent = await desk.one(Torrent)
    app = FastAPI()
    app.include_router(bangumi_api.router, prefix="/api/v1")

    async def own_session():
        async with desk.sessions() as session:
            yield session

    app.dependency_overrides[get_current_user] = lambda: "owner"
    app.dependency_overrides[get_db_session] = own_session
    fails("torrents_add", LOST)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        answer = await client.post("/api/v1/bangumi/torrent/download", params={"torrent_id": torrent.id})

    assert answer.status_code == 502
    assert "did not answer" in answer.json()["msg_en"] and "没有回应" in answer.json()["msg_zh"]
    await heal(desk)
    await agree(desk, SimpleNamespace(hash=torrent.hash))


async def test_a_status_write_that_fails_undoes_nothing(desk, monkeypatch):
    """P18: the tasks went although their rows were saved as downloaded."""
    releases = release(desk, 1), release(desk, 2)

    async def fails_to_write(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(RSSRepository, "set_status", fails_to_write)
    answer = await subscribe(desk, *releases)
    assert answer.status, answer
    await agree(desk, *releases)
