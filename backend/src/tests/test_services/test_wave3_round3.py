"""Wave 3B second re-check (round 3): every change waits in one queue
(``module.concurrency.mutation``). The re-check's counter-examples
(``test_verify2_observations.py``, where a green test meant the defect)
turned around: the second change is started while the first one is inside
the queue, must still be waiting there, and once the first one is through,
the end state is one a single change after another gives. Races use two
AsyncSessions on one SQLite file and two asyncio tasks, like two requests."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from module.concurrency.mutation import downloader_lane, mutation, serialized
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.mikan.account_client import SITE_CHANGED, MikanAccountError
from module.mikan.parser import build_canonical_bangumi_url
from module.models.rss import RSSUpdate
from module.repositories.bangumi import BangumiRepository
from module.services import bangumi_rules, download_submit, subscription
from module.services.bangumi_merge import undo_and_commit
from module.services.mikan_errors import ServiceError
from module.services.pending_enrichment import PendingEnrichmentService
from module.services.pending_resolve import PendingChanged, resolve_with_mikan_url
from module.services.rss_feeds import update_feed
from tests.fake_mikan import IDENTITY
from tests.pending_helpers import resolve_as_seen
from tests.shown_helpers import shown_of, unsub_shown
from tests.test_services import test_subscription_safety as _safety
from tests.test_services.test_subscription import (
    MY_BANGUMI,
    SINGLE,
    _bangumi,
    _feed,
    _rule,
)
from tests.test_services.test_subscription_safety import OTHER_ACCOUNT, _other_session
from tests.test_services.test_wave3_round2 import (
    _listed_of_identity,
    _merged_disabled_loser_and_buried_card,
    _pending_on,
)

pytestmark = pytest.mark.asyncio

account, downloader, site = _safety.account, _safety.downloader, _safety.site


async def _still_waiting(task: asyncio.Task) -> None:
    await asyncio.sleep(0.05)
    assert not task.done(), "the second change ran while the first one held the queue"


# ------------------------------------- F1: a re-subscribe and a merge undo


async def test_f1_an_undo_sent_while_a_resubscribe_picks_its_card_waits_and_is_refused(db_session, account, site):
    history = await _merged_disabled_loser_and_buried_card(db_session)
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await db_session.commit()
    assert await _listed_of_identity(db_session) == []
    read = BangumiRepository.get_by_series_and_subgroup
    undo: list[asyncio.Task] = []

    async def undo_in_other_session():
        async with _other_session(db_session) as other:
            return await undo_and_commit(other, history_id=history, undone_by="user")

    async def revive_reads_then_undo_is_sent(repo, *args, **kwargs):
        found = await read(repo, *args, **kwargs)
        if args == (1, 371) and found is None and (42, 371) in site.subscriptions and not undo:
            undo.append(asyncio.create_task(undo_in_other_session()))
            await _still_waiting(undo[0])
        return found

    with patch.object(BangumiRepository, "get_by_series_and_subgroup", revive_reads_then_undo_is_sent):
        response = await subscription.mikan_subscribe(
            db_session, account, mikan_bangumi_id=42, subgroup_id=371, language=0, trigger_refresh=False,
        )
        with pytest.raises(ValueError, match="undo unavailable"):
            await undo[0]

    assert response["remote"] == "subscribed"
    assert await _listed_of_identity(db_session) == [3]


# ------------------------- F2: a feed moved to another account meanwhile


async def test_f2_a_resubscribe_queued_behind_a_feed_edit_never_feeds_the_card_from_the_other_account(
    db_session, account, downloader,
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False, shown=await unsub_shown(db_session, 10))

    async def edit():
        async with _other_session(db_session) as other:
            return await update_feed(other, 1, RSSUpdate(url=OTHER_ACCOUNT))

    async def subscribe():
        async with _other_session(db_session) as other:
            return await subscription.mikan_subscribe(
                other, account, mikan_bangumi_id=4031, subgroup_id=583, language=0, trigger_refresh=False,
            )

    async with mutation():
        editor = asyncio.create_task(edit())
        await asyncio.sleep(0.03)
        subscriber = asyncio.create_task(subscribe())
        await _still_waiting(editor)
        await _still_waiting(subscriber)
    assert await asyncio.wait_for(editor, 3) == "updated"
    answer = await asyncio.wait_for(subscriber, 3)

    assert answer["aggregate_rss_id"] is None
    card = await _bangumi(db_session, 10)
    assert card.rss_id is None
    assert (await db_session.get(RSSItem, 1)).url == OTHER_ACCOUNT


# --------------------------- F3: a confirmed card list and SQLite's ids


async def _new_card_after(other, *, rss_id, card_id, info_hash):
    """A new card made after card ``card_id`` was deleted. SQLite used to
    give it the deleted card's id; migration 0017 makes ids never reused,
    so it gets a new one (returned)."""
    async with serialized(other):
        other.add(Series(id=20, mikan_bangumi_id=777, canonical_title="new", normalized_title="new",
                         season=1, root_path="/new"))
        await other.flush()
        card = Bangumi(series_id=20, rss_id=rss_id, mikan_subgroup_id=12, rss_link=SINGLE,
                       group_name="other", filter="")
        other.add(card)
        await other.flush()
        assert card.id > card_id
        other.add(Torrent(bangumi_id=card.id, rss_id=rss_id, hash=info_hash, url="new", name="other"))
        await other.commit()
        return card.id


async def test_f3_a_card_made_while_a_feed_delete_runs_waits_and_keeps_its_files(db_session, account, downloader):
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1)
    await db_session.commit()
    delete = subscription.delete_feeds_of
    other: list[asyncio.Task] = []

    async def remake_card_1():
        async with _other_session(db_session) as session:
            await bangumi_rules.delete_rule(session, 1, False, await shown_of(session, cards=[1]))
            return await _new_card_after(session, rss_id=None, card_id=1, info_hash="e" * 40)

    async def delete_with_a_request_sent_meanwhile(*args, **kwargs):
        other.append(asyncio.create_task(remake_card_1()))
        await _still_waiting(other[0])
        return await delete(*args, **kwargs)

    with patch.object(subscription, "delete_feeds_of", delete_with_a_request_sent_meanwhile):
        response = await subscription.unsubscribe_card(db_session, account, 1, keep_bangumi=False, shown=await unsub_shown(db_session, 1))
        await asyncio.wait_for(other[0], 3)

    assert response["deleted_bangumi_ids"] == [1]
    deleted = {h for call in downloader.torrents_delete.await_args_list for h in call.args[0]}
    assert "e" * 40 not in deleted
    remade = await _bangumi(db_session, other[0].result())
    assert remade is not None and remade.series_id == 20


async def test_f3_a_confirmation_of_a_card_whose_id_another_card_took_is_asked_again(
    db_session, account, downloader,
):
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _rule(db_session, 1, rss_id=1, mikan_id=11, hashes=("a" * 40,))
    await _rule(db_session, 2, rss_id=1, mikan_id=22, hashes=("b" * 40,))
    with pytest.raises(ServiceError) as asked:
        await subscription.unsubscribe_card(db_session, account, 1, keep_bangumi=False, shown=await unsub_shown(db_session, 1))
    assert asked.value.error_code == "shared_rss_confirm_required"
    shown = asked.value.data["shared_bangumis"]
    assert [card["id"] for card in shown] == [1, 2]
    await db_session.commit()

    async with _other_session(db_session) as other:
        assert (await bangumi_rules.delete_rule(other, 2, False, await shown_of(other, cards=[2]))).status
        await _pending_on(other, 1)
        new = await resolve_as_seen(other, "d" * 40, build_canonical_bangumi_url(777, 123), "New", 1)
        assert new.bangumi_id > 2
        async with serialized(other):
            other.add(Torrent(bangumi_id=new.bangumi_id, rss_id=1, name="new", url="u", hash="e" * 40))
            await other.commit()

    with pytest.raises(ServiceError) as again:
        await subscription.unsubscribe_card(
            db_session, account, 1, keep_bangumi=False, confirm_shared_rss=True,
            confirmed_bangumi_keys=[card["key"] for card in shown],
            shown=await unsub_shown(db_session, 1),
        )
    assert again.value.error_code == "shared_rss_confirm_required"
    assert downloader.torrents_delete.await_count == 0
    assert await _bangumi(db_session, new.bangumi_id) is not None
    now = again.value.data["shared_bangumis"]
    assert [card["id"] for card in now] == [1, new.bangumi_id]
    assert now[1]["key"] != shown[1]["key"]

    result = await subscription.unsubscribe_card(
        db_session, account, 1, keep_bangumi=False, confirm_shared_rss=True,
        confirmed_bangumi_keys=[card["key"] for card in now],
        shown=await unsub_shown(db_session, 1),
    )
    assert set(result["deleted_bangumi_ids"]) == {1, new.bangumi_id}


# ------------------------------------------ F4: a failed season collect


def _collect_fixture(downloader, info_hash):
    held: set[str] = set()

    async def add(**_kwargs):
        held.add(info_hash)
        return True

    async def delete(hashes, *_a, **_k):
        held.difference_update(hashes)
        return True

    async def holds(hashes):
        return {h for h in hashes if h in held}

    downloader.torrents_info.return_value = []
    downloader.held_hashes.side_effect = holds
    downloader.add_torrents.side_effect = add
    downloader.torrents_delete.side_effect = delete
    return held


async def _two_cards_on_one_feed(db_session):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 1, rss_id=1, mikan_id=11, hashes=())
    await _rule(db_session, 2, rss_id=1, mikan_id=22, hashes=())
    await db_session.commit()


async def _submit_for_card_2(db_session, downloader, info_hash):
    async with _other_session(db_session) as other:
        async with downloader_lane(), serialized(other):
            row = Torrent(bangumi_id=2, rss_id=1, name="B", url="u", hash=info_hash)
            other.add(row)
            await other.commit()
            result = await download_submit.submit(other, downloader, "/b", [row])
            await download_submit.mark_submitted(other, 2, result)
            await other.commit()


async def _collect_card_1(db_session, downloader, mark_submitted, info_hash):
    from module.services import collector
    from tests.test_services.test_collector import _posted

    card = await BangumiRepository(db_session).get_by_id(1)
    rows = [SimpleNamespace(name="ep1", url="u", homepage="http://local.invalid", hash=info_hash)]
    with patch("asyncio.to_thread", return_value=rows), patch.object(collector, "mark_submitted", mark_submitted):
        await collector.SeasonCollectorService.collect_season(db_session, downloader, _posted(card.series, card))


async def test_f4_a_submit_sent_while_a_collect_fails_waits_and_keeps_its_task(db_session):
    info_hash = "5" * 40
    downloader = AsyncMock()
    held = _collect_fixture(downloader, info_hash)
    await _two_cards_on_one_feed(db_session)
    other: list[asyncio.Task] = []

    async def record_fails_while_card_2_submits(*_args):
        other.append(asyncio.create_task(_submit_for_card_2(db_session, downloader, info_hash)))
        await _still_waiting(other[0])
        raise RuntimeError("fixture: recording card 1's collect failed")

    with pytest.raises(RuntimeError, match="recording card 1"):
        await _collect_card_1(db_session, downloader, record_fails_while_card_2_submits, info_hash)
    await asyncio.wait_for(other[0], 3)

    assert info_hash in held
    db_session.expire_all()
    row = (await db_session.execute(select(Torrent).where(Torrent.bangumi_id == 2))).scalar_one()
    assert row.downloaded


async def test_f4_a_failed_collect_keeps_a_task_another_card_recorded_before_it(db_session):
    info_hash = "5" * 40
    downloader = AsyncMock()
    held = _collect_fixture(downloader, info_hash)
    await _two_cards_on_one_feed(db_session)
    await _submit_for_card_2(db_session, downloader, info_hash)

    async def record_fails(*_args):
        raise RuntimeError("fixture: recording card 1's collect failed")

    with pytest.raises(RuntimeError, match="recording card 1"):
        await _collect_card_1(db_session, downloader, record_fails, info_hash)

    assert info_hash in held
    assert all(info_hash not in call.args[0] for call in downloader.torrents_delete.await_args_list)


# ----------------------------- F5: a pending row replaced under one hash


async def test_f5_a_resolve_of_a_pending_row_replaced_meanwhile_changes_nothing(db_session):
    info_hash = "d" * 40
    await _feed(db_session, 1, SINGLE, aggregate=False)
    await _feed(db_session, 2, MY_BANGUMI, aggregate=True)
    await _pending_on(db_session, 1, info_hash)
    looked_at = await PendingEnrichmentService(db_session).get(info_hash)
    seen_at = looked_at.first_seen_at.isoformat()

    async def resolve():
        async with _other_session(db_session) as other:
            return await resolve_with_mikan_url(
                other, info_hash, build_canonical_bangumi_url(777, 123), "New", 1,
                expect_rss_id=1, expect_first_seen_at=seen_at,
            )

    async with mutation():
        resolver = asyncio.create_task(resolve())
        await _still_waiting(resolver)
        async with _other_session(db_session) as other:
            await PendingEnrichmentService(other).remove(info_hash)
            await other.commit()
            await _pending_on(other, 2, info_hash)
    result = await asyncio.wait_for(resolver, 3)

    assert isinstance(result, PendingChanged)
    assert result.rss_id == 2
    db_session.expire_all()
    left = await PendingEnrichmentService(db_session).list_pending()
    assert [row.rss_id for row in left] == [2]
    assert (await db_session.execute(select(Bangumi.id))).first() is None


# -------------------------------- a second activation of one pending card


async def test_a_second_activation_sent_meanwhile_finds_the_card_no_longer_pending(db_session):
    from module.services import bangumi_download
    from module.services.rss_engine import BackfillResult

    db_session.add(Series(id=1, mikan_bangumi_id=1, canonical_title="X", normalized_title="x",
                          season=1, root_path="/X"))
    await db_session.flush()
    db_session.add(Bangumi(id=1, series_id=1, rss_link="", group_name="A", pending_review=True))
    await db_session.commit()
    gate = asyncio.Event()

    async def slow_download(*_args, **_kwargs):
        await gate.wait()
        return BackfillResult(ok=True, message="0 torrents")

    async def activate():
        async with _other_session(db_session) as other:
            return await bangumi_download.activate_pending(other, 1, None, None, None)

    with patch.object(bangumi_download.RSSEngine, "download_bangumi", slow_download), \
            patch.object(bangumi_download, "create_downloader"):
        first = asyncio.create_task(activate())
        second = asyncio.create_task(activate())
        await asyncio.sleep(0.05)
        gate.set()
        answers = sorted([(await first).status_code, (await second).status_code])

    assert answers == [200, 409]


# --------------------- F6: an automatic re-login stays on the site it began


def _switch_site_after_the_login_post(account, site, new_base):
    handle = site.handle

    async def answer(request):
        reply = await handle(request)
        if request.url.path == "/Account/Login" and request.method == "POST":
            account._base_url = lambda: new_base
        return reply

    account._transport = httpx.MockTransport(answer)


def _sent_to(site, host):
    return [r for r in site.requests if r.url.host == host]


async def test_f6_a_subscribe_whose_relogin_outlives_the_site_stops_before_the_new_site(account, site):
    stale = account._store.load().cookies
    site.expire_sessions()
    _switch_site_after_the_login_post(account, site, "https://new-site.invalid")

    with pytest.raises(MikanAccountError) as err:
        await account.subscribe_bangumi(4031, 583, 2)

    assert err.value.code == SITE_CHANGED
    assert _sent_to(site, "new-site.invalid") == []
    assert site.subscriptions == {}
    assert account._store.load().cookies == stale


async def test_f6_a_page_whose_relogin_outlives_the_site_sends_no_cookie_to_the_new_site(account, site):
    site.expire_sessions()
    _switch_site_after_the_login_post(account, site, "https://new-site.invalid")

    try:
        await account.fetch_page("/Home/Bangumi/4031")
    except MikanAccountError:
        pass

    assert all(IDENTITY not in r.headers.get("cookie", "") for r in _sent_to(site, "new-site.invalid"))
