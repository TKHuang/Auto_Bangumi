"""The name each rename method gives a file (``rename_path``)."""

import pytest

from module.domain.episode_naming import rename_path
from module.domain.value_objects import EpisodeFile, EpisodeType, SubtitleFile


class TestRenamePath:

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
    def test_rename_path(self, media_file, official_title, method, expected):
        result = rename_path(media_file, official_title, method)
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
            rename_path(EpisodeFile(
                media_path=f"[Group] Title - {episode:02d}{mark}.mp4",
                title="Title",
                season=1,
                episode=episode,
                version=version,
                episode_type=episode_type,
                suffix=".mp4",
            ), "Title", method)
            for mark, version in (("", None), ("v2", 2), ("v3", 3))
        }
        assert names == {f"Title {expected_tail}.mp4"}

    def test_a_new_version_subtitle_gets_the_same_official_name(self):
        names = {
            rename_path(SubtitleFile(
                media_path=f"[Group] Title - 06{mark}.ass",
                title="Title",
                season=1,
                episode=6,
                version=version,
                language="zh",
                suffix=".ass",
            ), "Title", "subtitle_advance")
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
        result = rename_path(media, " Official Title ", method)
        assert not result.startswith(" ")
        assert "  " not in result
