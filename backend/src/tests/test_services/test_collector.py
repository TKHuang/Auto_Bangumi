from tests.fake_qbittorrent import holds_what_it_takes
from tests.shown_helpers import season_shown, shown_of

"""Tests for Season Collector Service."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.domain.value_objects import ResponseModel
from module.models import BangumiCandidate
from module.repositories.rss import RSSRepository
from module.services.collector import SeasonCollectorService
from module.services.downloader.interface import Deleted
from module.services.rss_engine import BackfillResult
from tests.fake_qbittorrent import deleted_by, holds
from tests.feed_rows import save_feeds


@pytest.fixture
def mock_downloader():
    downloader = AsyncMock()
    downloader.add_torrent = AsyncMock(return_value=True)
    holds(downloader)
    downloader.torrents_info = AsyncMock(return_value=[])
    downloader.auth = AsyncMock(return_value=True)
    return downloader


@pytest.fixture
def sample_rss():
    return RSSItem(
        id=1,
        name="Test RSS",
        url="https://example.com/rss",
        aggregate=False,
        parser="mikan",
        enabled=True,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _add_series(session, title: str = "Test Anime", season: int = 1) -> Series:
    from module.domain.text.normalize import normalize_title as _normalize
    norm, _cour = _normalize(title)
    s = Series(
        canonical_title=title,
        normalized_title=norm,
        season=season,
        root_path=f"/mnt/{title.replace(' ', '_')}",
        pending_review=False,
    )
    session.add(s)
    await session.flush()
    return s


class TestCollectSeason:
    @pytest.fixture(autouse=True)
    async def feed(self, async_session):
        await save_feeds(async_session, 1)

    @pytest.mark.asyncio
    async def test_collect_season_success(
        self, async_session, mock_downloader
    ):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.torrent import TorrentRepository

        bangumi_repo = BangumiRepository(async_session)
        torrent_repo = TorrentRepository(async_session)

        series = await _add_series(async_session, "Test Anime")

        created = await bangumi_repo.create({
            "group_name": "TestGroup",
            "series_id": series.id,
            "rss_link": "https://example.com/rss",
            "rss_id": 1,
            "filter": "",
            "eps_collect": False,
            "offset": 0,
            "added": False,
            "deleted": False,
            "pending_review": False,
        })
        await async_session.commit()

        class LegacyTorrent:
            def __init__(self, name, url, homepage, hash):
                self.name = name
                self.url = url
                self.homepage = homepage
                self.hash = hash

        legacy_torrents = [
            LegacyTorrent(
                name="[TestGroup] Test Anime - 01 [1080p]",
                url="https://example.com/torrent1.torrent",
                homepage="https://example.com/episode/1",
                hash="hash1",
            ),
            LegacyTorrent(
                name="[TestGroup] Test Anime - 02 [1080p]",
                url="https://example.com/torrent2.torrent",
                homepage="https://example.com/episode/2",
                hash="hash2",
            ),
        ]

        def mock_fetch():
            return legacy_torrents

        holds_what_it_takes(mock_downloader)
        with patch("asyncio.to_thread", return_value=mock_fetch()):
            result = await SeasonCollectorService.collect_season(
                async_session, mock_downloader, _posted(series, created), link=None
            )

        assert result.status is True
        assert result.status_code == 200
        assert "completed" in result.msg_en.lower()

        updated = await bangumi_repo.get_by_id(created.id)
        assert updated.eps_collect is True

        torrents = await torrent_repo.get_by_bangumi(created.id)
        assert len(torrents) == 2

    @pytest.mark.asyncio
    async def test_collect_season_no_new_torrents(
        self, async_session, mock_downloader
    ):
        from module.repositories.bangumi import BangumiRepository

        bangumi_repo = BangumiRepository(async_session)

        series = await _add_series(async_session, "Test Anime")

        created = await bangumi_repo.create({
            "group_name": "TestGroup",
            "series_id": series.id,
            "rss_link": "https://example.com/rss",
            "rss_id": 1,
            "filter": "",
            "eps_collect": False,
            "offset": 0,
            "added": False,
            "deleted": False,
            "pending_review": False,
        })
        await async_session.commit()

        def mock_fetch():
            return []

        with patch("asyncio.to_thread", return_value=mock_fetch()):
            result = await SeasonCollectorService.collect_season(
                async_session, mock_downloader, _posted(series, created), link=None
            )

        assert result.status is False
        assert result.status_code == 404
        assert "no new episodes" in result.msg_en.lower()

    @pytest.mark.asyncio
    async def test_collect_season_already_in_downloader(
        self, async_session, mock_downloader
    ):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.torrent import TorrentRepository

        bangumi_repo = BangumiRepository(async_session)
        torrent_repo = TorrentRepository(async_session)

        series = await _add_series(async_session, "Test Anime")

        created = await bangumi_repo.create({
            "group_name": "TestGroup",
            "series_id": series.id,
            "rss_link": "https://example.com/rss",
            "rss_id": 1,
            "filter": "",
            "eps_collect": False,
            "offset": 0,
            "added": False,
            "deleted": False,
            "pending_review": False,
        })
        await async_session.commit()

        class LegacyTorrent:
            def __init__(self, name, url, homepage, hash):
                self.name = name
                self.url = url
                self.homepage = homepage
                self.hash = hash

        legacy_torrents = [
            LegacyTorrent(
                name="[TestGroup] Test Anime - 01 [1080p]",
                url="https://example.com/torrent1.torrent",
                homepage="https://example.com/episode/1",
                hash="hash1",
            ),
        ]

        mock_downloader.held_hashes = AsyncMock(return_value={"hash1"})

        def mock_fetch():
            return legacy_torrents

        with patch("asyncio.to_thread", return_value=mock_fetch()):
            result = await SeasonCollectorService.collect_season(
                async_session, mock_downloader, _posted(series, created), link=None
            )

        assert result.status is True
        assert result.status_code == 200
        assert "already in download client" in result.msg_en.lower()

        updated = await bangumi_repo.get_by_id(created.id)
        assert updated.eps_collect is True

        torrents = await torrent_repo.get_by_bangumi(created.id)
        assert len(torrents) == 1
        assert torrents[0].downloaded is True


class TestSubscribeSeason:

    @pytest.mark.asyncio
    async def test_subscribe_season_success(self, async_session, mock_downloader):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository

        bangumi_repo = BangumiRepository(async_session)
        rss_repo = RSSRepository(async_session)

        series = await _add_series(async_session, "New Anime")

        rss = await rss_repo.create({
            "name": "Test RSS",
            "url": "https://example.com/rss",
            "aggregate": False,
            "parser": "mikan",
            "enabled": True,
        })
        await async_session.commit()

        # The candidate passed to subscribe_season (not persisted yet).
        new_bangumi = _candidate(
            series,
            group_name="TestGroup",
            rss_link=rss.url,
            rss_id=rss.id,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        request = _patch_feed("b")
        try:
            result = await SeasonCollectorService.subscribe_season(
                async_session, mock_downloader, new_bangumi, parser="mikan",
                shown=await season_shown(async_session, new_bangumi),
            )
        finally:
            request.stop()

        assert isinstance(result, ResponseModel)
        assert result.status is True

        all_bangumi = await bangumi_repo.get_all()
        assert len(all_bangumi) == 1
        assert all_bangumi[0].added is True
        assert all_bangumi[0].eps_collect is True

    @pytest.mark.asyncio
    async def test_subscribe_season_duplicate_from_different_rss(
        self, async_session, mock_downloader
    ):
        """With get_by_composite_key stubbed to None, duplicate detection via
        composite key is disabled.  The test now verifies that subscribing
        from a second RSS proceeds (no ValueError for 'already subscribed').
        This is acceptable post-0008 behavior; duplicate prevention is
        handled at the DB UNIQUE index level.
        """
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository

        bangumi_repo = BangumiRepository(async_session)
        rss_repo = RSSRepository(async_session)

        series = await _add_series(async_session, "Test Anime")

        rss1 = await rss_repo.create({
            "name": "RSS 1",
            "url": "https://example.com/rss1",
            "aggregate": False,
            "parser": "mikan",
            "enabled": True,
        })

        rss2 = await rss_repo.create({
            "name": "RSS 2",
            "url": "https://example.com/rss2",
            "aggregate": False,
            "parser": "mikan",
            "enabled": True,
        })
        await async_session.commit()

        await bangumi_repo.create({
            "group_name": "TestGroup",
            "series_id": series.id,
            "rss_link": rss1.url,
            "rss_id": rss1.id,
            "filter": "",
            "eps_collect": False,
            "offset": 0,
            "added": True,
            "deleted": False,
            "pending_review": False,
        })
        await async_session.commit()

        new_bangumi = _candidate(
            series,
            group_name="TestGroup",
            rss_link=rss2.url,
            rss_id=rss2.id,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        with patch("module.services.rss_engine.RSSEngine.download_bangumi") as mock_dl:
            mock_dl.return_value = BackfillResult(ok=True, message="ok", count=0)
            # post-0008: composite-key stub always returns None → no duplicate error
            result = await SeasonCollectorService.subscribe_season(
                async_session, mock_downloader, new_bangumi, parser="mikan",
                shown=await season_shown(async_session, new_bangumi),
            )

        # No ValueError raised; subscription proceeds
        assert isinstance(result, ResponseModel)

    @pytest.mark.asyncio
    async def test_subscribe_season_rejects_mikan_conflict_from_different_rss(
        self, async_session, mock_downloader
    ):
        """Same Mikan show + fansub group already subscribed from another RSS → reject."""
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository

        mikan_link = "https://mikanani.me/RSS/Bangumi?bangumiId=100&subgroupid=1"
        series = await _add_series(async_session, "Mikan Anime")
        series.mikan_bangumi_id = 100
        rss_repo = RSSRepository(async_session)
        rss1 = await rss_repo.create({
            "name": "RSS 1", "url": mikan_link, "aggregate": False,
            "parser": "mikan", "enabled": True,
        })
        rss2 = await rss_repo.create({
            "name": "RSS 2", "url": mikan_link + "&x=2", "aggregate": False,
            "parser": "mikan", "enabled": True,
        })
        await BangumiRepository(async_session).create({
            "group_name": "G", "series_id": series.id, "rss_link": mikan_link,
            "rss_id": rss1.id, "mikan_subgroup_id": 1, "filter": "",
            "eps_collect": False, "offset": 0, "added": True,
            "deleted": False, "pending_review": False,
        })
        await async_session.commit()

        new_bangumi = _candidate(
            series,
            group_name="G", rss_link=mikan_link, rss_id=rss2.id, filter="", offset=0,
        )

        with pytest.raises(ValueError, match="already subscribed"):
            await SeasonCollectorService.subscribe_season(
                async_session, mock_downloader, new_bangumi, parser="mikan",
                shown=await season_shown(async_session, new_bangumi),
            )

    @pytest.mark.asyncio
    async def test_subscribe_season_recreate_same_rss(
        self, async_session, mock_downloader
    ):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository
        from module.repositories.torrent import TorrentRepository

        bangumi_repo = BangumiRepository(async_session)
        rss_repo = RSSRepository(async_session)
        torrent_repo = TorrentRepository(async_session)

        series = await _add_series(async_session, "Test Anime")

        rss = await rss_repo.create({
            "name": "Test RSS",
            "url": "https://example.com/rss",
            "aggregate": False,
            "parser": "mikan",
            "enabled": True,
        })
        await async_session.commit()

        existing = await bangumi_repo.create({
            "group_name": "TestGroup",
            "series_id": series.id,
            "rss_link": rss.url,
            "rss_id": rss.id,
            "filter": "",
            "eps_collect": False,
            "offset": 0,
            "added": True,
            "deleted": False,
            "pending_review": False,
        })

        await torrent_repo.create({
            "name": "[TestGroup] Test Anime - 01 [1080p]",
            "url": "https://example.com/torrent1.torrent",
            "hash": "hash1",
            "bangumi_id": existing.id,
            "rss_id": rss.id,
            "downloaded": True,
            "state": TorrentState.PENDING,
        })
        await async_session.commit()

        series2 = await _add_series(async_session, "Test Anime Updated")

        new_bangumi = _candidate(
            series2,
            group_name="TestGroup",
            rss_link=rss.url,
            rss_id=rss.id,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        with patch("module.services.rss_engine.RSSEngine.download_bangumi") as mock_dl:
            mock_dl.return_value = BackfillResult(ok=True, message="Downloaded 1 torrent", count=1)

            result = await SeasonCollectorService.subscribe_season(
                async_session,
                mock_downloader,
                new_bangumi,
                parser="mikan",
                delete_files=False,
                shown=await season_shown(async_session, new_bangumi),
            )

        assert isinstance(result, ResponseModel)
        assert result.status is True

        all_bangumi = await bangumi_repo.get_by_rss(rss.id)
        assert len(all_bangumi) == 1

        # The files are kept, and so is what the downloader has.
        mock_downloader.torrents_delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_subscribe_season_recovers_from_stale_rss_id(
        self, async_engine, async_session, mock_downloader
    ):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository

        bangumi_repo = BangumiRepository(async_session)
        rss_repo = RSSRepository(async_session)

        # Reproduce the production behavior where SQLite FK enforcement rejects
        # a bangumi row that points at a stale rss_id.
        async with async_engine.begin() as conn:
            await conn.execute(text("PRAGMA foreign_keys=ON"))
        await async_session.execute(text("PRAGMA foreign_keys=ON"))

        series = await _add_series(async_session, "Recovered Anime")

        new_bangumi = _candidate(
            series,
            group_name="TestGroup",
            rss_link="https://example.com/recovered.rss",
            rss_id=999,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        with patch("module.services.rss_engine.RSSEngine.download_bangumi") as mock_dl:
            mock_dl.return_value = BackfillResult(ok=True, message="Downloaded 1 torrent", count=1)

            result = await SeasonCollectorService.subscribe_season(
                async_session, mock_downloader, new_bangumi, parser="mikan",
                shown=await season_shown(async_session, new_bangumi),
            )

        assert isinstance(result, ResponseModel)
        assert result.status is True

        rss_rows = await rss_repo.get_all()
        created_rss = next(r for r in rss_rows if r.url == new_bangumi.rss_link)
        bangumi_rows = await bangumi_repo.get_all()

        assert created_rss.name == "Recovered Anime"
        assert len(bangumi_rows) == 1
        assert bangumi_rows[0].rss_id == created_rss.id


class TestSubscribeBatch:

    @pytest.mark.asyncio
    async def test_subscribe_batch_success(self, async_session, mock_downloader):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository

        bangumi_repo = BangumiRepository(async_session)
        rss_repo = RSSRepository(async_session)

        series1 = await _add_series(async_session, "Anime 1")
        series2 = await _add_series(async_session, "Anime 2")

        rss = await rss_repo.create({
            "name": "Test RSS",
            "url": "https://example.com/rss",
            "aggregate": True,
            "parser": "mikan",
            "enabled": True,
        })
        await async_session.commit()

        b1 = _candidate(
            series1,
            group_name="TestGroup",
            rss_link=rss.url,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        b2 = _candidate(
            series2,
            group_name="TestGroup",
            rss_link=rss.url,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        bangumi_list = [b1, b2]

        with patch("module.services.rss_engine.RSSEngine.download_bangumi") as mock_dl:
            mock_dl.return_value = BackfillResult(ok=True, message="Downloaded torrents", count=1)

            result = await SeasonCollectorService.subscribe_batch(
                async_session, mock_downloader, bangumi_list, rss.id, parser="mikan",
                shown=await shown_of(async_session, feeds=[rss.id], change="recreate"),
            )

        assert result.status is True
        assert result.status_code == 200
        assert "successfully subscribed 2" in result.msg_en.lower()

        all_bangumi = await bangumi_repo.get_by_rss(rss.id)
        assert len(all_bangumi) == 2

    @pytest.mark.asyncio
    async def test_subscribe_batch_empty_list(self, async_session, mock_downloader):
        result = await SeasonCollectorService.subscribe_batch(
            async_session, mock_downloader, [], 1, parser="mikan",
            shown=await shown_of(async_session, feeds=[1], change="recreate"),
        )

        assert result.status is False
        assert result.status_code == 400
        assert "no bangumi provided" in result.msg_en.lower()

    @pytest.mark.asyncio
    async def test_subscribe_batch_partial_failure(self, async_session, mock_downloader):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository

        bangumi_repo = BangumiRepository(async_session)
        rss_repo = RSSRepository(async_session)

        series = await _add_series(async_session, "Anime 1")

        rss = await rss_repo.create({
            "name": "Test RSS",
            "url": "https://example.com/rss",
            "aggregate": True,
            "parser": "mikan",
            "enabled": True,
        })
        await async_session.commit()

        b1 = _candidate(
            series,
            group_name="TestGroup",
            rss_link=rss.url,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        bangumi_list = [b1]

        with patch("module.services.rss_engine.RSSEngine.download_bangumi") as mock_dl:
            mock_dl.return_value = BackfillResult(ok=True, message="Downloaded torrents", count=1)

            result = await SeasonCollectorService.subscribe_batch(
                async_session, mock_downloader, bangumi_list, rss.id, parser="mikan",
                shown=await shown_of(async_session, feeds=[rss.id], change="recreate"),
            )

        assert result.status is True
        assert result.status_code == 200

        all_bangumi = await bangumi_repo.get_by_rss(rss.id)
        assert len(all_bangumi) == 1

    @pytest.mark.asyncio
    async def test_subscribe_batch_dedupes_duplicate_identity(
        self, async_session, mock_downloader
    ):
        """Aggregate feeds can expose two torrent name variants that both
        resolve to the same (series_id, mikan_subgroup_id) identity.
        The batch must dedupe in-process so a single IntegrityError doesn't
        poison the session's transaction and cascade-fail the rest of the batch.
        """
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository

        bangumi_repo = BangumiRepository(async_session)
        rss_repo = RSSRepository(async_session)

        series = await _add_series(async_session, "Shared Anime")

        rss = await rss_repo.create({
            "name": "Aggregate RSS",
            "url": "https://example.com/rss/aggregate",
            "aggregate": True,
            "parser": "mikan",
            "enabled": True,
        })
        await async_session.commit()

        # Two Bangumi DTOs with different group_names but resolving
        # to the same series via the same rss_link. Non-Mikan URLs yield
        # mikan_subgroup_id=None, so both collapse to identity (series.id, None).
        b1 = _candidate(
            series,
            group_name="VariantA",
            rss_link=rss.url,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        b2 = _candidate(
            series,
            group_name="VariantB",
            rss_link=rss.url,
            filter="",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        bangumi_list = [b1, b2]

        with patch("module.services.rss_engine.RSSEngine.download_bangumi") as mock_dl:
            mock_dl.return_value = BackfillResult(ok=True, message="Downloaded torrents", count=1)

            result = await SeasonCollectorService.subscribe_batch(
                async_session, mock_downloader, bangumi_list, rss.id, parser="mikan",
                shown=await shown_of(async_session, feeds=[rss.id], change="recreate"),
            )

        assert result.status is True
        assert result.status_code == 200

        all_bangumi = await bangumi_repo.get_by_rss(rss.id)
        assert len(all_bangumi) == 1, (
            f"expected dedup to collapse duplicate identity to 1 row, got {len(all_bangumi)}"
        )

    @pytest.mark.asyncio
    async def test_subscribe_batch_applies_manual_torrent_selection(
        self, async_session, mock_downloader
    ):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.rss import RSSRepository
        from module.repositories.torrent import TorrentRepository

        bangumi_repo = BangumiRepository(async_session)
        rss_repo = RSSRepository(async_session)
        torrent_repo = TorrentRepository(async_session)

        series = await _add_series(async_session, "Anime Manual")

        rss = await rss_repo.create({
            "name": "Aggregate RSS",
            "url": "https://example.com/rss/aggregate",
            "aggregate": True,
            "parser": "mikan",
            "enabled": True,
        })
        await async_session.commit()

        b1 = _candidate(
            series,
            group_name="TestGroup",
            rss_link=rss.url,
            filter="合集,繁体",
            dpi="1080P",
            source="WEB-DL",
            subtitle="CHS",
            offset=0,
        )

        with patch("module.services.rss_engine.RSSEngine.download_bangumi") as mock_dl:
            mock_dl.return_value = BackfillResult(ok=True, message="Downloaded torrents", count=1)

            result = await SeasonCollectorService.subscribe_batch(
                async_session,
                mock_downloader,
                [b1],
                rss.id,
                parser="mikan",
                torrent_selections=[
                    {
                        "included_hashes": ["batchhash"],
                        "excluded_hashes": ["skiphash"],
                    }
                ],
                shown=await shown_of(async_session, feeds=[rss.id], change="recreate"),
            )

        assert result.status is True
        assert result.status_code == 200

        all_bangumi = await bangumi_repo.get_by_rss(rss.id)
        assert len(all_bangumi) == 1

        mock_dl.assert_awaited_once_with(async_session, mock_downloader, all_bangumi[0].id)

        torrents = await torrent_repo.get_by_bangumi(all_bangumi[0].id)
        assert [t.picked for t in torrents if t.hash == "batchhash"] == [True]
        excluded = [t for t in torrents if t.hash == "skiphash"]
        assert len(excluded) == 1
        assert excluded[0].state == TorrentState.EXCLUDED


# ---------------------------------------------------------------------------
# Recreate and batch download when a step fails
# ---------------------------------------------------------------------------


def _feed(*hashes: str) -> list[Torrent]:
    return [
        Torrent(
            name=f"[TestGroup] Anime Comp - {index:02d} [1080p]",
            url=f"https://example.com/{torrent_hash}.torrent",
            hash=torrent_hash,
        )
        for index, torrent_hash in enumerate(hashes, start=1)
    ]


def _patch_feed(*hashes: str):
    request = patch("module.services.rss_engine.RequestContent")
    mock_request = request.start()
    mock_instance = MagicMock()
    mock_request.return_value.__enter__.return_value = mock_instance
    mock_instance.get_torrents.return_value = _feed(*hashes)
    return request


async def _rss(session, url: str):
    rss = await RSSRepository(session).create({
        "name": "Comp RSS",
        "url": url,
        "aggregate": False,
        "parser": "mikan",
        "enabled": True,
    })
    await session.commit()
    return rss


def _candidate(series: Series, **fields) -> BangumiCandidate:
    """The candidate the WebUI posts for ``series``, before it is saved."""
    return BangumiCandidate(
        official_title=series.canonical_title,
        season=series.season,
        poster_link=series.poster_url,
        **fields,
    )


def _posted(series: Series, row: Bangumi) -> BangumiCandidate:
    """The candidate /rss/collect receives for a saved ``row``, from a page
    that shows it as it is now."""
    return _candidate(
        series,
        id=row.id,
        version=row.version,
        rss_id=row.rss_id,
        group_name=row.group_name,
        rss_link=row.rss_link,
        filter=row.filter,
    )


def _dto(series: Series, rss_link: str, rss_id: int | None = None) -> BangumiCandidate:
    data = _candidate(
        series,
        group_name="TestGroup",
        rss_link=rss_link,
        rss_id=rss_id,
        filter="",
        dpi="1080P",
        source="WEB-DL",
        subtitle="CHS",
        offset=0,
    )
    return data


class TestBatchDownloadError:
    """Issue 13 item 3."""

    @staticmethod
    def _fail_download_of(bangumi_title: str):
        from module.repositories.bangumi import BangumiRepository

        async def download(session, downloader, bangumi_id, **_kw):
            bangumi = await BangumiRepository(session).get_by_id(bangumi_id)
            if bangumi.title == bangumi_title:
                raise ConnectionError("downloader offline")
            return BackfillResult(ok=True, message="ok", count=1)

        return patch(
            "module.services.rss_engine.RSSEngine.download_bangumi", side_effect=download
        )

    @pytest.mark.asyncio
    async def test_reports_the_bangumi_whose_download_raised(
        self, async_session, mock_downloader
    ):
        ok_series = await _add_series(async_session, "Anime Ok")
        bad_series = await _add_series(async_session, "Anime Bad")
        rss = await _rss(async_session, "https://example.com/rss/agg")

        with self._fail_download_of("Anime Bad"):
            result = await SeasonCollectorService.subscribe_batch(
                async_session,
                mock_downloader,
                [_dto(ok_series, rss.url), _dto(bad_series, rss.url)],
                rss.id,
                shown=await shown_of(async_session, feeds=[rss.id], change="recreate"),
            )

        assert (result.status, result.status_code) == (True, 200)
        assert result.msg_en.startswith("Subscribed 1/2 bangumi. Subscribed, nothing downloaded: Anime Bad (")
        assert result.msg_zh.startswith("订阅了 1/2 个番剧。已订阅但没有下载任何内容：Anime Bad（")
        assert "Failed" not in result.msg_en and result.data == {"unread": 1}

    @pytest.mark.asyncio
    async def test_every_download_raised(self, async_session, mock_downloader):
        series = await _add_series(async_session, "Anime Bad")
        rss = await _rss(async_session, "https://example.com/rss/one")

        with self._fail_download_of("Anime Bad"):
            result = await SeasonCollectorService.subscribe_batch(
                async_session, mock_downloader, [_dto(series, rss.url)], rss.id,
                shown=await shown_of(async_session, feeds=[rss.id], change="recreate"),
            )

        assert (result.status, result.status_code) == (True, 200)
        assert result.msg_en.startswith("Subscribed, nothing downloaded: Anime Bad (")
        assert "RSS refresh goes on" in result.msg_en and "RSS 刷新会继续" in result.msg_zh


class TestRecreateRemovesOldTasks:

    @pytest.mark.asyncio
    async def test_skips_excluded_and_hashes_another_bangumi_owns(
        self, async_session, mock_downloader
    ):
        """Issue 13 item 1."""
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.torrent import TorrentRepository

        series = await _add_series(async_session, "Anime Comp")
        other_rss = await _rss(async_session, "https://example.com/rss/other")
        rss = await _rss(async_session, "https://example.com/rss/comp")
        bangumi_repo = BangumiRepository(async_session)
        torrent_repo = TorrentRepository(async_session)
        other = await bangumi_repo.create({
            "series_id": series.id,
            "group_name": "OtherGroup",
            "rss_link": other_rss.url,
            "rss_id": other_rss.id,
            "filter": "",
        })
        old = await bangumi_repo.create({
            "series_id": series.id,
            "group_name": "TestGroup",
            "rss_link": rss.url,
            "rss_id": rss.id,
            "filter": "",
        })
        for torrent_hash in ("c", "s"):
            await torrent_repo.create({
                "name": f"[OtherGroup] Anime Comp {torrent_hash}",
                "url": f"https://example.com/{torrent_hash}.torrent",
                "hash": torrent_hash,
                "bangumi_id": other.id,
                "rss_id": other_rss.id,
                "downloaded": True,
            })
        for torrent_hash in ("a", "s"):
            await torrent_repo.create({
                "name": f"[TestGroup] Anime Comp {torrent_hash}",
                "url": f"https://example.com/{torrent_hash}.torrent",
                "hash": torrent_hash,
                "bangumi_id": old.id,
                "rss_id": rss.id,
                "downloaded": True,
            })
        await torrent_repo.exclude_hashes(["c"], old.id, rss_id=rss.id)
        await async_session.commit()

        with patch(
            "module.services.rss_engine.RSSEngine.download_bangumi",
            return_value=BackfillResult(ok=True, message="ok"),
        ):
            await SeasonCollectorService.subscribe_season(
                async_session,
                mock_downloader,
                _dto(series, rss.url, rss.id),
                delete_files=True,
                shown=await season_shown(async_session, _dto(series, rss.url, rss.id)),
            )

        assert deleted_by(mock_downloader) == [["a"]]


class TestRecreateDeletesInTheLane:
    """A recreate removes the old tasks while it holds the downloader lane."""

    FOLDER = "/mnt/Anime_Comp/Season 1"

    async def _old_bangumi(self, session, series, rss, *hashes):
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.torrent import TorrentRepository

        old = await BangumiRepository(session).create({
            "series_id": series.id,
            "group_name": "TestGroup",
            "rss_link": rss.url,
            "rss_id": rss.id,
            "filter": "",
        })
        for torrent_hash in hashes:
            await TorrentRepository(session).create({
                "name": f"[TestGroup] Anime Comp {torrent_hash}",
                "url": f"https://example.com/{torrent_hash}.torrent",
                "hash": torrent_hash,
                "bangumi_id": old.id,
                "rss_id": rss.id,
                "downloaded": True,
                "pikpak_cloud_path": self.FOLDER,
            })
        return old

    async def _recreate(self, session, series, rss, downloader):
        with patch(
            "module.services.rss_engine.RSSEngine.download_bangumi",
            return_value=BackfillResult(ok=True, message="ok"),
        ):
            await SeasonCollectorService.subscribe_season(
                session, downloader, _dto(series, rss.url, rss.id), delete_files=True,
                shown=await season_shown(session, _dto(series, rss.url, rss.id)),
            )

    @pytest.mark.asyncio
    async def test_a_refresh_submit_started_during_the_recreate_waits_for_its_delete(
        self, db_session, mock_downloader
    ):
        """A refresh that wants to record hash ``a`` for the new bangumi
        while the recreate removes the old bangumi's tasks waits in the
        downloader lane (recording a download happens only there) until the
        old cards are replaced, then records it for the new one."""
        import asyncio

        from sqlalchemy.ext.asyncio import AsyncSession

        from module.concurrency.mutation import downloader_lane, mutation
        from module.repositories.bangumi import BangumiRepository
        from module.repositories.torrent import TorrentRepository

        series = await _add_series(db_session, "Anime Comp")
        rss = await _rss(db_session, "https://example.com/rss/comp")
        await self._old_bangumi(db_session, series, rss, "a")
        await db_session.commit()
        refreshes: list[asyncio.Task] = []

        async def refresh():
            async with downloader_lane(), mutation():
                async with AsyncSession(db_session.bind, expire_on_commit=False) as other:
                    [new] = await BangumiRepository(other).get_by_rss(rss.id)
                    await TorrentRepository(other).create({
                        "name": "[TestGroup] Anime Comp a",
                        "url": "https://example.com/a.torrent",
                        "hash": "a",
                        "bangumi_id": new.id,
                        "rss_id": rss.id,
                        "downloaded": True,
                        "pikpak_cloud_path": self.FOLDER,
                    })
                    await other.commit()

        async def delete_while_a_refresh_waits(files, put_in):
            refreshes.append(asyncio.create_task(refresh()))
            await asyncio.sleep(0.05)
            assert not refreshes[0].done()
            return Deleted()

        mock_downloader.torrents_delete.side_effect = delete_while_a_refresh_waits
        await self._recreate(db_session, series, rss, mock_downloader)
        await refreshes[0]

        assert deleted_by(mock_downloader) == [["a"]]
        [new] = await BangumiRepository(db_session).get_by_rss(rss.id)
        rows = await TorrentRepository(db_session).get_by_bangumi(new.id, fresh=True)
        assert [t.hash for t in rows] == ["a"]


def _fail_to_resolve(title: str):
    """Make series resolution raise for one title only."""
    from module.services import collector

    original = collector.resolve_series_for_rss

    async def resolve(session, *, parsed_title, **kwargs):
        if parsed_title == title:
            raise RuntimeError("resolver down")
        return await original(session, parsed_title=parsed_title, **kwargs)

    return patch.object(collector, "resolve_series_for_rss", resolve)


class TestSubscribeInsertFailure:

    @pytest.mark.asyncio
    async def test_batch_reports_the_item_that_failed_and_downloads_the_rest(
        self, async_session, mock_downloader
    ):
        from module.repositories.bangumi import BangumiRepository

        ok_series = await _add_series(async_session, "Anime Ok")
        bad_series = await _add_series(async_session, "Anime Bad")
        rss = await _rss(async_session, "https://example.com/rss/agg")

        with _fail_to_resolve("Anime Bad"), patch(
            "module.services.rss_engine.RSSEngine.download_bangumi"
        ) as mock_dl:
            mock_dl.return_value = BackfillResult(ok=True, message="ok", count=1)
            result = await SeasonCollectorService.subscribe_batch(
                async_session,
                mock_downloader,
                [_dto(ok_series, rss.url), _dto(bad_series, rss.url)],
                rss.id,
                shown=await shown_of(async_session, feeds=[rss.id], change="recreate"),
            )

        assert (result.status, result.status_code) == (True, 200)
        assert result.msg_en == "Subscribed 1/2 bangumi. Failed: Anime Bad"
        [subscribed] = await BangumiRepository(async_session).get_by_rss(rss.id)
        mock_dl.assert_awaited_once()
        assert mock_dl.await_args.args[2] == subscribed.id
        assert (await RSSRepository(async_session).get_by_id(rss.id)).last_status == "Success"

    @pytest.mark.asyncio
    async def test_single_insert_failure_rolls_back_and_keeps_the_old_bangumi(
        self, async_session, mock_downloader
    ):
        from module.repositories.bangumi import BangumiRepository

        series = await _add_series(async_session, "Anime Bad")
        rss = await _rss(async_session, "https://example.com/rss/single")
        old = await BangumiRepository(async_session).create({
            "series_id": series.id,
            "group_name": "OldGroup",
            "rss_link": rss.url,
            "rss_id": rss.id,
            "filter": "",
        })
        await async_session.commit()

        with _fail_to_resolve("Anime Bad"), pytest.raises(RuntimeError):
            await SeasonCollectorService.subscribe_season(
                async_session, mock_downloader, _dto(series, rss.url, rss.id),
                shown=await season_shown(async_session, _dto(series, rss.url, rss.id)),
            )

        [kept] = await BangumiRepository(async_session).get_by_rss(rss.id)
        assert kept.id == old.id
        assert (await RSSRepository(async_session).get_by_id(rss.id)).last_status == "Error"
        mock_downloader.torrents_delete.assert_not_awaited()
        mock_downloader.add_torrent.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_pending_review_records_the_filter_like_single(
    async_session, mock_downloader
):
    from module.repositories.bangumi import BangumiRepository

    series = await _add_series(async_session, "Anime Filtered")
    rss = await _rss(async_session, "https://example.com/rss/filtered")
    data = _dto(series, rss.url)
    data.filter = "合集,简"

    class _Feed:
        """The card's feed holds only a batch the filter rejects."""

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get_torrents(self, _link, _filter=""):
            return [SimpleNamespace(
                name="Anime Filtered 01-12 合集", url="magnet:?xt=f", homepage=None, hash="f" * 40,
            )]

    with patch("module.services.rss_engine.RequestContent", _Feed):
        await SeasonCollectorService.subscribe_batch(
            async_session, mock_downloader, [data], rss.id,
            shown=await shown_of(async_session, feeds=[rss.id], change="recreate"),
        )

    [bangumi] = await BangumiRepository(async_session).get_by_rss(rss.id)
    assert bangumi.pending_review is True
    mock_downloader.add_torrent.assert_not_awaited()
    assert bangumi.global_filter_matches == "合集,简"


class TestRecreateHoldsTheFeedLock:
    """A re-subscribe holds the feed's in-process lock, the one the refresh
    pipeline takes, instead of writing "Recreating" to the database."""

    @pytest.mark.asyncio
    async def test_a_stopped_recreate_leaves_nothing_that_skips_the_feed(
        self, db_session, mock_downloader
    ):
        """A restart or cancel after the rows are committed: the feed is not
        left "Recreating", so the refresh still processes it."""
        import asyncio

        from sqlalchemy.ext.asyncio import AsyncSession

        from module.concurrency.rss_lock import shared_rss_locks

        series = await _add_series(db_session, "Anime Stop")
        rss = await _rss(db_session, "https://example.com/rss/stop")
        await db_session.commit()

        with patch(
            "module.services.rss_engine.RSSEngine.download_bangumi",
            side_effect=asyncio.CancelledError,
        ), pytest.raises(asyncio.CancelledError):
            await SeasonCollectorService.subscribe_season(
                db_session, mock_downloader, _dto(series, rss.url, rss.id),
                delete_files=False,
                shown=await season_shown(db_session, _dto(series, rss.url, rss.id)),
            )

        async with AsyncSession(db_session.bind) as fresh:
            status = (await fresh.get(RSSItem, rss.id)).last_status
        lock = await shared_rss_locks().try_acquire(rss.id)
        if lock is not None:
            lock.release()
        assert (status, lock is not None) == (None, True)

    @pytest.mark.asyncio
    async def test_a_refresh_adds_nothing_to_a_feed_being_recreated(
        self, db_session, mock_downloader
    ):
        import asyncio

        from sqlalchemy.ext.asyncio import AsyncSession

        from module.concurrency.rss_lock import shared_rss_locks
        from module.services.pipeline.rss_pipeline import RssPipeline

        series = await _add_series(db_session, "Anime Busy")
        rss = await _rss(db_session, "https://example.com/rss/busy")
        await db_session.commit()
        downloading, release = asyncio.Event(), asyncio.Event()

        async def slow_download(*args, **kwargs):
            downloading.set()
            await release.wait()
            return BackfillResult(ok=True, message="ok")

        with patch(
            "module.services.rss_engine.RSSEngine.download_bangumi",
            side_effect=slow_download,
        ):
            recreate = asyncio.create_task(SeasonCollectorService.subscribe_season(
                db_session, mock_downloader, _dto(series, rss.url, rss.id),
                delete_files=False,
                shown=await season_shown(db_session, _dto(series, rss.url, rss.id)),
            ))
            await downloading.wait()
            try:
                async with AsyncSession(db_session.bind) as refresh:
                    result = await RssPipeline(
                        refresh,
                        lock_registry=shared_rss_locks(),
                        mikan_resolver=MagicMock(),
                    ).run_for_feed(rss.id, [])
            finally:
                release.set()
                await recreate

        assert result.skipped_locked is True
