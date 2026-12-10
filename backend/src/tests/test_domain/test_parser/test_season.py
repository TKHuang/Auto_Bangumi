"""The season a Mikan show title names."""

import pytest

from module.domain.parser.season import season_from_title


@pytest.mark.unit
@pytest.mark.parametrize(
    ("title", "season"),
    [
        ("【我推的孩子】 第二季", 2),
        ("Re：从零开始的异世界生活 第二季", 2),
        ("碧蓝之海 第三季", 3),
        ("幼女战记 第二季", 2),
        ("夜樱家的大作战 第二季 第2部分", 2),
        ("Re：从零开始的异世界生活 第二季 后半部分", 2),
        ("乱马1/2 第三季", 3),
        ("石纪元 科学与未来 第3部分", None),
        ("Psycho-Pass 3", None),
        ("葬送的芙莉莲", None),
        ("", None),
        (None, None),
    ],
)
def test_only_an_explicit_season_marker_names_a_season(title, season):
    assert season_from_title(title) == season
