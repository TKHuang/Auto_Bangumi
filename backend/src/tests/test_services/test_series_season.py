"""A new series takes its season from the Mikan show title first, the
torrent name second; the owner's season wins and a known series keeps its."""

from unittest.mock import patch

import pytest
from sqlalchemy import select

from module.concurrency.mutation import mutation
from module.conf import settings
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.parser.title_parser import MikanParserResult
from module.mikan.parser import MikanRef
from module.models import RSSItem as RSSItemModel
from module.models import Torrent as TorrentModel
from module.rss.analyser import RSSAnalyser
from module.scheduler.jobs.rss_refresh import _parse_torrent_title
from module.services.collector import SubscribeItem, _insert
from module.services.pipeline.rss_pipeline import FeedItem, finalize_resolved_item

ANI = "[1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"

# Production shows whose series got season 1 (RCA 27, 32, 60, 65), and
# the cases a season marker must not be read from.
CASES = [
    ("【我推的孩子】 第二季", f"[ANi] 【我推的孩子】 - 12 {ANI}", 2),
    (
        "Re：从零开始的异世界生活 第二季",
        "[动漫国字幕组&LoliHouse] Re:从零开始的异世界生活 / Re:Zero kara Hajimeru "
        "Isekai Seikatsu - 26-38 合集 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]",
        2,
    ),
    ("碧蓝之海 第三季", f"[ANi] GRAND BLUE 碧蓝之海 3 - 01 {ANI}", 3),
    ("幼女战记 第二季", f"[ANi] 幼女战记 2 - 01 {ANI}", 2),
    ("石纪元 科学与未来 第3部分", f"[ANi] Dr. STONE 石纪元 科学与未来 S04 - 13 {ANI}", 4),
    ("夜樱家的大作战 第二季 第2部分", f"[ANi] 夜樱家的大作战 - 13 {ANI}", 2),
    ("Re：从零开始的异世界生活 第二季 后半部分", f"[ANi] Re：从零开始的异世界生活 - 14 {ANI}", 2),
    # An explicit season 1 wins over the torrent's; a part is not a season.
    ("某番 第一季", f"[ANi] 某番 S04 - 01 {ANI}", 1),
    ("某番 S01", f"[ANi] 某番 S04 - 01 {ANI}", 1),
    ("某番 Part 3", f"[ANi] 某番 S04 - 01 {ANI}", 4),
    # Season 0 is a season, not a missing one.
    ("某番 S00", f"[ANi] 某番 S04 - 01 {ANI}", 0),
]


def _feed_item(raw_name: str, info_hash: str = "h1") -> FeedItem:
    title, season, poster, group = _parse_torrent_title(raw_name)
    return FeedItem(
        info_hash=info_hash,
        raw_name=raw_name,
        homepage=f"https://mikanani.me/Home/Episode/{info_hash}",
        url=f"magnet:?xt=urn:btih:{info_hash}",
        rss_id=1,
        published_at=None,
        rss_link="https://mikanani.me/RSS/MyBangumi?token=x",
        parsed_title=title,
        parsed_season=season,
        parsed_poster=poster,
        parsed_group_name=group,
    )


async def _seed_rss(db_session) -> None:
    db_session.add(
        RSSItem(id=1, name="X", url="https://mikanani.me", aggregate=True, parser="mikan")
    )
    await db_session.flush()


@pytest.mark.integration
@pytest.mark.parametrize(("mikan_title", "raw_name", "season"), CASES)
async def test_a_new_series_takes_the_mikan_title_season(
    db_session, mikan_title, raw_name, season
):
    await _seed_rss(db_session)
    ref = MikanRef(mikan_bangumi_id=3994, mikan_subgroup_id=583, canonical_title=mikan_title)

    await finalize_resolved_item(db_session, item=_feed_item(raw_name), mikan_ref=ref)

    series = (await db_session.execute(select(Series))).scalar_one()
    assert (series.canonical_title, series.season) == (mikan_title, season)


@pytest.mark.integration
async def test_a_known_series_keeps_its_season(db_session):
    await _seed_rss(db_session)
    db_session.add(
        Series(
            mikan_bangumi_id=3994,
            canonical_title="幼女战记 第二季",
            normalized_title="幼女战记",
            season=1,
            root_path="/downloads/Bangumi/幼女战记 第二季",
        )
    )
    await db_session.flush()
    ref = MikanRef(mikan_bangumi_id=3994, mikan_subgroup_id=583, canonical_title="幼女战记 第二季")

    await finalize_resolved_item(
        db_session, item=_feed_item(f"[ANi] 幼女战记 2 - 02 {ANI}", "h2"), mikan_ref=ref
    )

    series = (await db_session.execute(select(Series))).scalar_one()
    assert series.season == 1


def _analyse(
    mikan_title: str,
    raw_name: str,
    season: int | None = None,
    official_title: str | None = None,
    season_rss_link: str | None = None,
):
    rss = RSSItemModel(id=1, name="X", url="https://mikanani.me/RSS/x", parser="mikan")
    torrent = TorrentModel(name=raw_name, homepage="https://mikanani.me/Home/Episode/h1")
    page = MikanParserResult(
        poster_link="", official_title=mikan_title, season_rss_link=season_rss_link
    )
    with patch.object(RSSAnalyser, "mikan_parser_with_rss", return_value=page):
        return RSSAnalyser().torrent_to_data(
            torrent, rss, official_title=official_title, season=season
        )


@pytest.mark.unit
@pytest.mark.parametrize(("mikan_title", "raw_name", "season"), CASES)
def test_analysing_a_feed_takes_the_mikan_title_season(mikan_title, raw_name, season):
    assert _analyse(mikan_title, raw_name).season == season


@pytest.mark.unit
def test_the_owner_season_wins_over_the_mikan_title():
    bangumi = _analyse("幼女战记 第二季", f"[ANi] 幼女战记 2 - 01 {ANI}", season=1)
    assert bangumi.season == 1


@pytest.mark.unit
def test_a_typed_title_still_takes_the_mikan_title_season():
    bangumi = _analyse("幼女战记 第二季", f"[ANi] 幼女战记 2 - 01 {ANI}", official_title="幼女战记")
    assert (bangumi.official_title, bangumi.season) == ("幼女战记", 2)


@pytest.mark.unit
@pytest.mark.parametrize("mikan_title", ["Example", "Example Part 3"])
def test_a_typed_title_keeps_the_torrent_season_when_the_mikan_title_has_none(mikan_title):
    """`POST /rss/add` with only `official_title`: the torrent's S04 stays."""
    bangumi = _analyse(mikan_title, f"[ANi] Example S04 - 01 {ANI}", official_title="Owner title")
    assert (bangumi.official_title, bangumi.season) == ("Owner title", 4)


@pytest.mark.integration
async def test_subscribing_a_feed_and_the_aggregate_refresh_name_one_folder(db_session):
    """The same Mikan title names the same folder, whether a single feed is
    subscribed or the aggregate refresh first meets the show."""
    await _seed_rss(db_session)
    title = "Example/A 第二季"
    data = _analyse(
        title,
        f"[ANi] Example A - 01 {ANI}",
        season_rss_link="https://mikanani.me/RSS/Bangumi?bangumiId=4001&subgroupid=583",
    )
    async with mutation():
        await _insert(db_session, 1, SubscribeItem(data=data), set())
    ref = MikanRef(mikan_bangumi_id=4002, mikan_subgroup_id=583, canonical_title=title)
    await finalize_resolved_item(
        db_session, item=_feed_item(f"[ANi] Example A - 01 {ANI}"), mikan_ref=ref
    )

    roots = (await db_session.execute(
        select(Series.mikan_bangumi_id, Series.root_path).order_by(Series.mikan_bangumi_id)
    )).all()
    folder = f"{settings.downloader.path}/Example／A 第二季"
    assert roots == [(4001, folder), (4002, folder)]
