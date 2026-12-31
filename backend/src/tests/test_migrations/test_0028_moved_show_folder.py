"""Migration 0028: a download of a show that was moved names the folder the
show has now, and no other row changes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from tests.test_migrations.test_0020_file_ledger import (
    _alembic,
    _connect,
    _health,
    _insert,
)
from tests.test_migrations.test_0021_member_kept_current import _version

BEFORE = "0027_owed_outside"
HEAD = "0028_moved_show_folder"


@pytest.mark.integration
def test_0028_names_the_folder_a_moved_show_has_now(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", BEFORE)

    with closing(_connect(db)) as con, con:
        def show(title: str, season: int, pinned: str | None = None) -> tuple[int, int]:
            series = _insert(con, "series", canonical_title=title, normalized_title=title.lower(), season=season,
                             root_path=f"Bangumi/{title}")
            return series, _insert(con, "bangumi", series_id=series, path_override=pinned)

        def moved(series: int, src: str, state: str = "committed") -> None:
            con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state, relocation)"
                        " VALUES ('pikpak:a', 'relocate', 'owner', ?, ?)",
                        (state, json.dumps({"series_id": series, "src": {"season_path": src}})))

        def download(name: str, card: int, path: str | None) -> None:
            _insert(con, "torrent", name=name, bangumi_id=card, pikpak_cloud_path=path)

        twice, card = show("Twice", 3)
        moved(twice, "/Bangumi/Old Name/Season 1")
        moved(twice, "/Bangumi/Twice/Season 2")
        download("from the first folder", card, "Bangumi/Old Name/Season 1")
        download("from the second folder", card, "Bangumi/Twice/Season 2")
        download("sent since", card, "Bangumi/Twice/Season 3")
        download("elsewhere", card, "Bangumi/Mine")
        download("never sent", card, None)
        stays, card = show("Stays", 1)
        moved(stays, "/Bangumi/Stays/Season 1", "rolled_back")
        moved(stays, "/Bangumi/Stays/Season 1", "planned")
        download("not moved", card, "Bangumi/Stays/Season 1")
        pinned, card = show("Pinned", 2, "Bangumi/Pinned/Season 1")
        moved(pinned, "/Bangumi/Pinned/Season 1")
        download("pinned since", card, "Bangumi/Pinned/Season 1")
        _, card = show("Other", 1)
        download("another show", card, "Bangumi/Twice/Season 2")

    def named() -> dict[str, str | None]:
        with closing(sqlite3.connect(db)) as con:
            return dict(con.execute("SELECT name, pikpak_cloud_path FROM torrent"))

    before = named()
    _alembic(tmp_path, "upgrade", HEAD)

    after = before | {"from the first folder": "Bangumi/Twice/Season 3",
                      "from the second folder": "Bangumi/Twice/Season 3"}
    assert named() == after
    assert _version(db) == HEAD and _health(db) == ([], [("ok",)])

    _alembic(tmp_path, "downgrade", BEFORE)
    assert _version(db) == BEFORE and named() == after
