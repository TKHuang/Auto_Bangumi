"""Tests for the read properties of the ORM Bangumi."""

from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series


def _series(**kw):
    base = dict(
        canonical_title="Frieren",
        season=2,
        year=2023,
        poster_url="posters/f.jpg",
        root_path="/data/Bangumi/Frieren (2023)",
    )
    base.update(kw)
    return Series(**base)


def test_fields_read_through_series():
    b = Bangumi(series=_series())
    assert b.title == "Frieren"
    assert b.season == 2
    assert b.year == 2023
    assert b.poster == "posters/f.jpg"
    assert b.save_path == "/data/Bangumi/Frieren (2023)/Season 2"


def test_path_override_wins():
    b = Bangumi(series=_series(), path_override="/custom/path")
    assert b.save_path == "/custom/path"


def test_empty_title_and_missing_fields():
    b = Bangumi(series=_series(canonical_title="", season=None, year=None, poster_url=None))
    assert b.title == ""
    assert b.season == 1
    assert b.year is None
    assert b.poster is None
    assert b.save_path == "/data/Bangumi/Frieren (2023)/Season 1"
