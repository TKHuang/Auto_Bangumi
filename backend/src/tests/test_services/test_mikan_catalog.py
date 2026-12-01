"""The Mikan page reads: catalog, search and three-column details joined
with the local rules in a fixed number of SQL statements."""
from contextlib import contextmanager

import pytest
from sqlalchemy import event

from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.services import mikan_catalog
from module.services.mikan_errors import ServiceError
from tests.fake_mikan import TOKEN, FakeMikan

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _fresh_cache():
    mikan_catalog.clear_cache()
    yield
    mikan_catalog.clear_cache()


@pytest.fixture
def site():
    return FakeMikan()


@pytest.fixture
def account(site, tmp_path):
    return site.client(tmp_path / "s.enc")


@contextmanager
def count_sql(session):
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def _seed_4031(session) -> None:
    session.add_all([
        RSSItem(id=1, name="agg", url=f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}", aggregate=True),
        RSSItem(id=2, name="single", url="https://mikanani.me/RSS/Bangumi?bangumiId=4031&subgroupid=615"),
        Series(id=1, mikan_bangumi_id=4031, canonical_title="天是红河岸", normalized_title="t",
               season=1, root_path="/b/t"),
    ])
    await session.flush()
    session.add_all([
        Bangumi(id=10, series_id=1, rss_id=1, mikan_subgroup_id=583, group_name="ANi", filter=""),
        Bangumi(id=11, series_id=1, rss_id=2, mikan_subgroup_id=615, group_name="Kirara", filter="",
                deleted=True),
    ])
    await session.flush()
    session.add_all([
        Torrent(bangumi_id=10, name="a", url="u", hash="a" * 40),
        Torrent(bangumi_id=10, name="b", url="u", hash="b" * 40),
    ])
    await session.commit()


async def test_catalog_home_with_local_rules(db_session, account, site):
    await _seed_4031(db_session)
    await account.login("owner", "s3cret")

    result = await mikan_catalog.catalog(db_session, account, None, None)

    assert (result["year"], result["season"]) == (2026, "秋")
    assert len(result["groups"]) == 9 and result["seasons"][0] == {"year": 2026, "season": "秋", "label": "2026 秋季番组"}
    card = result["groups"][0]["cards"][0]
    assert card["bangumi_id"] == 4031 and card["mikan_subscribed"] is True
    assert card["poster_url"] == "/api/v1/mikan/poster?path=/images/Bangumi/202607/936c616f.jpg"
    assert [(r["bangumi_id"], r["source_type"], r["active"]) for r in card["ab_rules"]] == [
        (10, "mikan_aggregate", True), (11, "single_rss", False),
    ]
    other = result["groups"][0]["cards"][1]
    assert other["ab_rules"] == [] and other["mikan_subscribed"] is False


async def test_catalog_logged_out_shows_no_subscription(db_session, account):
    result = await mikan_catalog.catalog(db_session, account, None, None)
    assert not any(c["mikan_subscribed"] for g in result["groups"] for c in g["cards"])


async def test_catalog_other_season_and_aliases(db_session, account, site):
    result = await mikan_catalog.catalog(db_session, account, 2026, "spring")
    assert (result["year"], result["season"]) == (2026, "春")
    assert result["seasons"] and [g["day_of_week"] for g in result["groups"]][:2] == [1, 2]
    assert ("GET", "/Home/BangumiCoverFlowByDayOfWeek") in site.calls

    for year, season in ((2026, None), (None, "春"), (2026, "x"), (1800, "春")):
        with pytest.raises(ServiceError) as err:
            await mikan_catalog.catalog(db_session, account, year, season)
        assert err.value.status_code == 422


async def test_catalog_is_cached_until_the_account_changes(db_session, account, site):
    await mikan_catalog.catalog(db_session, account, None, None)
    await mikan_catalog.catalog(db_session, account, None, None)
    assert site.calls.count(("GET", "/")) == 1

    await account.login("owner", "s3cret")
    await mikan_catalog.catalog(db_session, account, None, None)
    await account.subscribe_bangumi(4031, 583)
    await mikan_catalog.catalog(db_session, account, None, None)
    assert site.calls.count(("GET", "/")) == 3


async def test_unreachable_mikan_is_502(db_session, account, site):
    site.fail = "timeout"
    with pytest.raises(ServiceError) as err:
        await mikan_catalog.catalog(db_session, account, None, None)
    assert (err.value.status_code, err.value.error_code) == (502, "mikan_unreachable")


async def test_search(db_session, account):
    result = await mikan_catalog.search(db_session, account, "  僵尸 ")
    assert result["query"] == "僵尸"
    assert result["results"][0]["bangumi_id"] == 3099
    for bad in ("", "   ", "x" * 101):
        with pytest.raises(ServiceError):
            await mikan_catalog.search(db_session, account, bad)


async def test_detail_three_columns_with_local_status(db_session, account, site):
    await _seed_4031(db_session)
    await account.login("owner", "s3cret")

    result = await mikan_catalog.detail(db_session, account, 4031)

    assert result["title"] == "天是红河岸" and result["jp_title"] == "天は赤い河のほとり"
    assert result["air_day"] == "星期二" and result["start_date"] == "7/7/2026"
    assert result["official_url"].startswith("https://www.vap.co.jp/")
    assert result["bgm_url"] == "https://bgm.tv/subject/627648"
    assert result["mikan_url"] == "https://mikanani.me/Home/Bangumi/4031"
    assert result["rss_url"] == "https://mikanani.me/RSS/Bangumi?bangumiId=4031"
    assert result["mikan_subscribed"] is True
    kirara, ani = result["subgroups"]
    assert (ani["subgroup_id"], ani["mikan_subscribed"], ani["language"]) == (583, True, 2)
    assert (ani["ab_bangumi_id"], ani["ab_source_type"], ani["ab_active"], ani["ab_owned_torrent_count"]) == (
        10, "mikan_aggregate", True, 2,
    )
    assert (kirara["ab_bangumi_id"], kirara["ab_source_type"], kirara["ab_active"]) == (11, "single_rss", False)
    assert kirara["rss_url"] == "https://mikanani.me/RSS/Bangumi?bangumiId=4031&subgroupid=615"
    assert kirara["see_more_url"] == "https://mikanani.me/Home/Bangumi/4031#615"
    episode = ani["episodes"][0]
    assert episode["size"] == "393.6 MB" and episode["published_at"] == "2026/11/25 01:36"
    assert episode["torrent_url"].startswith("https://mikanani.me/Download/")
    assert episode["episode_url"].startswith("https://mikanani.me/Home/Episode/")
    assert episode["magnet"].startswith("magnet:?xt=urn:btih:")
    assert ("GET", "/Home/ExpandEpisodeTable") in site.calls
    assert all(s["episodes_truncated"] is False for s in result["subgroups"])
    assert [r["owned_torrent_count"] for r in result["ab_rules"]] == [2, 0]


async def test_detail_without_full_episodes_skips_the_tables(db_session, account, site):
    result = await mikan_catalog.detail(db_session, account, 4031, full_episodes=False)
    assert ("GET", "/Home/ExpandEpisodeTable") not in site.calls
    assert result["subgroups"][0]["episodes_truncated"] is True


async def test_unknown_bangumi_is_404(db_session, account):
    with pytest.raises(ServiceError) as err:
        await mikan_catalog.detail(db_session, account, 999999)
    assert err.value.status_code == 404


async def test_episodes_endpoint(account):
    result = await mikan_catalog.episodes(account, 4031, 583, take=50)
    assert len(result["episodes"]) == 3 and result["episodes_truncated"] is False


async def _seed_many(session, shows: int) -> list[int]:
    session.add(RSSItem(id=1, name="agg", url=f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}", aggregate=True))
    for i in range(1, shows + 1):
        session.add(Series(id=i, mikan_bangumi_id=5000 + i, canonical_title=f"s{i}",
                           normalized_title=f"s{i}", season=1, root_path=f"/b/{i}"))
    await session.flush()
    for i in range(1, shows + 1):
        session.add(Bangumi(id=i, series_id=i, rss_id=1, mikan_subgroup_id=i, group_name="g", filter=""))
        session.add(Torrent(bangumi_id=i, name="t", url="u", hash=f"{i:040d}"))
    await session.commit()
    return [5000 + i for i in range(1, shows + 1)]


@pytest.mark.parametrize("shows", [1, 30])
async def test_local_join_is_a_fixed_number_of_statements(db_session, shows):
    ids = await _seed_many(db_session, shows)

    with count_sql(db_session) as statements:
        rules, rows = await mikan_catalog._local_rules(db_session, ids)
        from module.repositories.torrent import TorrentRepository

        await TorrentRepository(db_session).visible_counts_of([r.bangumi_id for r in rows])

    assert len(rules) == shows
    assert len(statements) == 3
