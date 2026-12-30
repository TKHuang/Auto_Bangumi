"""IdentityResolver integration tests (spec §6.4)."""
import pytest
from sqlalchemy import func, select

from module.conf import settings
from module.domain.models.series import Series
from module.domain.value_objects import gen_save_path
from module.mikan.parser import MikanRef
from module.repositories.series import SeriesRepository
from module.services.identity_resolver import IdentityResolver, ResolvedIdentity
from tests.feed_rows import save_feeds


@pytest.mark.integration
class TestIdentityResolverTier1:
    async def test_mikan_match_returns_existing_series(self, db_session):
        series_repo = SeriesRepository(db_session)
        existing = await series_repo.create({
            "mikan_bangumi_id": 3906,
            "canonical_title": "LasTame S2",
            "normalized_title": "lastame",
            "season": 2,
            "root_path": "/downloads/LasTame/Season 2",
        })
        await db_session.commit()

        resolver = IdentityResolver(series_repo=series_repo)
        result = await resolver.resolve(
            mikan_ref=MikanRef(mikan_bangumi_id=3906, mikan_subgroup_id=370,
                               canonical_title="LasTame S2", poster_url=None),
            normalized_title="different_but_ignored",
            season=2,
            cour_part=None,
            raw_title_for_root="LasTame Season2",
        )
        assert isinstance(result, ResolvedIdentity)
        assert result.series.id == existing.id
        assert result.tier == "mikan"
        assert result.newly_created is False

    async def test_mikan_miss_creates_new_series_from_mikan_ref(self, db_session):
        series_repo = SeriesRepository(db_session)
        resolver = IdentityResolver(series_repo=series_repo)

        result = await resolver.resolve(
            mikan_ref=MikanRef(mikan_bangumi_id=1234, mikan_subgroup_id=99,
                               canonical_title="葬送的芙莉蓮",
                               poster_url="/p/frieren.jpg"),
            normalized_title="葬送的芙莉莲",
            season=1,
            cour_part=None,
            raw_title_for_root="葬送的芙莉蓮",
        )
        await db_session.commit()

        assert result.series.mikan_bangumi_id == 1234
        assert result.series.canonical_title == "葬送的芙莉蓮"
        assert result.series.normalized_title == "葬送的芙莉莲"
        assert result.series.poster_url == "/p/frieren.jpg"
        assert result.tier == "mikan"
        assert result.newly_created is True
        assert result.series.pending_review is False

    async def test_mikan_match_backfills_missing_poster(self, db_session):
        """A series whose first episode's poster failed to cache (poster_url
        None) is healed when a later episode resolves WITH a cached
        'posters/*' path. This is the '躲在超市后门抽烟的两人' regression: the
        series was created once with a broken poster and never updated."""
        series_repo = SeriesRepository(db_session)
        existing = await series_repo.create({
            "mikan_bangumi_id": 3970,
            "canonical_title": "Smokers",
            "normalized_title": "smokers",
            "season": 1,
            "root_path": "/downloads/Smokers",
            "poster_url": None,
        })
        await db_session.commit()

        resolver = IdentityResolver(series_repo=series_repo)
        result = await resolver.resolve(
            mikan_ref=MikanRef(mikan_bangumi_id=3970, mikan_subgroup_id=1243,
                               canonical_title="Smokers",
                               poster_url="posters/72f0f639.jpg"),
            normalized_title="smokers",
            season=1,
            cour_part=None,
            raw_title_for_root="Smokers",
        )
        await db_session.commit()

        assert result.series.id == existing.id
        assert result.tier == "mikan"
        assert result.newly_created is False
        assert result.series.poster_url == "posters/72f0f639.jpg"

    async def test_mikan_match_does_not_overwrite_good_poster(self, db_session):
        """Self-heal must not clobber an already-cached poster when a later
        episode resolves without one (its own image cache failed → None)."""
        series_repo = SeriesRepository(db_session)
        await series_repo.create({
            "mikan_bangumi_id": 3971,
            "canonical_title": "Keeper",
            "normalized_title": "keeper",
            "season": 1,
            "root_path": "/downloads/Keeper",
            "poster_url": "posters/good.jpg",
        })
        await db_session.commit()

        resolver = IdentityResolver(series_repo=series_repo)
        result = await resolver.resolve(
            mikan_ref=MikanRef(mikan_bangumi_id=3971, mikan_subgroup_id=1,
                               canonical_title="Keeper", poster_url=None),
            normalized_title="keeper",
            season=1,
            cour_part=None,
            raw_title_for_root="Keeper",
        )
        await db_session.commit()

        assert result.series.poster_url == "posters/good.jpg"


@pytest.mark.integration
class TestIdentityResolverTier2:
    async def test_no_mikan_ref_falls_back_to_existing_series(self, db_session):
        series_repo = SeriesRepository(db_session)
        existing = await series_repo.create({
            "canonical_title": "Fallback Show",
            "normalized_title": "fallbackshow",
            "season": 1,
            "root_path": "/downloads/fallbackshow",
        })
        await db_session.commit()

        resolver = IdentityResolver(series_repo=series_repo)
        result = await resolver.resolve(
            mikan_ref=None,
            normalized_title="fallbackshow",
            season=1,
            cour_part=None,
            raw_title_for_root="Fallback Show",
        )
        assert result.series.id == existing.id
        assert result.tier == "fallback"
        assert result.newly_created is False
        assert result.series.pending_review is False


@pytest.mark.integration
class TestIdentityResolverTier3:
    async def test_creates_pending_review_series_when_no_match(self, db_session):
        series_repo = SeriesRepository(db_session)
        resolver = IdentityResolver(series_repo=series_repo)

        result = await resolver.resolve(
            mikan_ref=None,
            normalized_title="unknownshow",
            season=1,
            cour_part=None,
            raw_title_for_root="Unknown Show",
        )
        await db_session.commit()

        assert result.series.pending_review is True
        assert result.tier == "pending_review"
        assert result.newly_created is True
        assert result.series.canonical_title == "Unknown Show"

    async def test_tier3_creates_new_pending_series_with_cross_source_candidates(
        self, db_session,
    ):
        """When a non-Mikan torrent's fallback key matches an existing Mikan
        series, IdentityResolver creates a NEW pending series and surfaces the
        Mikan candidate ID for manual review (spec §6.4 Tier 3)."""
        repo = SeriesRepository(db_session)
        # Existing Mikan series with the same fallback key
        mikan_row = await repo.create({
            "mikan_bangumi_id": 9999,
            "canonical_title": "Foo",
            "normalized_title": "foo",
            "season": 1,
            "cour_part": None,
            "root_path": "/downloads/Foo",
            "pending_review": False,
        })
        await db_session.commit()

        resolver = IdentityResolver(series_repo=repo)
        result = await resolver.resolve(
            mikan_ref=None,
            normalized_title="foo",
            season=1,
            cour_part=None,
            raw_title_for_root="Foo (nyaa)",
        )
        await db_session.commit()

        assert result.tier == "pending_review"
        assert result.newly_created is True
        assert result.series.id != mikan_row.id
        assert result.series.mikan_bangumi_id is None
        assert result.series.pending_review is True
        assert result.merge_candidates == [mikan_row.id]

        # Mikan row must NOT have been mutated
        refreshed = await repo.get_by_id(mikan_row.id)
        assert refreshed.pending_review is False


@pytest.mark.integration
class TestFindConflictingMikanSubscription:
    LINK = "https://mikanani.me/RSS/Bangumi?bangumiId=100&subgroupid=1"

    async def _seed(self, db_session, rss_id=7):
        from module.repositories.bangumi import BangumiRepository

        await save_feeds(db_session, rss_id)
        series = await SeriesRepository(db_session).create({
            "mikan_bangumi_id": 100, "canonical_title": "Show A",
            "normalized_title": "show a", "season": 1, "root_path": "/downloads/Show A",
        })
        await BangumiRepository(db_session).create({
            "series_id": series.id, "group_name": "G", "rss_link": self.LINK,
            "rss_id": rss_id, "mikan_subgroup_id": 1,
        })
        await db_session.commit()

    async def test_non_mikan_link_returns_none(self, db_session):
        from module.services.identity_resolver import (
            find_conflicting_mikan_subscription,
        )

        assert await find_conflicting_mikan_subscription(
            db_session, rss_link="https://example.com/rss", exclude_rss_id=None
        ) is None

    async def test_unknown_show_returns_none_and_creates_no_series(self, db_session):
        from module.services.identity_resolver import (
            find_conflicting_mikan_subscription,
        )

        before = await db_session.scalar(select(func.count(Series.id)))
        assert await find_conflicting_mikan_subscription(
            db_session, rss_link=self.LINK, exclude_rss_id=None
        ) is None
        assert await db_session.scalar(select(func.count(Series.id))) == before

    async def test_same_show_and_group_from_other_rss_is_conflict(self, db_session):
        from module.services.identity_resolver import (
            find_conflicting_mikan_subscription,
        )

        await self._seed(db_session, rss_id=7)
        db_session.expire_all()
        hit = await find_conflicting_mikan_subscription(
            db_session, rss_link=self.LINK.replace("mikanani.me", "mikanime.tv"),
            exclude_rss_id=8,
        )
        assert hit is not None
        # .series is eager-loaded: a plain attribute read, no lazy load.
        assert hit.series.canonical_title == "Show A"

    async def test_same_rss_or_other_group_is_not_conflict(self, db_session):
        from module.services.identity_resolver import (
            find_conflicting_mikan_subscription,
        )

        await self._seed(db_session, rss_id=7)
        assert await find_conflicting_mikan_subscription(
            db_session, rss_link=self.LINK, exclude_rss_id=7
        ) is None
        assert await find_conflicting_mikan_subscription(
            db_session, rss_link=self.LINK.replace("subgroupid=1", "subgroupid=2"),
            exclude_rss_id=None,
        ) is None

    async def test_old_row_without_subgroup_column_is_conflict(self, db_session):
        """add_rss before A-004 stored no mikan_subgroup_id; the link still has it."""
        from module.repositories.bangumi import BangumiRepository
        from module.services.identity_resolver import (
            find_conflicting_mikan_subscription,
        )

        await save_feeds(db_session, 7)
        series = await SeriesRepository(db_session).create({
            "mikan_bangumi_id": 100, "canonical_title": "Show A",
            "normalized_title": "show a", "season": 1, "root_path": "/downloads/Show A",
        })
        await BangumiRepository(db_session).create({
            "series_id": series.id, "group_name": "G", "rss_link": self.LINK, "rss_id": 7,
        })
        await db_session.commit()
        db_session.expire_all()

        alias = self.LINK.replace("mikanani.me", "mikanime.tv")
        hit = await find_conflicting_mikan_subscription(
            db_session, rss_link=alias, exclude_rss_id=None
        )
        assert hit is not None
        assert hit.series.canonical_title == "Show A"
        assert await find_conflicting_mikan_subscription(
            db_session, rss_link=alias.replace("subgroupid=1", "subgroupid=2"),
            exclude_rss_id=None,
        ) is None

    @pytest.mark.parametrize("rss1_column", [None, 1])
    async def test_self_match_does_not_hide_other_rss_conflict(self, db_session, rss1_column):
        """RSS 1 (column or pre-upgrade row) and pre-upgrade RSS 2 share show + group."""
        from module.repositories.bangumi import BangumiRepository
        from module.services.identity_resolver import (
            find_conflicting_mikan_subscription,
        )

        await save_feeds(db_session, 1, 2)
        series = await SeriesRepository(db_session).create({
            "mikan_bangumi_id": 100, "canonical_title": "Show A",
            "normalized_title": "show a", "season": 1, "root_path": "/downloads/Show A",
        })
        repo = BangumiRepository(db_session)
        await repo.create({
            "series_id": series.id, "group_name": "G", "rss_link": self.LINK,
            "rss_id": 1, "mikan_subgroup_id": rss1_column,
        })
        await repo.create({
            "series_id": series.id, "group_name": "G",
            "rss_link": self.LINK.replace("mikanani.me", "mikanime.tv"), "rss_id": 2,
        })
        await db_session.commit()
        db_session.expire_all()

        hit = await find_conflicting_mikan_subscription(
            db_session, rss_link=self.LINK, exclude_rss_id=1
        )
        assert hit is not None and hit.rss_id == 2


@pytest.mark.integration
async def test_a_new_series_folder_is_the_folder_a_rule_saves_to(db_session):
    """One naming rule for a series' root and a rule's save path: series 86
    (乱马1/2 第三季) once had its files in ``乱马1／2 第三季/Season 3`` while
    its root said ``乱马1 2 第三季``."""
    resolver = IdentityResolver(series_repo=SeriesRepository(db_session))

    result = await resolver.resolve(
        mikan_ref=MikanRef(mikan_bangumi_id=86, mikan_subgroup_id=1, canonical_title="乱马1/2 第三季"),
        normalized_title="乱马1/2",
        season=3,
        cour_part=None,
        raw_title_for_root="乱马1/2 第三季",
    )

    save_path = gen_save_path(settings.downloader.path, "乱马1/2 第三季", 3)
    assert f"{result.series.root_path}/Season 3" == save_path
    assert result.series.root_path.endswith("/乱马1／2 第三季")
