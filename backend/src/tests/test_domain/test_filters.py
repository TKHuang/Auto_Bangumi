"""Tests for the exclusion filter rules and the Mikan season RSS check."""

from module.conf.const import is_mikan_season_rss
from module.domain.filters import (
    compile_global_filter,
    excludes_by_filter,
    matching_global_filters,
)


class TestExcludesByFilter:
    def test_empty_filter_excludes_nothing(self):
        assert excludes_by_filter("Anime - 01 [720p]", "") is False

    def test_match_excludes(self):
        assert excludes_by_filter("Anime - 01 [720p]", "720") is True

    def test_no_match_keeps(self):
        assert excludes_by_filter("Anime - 01 [1080p]", "720") is False

    def test_comma_separated_rules_are_alternatives(self):
        assert excludes_by_filter("Anime - 01-12 [1080p]", r"720,\d+-\d") is True
        assert excludes_by_filter("Anime - 01 [720p]", r"720,\d+-\d") is True
        assert excludes_by_filter("Anime - 01 [1080p]", r"720,\d+-\d") is False

    def test_case_insensitive(self):
        assert excludes_by_filter("ANIME_720P.mkv", "720p") is True


class TestCompileGlobalFilter:
    def test_empty_rules_returns_none(self):
        assert compile_global_filter([]) is None

    def test_single_literal_rule(self):
        pattern = compile_global_filter(["720"])
        assert pattern is not None
        assert pattern.search("Some Anime [720p]")
        assert not pattern.search("Some Anime [1080p]")

    def test_multiple_rules_joined(self):
        pattern = compile_global_filter(["720", r"\d+-\d"])
        assert pattern is not None
        assert pattern.search("Some Anime [720p]")
        assert pattern.search("Some Anime [01-12]")
        assert not pattern.search("Some Anime - 01 [1080p]")

    def test_case_insensitive(self):
        pattern = compile_global_filter(["720p"])
        assert pattern is not None
        assert pattern.search("ANIME_720P.mkv")


class TestMatchingGlobalFilters:
    def test_returns_matching_rules_in_configured_order(self):
        rules = ["720", r"\d+-\d", "合集"]
        assert matching_global_filters("Anime [01-12 合集][720p]", rules) == (
            "720",
            r"\d+-\d",
            "合集",
        )

    def test_no_match_returns_empty(self):
        assert matching_global_filters("Anime - 01 [1080p]", ["720", "合集"]) == ()

    def test_case_insensitive(self):
        assert matching_global_filters("ANIME_720P.mkv", ["720p"]) == ("720p",)


class TestIsMikanSeasonRss:
    SEASON = "https://mikanani.me/RSS/Bangumi?bangumiId=3141&subgroupid=370"

    def test_empty_link_is_false(self):
        assert is_mikan_season_rss("") is False

    def test_season_link_is_true(self):
        assert is_mikan_season_rss(self.SEASON) is True

    def test_bangumi_link_without_subgroup_is_false(self):
        assert is_mikan_season_rss("https://mikanani.me/RSS/Bangumi?bangumiId=3141") is False

    def test_only_first_link_counts(self):
        other = "https://example.com/rss"
        assert is_mikan_season_rss(f"{self.SEASON},{other}") is True
        assert is_mikan_season_rss(f"{other},{self.SEASON}") is False
