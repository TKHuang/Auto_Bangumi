"""Round 4: the 14 cases of the third review (/private/tmp/mikan-verify3,
``test_review3.py``), turned around. Each case there passed while the bug
was there; here each asserts the bug does not happen. They are written
against behaviour, not new names, so they run on the commit before this
round too, where they fail.

Two real SQLite sessions and separate tasks, as the owner's requests and
the scheduler are. Ids are never handed out twice (migration 0017), so a
card or feed made after one was deleted has a new id."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select

from module.concurrency.mutation import checked_entry, mutation, serialized
from module.concurrency.rss_lock import shared_rss_locks
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent
from module.mikan.parser import MikanRef, build_canonical_bangumi_url
from module.models.rss import RSSUpdate
from module.scheduler.jobs.rss_refresh import _build_feed_item
from module.services import bangumi_rules, mikan_account, subscription
from module.services.mikan_errors import ServiceError
from module.services.pending_enrichment import (
    PendingEnrichmentService,
    resolve_with_mikan_url,
)
from module.services.pipeline.rss_pipeline import RssPipeline
from module.services.rss_engine import RSSEngine
from module.services.rss_feeds import update_feed
from tests.shown_helpers import (
    mikan_shown,
    page_choice,
    season_shown,
    shown_of,
    unsub_shown,
)
from tests.test_services import test_subscription_safety as _safety
from tests.test_services import test_version_swap as _swap
from tests.test_services.test_subscription import (
    MY_BANGUMI,
    SINGLE,
    _bangumi,
    _feed,
    _rule,
)
from tests.test_services.test_subscription_safety import OTHER_ACCOUNT, _other_session
from tests.test_services.test_version_swap import V1_NAME, SwapStep, pin_back_to_v1
from tests.test_services.test_wave3_round2 import _pending_on
from tests.test_services.test_wave3_round3 import _still_waiting

account, downloader, site = _safety.account, _safety.downloader, _safety.site
world, base_path = _swap.world, _swap.base_path

pytestmark = pytest.mark.asyncio


async def _resolve(session, info_hash, url, title):
    """A resolve from the WebUI: it names the queued row it showed."""
    row = await PendingEnrichmentService(session).get(info_hash)
    return await resolve_with_mikan_url(
        session, info_hash, url, title, 1,
        expect_rss_id=row.rss_id, expect_first_seen_at=row.first_seen_at.isoformat(),
    )


async def _hashes_deleted(downloader) -> set[str]:
    return {h for call in downloader.torrents_delete.await_args_list for h in call.args[0]}


# ------------------- G1: an old confirmation of a feed that shrank to one card


async def test_g1_an_old_confirmation_never_deletes_a_card_made_after_it(db_session, account, downloader):
    await _feed(db_session, 1, SINGLE, aggregate=False)
    for card in (1, 2):
        await _rule(db_session, card, rss_id=1, mikan_id=card, hashes=(str(card) * 40,))
    with pytest.raises(ServiceError) as confirm:
        await subscription.unsubscribe_card(db_session, account, 1, keep_bangumi=False, shown=await unsub_shown(db_session, 1))
    keys = [card["key"] for card in confirm.value.data["shared_bangumis"]]
    async with _other_session(db_session) as other:
        for card in (2, 1):
            assert (await bangumi_rules.delete_rule(other, card, False, await shown_of(other, cards=[card]))).status
        await _pending_on(other, 1)
        new = await _resolve(other, "d" * 40, build_canonical_bangumi_url(777, 123), "New")
        async with serialized(other):
            other.add(Torrent(bangumi_id=new.bangumi_id, rss_id=1, name="new", url="u", hash="e" * 40))
            await other.commit()

    assert new.bangumi_id not in (1, 2)
    async with _other_session(db_session) as request:
        for target in (1, new.bangumi_id):
            with pytest.raises(ServiceError) as refused:
                await subscription.unsubscribe_card(
                    request, account, target, keep_bangumi=False,
                    confirm_shared_rss=True, confirmed_bangumi_keys=keys,
                    shown=await unsub_shown(request, target),
                )
            assert refused.value.status_code in (404, 409)

    assert "e" * 40 not in await _hashes_deleted(downloader)
    assert await _bangumi(db_session, new.bangumi_id) is not None


async def test_g1_a_confirmation_must_name_the_card_acted_on(db_session, account, downloader):
    """A single card's own feed, with a confirmation naming another card."""
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1, hashes=("a" * 40,))
    with pytest.raises(ServiceError) as refused:
        await subscription.unsubscribe_card(
            db_session, account, 1, keep_bangumi=False, confirm_shared_rss=True,
            confirmed_bangumi_keys=["2:2026-01-01T00:00:00.000000:9:9"],
            shown=await unsub_shown(db_session, 1),
        )
    assert refused.value.status_code == 409
    downloader.torrents_delete.assert_not_awaited()


# ------------------------ G3: the order of Mikan's answers and the local step


async def test_g3_a_resubscribe_sent_while_an_unsubscribe_waits_wins(db_session, account, site, downloader):
    """The owner unsubscribes, Mikan is slow to answer, the owner subscribes
    again. The subscribe waits for the unsubscribe of the same show, which
    then changes nothing local: the newer request decides."""
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 1, rss_id=1, hashes=("a" * 40,))
    await db_session.commit()
    sent, release = asyncio.Event(), asyncio.Event()
    site.subscriptions[(4031, 583)] = 0
    answer = site.handle

    async def slow_unsubscribe(request):
        response = await answer(request)
        if request.url.path.endswith("/UnsubscribeBangumi"):
            sent.set()
            await asyncio.wait_for(release.wait(), 3)
        return response

    account._transport = httpx.MockTransport(slow_unsubscribe)
    async with _other_session(db_session) as other:
        unsubscribing = asyncio.create_task(
            subscription.unsubscribe_card(other, account, 1, keep_bangumi=False, shown=await unsub_shown(other, 1))
        )
        await asyncio.wait_for(sent.wait(), 2)
        resubscribing = asyncio.create_task(subscription.mikan_subscribe(
            db_session, account, mikan_bangumi_id=4031, subgroup_id=583, language=0, trigger_refresh=False,
        ))
        await _still_waiting(resubscribing)
        release.set()
        with pytest.raises(ServiceError):
            await asyncio.wait_for(unsubscribing, 2)
        assert (await asyncio.wait_for(resubscribing, 2))["remote"] == "subscribed"

    assert (4031, 583) in site.subscriptions
    card = await _bangumi(db_session, 1)
    assert not card.deleted and card.active
    downloader.torrents_delete.assert_not_awaited()


async def test_g3_a_logout_while_the_unsubscribe_waits_for_its_turn_keeps_the_files(
    db_session, account, downloader,
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 1, rss_id=1, hashes=("a" * 40,))
    await db_session.commit()
    queued, proceed = asyncio.Event(), asyncio.Event()
    act = subscription._act_for_account

    async def signal(*args, **kwargs):
        queued.set()
        await proceed.wait()
        return await act(*args, **kwargs)

    async with _other_session(db_session) as other:
        with patch.object(subscription, "_act_for_account", signal):
            shown = await unsub_shown(other, 1)
            task = asyncio.create_task(subscription.unsubscribe_card(other, account, 1, keep_bangumi=False, shown=shown))
            await asyncio.wait_for(queued.wait(), 2)
            # Mikan answered; the local step now waits for its queue turn.
            async with mutation():
                proceed.set()
                await _still_waiting(task)
                account.logout()
            with pytest.raises(ServiceError) as refused:
                await asyncio.wait_for(task, 2)

    assert refused.value.status_code == 409
    downloader.torrents_delete.assert_not_awaited()
    assert not (await _bangumi(db_session, 1)).deleted


async def test_g3_a_logout_while_binding_waits_for_its_turn_adds_no_feed(db_session, account):
    async with _other_session(db_session) as other:
        queued = asyncio.Event()
        commit = other.commit

        async def signal():
            await commit()
            queued.set()

        with patch.object(other, "commit", signal):
            async with mutation():
                task = asyncio.create_task(mikan_account.bind_rss(other, account))
                await asyncio.wait_for(queued.wait(), 2)
                account.logout()
            with pytest.raises(ServiceError):
                await asyncio.wait_for(task, 2)

    db_session.expire_all()
    assert (await db_session.execute(select(RSSItem).where(RSSItem.url == MY_BANGUMI))).first() is None


# ------------------------- G5: an old network result and a feed or card moved


async def test_g5_a_refresh_drops_items_of_a_feed_moved_to_another_url(db_session):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await db_session.commit()
    resolving, release = asyncio.Event(), asyncio.Event()

    async def resolve(_hash):
        resolving.set()
        await asyncio.wait_for(release.wait(), 3)
        return MikanRef(mikan_bangumi_id=177, mikan_subgroup_id=133, canonical_title="Old")

    pipeline = RssPipeline(
        db_session, lock_registry=shared_rss_locks(), mikan_resolver=SimpleNamespace(resolve=resolve),
    )
    item = _build_feed_item(Torrent(name="Old", hash="c" * 40, url="u"), 1, MY_BANGUMI, "Old", 1, None)
    async with _other_session(db_session) as other:
        task = asyncio.create_task(pipeline.run_for_feed(1, [item]))
        await asyncio.wait_for(resolving.wait(), 2)
        assert await update_feed(other, 1, RSSUpdate(url=OTHER_ACCOUNT)) == "updated"
        release.set()
        await asyncio.wait_for(task, 2)

    db_session.expire_all()
    assert (await db_session.execute(select(Torrent).where(Torrent.hash == "c" * 40))).first() is None
    assert (await db_session.execute(select(Bangumi))).first() is None


async def test_g5_a_backfill_of_a_card_deleted_meanwhile_downloads_nothing(db_session, downloader):
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1, mikan_id=12, hashes=())
    await db_session.commit()
    fetching, release = asyncio.Event(), asyncio.Event()

    async def fetch(_fn):
        fetching.set()
        await asyncio.wait_for(release.wait(), 3)
        return [Torrent(name="Old episode", url="u", hash="e" * 40)]

    downloader.held_hashes.return_value = set()
    async with _other_session(db_session) as other:
        with patch("asyncio.to_thread", side_effect=fetch):
            task = asyncio.create_task(RSSEngine.download_bangumi(db_session, downloader, 1))
            await asyncio.wait_for(fetching.wait(), 2)
            assert (await bangumi_rules.delete_rule(other, 1, False, await shown_of(other, cards=[1]))).status
            await _pending_on(other, 1)
            card = await _resolve(other, "d" * 40, build_canonical_bangumi_url(777, 123), "New")
            release.set()
            result = await asyncio.wait_for(task, 2)

    assert card.bangumi_id != 1
    assert not result.ok
    downloader.add_torrents.assert_not_awaited()
    db_session.expire_all()
    assert (await db_session.execute(select(Torrent).where(Torrent.hash == "e" * 40))).first() is None


async def test_g5_a_season_collect_of_a_card_disabled_meanwhile_downloads_nothing(db_session, downloader):
    from module.repositories.bangumi import BangumiRepository
    from module.services.collector import SeasonCollectorService
    from tests.test_services.test_collector import _posted

    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1, hashes=())
    card = await BangumiRepository(db_session).get_by_id(1)
    posted = _posted(card.series, card)
    await db_session.commit()
    searching, release = asyncio.Event(), asyncio.Event()

    async def search(_fn):
        searching.set()
        await asyncio.wait_for(release.wait(), 3)
        return [Torrent(name="episode", url="u", hash="f" * 40)]

    downloader.held_hashes.return_value = set()
    downloader.torrents_info.return_value = []
    async with _other_session(db_session) as other:
        with patch("asyncio.to_thread", side_effect=search):
            task = asyncio.create_task(SeasonCollectorService.collect_season(db_session, downloader, posted))
            await asyncio.wait_for(searching.wait(), 2)
            assert (await bangumi_rules.disable_rule(other, 1, False)).status
            release.set()
            answer = await asyncio.wait_for(task, 2)

    assert not answer.status
    assert (await _bangumi(db_session, 1)).deleted
    downloader.add_torrents.assert_not_awaited()
    db_session.expire_all()
    downloaded = await db_session.execute(
        select(Torrent).where(Torrent.hash == "f" * 40, Torrent.downloaded.is_(True))
    )
    assert downloaded.first() is None


async def test_g5_a_poster_fetched_for_a_card_moved_to_another_show_is_not_saved(db_session):
    from module.domain.models.series import Series
    from module.services.poster import PosterService

    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1, hashes=())
    db_session.add(Series(id=30, mikan_bangumi_id=888, canonical_title="Other", normalized_title="other",
                          season=1, root_path="/b/Other"))
    await db_session.commit()
    old_series = (await _bangumi(db_session, 1)).series_id

    async def fetch_while_the_card_moves(_bangumi_row, _title):
        async with _other_session(db_session) as other:
            async with serialized(other):
                card = await other.get(Bangumi, 1)
                card.series_id = 30
                await other.commit()
        return "posters/old-show.jpg"

    service = PosterService(db_session)
    with patch.object(PosterService, "_fetch_mikan_poster", side_effect=fetch_while_the_card_moves):
        result = await service.refresh_poster(1)

    assert not result["success"]
    db_session.expire_all()
    for series_id in (old_series, 30):
        assert (await db_session.get(Series, series_id)).poster_url != "posters/old-show.jpg"


# ------------------------------------- G4: a recreate after its feed was replaced


async def test_g4_a_recreate_whose_feed_was_replaced_meanwhile_changes_nothing(db_session, downloader):
    from module.repositories.bangumi import BangumiRepository
    from module.repositories.rss import RSSRepository
    from module.services.collector import SeasonCollectorService
    from module.services.rss_engine import BackfillResult
    from module.services.rss_feeds import delete_feed
    from tests.test_services.test_collector import _posted

    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1)
    card = await BangumiRepository(db_session).get_by_id(1)
    posted = _posted(card.series, card)
    await db_session.commit()
    waiting = asyncio.Event()
    recreate = SeasonCollectorService.subscribe

    async def staged(*args, **kwargs):
        waiting.set()
        return await recreate(*args, **kwargs)

    with patch.object(SeasonCollectorService, "subscribe", staged), patch.object(
        RSSEngine, "download_bangumi", return_value=BackfillResult(ok=True, message="ok")
    ):
        async with _other_session(db_session) as other:
            async with shared_rss_locks().hold(1):
                task = asyncio.create_task(
                    SeasonCollectorService.subscribe_season(db_session, downloader, posted, delete_files=True, shown=await season_shown(db_session, posted))
                )
                await asyncio.wait_for(waiting.wait(), 3)
                await delete_feed(other, 1, False, await shown_of(other, feeds=[1]))
                async with serialized(other):
                    feed = await RSSRepository(other).create({"url": OTHER_ACCOUNT, "name": "new", "aggregate": True})
                    await other.commit()
                await _pending_on(other, feed.id)
                made = await _resolve(other, "d" * 40, build_canonical_bangumi_url(777, 123), "New")
                async with serialized(other):
                    other.add(Torrent(bangumi_id=made.bangumi_id, rss_id=feed.id, url="u", hash="e" * 40, name="new"))
                    await other.commit()
            try:
                answer = await asyncio.wait_for(task, 3)
            except Exception as exc:
                answer = exc

    assert not getattr(answer, "status", False)
    assert "e" * 40 not in await _hashes_deleted(downloader)
    assert await _bangumi(db_session, made.bangumi_id) is not None


# ------------------------------------------ G6: version work outside the queue


async def test_g6_reconcile_waits_while_another_change_holds_the_queue(world):
    async with mutation():
        with checked_entry("scheduled:rename"):
            task = asyncio.create_task(world.service().reconcile_slots())
        await _still_waiting(task)
    await asyncio.wait_for(task, 2)


async def test_g6_a_cancelled_swaps_staging_is_cleaned_in_its_turn(world):
    swap_id = await pin_back_to_v1(world)
    await world.service().drive(swap_id)
    swap = await world.swap(swap_id)
    await world.repo.advance_swap(swap_id, SwapStep.FETCHING, SwapStep.CANCELLED)
    await world.session.commit()
    world.cloud.finish_staged(swap.staging_task_id, f"{V1_NAME}.mp4")
    async with mutation():
        with checked_entry("scheduled:rename"):
            task = asyncio.create_task(world.service().run_pending_swaps())
        await _still_waiting(task)
        assert world.cloud.staging_has_files(world.slot_id)
    await asyncio.wait_for(task, 2)
    assert not world.cloud.staging_has_files(world.slot_id)


async def test_g6_a_downloader_change_outside_the_lane_is_refused_in_tests():
    from module.concurrency import mutation as queue

    if not hasattr(queue, "downloader_change"):
        pytest.fail("no guard on downloader calls")

    class Cloud:
        @queue.downloader_change
        async def torrents_delete(self, hashes):
            return True

    with checked_entry("http DELETE /bangumi"):
        with pytest.raises(queue.MutationOutsideLock):
            await Cloud().torrents_delete(["a" * 40])
        async with queue.downloader_lane():
            assert await Cloud().torrents_delete(["a" * 40])


# --------------------------------------- G7: deletes the downloader did not do


async def test_g7_a_redownload_never_deletes_a_task_another_card_shares(db_session, downloader):
    from module.services import bangumi_download

    await _feed(db_session, 1, SINGLE, aggregate=False)
    for card in (1, 2):
        await _rule(db_session, card, rss_id=1, mikan_id=card, hashes=("a" * 40,))
    row = (await db_session.execute(select(Torrent).where(Torrent.bangumi_id == 1))).scalar_one()
    await db_session.commit()
    with patch.object(bangumi_download, "create_downloader", return_value=downloader):
        answer = await bangumi_download.redownload_torrent(db_session, row.id)

    assert answer.status_code == 409
    downloader.torrents_delete.assert_not_awaited()
    downloader.add_torrents.assert_not_awaited()
    assert (await db_session.execute(select(Torrent).where(Torrent.bangumi_id == 2))).scalar_one()


async def test_g7_a_recreate_the_downloader_refused_keeps_the_old_cards(db_session, downloader):
    from module.services.collector import SeasonCollectorService

    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1)
    await db_session.commit()
    downloader.torrents_delete.return_value = False

    with pytest.raises(Exception) as refused:
        await SeasonCollectorService.subscribe(db_session, downloader, 1, [], partial=True, delete_files=True, expect=await page_choice(db_session, 1))

    assert getattr(refused.value, "status_code", None) == 502
    assert await _bangumi(db_session, 1) is not None
    db_session.expire_all()
    assert (await db_session.execute(select(Torrent).where(Torrent.bangumi_id == 1))).scalars().all()


# ---------------------------------- G8: a resolve of a row another feed queued


async def test_g8_a_resolve_of_a_row_replaced_by_another_feed_changes_nothing(db_session):
    from module.services.pending_enrichment import PendingChanged

    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _feed(db_session, 2, OTHER_ACCOUNT, aggregate=True)
    await _pending_on(db_session, 1)
    shown = await PendingEnrichmentService(db_session).get("d" * 40)
    shown_at = shown.first_seen_at.isoformat()
    async with _other_session(db_session) as other:
        async with serialized(other):
            await PendingEnrichmentService(other).remove("d" * 40)
            await other.commit()
        await _pending_on(other, 2)

    answer = await resolve_with_mikan_url(
        db_session, "d" * 40, build_canonical_bangumi_url(777, 123), "Original", 1,
        expect_rss_id=1, expect_first_seen_at=shown_at,
    )

    assert isinstance(answer, PendingChanged)
    [still_queued] = await PendingEnrichmentService(db_session).list_pending()
    assert still_queued.rss_id == 2
    with pytest.raises(TypeError):
        await resolve_with_mikan_url(db_session, "d" * 40, build_canonical_bangumi_url(777, 123), "Original", 1)


# ------------------------- G2: a subscribe never takes another account's card


async def test_g2_a_subscribe_leaves_another_accounts_enabled_card_alone(db_session, account, downloader):
    await _feed(db_session, 1, OTHER_ACCOUNT, aggregate=True)
    await _feed(db_session, 2, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 7, rss_id=1, hashes=("b" * 40,))
    await db_session.commit()

    subscribed = await subscription.mikan_subscribe(
        db_session, account, mikan_bangumi_id=4031, subgroup_id=583, language=0, trigger_refresh=False,
    )
    assert subscribed["aggregate_rss_id"] == 2
    card = await _bangumi(db_session, 7)
    assert not card.deleted and card.active and card.rss_id == 1

    unsubscribed = await subscription.mikan_unsubscribe(
        db_session, account, mikan_bangumi_id=4031, subgroup_id=583, keep_bangumi=False,
        shown=await mikan_shown(db_session, 4031, 583),
    )
    assert unsubscribed["deleted_bangumi_ids"] == []
    assert 7 in unsubscribed["skipped_bangumi_ids"]
    assert "b" * 40 not in await _hashes_deleted(downloader)


# --------------------------- a card busy with a downloader change, the others not


async def test_an_edit_of_a_card_whose_files_move_waits_and_other_cards_do_not(db_session):
    from module.concurrency.mutation import downloader_lane, outside_queue

    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1, mikan_id=1, hashes=())
    await _rule(db_session, 2, rss_id=1, mikan_id=2, hashes=())
    await db_session.commit()
    moving, release = asyncio.Event(), asyncio.Event()

    async def slow_move_of_card_1():
        async with downloader_lane(cards=[1]), serialized(db_session):
            async with outside_queue(db_session):
                moving.set()
                await release.wait()

    async def enable(card):
        async with _other_session(db_session) as other:
            return await bangumi_rules.enable_rule(other, card)

    mover = asyncio.create_task(slow_move_of_card_1())
    await asyncio.wait_for(moving.wait(), 2)
    other_card = await asyncio.wait_for(asyncio.create_task(enable(2)), 1)
    same_card = asyncio.create_task(enable(1))
    await _still_waiting(same_card)
    release.set()
    await asyncio.wait_for(mover, 2)
    assert other_card.status and (await asyncio.wait_for(same_card, 2)).status
