"""Unsubscribing a Mikan show with its files while PikPak still moves them:
refused before Mikan is asked, and, when the move started only after that,
kept open until the files are free (``services/subscription.py``).

The real services run over ``FakeDrive`` and ``FakeMikan``."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry
from module.domain.ledger_states import OpKind, OpState
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.services import (
    download_removal,
    mikan_account,
    rss_feeds,
    subscription,
)
from module.services.mikan_errors import ServiceError
from tests.fake_mikan import TOKEN, FakeMikan
from tests.inbox_helpers import ledger_session
from tests.shown_helpers import mikan_shown, unsub_shown
from tests.test_ledger.test_relocate import SEASON_2, Mover, _mover

SHOW, SUBGROUP = 4031, 583


@pytest.fixture
async def ow(tmp_path, monkeypatch):
    async with ledger_session(tmp_path / "mikan.db") as session:
        mover = await _mover(session, monkeypatch)
        monkeypatch.setattr(download_removal, "ledger_drive", lambda _config: mover.drive)
        monkeypatch.setattr(rss_feeds, "create_downloader", lambda _config: None)
        yield mover


@pytest.fixture
def site():
    return FakeMikan()


@pytest.fixture
async def account(site, tmp_path):
    client = site.client(tmp_path / "mikan_session.enc")
    site.subscriptions[(SHOW, SUBGROUP)] = 0
    await client.login("owner", "s3cret")
    site.calls.clear()
    return client


async def subscribed_card(ow: Mover, torrent) -> int:
    """The torrent's card, fed by the account's MyBangumi feed."""
    card = await ow.card_of(torrent)
    feed = RSSItem(url=f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}", name="Mikan", aggregate=True)
    ow.session.add(feed)
    await ow.session.flush()
    await ow.session.execute(
        update(Bangumi).where(Bangumi.id == card).values(rss_id=feed.id, mikan_subgroup_id=SUBGROUP))
    await ow.session.execute(update(Series).values(mikan_bangumi_id=SHOW))
    await ow.session.commit()
    return card


async def from_the_card(ow, account, card):
    shown = await unsub_shown(ow.session, card)
    with checked_entry("api: unsubscribe"):
        return await subscription.unsubscribe_card(
            ow.session, account, card, keep_bangumi=False, shown=shown)


async def from_the_mikan_page(ow, account, card):
    shown = await mikan_shown(ow.session, SHOW, SUBGROUP)
    with checked_entry("api: unsubscribe"):
        return await subscription.mikan_unsubscribe(
            ow.session, account, mikan_bangumi_id=SHOW, subgroup_id=SUBGROUP, keep_bangumi=False, shown=shown)


async def tick(ow, account) -> None:
    with checked_entry("job mikan_commands"):
        await subscription.finish_commands(ow.session, account)


async def opened(ow, account) -> list[dict]:
    found = (await mikan_account.account_status(ow.session, account))["open_commands"]
    await ow.session.commit()
    return found


def on_unsubscribe(account, site, act) -> None:
    """``act`` runs after Mikan did an unsubscribe and before it answers."""
    async def handle(request):
        answer = await site.handle(request)
        if request.url.path == "/Home/UnsubscribeBangumi":
            await act()
        return answer
    account._transport = httpx.MockTransport(handle)


@pytest.fixture(params=[from_the_card, from_the_mikan_page])
def unsubscribe(request):
    return request.param


async def test_mikan_is_not_asked_while_the_files_move_to_another_season(ow, account, site, unsubscribe):
    torrent, _ = await ow.placed()
    card = await subscribed_card(ow, torrent)
    assert (await ow.edit(torrent, season=2)).status_code == 202

    with pytest.raises(ServiceError) as refused:
        await unsubscribe(ow, account, card)

    assert (refused.value.status_code, refused.value.error_code) == (409, "relocating")
    assert site.calls == [] and (SHOW, SUBGROUP) in site.subscriptions
    assert await opened(ow, account) == []


async def test_a_file_operation_that_starts_while_mikan_answers_is_waited_for(ow, account, site, unsubscribe):
    torrent, attempt = await ow.single()
    card = await subscribed_card(ow, torrent)

    async def a_tidy_starts():
        ow.drive.move_lag = 99
        await ow.tidy_attempt(attempt)
        (op,) = await ow.ops()
        assert op.kind is OpKind.PLACE and op.state in (OpState.RUNNING, OpState.PLACED)
        ow.drive.move_lag = 0

    on_unsubscribe(account, site, a_tidy_starts)
    with pytest.raises(ServiceError) as waits:
        await unsubscribe(ow, account, card)

    assert (waits.value.status_code, waits.value.error_code) == (409, "op_in_flight")
    assert waits.value.data == {"remote": "unsubscribed", "pending_bangumi_ids": [card]}
    assert "finishes this by itself" in waits.value.msg_en
    (still_open,) = await opened(ow, account)
    assert (still_open["wanted"], still_open["bangumi_ids"]) == ("unsubscribed", [card])
    asked = len(site.calls)
    await tick(ow, account)
    assert (await ow.card(card)).deleted is False
    assert len(site.calls) == asked, "a held card needs no look at Mikan"

    (video,) = await ow.ledger(attempt)
    ow.drive.land_now(video.file_id)
    await ow.settle()
    await tick(ow, account)

    row = await ow.card(card)
    assert (row.deleted, row.active) == (True, False)
    assert await opened(ow, account) == []


async def test_a_season_edit_made_while_mikan_answers_is_never_undone(ow, account, site, unsubscribe):
    """The owner moved the show to another season after they asked: the card
    is no longer the one they saw, so nothing of it is dropped."""
    torrent, _ = await ow.placed()
    card = await subscribed_card(ow, torrent)

    async def the_owner_edits():
        assert (await ow.edit(torrent, season=2)).status_code == 202

    on_unsubscribe(account, site, the_owner_edits)
    with pytest.raises(ServiceError) as changed:
        await unsubscribe(ow, account, card)

    assert (changed.value.status_code, changed.value.error_code) == (409, "local_changed")
    assert changed.value.data == {"remote": "unsubscribed"}
    await ow.settle()
    await tick(ow, account)
    assert (await ow.card(card)).deleted is False
    assert ow.names(SEASON_2) == ["Show S02E03.mkv"]
    assert await opened(ow, account) == []
