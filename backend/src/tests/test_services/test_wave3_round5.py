"""Round 5: the cases of the fourth review (/private/tmp/mikan-verify4,
``test_observations4.py``), turned around, and the one rule behind most of
them: a change that deletes, rebuilds or rebinds rows acts on what the
owner's page showed (``services/shown.py``), or answers 409
``stale_view`` before any downloader call.

Two real SQLite sessions and separate tasks, as the owner's tabs and the
scheduler are."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

from module.concurrency.mutation import (
    checked_entry,
    mutation,
    mutation_held,
    outside_queue,
)
from module.concurrency.seen import look
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent
from module.models.bangumi import BangumiUpdate
from module.models.rss import RSSUpdate
from module.repositories.bangumi import BangumiRepository
from module.services import bangumi_rules, rss_feeds, subscription
from module.services.collector import SeasonCollectorService
from module.services.mikan_errors import ServiceError
from module.services.shown import Shown
from tests.shown_helpers import shown_of
from tests.test_services import test_subscription_safety as _safety
from tests.test_services.test_collector import _posted
from tests.test_services.test_subscription import (
    MY_BANGUMI,
    SINGLE,
    _bangumi,
    _feed,
    _refresh,
    _rule,
)
from tests.test_services.test_subscription_safety import _other_session

account, downloader, site = _safety.account, _safety.downloader, _safety.site

pytestmark = pytest.mark.asyncio

A, B = "https://a.invalid/rss", "https://b.invalid/rss"


def _stale(error: ServiceError) -> bool:
    return error.status_code == 409 and error.error_code == "stale_view"


async def _torrent(session, info_hash):
    session.expire_all()
    return await session.scalar(select(Torrent).where(Torrent.hash == info_hash))


# ------------------------------------------------------------------ H2


async def test_h2_a_feed_delete_never_deletes_a_card_matching_the_url_set_while_files_go(db_session, downloader):
    """Another tab changes the feed's URL while its files go: the feed is
    gone by then, and a card that would match the new URL only by
    ``rss_link`` keeps its row and torrents."""
    h1, h2 = "a" * 40, "b" * 40
    await _feed(db_session, 1, A, aggregate=False)
    await _rule(db_session, 1, rss_id=1, rss_link=A, mikan_id=1, hashes=(h1,))
    await _rule(db_session, 2, rss_id=None, rss_link=B, mikan_id=2, hashes=(h2,))
    shown = await shown_of(db_session, feeds=[1])
    assert set(shown.cards) == {1}
    sent, release = asyncio.Event(), asyncio.Event()

    async def delete(hashes, *args, **kwargs):
        assert set(hashes) == {h1}
        sent.set()
        await asyncio.wait_for(release.wait(), 3)
        return True

    downloader.torrents_delete.side_effect = delete
    with checked_entry("HTTP"):
        task = asyncio.create_task(rss_feeds.delete_feed(db_session, 1, True, shown))
        await asyncio.wait_for(sent.wait(), 2)
        async with _other_session(db_session) as other:
            assert await rss_feeds.update_feed(other, 1, RSSUpdate(url=B)) == rss_feeds.FeedEdit.NOT_FOUND
        release.set()
        assert await asyncio.wait_for(task, 2)
    assert await _bangumi(db_session, 1) is None
    assert await _bangumi(db_session, 2) is not None
    assert await _torrent(db_session, h2) is not None


async def test_h2_a_refresh_running_while_the_files_of_its_feed_go_adds_no_card(db_session, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 1, rss_id=1, hashes=("a" * 40,))
    shown = await shown_of(db_session, feeds=[1])
    fetched_from = await look(db_session, feeds=[1])
    await db_session.commit()
    sent, release = asyncio.Event(), asyncio.Event()

    async def delete(hashes, *args, **kwargs):
        assert hashes == ["a" * 40]
        sent.set()
        await asyncio.wait_for(release.wait(), 3)
        return True

    downloader.torrents_delete.side_effect = delete
    with checked_entry("HTTP"):
        task = asyncio.create_task(rss_feeds.delete_feed(db_session, 1, True, shown))
        await sent.wait()
        async with _other_session(db_session) as other:
            outcome = await _refresh(other, 1, "b" * 40, mikan_id=772, subgroup=3, seen=fetched_from)
            assert outcome.items_stale == 1, outcome
        release.set()
        assert await asyncio.wait_for(task, 2)
    assert (await db_session.execute(select(Bangumi.id))).scalars().all() == []
    assert await _torrent(db_session, "b" * 40) is None
    assert downloader.torrents_delete.await_count == 1


async def test_h2_a_feed_delete_from_a_page_that_showed_other_cards_deletes_nothing(db_session, downloader):
    await _feed(db_session, 1, A, aggregate=False)
    await _rule(db_session, 1, rss_id=1, rss_link=A, hashes=("a" * 40,))
    shown = await shown_of(db_session, feeds=[1])
    async with _other_session(db_session) as other:
        await _rule(other, 2, rss_id=1, rss_link=A, mikan_id=2, hashes=("b" * 40,))
    with checked_entry("HTTP"), pytest.raises(ServiceError) as refused:
        await rss_feeds.delete_feed(db_session, 1, True, shown)
    assert _stale(refused.value)
    downloader.torrents_delete.assert_not_awaited()
    assert await _bangumi(db_session, 1) is not None and await _bangumi(db_session, 2) is not None


# ------------------------------------------------------------------ H1


async def test_h1_a_recreate_confirmed_on_an_old_preview_deletes_nothing(db_session, downloader):
    """WebUI batch recreate: tab A previews feed 1; tab B edits its URL and
    the refresh builds a new card from it; A confirms its preview with
    files. 409, no downloader call, the new card stays."""
    from module.api.v1.rss import subscribe_batch
    from module.models.rss import RSSItem as RSSItemModel
    from module.services.rss_engine import BackfillResult, RSSEngine

    await _feed(db_session, 1, "https://feeds.invalid/old", aggregate=True)
    await _rule(db_session, 1, rss_id=1, hashes=())
    card = await BangumiRepository(db_session).get_by_id(1)
    posted = _posted(card.series, card)
    feed_shown = RSSItemModel(id=1, url="https://feeds.invalid/old", aggregate=True)
    shown = await shown_of(db_session, feeds=[1], change="recreate")
    async with _other_session(db_session) as other:
        assert await rss_feeds.update_feed(
            other, 1, RSSUpdate(url="https://feeds.invalid/new")
        ) == rss_feeds.FeedEdit.UPDATED
        outcome = await _refresh(other, 1, "b" * 40, mikan_id=987, subgroup=7)
        assert outcome.items_resolved == 1
        new_card_id = await other.scalar(select(Torrent.bangumi_id).where(Torrent.hash == "b" * 40))
    with (
        patch("module.api.v1.rss.create_downloader", return_value=downloader),
        patch.object(RSSEngine, "download_bangumi", return_value=BackfillResult(ok=True, message="ok")),
        checked_entry("HTTP"),
    ):
        response = await subscribe_batch([posted], feed_shown, True, None, shown, db_session)
    assert response.status_code == 409, response.body
    assert json.loads(response.body)["error_type"] == "stale_view"
    downloader.torrents_delete.assert_not_awaited()
    assert await _bangumi(db_session, new_card_id) is not None
    assert await _bangumi(db_session, 1) is not None


async def test_h1_a_recreate_without_what_the_page_showed_is_refused(db_session, downloader):
    from module.services.collector import RecreateRefused

    await _feed(db_session, 1, A, aggregate=True)
    await _rule(db_session, 1, rss_id=1, hashes=("a" * 40,))
    card = await BangumiRepository(db_session).get_by_id(1)
    with checked_entry("HTTP"), pytest.raises(RecreateRefused) as refused:
        await SeasonCollectorService.subscribe_batch(
            db_session, downloader, [_posted(card.series, card)], 1, delete_files=True, shown=None,
        )
    assert refused.value.status_code == 409 and refused.value.error_type == "stale_view"
    downloader.torrents_delete.assert_not_awaited()


async def test_h5_a_subscribe_or_collect_from_a_page_with_no_versions_is_refused(db_session, downloader):
    """The tab opened before the upgrade sends no versions: a subscribe
    that would replace a saved feed's cards and a collect of a saved card
    are refused before any search, submit or delete."""
    from module.services.collector import RecreateRefused

    await _feed(db_session, 1, A, aggregate=False)
    await _rule(db_session, 1, rss_id=1, rss_link=A, hashes=("a" * 40,))
    card = await BangumiRepository(db_session).get_by_id(1)
    posted = _posted(card.series, card)
    posted.rss_id = 1
    posted.version = None
    await db_session.commit()
    search = MagicMock()
    with checked_entry("HTTP"), patch("module.searcher.SearchTorrent", return_value=search):
        with pytest.raises(RecreateRefused) as refused:
            await SeasonCollectorService.subscribe_season(
                db_session, downloader, posted, delete_files=True, shown=None,
            )
        with pytest.raises(ServiceError) as collect_refused:
            await SeasonCollectorService.collect_season(db_session, downloader, posted, posted.rss_link)
    assert refused.value.error_type == "stale_view"
    assert _stale(collect_refused.value)
    search.__enter__.return_value.get_torrents.assert_not_called()
    downloader.torrents_delete.assert_not_awaited()
    downloader.add_torrents.assert_not_awaited()
    assert (await _bangumi(db_session, 1)).rss_id == 1


# ------------------------------------------------------------------ H4, H6


async def test_h4_a_collect_from_a_page_shown_before_the_card_moved_is_refused(db_session, downloader):
    await _feed(db_session, 1, A, aggregate=False)
    await _feed(db_session, 2, B, aggregate=False)
    await _rule(db_session, 1, rss_id=1, rss_link=A, hashes=())
    card = await BangumiRepository(db_session).get_by_id(1)
    posted = _posted(card.series, card)
    posted.version = card.version
    await db_session.commit()
    async with _other_session(db_session) as other:
        answer = await bangumi_rules.update_rule(
            other, 1, BangumiUpdate(rss_id=2, rss_link=B, version=posted.version),
        )
        assert answer.status, answer
    search = MagicMock()
    with checked_entry("HTTP"), patch("module.searcher.SearchTorrent", return_value=search):
        with pytest.raises(ServiceError) as refused:
            await SeasonCollectorService.collect_season(db_session, downloader, posted, posted.rss_link)
    assert _stale(refused.value)
    search.__enter__.return_value.get_torrents.assert_not_called()
    assert await db_session.scalar(select(Torrent.id).where(Torrent.bangumi_id == 1)) is None


async def test_h4_a_collect_searches_the_cards_feed_as_it_is_now(db_session, downloader):
    """A current page: the search reads the card's feed and filter from
    the database, never the ones the request carried."""
    await _feed(db_session, 1, A, aggregate=False)
    await _feed(db_session, 2, B, aggregate=False)
    await _rule(db_session, 1, rss_id=2, rss_link=B, hashes=())
    card = await BangumiRepository(db_session).get_by_id(1)
    posted = _posted(card.series, card)
    posted.version, posted.rss_link, posted.rss_id = card.version, A, 1
    await db_session.commit()
    search = MagicMock()
    search.__enter__.return_value.get_torrents.return_value = [Torrent(name="ep", url="u", hash="e" * 40)]
    downloader.held_hashes.return_value = set()
    downloader.torrents_info.return_value = []
    with checked_entry("HTTP"), patch("module.searcher.SearchTorrent", return_value=search):
        answer = await SeasonCollectorService.collect_season(db_session, downloader, posted, posted.rss_link)
    assert answer.status, answer
    search.__enter__.return_value.get_torrents.assert_called_once_with(B, card.filter)
    row = await _torrent(db_session, "e" * 40)
    assert row.bangumi_id == 1 and row.rss_id == 2


async def test_h6_a_collect_whose_card_was_renamed_and_filtered_during_the_search_submits_nothing(
    db_session, downloader,
):
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1, hashes=())
    card = await BangumiRepository(db_session).get_by_id(1)
    posted = _posted(card.series, card)
    posted.save_path, posted.version = card.save_path, card.version
    await db_session.commit()
    entered, release = asyncio.Event(), asyncio.Event()

    async def search(fn):
        entered.set()
        await asyncio.wait_for(release.wait(), 3)
        return [Torrent(name="release", url="u", hash="f" * 40)]

    downloader.held_hashes.return_value = set()
    downloader.torrents_info.return_value = []
    with checked_entry("HTTP"), patch("asyncio.to_thread", side_effect=search):
        task = asyncio.create_task(SeasonCollectorService.collect_season(db_session, downloader, posted))
        await entered.wait()
        async with _other_session(db_session) as other:
            current = await BangumiRepository(other).get_by_id(1)
            answer = await bangumi_rules.update_rule(
                other, 1, BangumiUpdate(official_title="New title", filter="release", version=current.version,
                                        series_version=current.series.version),
            )
            assert answer.status, answer
        release.set()
        answer = await asyncio.wait_for(task, 2)
    assert not answer.status and answer.status_code == 409
    downloader.add_torrents.assert_not_awaited()
    assert await _torrent(db_session, "f" * 40) is None


# ------------------------------------------------------------------ H5


def _migrate(db, revision):
    env = dict(os.environ, AB_ALEMBIC_DB_URL=f"sqlite+aiosqlite:///{db}")
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        cwd=Path(__file__).resolve().parents[3], env=env, check=True, capture_output=True, timeout=60,
    )


async def test_h5_a_tab_open_across_the_upgrade_cannot_delete_the_feed_that_took_its_id(tmp_path):
    """0016 reused a deleted feed's id; a tab opened before the upgrade
    never sent versions, so its delete is refused and the feed stays."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from module.api.v1.rss import delete_rss

    db = tmp_path / "upgrade.db"
    url = f"sqlite+aiosqlite:///{db}"

    async def add(session, label):
        feed = RSSItem(name=label, url=f"https://{label}.invalid/rss", aggregate=False)
        session.add(feed)
        await session.commit()
        return feed.id

    _migrate(db, "0016_add_torrent_indexes")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        await add(session, "first")
        old_id = await add(session, "removed")
        await session.delete(await session.get(RSSItem, old_id))
        await session.commit()
    await engine.dispose()
    _migrate(db, "head")
    async with sessions() as session:
        new_id = await add(session, "replacement")
        assert new_id == old_id
        response = await delete_rss(old_id, False, None, session)
        assert response.status_code == 409
        assert json.loads(response.body)["error_type"] == "stale_view"
        assert await session.get(RSSItem, new_id) is not None
    await engine.dispose()


# ------------------------------------------------------------------ H7


async def test_h7_a_task_cancelled_while_it_waits_to_take_the_queue_back_lets_nobody_in():
    start, release, b_in, stop = (asyncio.Event() for _ in range(4))

    async def a():
        async with mutation():
            async with outside_queue():
                start.set()
                await release.wait()

    async def b():
        async with mutation():
            b_in.set()
            await stop.wait()
            assert mutation_held()

    a_task = asyncio.create_task(a())
    await start.wait()
    b_task = asyncio.create_task(b())
    await b_in.wait()
    release.set()
    await asyncio.sleep(0)
    a_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a_task

    c_in = asyncio.Event()

    async def c():
        async with mutation():
            c_in.set()
            assert b_task.done()

    c_task = asyncio.create_task(c())
    await asyncio.sleep(0.05)
    assert not c_in.is_set()
    stop.set()
    await asyncio.wait_for(b_task, 1)
    await asyncio.wait_for(c_task, 1)


# ------------------------------------------------------------------ H8


async def test_h8_a_feed_disabled_before_its_turn_in_a_scheduled_run_imports_nothing(db_session, downloader):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from module.mikan.parser import MikanRef
    from module.mikan.resolver import MikanResolver
    from module.scheduler.jobs import rss_refresh

    await _feed(db_session, 1, A, aggregate=True)
    await _feed(db_session, 2, B, aggregate=True)
    await db_session.commit()
    seen = []

    async def fetch(url, *args):
        seen.append(url)
        if url == A:
            async with _other_session(db_session) as other:
                assert await rss_feeds.update_feed(other, 2, RSSUpdate(enabled=False)) == rss_feeds.FeedEdit.UPDATED
            return []
        return [Torrent(hash="c" * 40, name="[AB] Show - 01", url="u", homepage="https://site.invalid/Home/Episode/t")]

    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    with (
        patch.object(rss_refresh, "AsyncSessionLocal", sessions),
        patch.object(rss_refresh, "create_downloader", return_value=downloader),
        patch.object(rss_refresh.RSSEngine, "parse_rss_feed", side_effect=fetch),
        patch.object(
            MikanResolver, "resolve",
            return_value=MikanRef(mikan_bangumi_id=123, mikan_subgroup_id=7, canonical_title="Show"),
        ),
    ):
        result = await rss_refresh.run_refresh_once()
    assert result.ok
    assert seen == [A]
    assert await db_session.scalar(select(Torrent.id).where(Torrent.hash == "c" * 40)) is None


# ------------------------------------------------------------------ H3


async def test_h3_an_unsubscribe_that_arrived_first_never_undoes_a_later_subscribe(
    db_session, account, site, downloader,
):
    """The owner unsubscribes from a card; while it still reads the card,
    they subscribe the show again from another tab. The earlier unsubscribe
    then sends nothing and deletes nothing."""
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 1, rss_id=1, hashes=("a" * 40,))
    site.subscriptions[(4031, 583)] = 0
    shown = await shown_of(db_session, cards=[1])
    reading, release = asyncio.Event(), asyncio.Event()
    original = subscription.describe_source

    async def read_source(*args, **kwargs):
        result = await original(*args, **kwargs)
        reading.set()
        await asyncio.wait_for(release.wait(), 3)
        return result

    with checked_entry("HTTP"), patch.object(subscription, "describe_source", side_effect=read_source):
        older = asyncio.create_task(
            subscription.unsubscribe_card(db_session, account, 1, keep_bangumi=False, shown=shown)
        )
        await reading.wait()
        async with _other_session(db_session) as other:
            newer = asyncio.create_task(subscription.mikan_subscribe(
                other, account, mikan_bangumi_id=4031, subgroup_id=583, language=0, trigger_refresh=False,
            ))
            await asyncio.sleep(0.05)
            release.set()
            answer = await asyncio.wait_for(newer, 2)
            assert answer["remote"] == "subscribed", answer
            with pytest.raises(ServiceError) as superseded:
                await asyncio.wait_for(older, 2)
    assert superseded.value.error_code == "superseded"
    assert (4031, 583) in site.subscriptions
    card = await _bangumi(db_session, 1)
    assert card is not None and not card.deleted
    downloader.torrents_delete.assert_not_awaited()


# ------------------------------------------------- requests that showed nothing


async def test_every_destructive_change_without_what_the_page_showed_is_refused(
    db_session, account, site, downloader,
):
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1, hashes=("a" * 40,))
    await _feed(db_session, 2, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 2, rss_id=2, mikan_id=4032, hashes=("b" * 40,))
    site.subscriptions[(4032, 583)] = 0
    sent = len(site.requests)
    with checked_entry("HTTP"):
        refusals = []
        for call in (
            lambda: rss_feeds.delete_feed(db_session, 1, True, None),
            lambda: rss_feeds.delete_feeds(db_session, [1], True, None),
            lambda: bangumi_rules.delete_rule(db_session, 1, False, None),
            lambda: bangumi_rules.delete_rules(db_session, [1], True, None),
            lambda: bangumi_rules.disable_rule(db_session, 1, True, None),
            lambda: bangumi_rules.disable_rules(db_session, [1], True, None),
            lambda: bangumi_rules.update_rule(db_session, 1, BangumiUpdate(rss_id=2)),
            lambda: subscription.unsubscribe_card(db_session, account, 1, keep_bangumi=False, shown=None),
            lambda: subscription.unsubscribe_card(db_session, account, 2, keep_bangumi=False, shown=None),
            lambda: subscription.mikan_unsubscribe(
                db_session, account, mikan_bangumi_id=4032, subgroup_id=583, keep_bangumi=False, shown=None,
            ),
        ):
            with pytest.raises(ServiceError) as refused:
                await call()
            refusals.append(refused.value)
    assert all(_stale(error) for error in refusals), [e.error_code for e in refusals]
    downloader.torrents_delete.assert_not_awaited()
    assert len(site.requests) == sent
    assert (4032, 583) in site.subscriptions
    for card in (1, 2):
        row = await _bangumi(db_session, card)
        assert row is not None and not row.deleted and row.rss_id == card


async def test_a_page_shown_now_lets_the_same_changes_through(db_session, account, site, downloader):
    await _feed(db_session, 2, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 2, rss_id=2, mikan_id=4032, hashes=("b" * 40,))
    site.subscriptions[(4032, 583)] = 0
    downloader.torrents_delete.return_value = True
    shown = await shown_of(db_session, cards=await subscription.mikan_unsubscribe_cards(db_session, 4032, 583))
    assert shown == Shown(cards={2: (await _bangumi(db_session, 2)).version})
    with checked_entry("HTTP"):
        result = await subscription.mikan_unsubscribe(
            db_session, account, mikan_bangumi_id=4032, subgroup_id=583, keep_bangumi=False, shown=shown,
        )
    assert result["deleted_bangumi_ids"] == [2]
    assert (4032, 583) not in site.subscriptions


async def test_every_write_of_a_deciding_column_moves_the_version(db_session):
    await _feed(db_session, 1, A, aggregate=False)
    await _rule(db_session, 1, rss_id=1, hashes=())
    before = await shown_of(db_session, feeds=[1])
    row = await db_session.get(Bangumi, 1)
    row.filter = "720"
    await db_session.commit()
    feed = await db_session.get(RSSItem, 1)
    feed.last_status = "Success"
    await db_session.commit()
    after = await shown_of(db_session, feeds=[1])
    assert after.cards[1] == before.cards[1] + 1
    assert after.feeds[1] == before.feeds[1]
