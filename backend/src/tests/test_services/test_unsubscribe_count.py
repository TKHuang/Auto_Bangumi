"""The number of downloads the unsubscribe dialog and the Mikan page say go is
the number that goes: ``count_removal`` and ``decide_removal`` select alike
(``services/download_removal.py``), with PikPak and with qBittorrent."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import SlotMember
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.services import mikan_catalog, subscription
from tests.fake_mikan import TOKEN, FakeMikan
from tests.shown_helpers import mikan_shown, unsub_shown
from tests.test_ledger.test_removal import (  # noqa: F401
    EP3,
    EP4,
    feed_of,
    ow,
    same_hash,
    tick,
    trashed,
    two_episodes,
    use,
)
from tests.test_services.test_downloader_removal import desk  # noqa: F401

SHOW, SUBGROUP = 4031, 583


async def said(session, card: int) -> int:
    source = await subscription.describe_source(session, card)
    await session.commit()
    assert source is not None
    return source.owned_torrent_count


async def unsubscribe(session, card: int) -> dict:
    """The card's dialog, its switch off: a single feed, so no Mikan."""
    shown = await unsub_shown(session, card)
    with checked_entry("api: unsubscribe"):
        return await subscription.unsubscribe_card(session, None, card, keep_bangumi=False, shown=shown)


@pytest.fixture
async def account(tmp_path):
    site = FakeMikan()
    client = site.client(tmp_path / "mikan_session.enc")
    site.subscriptions[(SHOW, SUBGROUP)] = 0
    await client.login("owner", "s3cret")
    return client


class TestPikPak:
    async def test_a_download_another_card_has_too_goes_and_is_counted(self, ow):  # noqa: F811
        torrent, _, files = await two_episodes(ow)
        await feed_of(ow, torrent.bangumi_id)
        _, theirs = await same_hash(ow, torrent)

        assert await said(ow.session, torrent.bangumi_id) == 2
        assert (await unsubscribe(ow.session, torrent.bangumi_id))["deleted_bangumi_ids"]
        assert [trashed(ow, f) for f in files] == [True, True] and not trashed(ow, theirs)

    async def test_a_running_download_counts_and_one_never_sent_does_not(self, ow):  # noqa: F811
        torrent, attempt = await ow.placed(EP3)
        (mine,) = [f.file_id for f in await ow.ledger(attempt)]
        await feed_of(ow, torrent.bangumi_id)
        running = Torrent(bangumi_id=torrent.bangumi_id, name=EP4, hash="4" * 40, url="magnet:?xt=urn:btih:" + "4" * 40)
        waiting = Torrent(bangumi_id=torrent.bangumi_id, name="[A] Show - 05.mkv", hash="5" * 40, url="u")
        ow.session.add_all([running, waiting])
        await ow.session.commit()
        sent = await ow.call("submit", running.id)
        task = (await ow.attempt(sent)).pikpak_task_id

        assert await said(ow.session, torrent.bangumi_id) == 2
        await unsubscribe(ow.session, torrent.bangumi_id)
        brought = ow.drive.finish_task(task, {EP4: (701, "video/x-matroska")})
        for _ in range(3):
            await tick(ow)
            ow.clock.tick(minutes=16)
        assert trashed(ow, mine) and trashed(ow, brought)

    async def test_a_deselected_release_keeps_its_files_and_is_not_counted(self, ow):  # noqa: F811
        torrent, second, files = await two_episodes(ow)
        await feed_of(ow, torrent.bangumi_id)
        await ow.session.execute(update(Torrent).where(Torrent.id == second.id).values(state=TorrentState.EXCLUDED))
        await ow.session.commit()

        assert await said(ow.session, torrent.bangumi_id) == 1
        await unsubscribe(ow.session, torrent.bangumi_id)
        assert [trashed(ow, f) for f in files] == [True, False]

    async def test_the_mikan_page_counts_what_its_unsubscribe_takes(self, ow, account):  # noqa: F811
        """Every card of the subgroup this login's feed built, disabled ones
        too, not only the one the row shows, and none of another account's."""
        torrent, _, files = await two_episodes(ow)
        mine = RSSItem(url=f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}", name="Mikan", aggregate=True)
        other = RSSItem(url="https://mikanani.me/RSS/MyBangumi?token=somebody", name="Other", aggregate=True)
        ow.session.add_all([mine, other])
        await ow.session.flush()
        await ow.session.execute(update(Series).values(mikan_bangumi_id=SHOW))
        await ow.session.execute(update(Bangumi).values(rss_id=mine.id, mikan_subgroup_id=SUBGROUP))
        await ow.session.commit()
        first, second = await same_hash(ow, torrent), await same_hash(ow, torrent)
        for (row, _), feed in ((first, mine), (second, other)):
            await ow.session.execute(update(Bangumi).where(Bangumi.id == row.bangumi_id)
                                     .values(rss_id=feed.id, mikan_subgroup_id=SUBGROUP, deleted=True))
        await ow.session.commit()

        page = await mikan_catalog.detail(ow.session, account, SHOW)
        await ow.session.commit()
        (count,) = [s["ab_owned_torrent_count"] for s in page["subgroups"] if s["subgroup_id"] == SUBGROUP]
        assert count == 3
        shown = await mikan_shown(ow.session, SHOW, SUBGROUP)
        with checked_entry("api: unsubscribe"):
            await subscription.mikan_unsubscribe(ow.session, account, mikan_bangumi_id=SHOW, subgroup_id=SUBGROUP,
                                                 keep_bangumi=False, shown=shown)
        assert [trashed(ow, f) for f in (*files, first[1], second[1])] == [True, True, True, False]


class TestQBittorrent:
    async def test_a_download_another_card_has_too_stays_and_is_not_counted(self, desk):  # noqa: F811
        card, other = await desk.show(1, 2, feed=True), await desk.show(title="Other")
        first, second = await desk.rows(Torrent)
        await desk.add(Torrent(bangumi_id=other, name=second.name, url=second.url, hash=second.hash, downloaded=True))

        async with desk.sessions() as session:
            assert await said(session, card) == 1
        async with desk.sessions() as session:
            await unsubscribe(session, card)
        assert set(desk.client.torrents) == {second.hash}

    async def test_one_put_away_is_not_counted(self, desk, monkeypatch):  # noqa: F811
        """Its file went when another release was kept over it."""
        monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")
        card = await desk.show(1, feed=True)
        await desk.add(desk.row(card, 1, group="Other"))
        await desk.download()
        held = await desk.one(SlotMember, SlotMember.hold_reason.is_not(None))
        async with desk.sessions() as session:
            assert await said(session, card) == 2

        assert (await desk.keep_current(held.slot_id, held.id)).status_code == 200
        async with desk.sessions() as session:
            assert await said(session, card) == 1

    async def test_a_torrent_of_the_feed_with_no_card_goes_and_is_counted(self, desk):  # noqa: F811
        card = await desk.show(1, feed=True)
        source = await desk.one(RSSItem)
        row = desk.row(card, 2)
        row.bangumi_id, row.rss_id, row.downloaded = None, source.id, True
        await desk.add(row)
        desk.client.torrents_add(urls=row.url, save_path="/downloads/Bangumi/loose")

        async with desk.sessions() as session:
            assert await said(session, card) == 2
        async with desk.sessions() as session:
            await unsubscribe(session, card)
        assert desk.client.torrents == {}
