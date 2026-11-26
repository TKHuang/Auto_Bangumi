"""A title never keeps outer spaces: PikPak strips them from a folder name
and refuses a file name that starts with one."""

from module.models.bangumi import BangumiCandidate, BangumiUpdate


def test_a_subscribed_title_drops_outer_spaces():
    assert BangumiCandidate(official_title="  Show  ").official_title == "Show"


def test_an_edited_title_drops_outer_spaces():
    assert BangumiUpdate(official_title=" Show ").official_title == "Show"
