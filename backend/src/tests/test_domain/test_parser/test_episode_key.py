"""episode_key_for_name: a version mark after the episode names the same episode."""

import pytest

from module.domain.parser.episode import episode_key_for_name


@pytest.mark.parametrize(
    "name, key",
    [
        pytest.param("女友的朋友 S01E06.mp4", (1, 6), id="official"),
        pytest.param("女友的朋友 S01E06v2.mp4", (1, 6), id="legacy_version_suffix"),
        pytest.param("女友的朋友 S01E06v2.chs.ass", (1, 6), id="legacy_version_subtitle"),
        pytest.param("Title S02E12V3.mkv", (2, 12), id="upper_version"),
        pytest.param("Title S01E06.5v2.mkv", (1, 6.5), id="decimal_with_version"),
        pytest.param("Season 1/女友的朋友 S01E06v2.mp4", (1, 6), id="with_folder"),
    ],
)
def test_episode_key(name, key):
    assert episode_key_for_name(name) == key


def test_legacy_and_official_names_share_one_key():
    assert episode_key_for_name("Title S01E06v2.mp4") == episode_key_for_name("Title S01E06.mp4")
