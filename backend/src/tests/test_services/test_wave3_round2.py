"""Wave 3B re-check (round 2): the interleavings the re-check found, each
as the test that failed before its fix. Races use two AsyncSessions on one
SQLite file, never a mocked single session."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select

from module.domain.models.bangumi import Bangumi
from module.domain.models.pending_enrichment import PendingTorrentEnrichment
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.mikan.account_client import (
    LOGIN_REQUIRED,
    SITE_CHANGED,
    UNEXPECTED,
    MikanAccountError,
    is_secure_site,
)
from module.mikan.parser import build_canonical_bangumi_url
from module.services import download_submit, subscription
from module.services.mikan_errors import ServiceError
from module.services.pending_enrichment import resolve_with_mikan_url
from tests.pending_helpers import resolve_as_seen
from tests.shown_helpers import unsub_shown
from tests.test_services import test_subscription_safety as _safety
from tests.test_services.test_subscription import (
    MY_BANGUMI,
    SINGLE,
    _bangumi,
    _feed,
    _rule,
)
from tests.test_services.test_subscription_safety import OTHER_ACCOUNT, _other_session

pytestmark = pytest.mark.asyncio

account, downloader, site = _safety.account, _safety.downloader, _safety.site


async def _torrents_of(session, bangumi_id):
    session.expire_all()
    return (await session.execute(select(Torrent).where(Torrent.bangumi_id == bangumi_id))).scalars().all()


# ------------------------------------------- N1: only {"success": true}


async def test_n1_an_uppercase_success_key_is_not_a_confirmation(db_session, account, site, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    site.subscriptions[(4031, 583)] = 0
    site.unsubscribe_answer = {"Success": True}

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert err.value.status_code == 502
    assert not (await _bangumi(db_session, 10)).deleted
    assert await _torrents_of(db_session, 10)
    downloader.torrents_delete.assert_not_awaited()


# ------------------------- N2: the account checked is the account used


async def test_n2_a_login_to_another_account_before_the_unsubscribe_is_sent_stops_it(
    db_session, account, site, downloader
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    site.subscriptions[(4031, 583)] = 0
    shown = await unsub_shown(db_session, 10)
    commit = db_session.commit
    switched = False

    async def commit_then_switch():
        nonlocal switched
        await commit()
        if not switched:
            switched = True
            site.username = "second"
            await account.login("second", site.password)

    with patch.object(db_session, "commit", commit_then_switch), pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=shown)

    assert err.value.error_code == LOGIN_REQUIRED
    assert (4031, 583) in site.subscriptions, "nothing was sent with the second login"
    assert not (await _bangumi(db_session, 10)).deleted
    downloader.torrents_delete.assert_not_awaited()


async def test_n2_a_login_to_another_account_while_mikan_answers_an_unsubscribe_changes_nothing_local(
    db_session, account, site, downloader
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    handle = site.handle

    async def switch_on_answer(request):
        reply = await handle(request)
        if request.url.path == "/Home/UnsubscribeBangumi":
            account._transport = httpx.MockTransport(handle)
            site.username = "second"
            await account.login("second", site.password)
        return reply

    account._transport = httpx.MockTransport(switch_on_answer)
    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert err.value.error_code == "local_changed"
    assert err.value.data["remote"] == "unsubscribed"
    assert not (await _bangumi(db_session, 10)).deleted
    downloader.torrents_delete.assert_not_awaited()


async def test_n2_a_login_to_another_account_while_mikan_answers_a_subscribe_changes_nothing_local(
    db_session, account, site, downloader
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _feed(db_session, 2, OTHER_ACCOUNT, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))
    handle = site.handle

    async def switch_on_answer(request):
        reply = await handle(request)
        if request.url.path == "/Home/SubscribeBangumi":
            account._transport = httpx.MockTransport(handle)
            site.username = "second"
            site._my_bangumi_link = lambda: f'<a href="{OTHER_ACCOUNT}">RSS</a>'
            await account.login("second", site.password)
        return reply

    account._transport = httpx.MockTransport(switch_on_answer)
    with pytest.raises(ServiceError) as err:
        await subscription.mikan_subscribe(
            db_session, account, mikan_bangumi_id=4031, subgroup_id=583, language=0, trigger_refresh=False
        )

    assert err.value.error_code == "local_changed"
    assert err.value.data["remote"] == "subscribed"
    row = await _bangumi(db_session, 10)
    assert row.deleted and row.rss_id != 2, "the first account's card is not revived on the second's feed"


# ------------------------- N3: the feed still belongs to the account


async def test_n3_a_feed_moved_to_another_account_while_mikan_answers_is_left_alone(
    db_session, account, site, downloader
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    handle = site.handle

    async def rebind_feed(request):
        if request.url.path == "/Home/UnsubscribeBangumi":
            async with _other_session(db_session) as other:
                (await other.get(RSSItem, 1)).url = OTHER_ACCOUNT
                await other.commit()
        return await handle(request)

    account._transport = httpx.MockTransport(rebind_feed)
    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert err.value.error_code == "local_changed"
    assert not (await _bangumi(db_session, 10)).deleted
    assert await _torrents_of(db_session, 10)
    downloader.torrents_delete.assert_not_awaited()


async def test_n3_a_feed_url_edit_waits_for_the_change_in_flight(db_session):
    from module.concurrency.mutation import mutation
    from module.models import RSSUpdate
    from module.services.rss_feeds import update_feed

    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await db_session.commit()
    async with mutation():
        edit = asyncio.create_task(update_feed(db_session, 1, RSSUpdate(url=OTHER_ACCOUNT)))
        await asyncio.sleep(0.05)
        assert not edit.done(), "a feed edit waits while an unsubscribe holds the feed"
    await edit
    db_session.expire_all()
    assert (await db_session.get(RSSItem, 1)).url == OTHER_ACCOUNT


# ------------------- N4: a confirmed feed delete takes nothing else along


async def _pending_on(session, rss_id, info_hash="d" * 40):
    session.add(PendingTorrentEnrichment(
        info_hash=info_hash, raw_name="other", homepage="https://mikanani.me/Home/Episode/x",
        url="u", rss_id=rss_id, first_seen_at=datetime.now(timezone.utc),
    ))
    await session.commit()


async def test_n4_a_pending_resolve_during_a_feed_delete_runs_and_its_card_stays(db_session, account, downloader):
    """Round 4: a resolve only writes rows, so it no longer waits for the
    downloader deleting the feed's files (the queue is handed back during
    the downloader call). The card it makes on the feed is not one the
    owner confirmed deleting: it stays, detached from the deleted feed."""
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 10, rss_id=1)
    await _pending_on(db_session, 1)
    tasks = []

    async def resolve_in_other_session():
        async with _other_session(db_session) as other:
            return await resolve_as_seen(other, "d" * 40, build_canonical_bangumi_url(789, 123), "Other", 1)

    async def delete(*_a, **_k):
        tasks.append(asyncio.create_task(resolve_in_other_session()))
        await asyncio.wait_for(asyncio.shield(tasks[0]), 1)
        return True

    downloader.torrents_delete.side_effect = delete
    result = await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert result["deleted_bangumi_ids"] == [10]
    resolved = await tasks[0]
    db_session.expire_all()
    kept = await _bangumi(db_session, resolved.bangumi_id)
    assert kept is not None and kept.rss_id is None
    assert (await db_session.execute(select(Bangumi.id))).scalars().all() == [resolved.bangumi_id]


async def test_n4_a_card_attached_to_the_feed_meanwhile_is_kept_detached(db_session, account, downloader):
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 10, rss_id=1)
    db_session.add(Series(id=50, mikan_bangumi_id=789, canonical_title="Other", normalized_title="other",
                          season=1, root_path="/b/Other"))
    await db_session.commit()

    async def attach_another_card(*_a, **_k):
        async with _other_session(db_session) as other:
            other.add(Bangumi(id=11, series_id=50, rss_id=1, mikan_subgroup_id=123, rss_link="",
                              group_name="X", filter=""))
            await other.commit()
        return True

    downloader.torrents_delete.side_effect = attach_another_card
    result = await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert result["deleted_bangumi_ids"] == [10]
    kept = await _bangumi(db_session, 11)
    assert kept is not None and kept.rss_id is None
    assert await _bangumi(db_session, 10) is None


# --------------------------------------- N5: one origin for one login


async def test_n5_a_site_change_during_an_explicit_login_saves_nothing_for_the_new_site(account, site):
    old = account.base_url()
    handle = site.handle

    async def switch_after_last_read(request):
        reply = await handle(request)
        if request.url.path == "/Home/MyBangumi":
            account._base_url = lambda: "https://new-site.invalid"
        return reply

    account._transport = httpx.MockTransport(switch_after_last_read)
    with pytest.raises(MikanAccountError) as err:
        await account.login(site.username, site.password)

    assert err.value.code == SITE_CHANGED
    assert account._store.load().base_url == old
    assert account.snapshot().state == "site_changed"


@pytest.mark.parametrize(
    "url,secure",
    [
        ("http://127.0.0.1:8080", True),
        ("http://localhost:8080", True),
        ("http://[::1]:8080", True),
        ("http://127.evil.example", False),
        ("http://127.0.0.1.evil.example", False),
        ("http://localhost.evil.example", False),
        ("https://mikanani.me", True),
    ],
)
async def test_n5_only_a_real_loopback_address_may_use_plain_http(url, secure):
    assert is_secure_site(url) is secure


# ------------------------------- N6: an explicit login loses to a logout


async def test_n6_an_explicit_login_that_ends_after_a_logout_saves_nothing(site, account):
    site.login_gate = asyncio.Event()
    posts = site.login_posts
    login = asyncio.create_task(account.login(site.username, site.password))
    while site.login_posts == posts:
        await asyncio.sleep(0)
    account.logout()
    site.login_gate.set()

    with pytest.raises(MikanAccountError) as err:
        await login

    assert err.value.code == LOGIN_REQUIRED
    assert account.snapshot().state == "logged_out"
    assert not account._store.path.exists()


# ----------------------------- N7: a rollback delete holds the hash lock


async def test_n7_a_rollback_delete_in_flight_keeps_the_task_another_card_submits_after_it(db_session, downloader):
    h = "a" * 40
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=(h,))
    await _rule(db_session, 11, rss_id=1, mikan_id=99, hashes=())
    held = {h}
    started, finish = asyncio.Event(), asyncio.Event()

    async def delete(hashes, *_a, **_k):
        started.set()
        await finish.wait()
        held.difference_update(hashes)
        return True

    async def add(**_k):
        held.add(h)
        return True

    downloader.torrents_delete.side_effect = delete
    downloader.add_torrents.side_effect = add
    cleanup = asyncio.create_task(download_submit.undo_submitted(db_session, downloader, {h: "/a"}, {10}))
    await asyncio.wait_for(started.wait(), 2)

    async def submit_for_11():
        async with _other_session(db_session) as other:
            torrent = Torrent(bangumi_id=11, rss_id=1, name="B", url="u", hash=h)
            other.add(torrent)
            await other.commit()
            result = await download_submit.submit(other, downloader, "/b", [torrent])
            await download_submit.mark_submitted(other, 11, result)
            await other.commit()

    other_submit = asyncio.create_task(submit_for_11())
    await asyncio.sleep(0.05)
    assert not downloader.add_torrents.await_count, "the submit waits for the rollback's delete"
    finish.set()
    await cleanup
    await other_submit

    assert h in held
    row = (await _torrents_of(db_session, 11))[0]
    assert row.downloaded


async def test_n7_a_rollback_after_another_card_recorded_the_hash_keeps_its_task(db_session, downloader):
    h = "a" * 40
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=(h,))
    await _rule(db_session, 11, rss_id=1, mikan_id=99, hashes=())
    async with _other_session(db_session) as other:
        torrent = Torrent(bangumi_id=11, rss_id=1, name="B", url="u", hash=h)
        other.add(torrent)
        await other.commit()
        result = await download_submit.submit(other, downloader, "/b", [torrent])
        await download_submit.mark_submitted(other, 11, result)
        await other.commit()

    await download_submit.undo_submitted(db_session, downloader, {h: "/a"}, {10})

    downloader.torrents_delete.assert_not_awaited()


# -------------------------- N9: waiting poster requests share one lock


async def test_n9_a_failed_poster_fetch_keeps_its_waiters_on_one_lock(tmp_path):
    from module.services.mikan_poster import poster_file

    gates = [asyncio.Event() for _ in range(3)]
    started = [asyncio.Event() for _ in range(3)]
    calls: list[int] = []
    inflight = 0
    peak = 0

    async def fetch(*_a, **_k):
        nonlocal inflight, peak
        i = len(calls)
        calls.append(i)
        inflight += 1
        peak = max(peak, inflight)
        started[i].set()
        try:
            await gates[i].wait()
            if i == 0:
                raise MikanAccountError(UNEXPECTED, "simulated")
            return b"img", "image/jpeg"
        finally:
            inflight -= 1

    account = SimpleNamespace(fetch_bytes=fetch)
    run = lambda: poster_file(account, "/images/Bangumi/abc.jpg", tmp_path)  # noqa: E731
    first = asyncio.create_task(run())
    await started[0].wait()
    second = asyncio.create_task(run())
    await asyncio.sleep(0)
    gates[0].set()
    with pytest.raises(ServiceError):
        await first
    await started[1].wait()
    third = asyncio.create_task(run())
    await asyncio.sleep(0.05)
    assert not started[2].is_set(), "the third request waits for the second, which holds the lock"
    gates[1].set()
    await second
    gates[2].set()
    await third
    assert peak == 1


# ------------- N10: a card moved to another subgroup forgets its old URL


async def test_n10_resolving_the_old_subgroups_url_after_a_move_finds_the_old_subgroup(
    db_session, account, site, downloader
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    before = build_canonical_bangumi_url(4031, 583)
    (await _bangumi(db_session, 10)).mikan_bangumi_url = before
    await db_session.commit()
    await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))
    await subscription.mikan_subscribe(
        db_session, account, mikan_bangumi_id=4031, subgroup_id=615, language=0, trigger_refresh=False
    )
    moved = await _bangumi(db_session, 10)
    assert moved.mikan_subgroup_id == 615 and moved.mikan_bangumi_url != before
    db_session.add(RSSItem(id=2, name="x", url="https://mikanani.me/RSS/Bangumi?bangumiId=4031", aggregate=False))
    await db_session.flush()
    await _pending_on(db_session, 2, "h" * 40)

    result = await resolve_as_seen(db_session, "h" * 40, before, "Show", 1)

    row = await _bangumi(db_session, result.bangumi_id)
    assert (row.mikan_subgroup_id, row.mikan_bangumi_url) == (583, before)
    assert result.bangumi_id != 10


async def test_n10_a_url_stamped_on_a_card_of_another_subgroup_is_not_taken_for_it(db_session):
    db_session.add(Series(id=1, mikan_bangumi_id=4031, canonical_title="Show", normalized_title="show",
                          season=1, root_path="/b/Show"))
    await db_session.flush()
    stale = build_canonical_bangumi_url(4031, 583)
    db_session.add(Bangumi(id=5, series_id=1, mikan_subgroup_id=615, rss_link="", group_name="K",
                           filter="", mikan_bangumi_url=stale))
    await db_session.flush()
    await _feed(db_session, 2, "https://mikanani.me/RSS/Bangumi?bangumiId=4031", aggregate=False)
    await _pending_on(db_session, 2, "h" * 40)

    result = await resolve_as_seen(db_session, "h" * 40, stale, "Show", 1)

    assert result.bangumi_id != 5
    assert (await _bangumi(db_session, result.bangumi_id)).mikan_subgroup_id == 583


# ----------------- N11: enable and undo of one show never both succeed


async def _merged_disabled_loser_and_buried_card(db_session):
    from module.services.bangumi_merge import BangumiMergeService

    db_session.add(Series(id=1, mikan_bangumi_id=42, canonical_title="X", normalized_title="x",
                          season=1, root_path="/X"))
    await db_session.flush()
    db_session.add_all([
        Bangumi(id=1, series_id=1, mikan_subgroup_id=370, rss_link="", group_name="A"),
        Bangumi(id=2, series_id=1, mikan_subgroup_id=371, rss_link="", group_name="B", deleted=True),
    ])
    await db_session.flush()
    history = await BangumiMergeService(db_session).merge(
        winner_id=1, loser_id=2, merge_reason="x", merged_by="x"
    )
    db_session.add(Bangumi(id=3, series_id=1, mikan_subgroup_id=371, rss_link="", group_name="B",
                           deleted=True, active=False))
    await db_session.commit()
    return history.id


async def _listed_of_identity(db_session):
    from module.repositories.bangumi import BangumiRepository

    db_session.expire_all()
    return sorted(b.id for b in await BangumiRepository(db_session).get_listed() if b.mikan_subgroup_id == 371)


async def test_n11_an_undo_started_while_an_enable_checks_the_show_is_refused(db_session):
    from module.repositories.bangumi import BangumiRepository
    from module.services import bangumi_rules
    from module.services.bangumi_merge import undo_and_commit

    history_id = await _merged_disabled_loser_and_buried_card(db_session)
    original = BangumiRepository.cards_of_identity
    undo: list[asyncio.Task] = []

    async def undo_in_other_session():
        async with _other_session(db_session) as other:
            return await undo_and_commit(other, history_id=history_id, undone_by="parallel")

    async def enable_reads_then_undo_runs(repo, *args, **kwargs):
        found = await original(repo, *args, **kwargs)
        if kwargs.get("exclude") == 3 and not undo:
            undo.append(asyncio.create_task(undo_in_other_session()))
            await asyncio.sleep(0.05)
        return found

    with patch.object(BangumiRepository, "cards_of_identity", enable_reads_then_undo_runs):
        result = await bangumi_rules.enable_rule(db_session, 3)
        with pytest.raises(ValueError, match="undo unavailable"):
            await undo[0]

    assert result.status
    assert await _listed_of_identity(db_session) == [3]


async def test_n11_an_enable_started_while_an_undo_checks_the_show_is_refused(db_session):
    from module.repositories.bangumi import BangumiRepository
    from module.services import bangumi_rules
    from module.services.bangumi_merge import undo_and_commit

    history_id = await _merged_disabled_loser_and_buried_card(db_session)
    original = BangumiRepository.cards_of_identity
    enable: list[asyncio.Task] = []

    async def enable_in_other_session():
        async with _other_session(db_session) as other:
            return await bangumi_rules.enable_rule(other, 3)

    async def undo_reads_then_enable_runs(repo, *args, **kwargs):
        found = await original(repo, *args, **kwargs)
        if kwargs.get("exclude") == 2 and not enable:
            enable.append(asyncio.create_task(enable_in_other_session()))
            await asyncio.sleep(0.05)
        return found

    with patch.object(BangumiRepository, "cards_of_identity", undo_reads_then_enable_runs):
        await undo_and_commit(db_session, history_id=history_id, undone_by="user")
        refused = await enable[0]

    assert refused.status_code == 409
    assert await _listed_of_identity(db_session) == [2]


async def test_n11_a_merge_started_while_an_enable_checks_the_card_never_leaves_the_loser_on(db_session):
    from module.repositories.bangumi import BangumiRepository
    from module.services import bangumi_rules
    from module.services.bangumi_merge import merge_and_commit

    db_session.add(Series(id=1, mikan_bangumi_id=42, canonical_title="X", normalized_title="x",
                          season=1, root_path="/X"))
    await db_session.flush()
    db_session.add_all([
        Bangumi(id=1, series_id=1, mikan_subgroup_id=370, rss_link="", group_name="A"),
        Bangumi(id=2, series_id=1, mikan_subgroup_id=371, rss_link="", group_name="B", deleted=True),
    ])
    await db_session.commit()
    original = BangumiRepository.cards_of_identity
    merge: list[asyncio.Task] = []

    async def merge_in_other_session():
        async with _other_session(db_session) as other:
            return await merge_and_commit(other, winner_id=1, loser_id=2, merge_reason="x", merged_by="x")

    async def enable_reads_then_merge_runs(repo, *args, **kwargs):
        found = await original(repo, *args, **kwargs)
        if kwargs.get("exclude") == 2 and not merge:
            merge.append(asyncio.create_task(merge_in_other_session()))
            await asyncio.sleep(0.05)
        return found

    with patch.object(BangumiRepository, "cards_of_identity", enable_reads_then_merge_runs):
        await bangumi_rules.enable_rule(db_session, 2)
        await merge[0]

    db_session.expire_all()
    assert await BangumiRepository(db_session).is_merged_loser(2)
    loser = await _bangumi(db_session, 2)
    assert loser.deleted and not loser.active


async def test_n11_changes_started_while_an_enable_checks_the_show_wait_for_it(db_session):
    """TLC's path before the queue: while the enable of card 1 checks the
    show, another session unsubscribes card 1, subscribes the show again
    (card 2 comes back) and disables card 2. Now they wait for the enable
    and run after it, so the show still ends with one card."""
    from module.concurrency.mutation import mutation
    from module.repositories.bangumi import BangumiRepository
    from module.services import bangumi_rules

    db_session.add(Series(id=1, mikan_bangumi_id=42, canonical_title="X", normalized_title="x",
                          season=1, root_path="/X"))
    await db_session.flush()
    db_session.add_all([
        Bangumi(id=1, series_id=1, mikan_subgroup_id=371, rss_link="", group_name="B"),
        Bangumi(id=2, series_id=1, mikan_subgroup_id=371, rss_link="", group_name="B",
                deleted=True, active=False),
    ])
    await db_session.commit()
    original = BangumiRepository.cards_of_identity
    others: list[asyncio.Task] = []

    async def unsubscribe_resubscribe_disable():
        async with _other_session(db_session) as other:
            async with mutation():
                await BangumiRepository(other).bury(1)
                await other.commit()
                revived = await bangumi_rules.revive_for_subscribe(
                    other, 1, 371, rss_id=None, rss_link_of=lambda sg: f"rss/{sg}"
                )
                await other.commit()
            assert (await bangumi_rules.disable_rule(other, revived[0], delete_files=False)).status

    async def enable_reads_then_others_start(repo, *args, **kwargs):
        found = await original(repo, *args, **kwargs)
        if kwargs.get("exclude") == 1 and not others:
            others.append(asyncio.create_task(unsubscribe_resubscribe_disable()))
            await asyncio.sleep(0.05)
            assert not others[0].done(), "the other changes wait for the enable"
        return found

    with patch.object(BangumiRepository, "cards_of_identity", enable_reads_then_others_start):
        result = await bangumi_rules.enable_rule(db_session, 1)
    await others[0]

    assert result.status
    assert len(await _listed_of_identity(db_session)) == 1


async def test_n11_a_subscribe_started_while_an_undo_checks_the_show_waits_for_it(db_session):
    """The undo checks the loser's show; a subscribe of the show started
    meanwhile waits for it, then turns the restored (disabled) loser back
    on instead of reviving the hidden tombstone beside it."""
    from module.concurrency.mutation import mutation
    from module.repositories.bangumi import BangumiRepository
    from module.services import bangumi_rules
    from module.services.bangumi_merge import undo_and_commit

    history_id = await _merged_disabled_loser_and_buried_card(db_session)
    original = BangumiRepository.cards_of_identity
    others: list[asyncio.Task] = []

    async def resubscribe():
        async with _other_session(db_session) as other, mutation():
            revived = await bangumi_rules.revive_for_subscribe(
                other, 1, 371, rss_id=None, rss_link_of=lambda sg: f"rss/{sg}"
            )
            await other.commit()
            return revived

    async def undo_reads_then_resubscribe_starts(repo, *args, **kwargs):
        found = await original(repo, *args, **kwargs)
        if kwargs.get("exclude") == 2 and not others:
            others.append(asyncio.create_task(resubscribe()))
            await asyncio.sleep(0.05)
            assert not others[0].done(), "the subscribe waits for the undo"
        return found

    with patch.object(BangumiRepository, "cards_of_identity", undo_reads_then_resubscribe_starts):
        await undo_and_commit(db_session, history_id=history_id, undone_by="user")
    assert await others[0] == [2]

    assert await _listed_of_identity(db_session) == [2]


# ------------------------- N12: a refused delete is not a done delete


async def test_n12_a_downloader_refusing_the_delete_leaves_the_card_and_its_rows(
    db_session, site, account, downloader
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    downloader.torrents_delete.return_value = False

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert err.value.error_code == "downloader_failed"
    assert err.value.status_code == 502
    assert err.value.data["remote"] == "unsubscribed"
    assert not (await _bangumi(db_session, 10)).deleted
    assert await _torrents_of(db_session, 10)


async def test_n12_a_downloader_refusing_a_feed_delete_keeps_the_feed(db_session, account, downloader):
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 10, rss_id=1)
    downloader.torrents_delete.return_value = False

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert err.value.error_code == "downloader_failed"
    db_session.expire_all()
    assert await db_session.get(RSSItem, 1) is not None
    assert await _bangumi(db_session, 10) is not None


@pytest.mark.parametrize("fail", ["timeout", 200])
async def test_n12_an_unconfirmed_unsubscribe_never_claims_mikan_is_unchanged(
    db_session, account, site, downloader, fail
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    if fail == "timeout":
        site.on_post = lambda: site._maybe_fail("timeout")
    else:
        site.unsubscribe_answer = {}

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    assert "Nothing was changed" not in err.value.msg_en
    assert "may" in err.value.msg_en and "nothing local" in err.value.msg_en.lower()
    assert err.value.body()["remote_state"] == "unknown"
    assert not (await _bangumi(db_session, 10)).deleted
