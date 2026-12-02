"""Tests for renamer service."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.domain.value_objects import EpisodeFile, EpisodeType, SubtitleFile
from module.services.downloader.interface import (
    DownloaderCapabilities,
    RenameOutcome,
    TorrentFile,
    TorrentInfo,
)
from module.services.renamer import RenamerService

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _add_series(session, *, title: str, season: int = 1, root_path: str | None = None) -> Series:
    s = Series(
        canonical_title=title,
        normalized_title=title.lower().replace(" ", "_"),
        season=season,
        root_path=root_path or f"/data/Bangumi/{title}/Season {season}",
    )
    session.add(s)
    await session.flush()
    return s


MULTI_VERSION_TORRENTS = [
    pytest.param(
        {
            "episode": 1,
            "hash": "9feaaa14189495fd55cb38f6c4fffc21a7b3239c",
            "root": (
                "[TV版&无修版] 令和妖神斑小姐 - EP01 "
                "[简／繁] (1080p H.264 AAC SRTx2)"
            ),
            "tv_name": "【7月】令和妖神斑小姐 01【TV Ver.】.mp4",
            "tv_size": 752_680_718,
            "padding_size": 196_850,
            "alternate_name": (
                "【7月】令和妖神斑小姐 01"
                "【在令和时代这样没问题吗！？Ver.】.mp4"
            ),
            "alternate_size": 1_448_320_983,
        },
        id="ep01",
    ),
    pytest.param(
        {
            "episode": 2,
            "hash": "dc0492333d459197efaff3a5d68939313cc300bd",
            "root": (
                "[TV版&无修版] 令和妖神斑小姐 - EP02 "
                "[简／繁] (1080p H.264 AAC SRTx2)"
            ),
            "tv_name": "【7月】令和的斑小姐 02【TV Ver.】.mp4",
            "tv_size": 752_676_167,
            "padding_size": 201_401,
            "alternate_name": (
                "【7月】令和的斑小姐 02"
                "【在令和时代这样没问题吗！？Ver.】.mp4"
            ),
            "alternate_size": 1_447_003_404,
        },
        id="ep02",
    ),
    pytest.param(
        {
            "episode": 4,
            "hash": "4fcca833aafa0e7d006ed9f76d3f5f2c676c3d41",
            "root": (
                "[TV版&无修版] 令和的斑小姐 - EP04 "
                "[简／繁] (1080p H.264 AAC SRTx2)"
            ),
            "tv_name": "【7月】令和的斑小姐 04【TV Ver.】.mp4",
            "tv_size": 752_481_599,
            "padding_size": 395_969,
            "alternate_name": (
                "【7月】令和的斑小姐 04"
                "【在令和时代这样没问题吗！？Ver.】.mp4"
            ),
            "alternate_size": 1_448_396_864,
        },
        id="ep04",
    ),
    pytest.param(
        {
            "episode": 5,
            "hash": "58e0ed2ee7005e95391e09c270942d7fbd5ce096",
            "root": (
                "[TV版&无修版] 令和的斑小姐 - EP05 "
                "[简／繁] (1080p H.264 AAC SRTx2)"
            ),
            "tv_name": "【7月】令和的斑小姐 05【TV Ver.】.mp4",
            "tv_size": 752_545_587,
            "padding_size": 331_981,
            "alternate_name": (
                "【7月】令和的斑小姐 05"
                "【在令和时代这样没问题吗！？Ver.】.mp4"
            ),
            "alternate_size": 1_449_416_253,
        },
        id="ep05",
    ),
]


class TestGenerateRenamePath:
    """Test generate_rename_path static method with all rename methods."""

    @pytest.mark.parametrize(
        "media_file, official_title, method, expected",
        [
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title - 01.mkv",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "pn",
                "Parsed Title S01E01.mkv",
                id="regular_episode_pn_method",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title - 01.mkv",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "advance",
                "Official Title S01E01.mkv",
                id="regular_episode_advance_method",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title - 01.mp4",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    suffix=".mp4",
                    is_movie=False,
                ),
                "没有辣妹会对阿宅温柔!?",
                "advance",
                "没有辣妹会对阿宅温柔!？ S01E01.mp4",
                id="regular_episode_advance_method_sanitizes_illegal_chars",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title - 01.mkv",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "none",
                "[Group] Title - 01.mkv",
                id="regular_episode_none_method",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title - 01.mkv",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "normal",
                "[Group] Title - 01.mkv",
                id="regular_episode_normal_method_deprecated",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title - 01v2.mkv",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    version=2,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "advance",
                "Official Title S01E01.mkv",
                id="episode_with_version",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title - 12.mkv",
                    title="Parsed Title",
                    season=10,
                    episode=12,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "pn",
                "Parsed Title S10E12.mkv",
                id="episode_double_digit",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title OAD 01.mkv",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    episode_type=EpisodeType.OAD,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "advance",
                "Official Title OAD 01.mkv",
                id="special_episode_oad",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title OVA 02.mkv",
                    title="Parsed Title",
                    season=1,
                    episode=2,
                    episode_type=EpisodeType.OVA,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "pn",
                "Parsed Title OVA 02.mkv",
                id="special_episode_ova",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title SP 01.mkv",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    episode_type=EpisodeType.SP,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "advance",
                "Official Title SP 01.mkv",
                id="special_episode_sp",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Movie Title.mkv",
                    title="Movie Title",
                    season=1,
                    episode=None,
                    suffix=".mkv",
                    is_movie=True,
                ),
                "Official Movie",
                "pn",
                "Movie Title.mkv",
                id="movie_pn_method",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Movie Title.mkv",
                    title="Movie Title",
                    season=1,
                    episode=None,
                    suffix=".mkv",
                    is_movie=True,
                ),
                "Official Movie",
                "advance",
                "Official Movie.mkv",
                id="movie_advance_method",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Movie Title.mkv",
                    title="Movie Title",
                    season=1,
                    episode=None,
                    suffix=".mkv",
                    is_movie=True,
                ),
                "Official Movie",
                "none",
                "[Group] Movie Title.mkv",
                id="movie_none_method",
            ),
            pytest.param(
                EpisodeFile(
                    media_path="[Group] Title.mkv",
                    title="Title",
                    season=1,
                    episode=None,
                    suffix=".mkv",
                    is_movie=False,
                ),
                "Official Title",
                "advance",
                "Official Title.mkv",
                id="no_episode_number_single_file",
            ),
            pytest.param(
                SubtitleFile(
                    media_path="[Group] Title - 01.ass",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    language="zh",
                    suffix=".ass",
                    is_movie=False,
                ),
                "Official Title",
                "subtitle_pn",
                "Parsed Title S01E01.zh.ass",
                id="subtitle_pn_method",
            ),
            pytest.param(
                SubtitleFile(
                    media_path="[Group] Title - 01.ass",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    language="zh-tw",
                    suffix=".ass",
                    is_movie=False,
                ),
                "Official Title",
                "subtitle_advance",
                "Official Title S01E01.zh-tw.ass",
                id="subtitle_advance_method",
            ),
            pytest.param(
                SubtitleFile(
                    media_path="[Group] Title - 01.ass",
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    language="zh",
                    suffix=".ass",
                    is_movie=False,
                ),
                "Official Title",
                "subtitle_none",
                "[Group] Title - 01.ass",
                id="subtitle_none_method",
            ),
            pytest.param(
                SubtitleFile(
                    media_path="[Group] Movie.ass",
                    title="Movie Title",
                    season=1,
                    episode=None,
                    language="zh",
                    suffix=".ass",
                    is_movie=True,
                ),
                "Official Movie",
                "subtitle_advance",
                "Official Movie.zh.ass",
                id="subtitle_movie",
            ),
        ],
    )
    def test_generate_rename_path(self, media_file, official_title, method, expected):
        result = RenamerService.generate_rename_path(media_file, official_title, method)
        assert result == expected

    @pytest.mark.parametrize("method", ["advance", "pn"])
    @pytest.mark.parametrize(
        "episode_type, episode, expected_tail",
        [
            pytest.param(None, 6, "S01E06", id="regular"),
            pytest.param(EpisodeType.SP, 1, "SP 01", id="sp"),
            pytest.param(EpisodeType.OVA, 2, "OVA 02", id="ova"),
        ],
    )
    def test_a_new_version_gets_the_same_official_name(
        self, method, episode_type, episode, expected_tail
    ):
        """Official names carry no vN: v1 and v2 of one episode compete for one name."""
        names = {
            RenamerService.generate_rename_path(
                EpisodeFile(
                    media_path=f"[Group] Title - {episode:02d}{mark}.mp4",
                    title="Title",
                    season=1,
                    episode=episode,
                    version=version,
                    episode_type=episode_type,
                    suffix=".mp4",
                ),
                "Title",
                method,
            )
            for mark, version in (("", None), ("v2", 2), ("v3", 3))
        }
        assert names == {f"Title {expected_tail}.mp4"}

    def test_a_new_version_subtitle_gets_the_same_official_name(self):
        names = {
            RenamerService.generate_rename_path(
                SubtitleFile(
                    media_path=f"[Group] Title - 06{mark}.ass",
                    title="Title",
                    season=1,
                    episode=6,
                    version=version,
                    language="zh",
                    suffix=".ass",
                ),
                "Title",
                "subtitle_advance",
            )
            for mark, version in (("", None), ("v2", 2))
        }
        assert names == {"Title S01E06.zh.ass"}

    @pytest.mark.parametrize("method", ["advance", "pn"])
    def test_a_title_with_outer_spaces_makes_a_name_pikpak_accepts(self, method):
        """PikPak refuses a file name that starts with a space."""
        media = EpisodeFile(
            media_path="[Group] Title - 01.mkv", title=" Parsed Title", season=1,
            episode=1, suffix=".mkv", is_movie=False,
        )
        result = RenamerService.generate_rename_path(media, " Official Title ", method)
        assert not result.startswith(" ")
        assert "  " not in result


class TestRenameAll:
    """Test rename_all method with state transitions."""

    @pytest.fixture
    def mock_downloader(self):
        """Mock downloader protocol."""
        downloader = AsyncMock()
        downloader.torrents_info.return_value = [
            Mock(
                hash="abc123",
                name="[Group] Title - 01",
                save_path="/data/Bangumi/Title/Season 1",
                files=[Mock(name="[Group] Title - 01.mkv")],
            )
        ]
        downloader.torrents_rename_file = AsyncMock(return_value=RenameOutcome.OK)
        return downloader

    @pytest.fixture
    def mock_parser(self):
        """Mock title parser."""
        with patch("module.services.renamer.TitleParser") as MockParser:
            parser = MockParser.return_value
            parser.torrent_parser.return_value = EpisodeFile(
                media_path="[Group] Title - 01.mkv",
                title="Parsed Title",
                season=1,
                episode=1,
                suffix=".mkv",
                is_movie=False,
            )
            yield parser

    @pytest.mark.asyncio
    async def test_rename_all_does_not_add_edition_to_single_media_file(
        self, db_session
    ):
        """A terminal source label alone does not change normal naming."""
        series = await _add_series(db_session, title="Test Bangumi")
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()
        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - EP04【TV Ver.】",
            url="https://example.com/single.torrent",
            hash="single04",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        source_path = "[Group] Title - EP04【TV Ver.】.mp4"
        downloader = AsyncMock()
        downloader.torrents_info.return_value = [
            TorrentInfo(
                hash="single04",
                name="[Group] Title - EP04【TV Ver.】",
                state="completed",
                progress=1.0,
                save_path="Bangumi/Test Bangumi/Season 1",
                size=100,
                files=[TorrentFile(name=source_path, size=100, path=source_path)],
            )
        ]
        downloader.torrents_rename_file.return_value = RenameOutcome.OK

        await RenamerService(db_session, rename_method="advance").rename_all(
            downloader
        )

        downloader.torrents_rename_file.assert_awaited_once()
        (torrent, old_path, new_path), _ = downloader.torrents_rename_file.await_args
        assert (torrent.hash, old_path, new_path) == (
            "single04",
            source_path,
            "Test Bangumi S01E04.mp4",
        )

    @pytest.mark.asyncio
    async def test_rename_all_uses_plain_name_for_real_ep03_single_file(
        self, db_session
    ):
        """The real EP03 single-file metainfo remains an ordinary episode."""
        torrent_hash = "fe5b3207710966052e1e2a73c33e8af103f92414"
        source_path = "【7月】令和的斑小姐 03.mp4"
        series = await _add_series(db_session, title="令和的斑小姐")
        bangumi = Bangumi(series_id=series.id, group_name="Nix-Raws")
        db_session.add(bangumi)
        await db_session.flush()
        torrent = Torrent(
            bangumi_id=bangumi.id,
            name=(
                "令和的斑小姐 - EP03 [简／繁] "
                "(1080p H.264 AAC SRTx2)"
            ),
            url="https://example.com/ep03.torrent",
            hash=torrent_hash,
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        downloader = AsyncMock()
        downloader.torrents_info.return_value = [
            TorrentInfo(
                hash=torrent_hash,
                name=source_path,
                state="completed",
                progress=1.0,
                save_path="Bangumi/令和的斑小姐/Season 1",
                size=1_448_499_020,
                files=[
                    TorrentFile(
                        name=source_path,
                        size=1_448_499_020,
                        path=source_path,
                    )
                ],
            )
        ]
        downloader.torrents_rename_file.return_value = RenameOutcome.OK

        await RenamerService(db_session, rename_method="advance").rename_all(
            downloader
        )

        downloader.torrents_rename_file.assert_awaited_once()
        (torrent, old_path, new_path), _ = downloader.torrents_rename_file.await_args
        assert (torrent.hash, old_path, new_path) == (
            torrent_hash,
            source_path,
            "令和的斑小姐 S01E03.mp4",
        )

    @pytest.mark.asyncio
    async def test_rename_all_keeps_normal_multi_episode_collection_names(
        self, db_session
    ):
        """Unique episode targets in a collection keep the legacy names."""
        series = await _add_series(db_session, title="Test Bangumi")
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()
        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Test Bangumi [01-02]",
            url="https://example.com/collection.torrent",
            hash="collection0102",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        source_paths = [
            "[Group] Test Bangumi [01-02]/[Group] Test Bangumi - 01.mkv",
            "[Group] Test Bangumi [01-02]/[Group] Test Bangumi - 02.mkv",
        ]
        downloader = AsyncMock()
        downloader.torrents_info.return_value = [
            TorrentInfo(
                hash="collection0102",
                name="[Group] Test Bangumi [01-02]",
                state="completed",
                progress=1.0,
                save_path="Bangumi/Test Bangumi/Season 1",
                size=200,
                files=[
                    TorrentFile(name=path, size=100, path=path)
                    for path in source_paths
                ],
            )
        ]
        downloader.torrents_rename_file.return_value = RenameOutcome.OK

        await RenamerService(db_session, rename_method="advance").rename_all(
            downloader
        )

        assert [
            call.args[2]
            for call in downloader.torrents_rename_file.await_args_list
        ] == [
            "Test Bangumi S01E01.mkv",
            "Test Bangumi S01E02.mkv",
        ]

    @pytest.mark.asyncio
    async def test_rename_all_leaves_ambiguous_collection_unchanged(
        self, db_session
    ):
        """Same-target files without distinct labels remain a conflict."""
        series = await _add_series(db_session, title="Test Bangumi")
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()
        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Test Bangumi - EP04",
            url="https://example.com/ambiguous.torrent",
            hash="ambiguous04",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        source_files = {
            "[Group] Test Bangumi - EP04/source-a.mp4": 100,
            "[Group] Test Bangumi - EP04/source-b.mp4": 200,
        }

        class FakeCloudDownloader:
            def __init__(self):
                self.files = dict(source_files)

            async def torrents_info(self, _tracked, **_kwargs):
                return [
                    TorrentInfo(
                        hash="ambiguous04",
                        name="[Group] Test Bangumi - EP04",
                        state="completed",
                        progress=1.0,
                        save_path="Bangumi/Test Bangumi/Season 1",
                        size=300,
                        files=[
                            TorrentFile(name=path, size=size, path=path)
                            for path, size in self.files.items()
                        ],
                    )
                ]

            async def torrents_rename_file(self, _torrent, old_path, new_path):
                self.files[new_path] = self.files.pop(old_path)
                return RenameOutcome.OK

        downloader = FakeCloudDownloader()

        result = await RenamerService(
            db_session, rename_method="advance"
        ).rename_all(downloader)

        assert downloader.files == source_files
        assert result == [
            {
                "torrent_id": torrent.id,
                "file_count": 0,
                "conflict": "Test Bangumi.mp4",
            }
        ]
        await db_session.refresh(torrent)
        assert torrent.rename_status == RenameStatus.CONFLICT

    @pytest.mark.parametrize("case", MULTI_VERSION_TORRENTS)
    @pytest.mark.asyncio
    async def test_rename_all_preserves_source_labels_for_same_episode_versions(
        self, db_session, case
    ):
        """Real two-version torrent metainfo keeps both source labels."""
        torrent_hash = case["hash"]
        root_name = case["root"]
        tv_path = f'{root_name}/{case["tv_name"]}'
        alternate_path = f'{root_name}/{case["alternate_name"]}'
        padding_path = f"{root_name}/_____padding_file_0_____"

        series = await _add_series(
            db_session,
            title="令和的斑小姐",
            root_path="Bangumi/令和的斑小姐",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Nix-Raws")
        db_session.add(bangumi)
        await db_session.flush()
        torrent = Torrent(
            bangumi_id=bangumi.id,
            name=root_name,
            url=f'https://example.com/ep{case["episode"]:02d}.torrent',
            hash=torrent_hash,
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        class FakeCloudDownloader:
            def __init__(self):
                self.files = {
                    tv_path: case["tv_size"],
                    padding_path: case["padding_size"],
                    alternate_path: case["alternate_size"],
                }

            async def torrents_info(self, _tracked, **_kwargs):
                return [
                    TorrentInfo(
                        hash=torrent_hash,
                        name=root_name,
                        state="completed",
                        progress=1.0,
                        save_path="Bangumi/令和的斑小姐/Season 1",
                        size=sum(self.files.values()),
                        files=[
                            TorrentFile(name=path, size=size, path=path)
                            for path, size in self.files.items()
                        ],
                    )
                ]

            async def torrents_rename_file(self, _torrent, old_path, new_path):
                if old_path not in self.files or new_path in self.files:
                    return RenameOutcome.CONFLICT
                self.files[new_path] = self.files.pop(old_path)
                return RenameOutcome.OK

        downloader = FakeCloudDownloader()
        service = RenamerService(db_session, rename_method="advance")

        result = await service.rename_all(downloader)

        expected_media = {
            f'令和的斑小姐 S01E{case["episode"]:02d} - TV Ver.mp4': case[
                "tv_size"
            ],
            (
                f'令和的斑小姐 S01E{case["episode"]:02d} - '
                "在令和时代这样没问题吗！？Ver.mp4"
            ): case["alternate_size"],
        }
        assert {
            path: size
            for path, size in downloader.files.items()
            if path.lower().endswith(".mp4")
        } == expected_media
        assert result == [{"torrent_id": torrent.id, "file_count": 2}]

        await db_session.refresh(torrent)
        assert torrent.rename_status == RenameStatus.DONE
        assert torrent.renamed_file_count == 2

    @pytest.mark.asyncio
    async def test_rename_all_handles_all_known_extensions(self, db_session):
        """Every media and subtitle extension is classified and renamed."""
        from module.domain.value_objects import MEDIA_EXTENSIONS, SUBTITLE_EXTENSIONS

        torrent_hash = "e" * 40
        root = "[Group] Show"
        media = {
            f"{root}/[Group] Show - {i:02d} [1080p]{ext}": 100 + i
            for i, ext in enumerate(MEDIA_EXTENSIONS, start=1)
        }
        subtitles = {
            f"{root}/[Group] Show - {i:02d} [1080p].chs{ext}": 10
            for i, ext in enumerate(SUBTITLE_EXTENSIONS, start=1)
        }
        other = {f"{root}/readme.txt": 1}

        series = await _add_series(db_session, title="Show", root_path="Bangumi/Show")
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()
        torrent = Torrent(
            bangumi_id=bangumi.id, name=root, url="https://example.com/all.torrent",
            hash=torrent_hash, state=TorrentState.COMPLETED, downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        class FakeDownloader:
            def __init__(self):
                self.files = {**media, **subtitles, **other}

            async def torrents_info(self, _tracked, **_kwargs):
                return [
                    TorrentInfo(
                        hash=torrent_hash, name=root, state="completed", progress=1.0,
                        save_path="Bangumi/Show/Season 1",
                        size=sum(self.files.values()),
                        files=[
                            TorrentFile(name=path, size=size, path=path)
                            for path, size in self.files.items()
                        ],
                    )
                ]

            async def torrents_rename_file(self, _torrent, old_path, new_path):
                if old_path not in self.files or new_path in self.files:
                    return RenameOutcome.CONFLICT
                self.files[new_path] = self.files.pop(old_path)
                return RenameOutcome.OK

        downloader = FakeDownloader()
        result = await RenamerService(db_session, rename_method="advance").rename_all(
            downloader
        )

        assert result == [{"torrent_id": torrent.id, "file_count": len(MEDIA_EXTENSIONS)}]
        # No media or subtitle file keeps its source name; other files are untouched.
        assert not (set(media) | set(subtitles)) & set(downloader.files)
        assert set(other) <= set(downloader.files)
        for ext in MEDIA_EXTENSIONS + SUBTITLE_EXTENSIONS:
            assert any(path.endswith(ext) for path in downloader.files), ext

    @pytest.mark.asyncio
    async def test_rename_all_success(
        self, db_session, mock_downloader, mock_parser
    ):
        """Test rename_all successfully renames unrenamed torrents."""
        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Test Bangumi/Season 1",
        )
        bangumi = Bangumi(
            series_id=series.id,
            group_name="Group",
        )
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        service = RenamerService(db_session, rename_method="advance")
        result = await service.rename_all(mock_downloader)

        assert len(result) == 1
        assert result[0]["torrent_id"] == torrent.id
        assert result[0]["file_count"] == 1

        await db_session.refresh(torrent)
        assert torrent.renamed_at is not None
        assert torrent.renamed_file_count == 1
        assert torrent.downloaded is True

    @pytest.mark.asyncio
    async def test_rename_all_no_unrenamed(self, db_session, mock_downloader):
        """Test rename_all when no unrenamed torrents exist."""
        service = RenamerService(db_session, rename_method="advance")
        result = await service.rename_all(mock_downloader)
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_rename_all_compensation_on_failure(
        self, db_session, mock_parser
    ):
        """Test compensation restores COMPLETED state on rename failure."""
        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Test/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        mock_downloader = AsyncMock()
        mock_downloader.torrents_info.return_value = [
            Mock(
                hash="abc123",
                name="[Group] Title - 01",
                save_path="/data/Bangumi/Test/Season 1",
                files=[Mock(name="[Group] Title - 01.mkv")],
            )
        ]
        mock_downloader.torrents_rename_file = AsyncMock(return_value=RenameOutcome.ERROR)

        service = RenamerService(db_session, rename_method="advance")
        result = await service.rename_all(mock_downloader)

        assert len(result) == 0

        await db_session.refresh(torrent)
        assert torrent.renamed_at is None

    @pytest.mark.asyncio
    async def test_rename_all_records_subtitle_conflict(
        self, db_session
    ):
        series = await _add_series(
            db_session,
            title="Test Bangumi",
            root_path="/data/Bangumi/Test Bangumi/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        downloader = AsyncMock()
        downloader.torrents_info.return_value = [
            Mock(
                hash="abc123",
                name="[Group] Title - 01",
                save_path="/data/Bangumi/Test Bangumi/Season 1",
                files=[
                    SimpleNamespace(name="[Group] Title - 01.mkv"),
                    SimpleNamespace(name="[Group] Title - 01.ass"),
                ],
            )
        ]
        downloader.torrents_rename_file = AsyncMock(
            side_effect=[RenameOutcome.OK, RenameOutcome.CONFLICT]
        )

        def parse_side_effect(**kwargs):
            if kwargs.get("file_type") == "subtitle":
                return SubtitleFile(
                    media_path="[Group] Title - 01.ass",
                    group=None,
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    language="zh",
                    suffix=".ass",
                    is_movie=False,
                    episode_type=None,
                )
            return EpisodeFile(
                media_path="[Group] Title - 01.mkv",
                title="Parsed Title",
                season=1,
                episode=1,
                suffix=".mkv",
                is_movie=False,
            )

        with patch("module.services.renamer.TitleParser") as MockParser:
            MockParser.return_value.torrent_parser.side_effect = parse_side_effect
            service = RenamerService(db_session, rename_method="advance")
            result = await service.rename_all(downloader)

        assert result == [{
            "torrent_id": torrent.id,
            "file_count": 0,
            "conflict": "Test Bangumi S01E01.zh.ass",
        }]

        await db_session.refresh(torrent)
        assert torrent.renamed_at is None
        assert torrent.rename_status == RenameStatus.CONFLICT
        assert torrent.rename_conflict_target == "Test Bangumi S01E01.zh.ass"

    @pytest.mark.asyncio
    async def test_rename_all_subtitle_error_leaves_torrent_for_next_run(
        self, db_session
    ):
        """Media rename OK + subtitle rename ERROR: not done, not a conflict."""
        series = await _add_series(
            db_session,
            title="Test Bangumi",
            root_path="/data/Bangumi/Test Bangumi/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        downloader = AsyncMock()
        downloader.torrents_info.return_value = [
            Mock(
                hash="abc123",
                name="[Group] Title - 01",
                save_path="/data/Bangumi/Test Bangumi/Season 1",
                files=[
                    SimpleNamespace(name="[Group] Title - 01.mkv"),
                    SimpleNamespace(name="[Group] Title - 01.ass"),
                ],
            )
        ]
        downloader.torrents_rename_file = AsyncMock(
            side_effect=[RenameOutcome.OK, RenameOutcome.ERROR]
        )

        def parse_side_effect(**kwargs):
            if kwargs.get("file_type") == "subtitle":
                return SubtitleFile(
                    media_path="[Group] Title - 01.ass",
                    group=None,
                    title="Parsed Title",
                    season=1,
                    episode=1,
                    language="zh",
                    suffix=".ass",
                    is_movie=False,
                    episode_type=None,
                )
            return EpisodeFile(
                media_path="[Group] Title - 01.mkv",
                title="Parsed Title",
                season=1,
                episode=1,
                suffix=".mkv",
                is_movie=False,
            )

        with patch("module.services.renamer.TitleParser") as MockParser:
            MockParser.return_value.torrent_parser.side_effect = parse_side_effect
            service = RenamerService(db_session, rename_method="advance")
            result = await service.rename_all(downloader)

        assert result == []
        await db_session.refresh(torrent)
        assert torrent.renamed_at is None
        assert torrent.rename_status != RenameStatus.CONFLICT


class TestRenameBangumi:
    """Test rename_bangumi method with retrigger logic."""

    @pytest.fixture
    def mock_downloader(self):
        """Mock downloader protocol."""
        downloader = AsyncMock()
        downloader.torrents_info.return_value = [
            Mock(
                hash="abc123",
                name="[Group] Title - 01",
                save_path="/data/Bangumi/Old Title/Season 1",
                files=[Mock(name="[Group] Title - 01.mkv")],
            )
        ]
        downloader.torrents_rename_file = AsyncMock(return_value=RenameOutcome.OK)
        downloader.move_torrent = AsyncMock(return_value=["abc123"])
        return downloader

    @pytest.fixture
    def mock_parser(self):
        """Mock title parser."""
        with patch("module.services.renamer.TitleParser") as MockParser:
            parser = MockParser.return_value
            parser.torrent_parser.return_value = EpisodeFile(
                media_path="[Group] Title - 01.mkv",
                title="Parsed Title",
                season=1,
                episode=1,
                suffix=".mkv",
                is_movie=False,
            )
            yield parser

    @pytest.mark.asyncio
    async def test_rename_bangumi_basic(
        self, db_session, mock_downloader, mock_parser
    ):
        """Test rename_bangumi for specific bangumi."""
        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Test Bangumi/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.COMPLETED,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        service = RenamerService(db_session, rename_method="advance")
        result = await service.rename_bangumi(
            mock_downloader, bangumi.id, retrigger=False
        )

        assert len(result) == 1
        assert result[0]["torrent_id"] == torrent.id

    @pytest.mark.asyncio
    async def test_rename_bangumi_uses_saved_path_of_a_shared_hash(
        self, db_session, mock_downloader, mock_parser
    ):
        """A hash another subscription downloaded keeps that row's save path."""
        from module.domain.value_objects import TrackedTorrent

        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Test Bangumi/Season 1",
        )
        first = Bangumi(series_id=series.id, group_name="Group", mikan_subgroup_id=1)
        second = Bangumi(series_id=series.id, group_name="Group", mikan_subgroup_id=2)
        db_session.add_all([first, second])
        await db_session.flush()
        db_session.add_all([
            Torrent(
                bangumi_id=first.id, name="[Group] Title - 01",
                url="https://example.com/torrent", hash="abc123",
                downloaded=True, pikpak_cloud_path="/cloud/Season 1",
            ),
            Torrent(
                bangumi_id=second.id, name="[Group] Title - 01",
                url="https://example.com/torrent", hash="abc123",
                downloaded=True, pikpak_cloud_path=None,
            ),
        ])
        await db_session.flush()

        service = RenamerService(db_session, rename_method="advance")
        await service.rename_bangumi(mock_downloader, second.id, retrigger=False)

        tracked = mock_downloader.torrents_info.await_args_list[0].args[0]
        assert tracked == [TrackedTorrent(hash="abc123", save_path="/cloud/Season 1")]

    @pytest.mark.asyncio
    async def test_rename_bangumi_with_retrigger(
        self, db_session, mock_downloader, mock_parser
    ):
        """Test rename_bangumi with retrigger clears rename status first."""
        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Test/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.RENAMED,
            renamed_at=datetime.now(),
            renamed_file_count=1,
        )
        db_session.add(torrent)
        await db_session.flush()

        service = RenamerService(db_session, rename_method="advance")
        await service.rename_bangumi(
            mock_downloader, bangumi.id, retrigger=True
        )

        await db_session.refresh(torrent)
        assert torrent.renamed_at is not None  # Re-renamed
        assert torrent.renamed_file_count == 1

    @pytest.mark.asyncio
    async def test_rename_bangumi_retrigger_keeps_failed_torrent_retryable(
        self, db_session, mock_downloader, mock_parser
    ):
        series = await _add_series(
            db_session,
            title="Test Bangumi",
            root_path="/data/Bangumi/Test/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.RENAMED,
            renamed_at=datetime.now(),
            renamed_file_count=1,
        )
        db_session.add(torrent)
        await db_session.flush()

        mock_downloader.torrents_rename_file.return_value = RenameOutcome.ERROR

        service = RenamerService(db_session, rename_method="advance")
        result = await service.rename_bangumi(
            mock_downloader, bangumi.id, retrigger=True
        )

        assert result == []

        await db_session.refresh(torrent)
        assert torrent.renamed_at is None
        assert torrent.renamed_file_count is None

    @pytest.mark.asyncio
    async def test_rename_bangumi_moves_torrents_if_path_changed(
        self, db_session, mock_downloader, mock_parser
    ):
        """Test rename_bangumi moves torrents when save_path changes."""
        # root_path is the base directory (without Season N).
        # save_path property appends "Season {series.season}" automatically.
        series = await _add_series(
            db_session, title="New Title", season=2,
            root_path="/data/Bangumi/New Title",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.COMPLETED,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        service = RenamerService(db_session, rename_method="advance")
        await service.rename_bangumi(mock_downloader, bangumi.id, retrigger=False)

        mock_downloader.move_torrent.assert_called_once()
        call_args = mock_downloader.move_torrent.call_args[0]
        assert "abc123" in call_args[0]
        assert call_args[2] == "/data/Bangumi/New Title/Season 2"
        await db_session.refresh(torrent)
        assert torrent.pikpak_cloud_path == "/data/Bangumi/New Title/Season 2"


    @pytest.mark.asyncio
    async def test_rename_bangumi_skips_already_renamed_torrents(
        self, db_session, mock_downloader, mock_parser
    ):
        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Old Title",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()
        db_session.add(Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Title - 01",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.RENAMED,
            renamed_at=datetime.now(),
            renamed_file_count=1,
        ))
        await db_session.flush()

        service = RenamerService(db_session, rename_method="advance")
        result = await service.rename_bangumi(
            mock_downloader, bangumi.id, retrigger=False
        )

        assert result == []
        mock_downloader.torrents_rename_file.assert_not_awaited()


class TestSubtitleRenameNaming:
    @pytest.fixture
    def mock_parser(self):
        with patch("module.services.renamer.TitleParser") as MockParser:
            parser = MockParser.return_value
            parser.torrent_parser.return_value = SubtitleFile(
                media_path="[Collection] Folder Name/sub1.ass",
                group=None,
                title="Parsed Subtitle",
                season=1,
                episode=1,
                version=None,
                language="zh",
                suffix=".ass",
                is_movie=False,
                episode_type=None,
            )
            yield parser

    @pytest.mark.asyncio
    async def test_rename_subtitles_no_torrent_name_kwarg(
        self, db_session, mock_parser
    ):
        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Test/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent_info = Mock(
            hash="abc123",
            name="[Collection] Folder Name",
            save_path="/data/Bangumi/Test/Season 1",
            files=[Mock(name="[Collection] Folder Name/sub1.ass")],
        )

        downloader = AsyncMock()
        downloader.torrents_rename_file = AsyncMock(return_value=RenameOutcome.OK)

        service = RenamerService(db_session, rename_method="advance")
        await service._rename_subtitles(
            torrent_info,
            ["[Collection] Folder Name/sub1.ass"],
            bangumi,
            downloader,
        )

        mock_parser.torrent_parser.assert_called_once()
        call_kwargs = mock_parser.torrent_parser.call_args[1]
        assert "torrent_name" not in call_kwargs
        assert call_kwargs["torrent_path"] == "[Collection] Folder Name/sub1.ass"
        assert call_kwargs["season"] == 1
        assert call_kwargs["file_type"] == "subtitle"


class TestRenameAllMediaZero:
    @pytest.fixture
    def mock_downloader(self):
        downloader = AsyncMock()
        downloader.torrents_info.return_value = [
            Mock(
                hash="abc123",
                name="[Group] Subtitles Only",
                save_path="/data/Bangumi/Test/Season 1",
                files=[Mock(name="sub1.ass"), Mock(name="sub2.ass")],
            )
        ]
        downloader.torrents_rename_file = AsyncMock(return_value=RenameOutcome.OK)
        return downloader

    @pytest.fixture
    def mock_parser(self):
        with patch("module.services.renamer.TitleParser") as MockParser:
            parser = MockParser.return_value
            parser.torrent_parser.return_value = SubtitleFile(
                media_path="sub1.ass",
                group=None,
                title="Parsed Sub",
                season=1,
                episode=1,
                version=None,
                language="zh",
                suffix=".ass",
                is_movie=False,
                episode_type=None,
            )
            yield parser

    @pytest.mark.asyncio
    async def test_rename_all_media_zero_with_subtitles(
        self, db_session, mock_downloader, mock_parser
    ):
        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Test/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Subtitles Only",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        service = RenamerService(db_session, rename_method="advance")
        with patch.object(service, "_classify_files", return_value=([], ["sub1.ass"])):
            with patch.object(
                service,
                "_rename_subtitles",
                new_callable=AsyncMock,
                return_value=(RenameOutcome.OK, None),
            ):
                result = await service.rename_all(mock_downloader)

        assert result == []

        await db_session.refresh(torrent)
        assert torrent.renamed_at is None
        assert torrent.renamed_file_count is None

    @pytest.mark.asyncio
    async def test_rename_all_media_zero_no_subtitles(
        self, db_session, mock_downloader
    ):
        mock_downloader.torrents_info.return_value = [
            Mock(
                hash="abc123",
                name="[Group] Empty Torrent",
                save_path="/data/Bangumi/Test/Season 1",
                files=[],
            )
        ]

        series = await _add_series(
            db_session, title="Test Bangumi",
            root_path="/data/Bangumi/Test/Season 1",
        )
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()

        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Empty Torrent",
            url="https://example.com/torrent",
            hash="abc123",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()

        service = RenamerService(db_session, rename_method="advance")
        result = await service.rename_all(mock_downloader)

        assert result == []

        await db_session.refresh(torrent)
        assert torrent.renamed_at is None
        assert torrent.renamed_file_count is None


class TestRenameErrorStatus:
    """A rename that fails for any reason but a name conflict is recorded as
    ``RenameStatus.ERROR`` with the reason, so the WebUI can say why the
    episode is not renamed; the renamer keeps retrying it."""

    class FakeCloud:
        capabilities = DownloaderCapabilities(can_stage=False, retire_actions=frozenset({"delete"}))

        def __init__(self, files: dict[str, int], outcome=RenameOutcome.OK):
            self.files = dict(files)
            self.outcome = outcome

        async def torrents_info(self, _tracked, **_kwargs):
            return [
                TorrentInfo(
                    hash="err01",
                    name="[Group] Test Bangumi - 05",
                    state="completed",
                    progress=1.0,
                    save_path="Bangumi/Test Bangumi/Season 1",
                    size=0,
                    files=[TorrentFile(name=p, size=s, path=p) for p, s in self.files.items()],
                )
            ]

        async def torrents_rename_file(self, _torrent, old_path, new_path):
            if self.outcome == RenameOutcome.OK:
                self.files[new_path] = self.files.pop(old_path)
            return self.outcome

    async def _torrent(self, db_session) -> Torrent:
        series = await _add_series(db_session, title="Test Bangumi")
        bangumi = Bangumi(series_id=series.id, group_name="Group")
        db_session.add(bangumi)
        await db_session.flush()
        torrent = Torrent(
            bangumi_id=bangumi.id,
            name="[Group] Test Bangumi - 05",
            url="https://example.com/err.torrent",
            hash="err01",
            state=TorrentState.COMPLETED,
            downloaded=True,
            renamed_at=None,
        )
        db_session.add(torrent)
        await db_session.flush()
        return torrent

    async def _run(self, db_session, cloud) -> None:
        await RenamerService(db_session, rename_method="advance").rename_all(cloud)

    @pytest.mark.asyncio
    async def test_downloader_failure_is_an_error_with_its_reason(self, db_session):
        torrent = await self._torrent(db_session)
        await self._run(
            db_session,
            self.FakeCloud({"[Group] Test Bangumi - 05.mkv": 1}, RenameOutcome.ERROR),
        )
        await db_session.refresh(torrent)
        assert torrent.rename_status == RenameStatus.ERROR
        assert torrent.rename_error == "downloader"
        assert torrent.renamed_at is None

    @pytest.mark.asyncio
    async def test_no_video_file_is_an_error(self, db_session):
        torrent = await self._torrent(db_session)
        await self._run(db_session, self.FakeCloud({"_____padding_file_0_.txt": 1}))
        await db_session.refresh(torrent)
        assert torrent.rename_status == RenameStatus.ERROR
        assert torrent.rename_error == "no_media"

    @pytest.mark.asyncio
    async def test_unreadable_episode_is_an_error(self, db_session):
        torrent = await self._torrent(db_session)
        service = RenamerService(db_session, rename_method="advance")
        with patch.object(service, "_parse_episode", return_value=None):
            await service.rename_all(self.FakeCloud({"[Group] Test Bangumi - 05.mkv": 1}))
        await db_session.refresh(torrent)
        assert torrent.rename_status == RenameStatus.ERROR
        assert torrent.rename_error == "unparsed"

    @pytest.mark.asyncio
    async def test_subtitle_failure_is_an_error(self, db_session):
        torrent = await self._torrent(db_session)
        service = RenamerService(db_session, rename_method="advance")
        with patch.object(
            service,
            "_rename_subtitles",
            new_callable=AsyncMock,
            return_value=(RenameOutcome.ERROR, None),
        ):
            await service.rename_all(
                self.FakeCloud({"[Group] Test Bangumi - 05.mkv": 1, "[Group] Test Bangumi - 05.ass": 1})
            )
        await db_session.refresh(torrent)
        assert torrent.rename_status == RenameStatus.ERROR
        assert torrent.rename_error == "subtitle"

    @pytest.mark.asyncio
    async def test_an_error_is_retried_and_cleared_once_it_renames(self, db_session):
        torrent = await self._torrent(db_session)
        cloud = self.FakeCloud({"[Group] Test Bangumi - 05.mkv": 1}, RenameOutcome.ERROR)
        await self._run(db_session, cloud)
        cloud.outcome = RenameOutcome.OK
        await self._run(db_session, cloud)
        await db_session.refresh(torrent)
        assert torrent.rename_status == RenameStatus.DONE
        assert torrent.rename_error is None
        assert torrent.renamed_at is not None

    @pytest.mark.asyncio
    async def test_collection_already_named_is_done(self, db_session):
        """A retriggered collection whose files already carry their official
        names has nothing left to rename; it must not stay pending forever."""
        from module.repositories.torrent import TorrentRepository

        torrent = await self._torrent(db_session)
        cloud = self.FakeCloud(
            {
                "[Group] Test Bangumi [05-06]/[Group] Test Bangumi - 05.mkv": 1,
                "[Group] Test Bangumi [05-06]/[Group] Test Bangumi - 06.mkv": 1,
            }
        )
        await self._run(db_session, cloud)
        await db_session.refresh(torrent)
        assert torrent.rename_status == RenameStatus.DONE
        named = dict(cloud.files)

        await TorrentRepository(db_session).clear_rename_status(torrent.bangumi_id)
        await db_session.commit()
        await self._run(db_session, cloud)

        await db_session.refresh(torrent)
        assert cloud.files == named
        assert torrent.rename_status == RenameStatus.DONE
        assert torrent.renamed_file_count == 2
