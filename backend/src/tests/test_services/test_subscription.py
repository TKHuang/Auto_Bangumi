"""Where a bangumi's episodes come from, and every branch of stopping them
(design §6 v2): remote first for a Mikan aggregate, nothing local on a
remote failure, never Mikan for a plain feed, a confirmation for a shared
feed, and ``keep_bangumi`` keeping the card and its files."""
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.services import subscription
from module.services.mikan_errors import ServiceError
from tests.fake_mikan import TOKEN, FakeMikan

pytestmark = pytest.mark.asyncio

MY_BANGUMI = f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}"
SINGLE = "https://mikanani.me/RSS/Bangumi?bangumiId=4031&subgroupid=583"


@pytest.fixture
def downloader():
    dl = AsyncMock()
    dl.torrents_delete.return_value = True
    with ExitStack() as stack:
        for target in (
            "module.services.bangumi_rules.create_downloader",
            "module.services.rss_feeds.create_downloader",
        ):
            stack.enter_context(patch(target, return_value=dl))
        yield dl


@pytest.fixture
def site():
    return FakeMikan()


@pytest.fixture
async def account(site, tmp_path):
    client = site.client(tmp_path / "mikan_session.enc")
    await client.login("owner", "s3cret")
    site.calls.clear()
    return client


async def _feed(session, rss_id: int, url: str, *, aggregate: bool) -> None:
    session.add(RSSItem(id=rss_id, name=f"feed{rss_id}", url=url, aggregate=aggregate, parser="mikan"))
    await session.flush()


async def _rule(
    session, bangumi_id: int, *, rss_id, mikan_id=4031, subgroup=583, rss_link=SINGLE,
    hashes=("a" * 40,), title="天是红河岸", series_id=None,
) -> None:
    if series_id is None:
        series_id = bangumi_id
        session.add(Series(
            id=bangumi_id, mikan_bangumi_id=mikan_id, canonical_title=f"{title}{bangumi_id}",
            normalized_title=f"{title}{bangumi_id}", season=1, root_path=f"/b/{title}{bangumi_id}",
        ))
        await session.flush()
    session.add(Bangumi(
        id=bangumi_id, series_id=series_id, rss_id=rss_id, mikan_subgroup_id=subgroup,
        rss_link=rss_link, group_name="ANi", filter="",
    ))
    await session.flush()
    for h in hashes:
        session.add(Torrent(bangumi_id=bangumi_id, rss_id=rss_id, name=f"t-{h[:4]}", url="u", hash=h))
    await session.commit()


async def _bangumi(session, bangumi_id):
    session.expire_all()
    return (await session.execute(select(Bangumi).where(Bangumi.id == bangumi_id))).scalar_one_or_none()


async def _feed_exists(session, rss_id) -> bool:
    session.expire_all()
    return (await session.execute(select(RSSItem.id).where(RSSItem.id == rss_id))).first() is not None


# ------------------------------------------------------------------ describe


async def test_describe_kinds(db_session):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _feed(db_session, 2, "https://other.example/rss/all", aggregate=True)
    await _feed(db_session, 3, SINGLE, aggregate=False)
    await _feed(db_session, 4, "https://mikanani.me/RSS/Bangumi?bangumiId=9", aggregate=False)
    await _rule(db_session, 10, rss_id=1, hashes=("a" * 40, "b" * 40))
    await _rule(db_session, 11, rss_id=2, mikan_id=11, hashes=())
    await _rule(db_session, 12, rss_id=3, mikan_id=12, hashes=("c" * 40,))
    await _rule(db_session, 13, rss_id=4, mikan_id=13, hashes=())
    await _rule(db_session, 14, rss_id=4, mikan_id=14, hashes=())
    await _rule(db_session, 15, rss_id=None, mikan_id=15, rss_link="https://nowhere.example/x", hashes=())

    kinds = {i: (await subscription.describe_source(db_session, i)).kind.value for i in range(10, 16)}

    assert kinds == {
        10: "mikan_aggregate", 11: "other_aggregate", 12: "single_rss",
        13: "shared_rss", 14: "shared_rss", 15: "none",
    }
    agg = await subscription.describe_source(db_session, 10)
    body = agg.to_json("logged_in")
    assert body["rss_url_display"] == "https://mikanani.me/RSS/MyBangumi?token=••••3f2a"
    assert TOKEN not in str(body)
    assert (body["mikan_bangumi_id"], body["mikan_subgroup_id"], body["mikan_ids_from"]) == (4031, 583, "db")
    assert body["owned_torrent_count"] == 2
    shared = await subscription.describe_source(db_session, 13)
    assert [b["id"] for b in shared.shared_bangumis] == [13, 14]
    assert (await subscription.describe_source(db_session, 12)).shared_bangumis == []
    assert await subscription.describe_source(db_session, 999) is None


async def test_describe_follows_rss_link_when_rss_id_is_null(db_session):
    await _feed(db_session, 3, SINGLE, aggregate=False)
    await _rule(db_session, 12, rss_id=None)

    source = await subscription.describe_source(db_session, 12)

    assert source.kind.value == "single_rss" and source.rss_id == 3


async def test_describe_finds_ids_in_rss_link_then_torrents(db_session):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, mikan_id=None, subgroup=None)
    source = await subscription.describe_source(db_session, 10)
    assert (source.mikan_bangumi_id, source.mikan_subgroup_id, source.ids_from) == (4031, 583, "rss_link")

    await _rule(db_session, 11, rss_id=1, mikan_id=None, subgroup=None, rss_link="", hashes=())
    db_session.add(Torrent(bangumi_id=11, name="x", url="u", hash="d" * 40,
                           mikan_bangumi_id=77, mikan_subgroup_id=8))
    await db_session.commit()
    source = await subscription.describe_source(db_session, 11)
    assert (source.mikan_bangumi_id, source.mikan_subgroup_id, source.ids_from) == (77, 8, "torrent")


# ----------------------------------------------------------- mikan aggregate


async def test_aggregate_keep_unsubscribes_then_detaches(db_session, account, site, downloader):
    site.subscriptions[(4031, 583)] = 0
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)

    result = await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=True)

    assert result == {
        "kind": "mikan_aggregate", "remote": "unsubscribed", "rss_deleted": False,
        "kept_bangumi_ids": [10], "deleted_bangumi_ids": [],
    }
    assert site.subscriptions == {}
    row = await _bangumi(db_session, 10)
    assert row is not None and row.rss_id is None and row.deleted is False
    assert await _feed_exists(db_session, 1)
    downloader.torrents_delete.assert_not_called()
    assert (await subscription.describe_source(db_session, 10)).kind.value == "none"


async def test_aggregate_delete_unsubscribes_then_deletes_rule_and_files(db_session, account, site, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, hashes=("a" * 40, "b" * 40))
    await _rule(db_session, 11, rss_id=1, mikan_id=99, hashes=("a" * 40,))

    result = await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=False)

    assert result["deleted_bangumi_ids"] == [10]
    assert ("POST", "/Home/UnsubscribeBangumi") in site.calls
    assert await _bangumi(db_session, 10) is None
    assert await _bangumi(db_session, 11) is not None
    downloader.torrents_delete.assert_awaited_once()
    deleted_hashes = downloader.torrents_delete.await_args.args[0]
    assert deleted_hashes == ["b" * 40], "a hash another rule owns keeps its files"


@pytest.mark.parametrize("setup,status,code", [
    (lambda site, account: setattr(site, "fail", "timeout"), 502, "mikan_unreachable"),
    (lambda site, account: setattr(site, "fail", 503), 502, "mikan_unreachable"),
    (lambda site, account: account.logout(), 409, "mikan_login_required"),
    (lambda site, account: (site.expire_sessions(), setattr(site, "password", "new")), 409, "mikan_auth_failed"),
])
@pytest.mark.parametrize("keep", [True, False])
async def test_aggregate_remote_failure_changes_nothing_local(
    db_session, account, site, downloader, setup, status, code, keep
):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    setup(site, account)

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=keep)

    assert (err.value.status_code, err.value.error_code) == (status, code)
    row = await _bangumi(db_session, 10)
    assert row is not None and row.rss_id == 1 and row.deleted is False
    downloader.torrents_delete.assert_not_called()


async def test_aggregate_not_subscribed_on_mikan_still_handles_local(db_session, account, site, downloader):
    site.unsubscribe_answer = {"success": False, "message": "not subscribed"}
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)

    result = await subscription.unsubscribe_card(db_session, account, 10, keep_bangumi=True)

    assert result["remote"] == "not_subscribed"
    assert (await _bangumi(db_session, 10)).rss_id is None


async def test_aggregate_without_ids_needs_a_manual_url(db_session, account, site, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1, mikan_id=None, subgroup=None, rss_link="", hashes=())

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 10)
    assert (err.value.status_code, err.value.error_code) == (422, "mikan_ids_missing")
    with pytest.raises(ServiceError) as bad:
        await subscription.unsubscribe_card(db_session, account, 10, manual_mikan_url="https://x/y")
    assert bad.value.error_code == "invalid_mikan_url"
    assert site.calls == []

    site.subscriptions[(4031, 615)] = 0
    await subscription.unsubscribe_card(
        db_session, account, 10, manual_mikan_url="https://mikanani.me/Home/Bangumi/4031#615"
    )
    assert site.subscriptions == {}


# ------------------------------------------------------------------- feeds


async def test_single_keep_detaches_then_deletes_feed_without_mikan(db_session, account, site, downloader):
    await _feed(db_session, 3, SINGLE, aggregate=False)
    await _rule(db_session, 12, rss_id=3, hashes=("c" * 40,))
    db_session.add(Torrent(rss_id=3, bangumi_id=None, name="orphan", url="u", hash="e" * 40))
    await db_session.commit()

    result = await subscription.unsubscribe_card(db_session, account, 12, keep_bangumi=True)

    assert result == {
        "kind": "single_rss", "remote": "skipped", "rss_deleted": True,
        "kept_bangumi_ids": [12], "deleted_bangumi_ids": [],
    }
    assert site.calls == []
    assert not await _feed_exists(db_session, 3)
    row = await _bangumi(db_session, 12)
    assert row is not None and row.rss_id is None
    hashes = (await db_session.execute(select(Torrent.hash, Torrent.rss_id))).all()
    assert hashes == [("c" * 40, None)]
    downloader.torrents_delete.assert_not_called()
    assert (await subscription.describe_source(db_session, 12)).kind.value == "none"


async def test_single_delete_removes_feed_rule_and_files_without_mikan(db_session, account, site, downloader):
    await _feed(db_session, 3, SINGLE, aggregate=False)
    await _rule(db_session, 12, rss_id=3, hashes=("c" * 40,))

    result = await subscription.unsubscribe_card(db_session, account, 12, keep_bangumi=False)

    assert result["deleted_bangumi_ids"] == [12] and result["rss_deleted"] is True
    assert site.calls == []
    assert not await _feed_exists(db_session, 3)
    assert await _bangumi(db_session, 12) is None
    assert downloader.torrents_delete.await_args.args[0] == ["c" * 40]


async def test_single_delete_keeps_everything_when_the_downloader_fails(db_session, account, site, downloader):
    downloader.torrents_delete.side_effect = RuntimeError("pikpak down")
    await _feed(db_session, 3, SINGLE, aggregate=False)
    await _rule(db_session, 12, rss_id=3)

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 12, keep_bangumi=False)

    assert (err.value.status_code, err.value.error_code) == (502, "downloader_failed")
    assert await _feed_exists(db_session, 3)
    assert await _bangumi(db_session, 12) is not None


@pytest.mark.parametrize("keep", [True, False])
async def test_shared_feed_needs_confirmation(db_session, account, site, downloader, keep):
    await _feed(db_session, 4, "https://mikanani.me/RSS/Search?searchstr=x", aggregate=False)
    await _rule(db_session, 13, rss_id=4, mikan_id=13, hashes=("1" * 40,))
    await _rule(db_session, 14, rss_id=4, mikan_id=14, hashes=("2" * 40,))

    with pytest.raises(ServiceError) as err:
        await subscription.unsubscribe_card(db_session, account, 13, keep_bangumi=keep)
    assert (err.value.status_code, err.value.error_code) == (409, "shared_rss_confirm_required")
    assert [b["id"] for b in err.value.data["shared_bangumis"]] == [13, 14]
    assert await _feed_exists(db_session, 4)

    result = await subscription.unsubscribe_card(
        db_session, account, 13, keep_bangumi=keep, confirm_shared_rss=True
    )

    assert site.calls == []
    assert not await _feed_exists(db_session, 4)
    if keep:
        assert sorted(result["kept_bangumi_ids"]) == [13, 14]
        assert (await _bangumi(db_session, 13)).rss_id is None
        assert (await _bangumi(db_session, 14)).rss_id is None
        downloader.torrents_delete.assert_not_called()
    else:
        assert sorted(result["deleted_bangumi_ids"]) == [13, 14]
        assert await _bangumi(db_session, 13) is None and await _bangumi(db_session, 14) is None
        assert sorted(downloader.torrents_delete.await_args.args[0]) == ["1" * 40, "2" * 40]


async def test_other_aggregate_and_no_source_are_refused(db_session, account, site, downloader):
    await _feed(db_session, 2, "https://other.example/all", aggregate=True)
    await _rule(db_session, 11, rss_id=2)
    await _rule(db_session, 15, rss_id=None, mikan_id=15, rss_link="", hashes=())

    for bangumi_id, code in ((11, "unsupported_source"), (15, "no_source")):
        with pytest.raises(ServiceError) as err:
            await subscription.unsubscribe_card(db_session, account, bangumi_id)
        assert (err.value.status_code, err.value.error_code) == (400, code)
    with pytest.raises(ServiceError) as missing:
        await subscription.unsubscribe_card(db_session, account, 404)
    assert missing.value.status_code == 404
    assert site.calls == []


# --------------------------------------------------------- Mikan page side


async def test_mikan_unsubscribe_handles_only_aggregate_rules(db_session, account, site, downloader):
    site.subscriptions[(4031, 583)] = 0
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _feed(db_session, 3, SINGLE, aggregate=False)
    await _rule(db_session, 10, rss_id=1)
    await _rule(db_session, 12, rss_id=3, subgroup=615, hashes=(), series_id=10)

    result = await subscription.mikan_unsubscribe(
        db_session, account, mikan_bangumi_id=4031, subgroup_id=None, keep_bangumi=False
    )

    assert result == {"remote": "unsubscribed", "kept_bangumi_ids": [], "deleted_bangumi_ids": [10]}
    assert await _bangumi(db_session, 10) is None
    assert (await _bangumi(db_session, 12)).rss_id == 3


async def test_mikan_unsubscribe_failure_changes_nothing(db_session, account, site, downloader):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await _rule(db_session, 10, rss_id=1)
    site.fail = "connect"

    with pytest.raises(ServiceError):
        await subscription.mikan_unsubscribe(
            db_session, account, mikan_bangumi_id=4031, subgroup_id=583, keep_bangumi=False
        )
    assert (await _bangumi(db_session, 10)).rss_id == 1


async def test_mikan_subscribe_schedules_refresh_of_the_bound_feed(db_session, account, site):
    await _feed(db_session, 1, MY_BANGUMI, aggregate=True)
    await db_session.commit()
    with patch.object(subscription, "schedule_feed_refresh") as schedule:
        result = await subscription.mikan_subscribe(
            db_session, account, mikan_bangumi_id=4031, subgroup_id=583, language=2, trigger_refresh=True
        )
        no_refresh = await subscription.mikan_subscribe(
            db_session, account, mikan_bangumi_id=4031, subgroup_id=615, language=0, trigger_refresh=False
        )

    assert result == {"remote": "subscribed", "aggregate_rss_id": 1, "refresh_scheduled": True}
    assert no_refresh["refresh_scheduled"] is False
    schedule.assert_called_once_with(1)
    assert site.subscriptions == {(4031, 583): 2, (4031, 615): 0}


async def test_mikan_subscribe_without_a_bound_feed_does_not_refresh(db_session, account, site):
    with patch.object(subscription, "schedule_feed_refresh") as schedule:
        result = await subscription.mikan_subscribe(
            db_session, account, mikan_bangumi_id=4031, subgroup_id=None, language=0, trigger_refresh=True
        )
    assert result == {"remote": "subscribed", "aggregate_rss_id": None, "refresh_scheduled": False}
    schedule.assert_not_called()
