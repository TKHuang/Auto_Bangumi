"""Unsubscribing never changes or deletes what it cannot prove is the
card's (Wave 3B review): a card of another Mikan account, a card that
changed while Mikan answered, a feed member nobody confirmed, a hash
another card picked up meanwhile. A kept card stops downloading, an old
subgroup keeps its stop record, and a failure says what already happened."""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.rss_lock import shared_rss_locks
from module.domain.models.bangumi import Bangumi
from module.domain.models.merge_history import BangumiMergeHistory
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.repositories.bangumi import BangumiRepository
from module.repositories.torrent import TorrentRepository
from module.services import subscription
from module.services.downloader.interface import Deleted
from module.services.mikan_errors import ServiceError
from tests.fake_mikan import TOKEN, FakeMikan
from tests.fake_qbittorrent import deleted_by, holds
from tests.shown_helpers import mikan_shown, unsub_shown
from tests.test_services.test_subscription import (
    MY_BANGUMI,
    SINGLE,
    _bangumi,
    _feed,
    _feed_exists,
    _refresh,
    _rule,
    _rules_of,
)

pytestmark = pytest.mark.asyncio

OTHER_ACCOUNT = "https://mikanani.me/RSS/MyBangumi?token=ffffffffffffffff9999"


@pytest.fixture
def downloader():
    dl = AsyncMock()
    holds(dl)
    dl.add_torrents.return_value = True
    with patch("module.services.bangumi_rules.create_downloader", return_value=dl), \
            patch("module.services.rss_feeds.create_downloader", return_value=dl):
        yield dl


@pytest.fixture
def site():
    return FakeMikan()


@pytest.fixture
async def account(site, tmp_path):
    """Logged in, with the account's MyBangumi URL known (``TOKEN``)."""
    client = site.client(tmp_path / "mikan_session.enc")
    site.subscriptions[(1, 1)] = 0
    await client.login("owner", "s3cret")
    site.subscriptions.clear()
    site.calls.clear()
    assert client.snapshot().my_bangumi_rss_url.endswith(TOKEN)
    return client


def _other_session(db_session) -> AsyncSession:
    return AsyncSession(db_session.bind, expire_on_commit=False)


# ------------------------------------------------- P1: remote confirmation


async def test_an_unconfirmed_unsubscribe_changes_nothing_local(db_session, account, site, downloader):
    site.subscriptions[(4031, 583)] = 0
    site.unsubscribe_answer = {}
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert (err.value.status_code, err.value.error_code) == (502, "mikan_unexpected")
    assert site.subscriptions == {(4031, 583): 0}
    assert await _rules_of(db_session) == [(10, False, True)]
    downloader.torrents_delete.assert_not_called()


# -------------------------------------------- P1: account and feed binding


@pytest.mark.parametrize("keep", [True, False])
async def test_a_card_of_another_accounts_feed_is_not_unsubscribed(db_session, account, site, downloader, keep):
    await _feed(db_session, 1, OTHER_ACCOUNT, aggregate=True)
    await _rule(db_session, 10, rss_id=1)

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=keep, shown=await unsub_shown(db_session, 10))

    assert (err.value.status_code, err.value.error_code) == (409, "mikan_account_mismatch")
    assert site.calls == []
    assert await _rules_of(db_session) == [(10, False, True)]
    assert (await _bangumi(db_session, 10)).rss_id == 1
    downloader.torrents_delete.assert_not_called()


async def test_a_card_is_not_unsubscribed_while_the_accounts_feed_is_unknown(db_session, site, tmp_path, downloader):
    account = site.client(tmp_path / "s.enc")
    await account.login("owner", "s3cret")
    assert account.snapshot().my_bangumi_rss_url is None
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert (err.value.status_code, err.value.error_code) == (409, "mikan_account_mismatch")
    assert await _rules_of(db_session) == [(10, False, True)]


async def test_the_mikan_page_unsubscribe_leaves_cards_of_another_accounts_feed(db_session, account, site, downloader):
    site.subscriptions[(4031, None)] = 0
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _feed(db_session, 2, OTHER_ACCOUNT, aggregate=True)
    await _rule(db_session, 10, rss_id=2, hashes=("a" * 40,))
    await _rule(db_session, 11, rss_id=1, subgroup=615, hashes=("b" * 40,), series_id=10)

    result = await subscription.mikan_unsubscribe(
        db_session, account, mikan_bangumi_id=4031, subgroup_id=None, keep_bangumi=False,
        shown=await mikan_shown(db_session, 4031, None),
    )

    assert result["deleted_bangumi_ids"] == [11]
    row = await _bangumi(db_session, 10)
    assert (row.deleted, row.rss_id) == (False, 2)
    assert deleted_by(downloader) == [["b" * 40]]


async def test_a_look_alike_url_is_not_a_my_bangumi_feed():
    from module.mikan.parser import is_my_bangumi_url

    assert is_my_bangumi_url(f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}")
    assert is_my_bangumi_url(f"https://mikanime.tv/RSS/MyBangumi?token={TOKEN}")
    for url in (
        f"https://evil.example/?next=mikanani.me/RSS/MyBangumi&token={TOKEN}",
        f"https://evil.example/mikanani.me/RSS/MyBangumi?token={TOKEN}",
        f"https://mikanani.me/RSS/MyBangumiX?token={TOKEN}",
        "https://mikanani.me/RSS/MyBangumi",
        f"https://mikanani.me.evil.example/RSS/MyBangumi?token={TOKEN}",
    ):
        assert not is_my_bangumi_url(url), url


async def test_the_only_my_bangumi_feed_is_not_bound_to_an_account_without_a_known_feed():
    from types import SimpleNamespace

    feed = SimpleNamespace(id=1, url=OTHER_ACCOUNT)
    assert subscription.bound_feed([feed], None) is None


# ------------------------------------- P1: the card while Mikan answers


@pytest.mark.parametrize("keep", [True, False])
async def test_a_card_deleted_and_rebuilt_while_mikan_answers_is_left_alone(db_session, account, site, downloader, keep):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=("a" * 40,))
    orig = site.handle

    async def handle(request):
        if request.url.path == "/Home/UnsubscribeBangumi":
            async with _other_session(db_session) as other:
                await other.execute(Torrent.__table__.delete())
                await other.execute(Bangumi.__table__.delete().where(Bangumi.id == 10))
                await other.commit()
                other.add(Series(id=20, mikan_bangumi_id=777, canonical_title="new", normalized_title="new",
                                 season=1, root_path="/b/new"))
                await other.flush()
                other.add(Bangumi(id=10, series_id=20, rss_id=1, mikan_subgroup_id=1, rss_link="",
                                  group_name="Other", filter=""))
                await other.flush()
                other.add(Torrent(bangumi_id=10, rss_id=1, name="new", url="u", hash="f" * 40))
                await other.commit()
        return await orig(request)

    account._transport = httpx.MockTransport(handle)

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=keep, shown=await unsub_shown(db_session, 10))

    assert (err.value.status_code, err.value.error_code) == (409, "local_changed")
    assert err.value.data["remote"] == "unsubscribed"
    row = await _bangumi(db_session, 10)
    assert (row.series_id, row.deleted, row.rss_id) == (20, False, 1)
    downloader.torrents_delete.assert_not_called()


async def test_a_card_merged_while_mikan_answers_is_left_alone(db_session, account, site, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=("a" * 40,))
    await _rule(db_session, 11, rss_id=1, subgroup=615, hashes=(), series_id=10)
    orig = site.handle

    async def handle(request):
        if request.url.path == "/Home/UnsubscribeBangumi":
            async with _other_session(db_session) as other:
                other.add(BangumiMergeHistory(
                    merged_at=datetime.now(), merged_by="owner", merge_reason="manual", winner_bangumi_id=11,
                    loser_bangumi_id=10, loser_snapshot="{}", moved_torrent_ids="[]", dropped_torrents="[]",
                ))
                row = await other.get(Bangumi, 10)
                row.deleted, row.active = True, False
                await other.commit()
        return await orig(request)

    account._transport = httpx.MockTransport(handle)

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert err.value.error_code == "local_changed"
    downloader.torrents_delete.assert_not_called()


async def test_a_card_moved_to_another_feed_while_mikan_answers_is_left_alone(db_session, account, site, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _feed(db_session, 3, SINGLE, aggregate=False)
    await _rule(db_session, 10, rss_id=1, hashes=("a" * 40,))
    orig = site.handle

    async def handle(request):
        if request.url.path == "/Home/UnsubscribeBangumi":
            async with _other_session(db_session) as other:
                row = await other.get(Bangumi, 10)
                row.rss_id = 3
                await other.commit()
        return await orig(request)

    account._transport = httpx.MockTransport(handle)

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=True, shown=await unsub_shown(db_session, 10))

    assert err.value.error_code == "local_changed"
    assert (await _bangumi(db_session, 10)).rss_id == 3


# ------------------------------------------- P1: the confirmed feed members


async def test_a_sibling_added_while_waiting_for_the_feed_is_not_deleted(db_session, account, site, downloader):
    await _feed(db_session, 3, SINGLE, aggregate=False)
    await _rule(db_session, 12, rss_id=3, hashes=("c" * 40,))

    async with shared_rss_locks().hold(3):
        task = asyncio.create_task(subscription.unsubscribe_card(db_session, account, 12, keep_bangumi=False, shown=await unsub_shown(db_session, 12)))
        for _ in range(50):
            await asyncio.sleep(0)
        async with _other_session(db_session) as other:
            other.add(Series(id=13, mikan_bangumi_id=13, canonical_title="sib", normalized_title="sib",
                             season=1, root_path="/b/sib"))
            await other.flush()
            other.add(Bangumi(id=13, series_id=13, rss_id=3, mikan_subgroup_id=583, rss_link="",
                              group_name="ANi", filter=""))
            other.add(Torrent(bangumi_id=13, rss_id=3, name="sib", url="u", hash="d" * 40))
            await other.commit()

    with pytest.raises(ServiceError) as err:
        await task
    # The sibling is written outside the change queue here, so it may land
    # between the confirmation check and the page check of the same turn:
    # either refusal keeps everything.
    assert err.value.status_code == 409
    assert err.value.error_code in ("shared_rss_confirm_required", "stale_view")
    if err.value.error_code == "shared_rss_confirm_required":
        assert [b["id"] for b in err.value.data["shared_bangumis"]] == [12, 13]
    assert await _feed_exists(db_session, 3)
    assert await _bangumi(db_session, 13) is not None
    downloader.torrents_delete.assert_not_called()


async def test_a_shared_feed_confirmation_covers_only_the_cards_it_named(db_session, account, site, downloader):
    await _feed(db_session, 4, "https://mikanani.me/RSS/Search?searchstr=x", aggregate=False)
    await _rule(db_session, 13, rss_id=4, mikan_id=13, hashes=("1" * 40,))
    await _rule(db_session, 14, rss_id=4, mikan_id=14, hashes=("2" * 40,))
    await _rule(db_session, 15, rss_id=4, mikan_id=15, hashes=("3" * 40,))

    keys = {b["id"]: b["key"] for b in (await subscription.describe_source(db_session, 13)).shared_bangumis}
    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(
            db_session, account, 13, keep_bangumi=False, confirm_shared_rss=True,
            confirmed_bangumi_keys=[keys[13], keys[14]],
            shown=await unsub_shown(db_session, 13),
        )
    assert err.value.error_code == "shared_rss_confirm_required"
    assert [b["id"] for b in err.value.data["shared_bangumis"]] == [13, 14, 15]
    downloader.torrents_delete.assert_not_called()

    result = await subscription.unsubscribe_card(
        db_session, account, 13, keep_bangumi=False, confirm_shared_rss=True,
        confirmed_bangumi_keys=[keys[15], keys[14], keys[13]],
        shown=await unsub_shown(db_session, 13),
    )
    assert sorted(result["deleted_bangumi_ids"]) == [13, 14, 15]


# ------------------------------------------------ P2: a kept card stops


@pytest.mark.parametrize("feed_kind", ["aggregate", "single"])
async def test_a_kept_card_downloads_no_new_episode(db_session, account, site, downloader, feed_kind):
    if feed_kind == "aggregate":
        await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
        await _rule(db_session, 10, rss_id=1, hashes=("a" * 40,))
    else:
        await _feed(db_session, 1, SINGLE, aggregate=False)
        await _rule(db_session, 10, rss_id=1, hashes=("a" * 40,))
    await _feed(db_session, 2, OTHER_ACCOUNT, aggregate=True)

    await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=True, shown=await unsub_shown(db_session, 10))
    await _refresh(db_session, 2, "c" * 40)

    db_session.expire_all()
    downloadable = [t.hash for t in await TorrentRepository(db_session).get_downloadable()]
    assert "c" * 40 not in downloadable
    hashes = (await db_session.execute(select(Torrent.hash).where(Torrent.bangumi_id == 10))).scalars().all()
    assert "a" * 40 in hashes, "the kept card keeps its torrents"


async def test_subscribing_a_kept_card_again_turns_it_back_on(db_session, account, site, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=True, shown=await unsub_shown(db_session, 10))

    await subscription.mikan_subscribe(
        db_session, account, mikan_bangumi_id=4031, subgroup_id=583, language=2, trigger_refresh=False
    )

    assert await _rules_of(db_session) == [(10, False, True)]
    assert (await _bangumi(db_session, 10)).rss_id == 1


# ------------------------------- P2: the old subgroup keeps its stop record


async def test_moving_the_card_to_another_subgroup_keeps_the_old_one_stopped(db_session, account, site, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))
    await subscription.mikan_subscribe(
        db_session, account, mikan_bangumi_id=4031, subgroup_id=615, language=0, trigger_refresh=False,
        subgroup_name="LoliHouse",
    )

    await _refresh(db_session, 1, "c" * 40, subgroup=583)
    await _refresh(db_session, 1, "d" * 40, subgroup=615)

    db_session.expire_all()
    downloadable = {t.hash: t.bangumi_id for t in await TorrentRepository(db_session).get_downloadable()}
    assert downloadable == {"d" * 40: 10}
    assert [(d, a) for _, d, a in await _rules_of(db_session, subgroup=583)] == [(True, False)]
    assert await _rules_of(db_session, subgroup=615) == [(10, False, True)]


# ------------------------------------------- P2: say what already happened


async def test_a_mikan_page_unsubscribe_that_fails_midway_lists_what_is_open_and_is_finished_later(
    db_session, account, site, downloader,
):
    """All cards of one unsubscribe change together or not at all, so a
    failure at the second leaves the first as it was too."""
    site.subscriptions[(4031, None)] = 0
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=("a" * 40,))
    await _rule(db_session, 11, rss_id=1, subgroup=615, hashes=("b" * 40,), series_id=10)
    bury = BangumiRepository.bury

    async def bury_only_the_first(repo, card):
        if card == 11:
            raise OperationalError("UPDATE bangumi", {}, Exception("database is locked"))
        return await bury(repo, card)

    with patch.object(BangumiRepository, "bury", bury_only_the_first), pytest.raises(ServiceError) as err:
        await subscription.mikan_unsubscribe(
            db_session, account, mikan_bangumi_id=4031, subgroup_id=None, keep_bangumi=False,
            shown=await mikan_shown(db_session, 4031, None),
        )

    assert err.value.error_code == "local_failed"
    assert err.value.data["remote"] == "unsubscribed"
    assert err.value.data["pending_bangumi_ids"] == [10, 11]
    assert [(await _bangumi(db_session, i)).deleted for i in (10, 11)] == [False, False]

    await subscription.finish_commands(db_session, account)

    assert [(await _bangumi(db_session, i)).deleted for i in (10, 11)] == [True, True]


# --------------------------------------- P1: a hash another card picks up


async def test_a_submit_of_the_same_hash_waits_for_the_delete(db_session, account, site, downloader):
    """Card 10 is unsubscribed with its files while card 11's refresh submits
    the same hash: the submit lands after the delete, so 11's task stays."""
    from module.services import download_submit

    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=("a" * 40,))
    await _rule(db_session, 11, rss_id=1, mikan_id=99, hashes=(), title="other")
    order: list[str] = []
    gate = asyncio.Event()

    async def slow_delete(files):
        order.append("delete-start")
        await gate.wait()
        held.difference_update(files)
        order.append("delete-end")
        return Deleted()

    async def add(**_k):
        order.append("add")
        held.add("a" * 40)
        return True

    held = {"a" * 40}
    holds(downloader, held)
    downloader.held_hashes.side_effect = lambda hashes: held & set(hashes)
    downloader.torrents_delete.side_effect = slow_delete
    downloader.add_torrents.side_effect = add
    bury = asyncio.create_task(subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10)))
    while "delete-start" not in order:
        await asyncio.sleep(0)

    async with _other_session(db_session) as other:
        other.add(Torrent(bangumi_id=11, rss_id=1, name="same", url="magnet:a", hash="a" * 40))
        await other.commit()
        torrent = (await other.execute(select(Torrent).where(Torrent.bangumi_id == 11))).scalar_one()
        submit = asyncio.create_task(download_submit.send(other, downloader, [torrent.id]))
        for _ in range(50):
            await asyncio.sleep(0)
        gate.set()
        await submit
    await bury

    assert order == ["delete-start", "delete-end", "add"]


async def test_a_hash_another_card_took_before_the_delete_locked_it_is_kept(db_session, account, site, downloader):
    from module.concurrency.mutation import mutation

    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=("a" * 40, "b" * 40))
    await _rule(db_session, 11, rss_id=1, mikan_id=99, hashes=(), title="other")

    async with mutation():
        bury = asyncio.create_task(subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10)))
        for _ in range(200):
            await asyncio.sleep(0)
        async with _other_session(db_session) as other:
            other.add(Torrent(bangumi_id=11, rss_id=1, name="same", url="magnet:a", hash="a" * 40))
            await other.commit()
    await bury

    assert deleted_by(downloader) == [["b" * 40]]


@pytest.mark.parametrize("feed_kind", ["aggregate", "single"])
async def test_a_kept_card_that_waited_for_review_stays_visible(db_session, account, site, downloader, feed_kind):
    from module.repositories.bangumi import BangumiRepository

    await _feed(db_session, 1, MY_BANGUMI if feed_kind == "aggregate" else SINGLE, aggregate=feed_kind == "aggregate")
    await _rule(db_session, 10, rss_id=1)
    (await _bangumi(db_session, 10)).pending_review = True
    await db_session.commit()

    await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=True, shown=await unsub_shown(db_session, 10))

    db_session.expire_all()
    listed = {b.id: b.deleted for b in await BangumiRepository(db_session).get_listed()}
    assert listed == {10: True}, "shown as a disabled card, not lost between the lists"


async def test_subscribing_brings_back_the_shown_disabled_card_before_a_hidden_tombstone(db_session, account, site, downloader):
    """A show with a hidden tombstone and a disabled card of the same
    subgroup (left by a merge undo): subscribing turns the shown card back
    on, so one card is listed, never two (TLC trace, BangumiLifecycleSameShow)."""
    from module.repositories.bangumi import BangumiRepository

    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=())
    row10 = await _bangumi(db_session, 10)
    row10.deleted, row10.active = True, True
    await db_session.commit()
    await _rule(db_session, 11, rss_id=1, hashes=(), series_id=10)
    row11 = await _bangumi(db_session, 11)
    row11.deleted, row11.active = True, False
    await db_session.commit()

    await subscription.mikan_subscribe(
        db_session, account, mikan_bangumi_id=4031, subgroup_id=583, language=2, trigger_refresh=False
    )

    db_session.expire_all()
    listed = {b.id: b.deleted for b in await BangumiRepository(db_session).get_listed()}
    assert listed == {10: False}


async def test_enabling_a_hidden_tombstone_beside_a_shown_card_of_the_show_is_refused(db_session):
    """A page loaded before the unsubscribe still offers the buried card;
    enabling it while a merge undo brought back a disabled card of the same
    show would list two cards (TLC trace, BangumiLifecycleSameShow)."""
    from module.repositories.bangumi import BangumiRepository
    from module.services.bangumi_rules import enable_rule

    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=())
    row10 = await _bangumi(db_session, 10)
    row10.deleted, row10.active = True, True
    await db_session.commit()
    await _rule(db_session, 11, rss_id=1, hashes=(), series_id=10)
    row11 = await _bangumi(db_session, 11)
    row11.deleted, row11.active = True, False
    await db_session.commit()

    answer = await enable_rule(db_session, 11)

    assert answer.status_code == 409
    db_session.expire_all()
    listed = {b.id: b.deleted for b in await BangumiRepository(db_session).get_listed()}
    assert listed == {10: True}
    assert (await enable_rule(db_session, 10)).status
