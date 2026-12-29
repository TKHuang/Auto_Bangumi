"""With the file ledger (PikPak) a card edit never splits a show's files:
a change of title, season, year or offset moves them by one RELOCATE op
(``tests/test_ledger/test_relocate.py``), refuses with nothing changed when
the ledger holds no file of a download (422 ``unaccounted_downloads``), and
without files in the library changes only the database, the episode slots'
keys and names included. qBittorrent keeps moving and renaming
(test_bangumi_crud)."""

import pytest
from sqlalchemy import text

from module.conf import settings
from module.database.engine import sync_engine
from tests.test_e2e.conftest import add_non_aggregate_rss, get_all_bangumi
from tests.test_e2e.test_bangumi_crud import _bangumi_to_update_payload

RELOCATING = [
    ("season", 2),
    ("offset", -12),
    ("official_title", "Another Title"),
    ("year", "2027"),
]


def _rows(bangumi_id: int) -> dict:
    with sync_engine.connect() as conn:
        row = conn.execute(text(
            "SELECT b.offset, b.path_override, b.version, s.canonical_title, s.season,"
            " s.year, s.root_path, s.version AS series_version, s.id AS series_id"
            " FROM bangumi b JOIN series s ON s.id = b.series_id WHERE b.id = :id"
        ), {"id": bangumi_id}).mappings().one()
    return dict(row)


def _sql(statement: str, **params) -> None:
    with sync_engine.begin() as conn:
        conn.execute(text(statement), params)


@pytest.fixture
def card(authed_client, monkeypatch):
    """A subscribed card, then the file ledger switched on."""
    client, mock_dl, _token = authed_client
    add_non_aggregate_rss(client)
    bangumi = get_all_bangumi(client).json()[0]
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    mock_dl.reset_mock()
    return client, mock_dl, bangumi


def _patch(client, bangumi: dict, **changes):
    payload = _bangumi_to_update_payload(bangumi) | changes
    return client.patch(f"/api/v1/bangumi/update/{bangumi['id']}", json=payload)


@pytest.mark.e2e
@pytest.mark.parametrize(("field", "value"), RELOCATING)
def test_downloads_the_ledger_holds_no_file_of_refuse_a_relocating_edit(card, field, value):
    client, mock_dl, bangumi = card
    _sql("UPDATE torrent SET downloaded = 1 WHERE bangumi_id = :id", id=bangumi["id"])
    before = _rows(bangumi["id"])

    resp = _patch(client, bangumi, **{field: value})

    assert resp.status_code == 422, resp.text
    assert resp.json()["error_type"] == "unaccounted_downloads"
    assert _rows(bangumi["id"]) == before
    assert before["path_override"] is None
    assert mock_dl.mock_calls == []


@pytest.mark.e2e
def test_an_episode_slot_with_no_file_takes_its_new_key_and_name_in_the_database(card):
    client, mock_dl, bangumi = card
    _sql("DELETE FROM torrent")
    series_id = _rows(bangumi["id"])["series_id"]
    _sql(
        "INSERT INTO episode_slot (series_id, season, episode_key, official_name, version,"
        " created_at, updated_at) VALUES (:s, 1, 'E01', 'Show S01E01', 1,"
        " CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        s=series_id,
    )

    resp = _patch(client, bangumi, season=2)

    assert resp.status_code == 200, resp.text
    assert _rows(bangumi["id"])["season"] == 2
    with sync_engine.connect() as conn:
        slot = conn.execute(text("SELECT season, episode_key, official_name FROM episode_slot")).one()
    assert tuple(slot) == (2, "E01", f"{bangumi['official_title']} S02E01")
    assert mock_dl.mock_calls == []


@pytest.mark.e2e
@pytest.mark.parametrize(("field", "value"), RELOCATING)
def test_a_show_without_downloads_saves_only_the_database(card, field, value):
    client, mock_dl, bangumi = card
    _sql("DELETE FROM torrent")

    resp = _patch(client, bangumi, **{field: value})

    assert resp.status_code == 200, resp.text
    after = _rows(bangumi["id"])
    stored = {
        "season": after["season"], "offset": after["offset"],
        "official_title": after["canonical_title"],
        "year": str(after["year"]) if after["year"] else None,
    }
    assert stored[field] == value
    assert after["path_override"] is None
    assert mock_dl.mock_calls == []
    saved = resp.json()["data"]
    title = saved["official_title"]
    folder = f"{title} ({saved['year']})" if saved["year"] else title
    assert saved["save_path"] == f"{settings.downloader.path}/{folder}/Season {saved['season']}"


@pytest.mark.e2e
@pytest.mark.parametrize(
    ("field", "value"),
    [("filter", "720p"), ("group_name", "Other Group"), ("eps_collect", True)],
)
def test_a_show_with_downloads_still_saves_other_edits(card, field, value):
    client, mock_dl, bangumi = card
    _sql("UPDATE torrent SET downloaded = 1 WHERE bangumi_id = :id", id=bangumi["id"])

    resp = _patch(client, bangumi, **{field: value})

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][field] == value
    assert mock_dl.mock_calls == []


def _other_series(root_path: str, season: int) -> None:
    _sql(
        "INSERT INTO series (canonical_title, normalized_title, season, root_path,"
        " default_offset, pending_review, created_at, updated_at, version)"
        " VALUES ('Other/Show', 'other show', :season, :root, 0, 0,"
        " CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)",
        season=season, root=root_path,
    )


def _other_root(bangumi: dict) -> str:
    folder = f"Other／Show ({bangumi['year']})" if bangumi["year"] else "Other／Show"
    return f"{settings.downloader.path}/{folder}"


@pytest.mark.e2e
def test_a_show_without_downloads_refuses_another_series_season_folder(card):
    client, mock_dl, bangumi = card
    _sql("DELETE FROM torrent")
    _other_series(_other_root(bangumi), bangumi["season"])
    before = _rows(bangumi["id"])

    resp = _patch(client, bangumi, official_title="Other/Show")

    assert resp.status_code == 409, resp.text
    assert resp.json()["error_type"] == "folder_taken"
    assert _rows(bangumi["id"]) == before
    assert mock_dl.mock_calls == []


@pytest.mark.e2e
def test_a_show_without_downloads_may_share_a_root_in_another_season(card):
    client, mock_dl, bangumi = card
    _sql("DELETE FROM torrent")
    _other_series(_other_root(bangumi), bangumi["season"] + 1)

    resp = _patch(client, bangumi, official_title="Other/Show")

    assert resp.status_code == 200, resp.text
    assert _rows(bangumi["id"])["root_path"] == _other_root(bangumi)
    assert mock_dl.mock_calls == []


@pytest.mark.e2e
def test_a_re_rename_is_refused_and_leaves_every_placed_episode_done(card):
    client, mock_dl, bangumi = card
    _sql(
        "UPDATE torrent SET downloaded = 1, rename_status = 'done',"
        " renamed_at = CURRENT_TIMESTAMP, renamed_file_count = 1 WHERE bangumi_id = :id",
        id=bangumi["id"],
    )

    def renamed():
        with sync_engine.connect() as conn:
            return conn.execute(text(
                "SELECT id, rename_status, renamed_at, renamed_file_count FROM torrent ORDER BY id"
            )).all()

    before = renamed()
    assert before

    resp = client.post(f"/api/v1/bangumi/{bangumi['id']}/retrigger-rename")

    assert resp.status_code == 409, resp.text
    assert resp.json()["error_type"] == "ledger_owns_names"
    assert renamed() == before
    assert mock_dl.mock_calls == []
