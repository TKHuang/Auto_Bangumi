"""Migration 0027: what a decision still owes outside is kept. Up changes no
row but the folder pins an edit left, and freezes a step's scope with its
plan; down refuses while anything is owed, and otherwise puts 0026 back."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.test_migrations.test_0020_file_ledger import (
    _alembic,
    _alembic_fails,
    _connect,
    _health,
    _insert,
    _raises,
    _seed,
)
from tests.test_migrations.test_0021_member_kept_current import _tables, _version

BEFORE = "0026_jellyfin_titles"
HEAD = "0027_owed_outside"
ADDED = {"unwanted", "scope", "picked"}


def _rows(path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(path)) as db:
        out = {}
        for table in _tables(path):
            columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[1] not in ADDED]
            rows = db.execute(f'SELECT {", ".join(columns)} FROM "{table}" ORDER BY rowid').fetchall()
            out[table] = hashlib.sha256(repr(rows).encode()).hexdigest()
        return out


def _triggers(path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(path)) as db:
        return dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"))


def _seeded(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    ids = _seed(db)
    _alembic(tmp_path, "upgrade", BEFORE)
    with closing(_connect(db)) as con, con:
        ids["attempt"] = con.execute(
            "INSERT INTO download_attempt(torrent_id, info_hash, account_key, state)"
            " VALUES (?, ?, 'pikpak:a', 'downloading')", (ids["pending"], "b" * 40)).lastrowid
        ids["op"] = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                                " VALUES ('pikpak:a', 'purge', 'owner', 'planned')").lastrowid
        file = con.execute("SELECT id FROM cloud_file ORDER BY id").fetchone()[0]
        ids["step"] = con.execute("INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement)"
                                  " VALUES (?, 1, ?, 'trash', 'trash')", (ids["op"], file)).lastrowid
    return db, ids


@pytest.mark.integration
def test_0027_up_changes_no_row_and_down_puts_0026_back(tmp_path):
    db, _ = _seeded(tmp_path)
    before, triggers = _rows(db), _triggers(db)

    _alembic(tmp_path, "upgrade", HEAD)

    after = _rows(db)
    assert _version(db) == HEAD and _health(db) == ([], [("ok",)])
    assert {t: after[t] for t in before if t != "alembic_version"} == {
        t: h for t, h in before.items() if t != "alembic_version"}
    assert set(_triggers(db)) == set(triggers)
    with closing(_connect(db)) as con:
        assert con.execute("SELECT DISTINCT unwanted FROM download_attempt").fetchall() == [(0,)]

    _alembic(tmp_path, "downgrade", BEFORE)

    assert _version(db) == BEFORE and _rows(db) == before and _triggers(db) == triggers


@pytest.mark.integration
@pytest.mark.parametrize("root, season, pins, root_after, pins_after", [
    pytest.param("/lib/Old", 1, ["/lib/New/Season 1"], "/lib/New", [None], id="one pinned card"),
    pytest.param("/lib/Old", 2, ["/lib/New/Season 2", "/lib/New/Season 2/"], "/lib/New", [None, None],
                 id="two cards pinned to one folder"),
    pytest.param("/lib/Old", 1, ["/lib/New/Season 1", None], "/lib/Old", ["/lib/New/Season 1", None],
                 id="the other card is still in the old folder"),
    pytest.param("/lib/Old", 1, ["/lib/New/Season 1", "/lib/Else/Season 1"], "/lib/Old",
                 ["/lib/New/Season 1", "/lib/Else/Season 1"], id="two folders"),
    pytest.param("/lib/Old", 2, ["/lib/New/Season 1"], "/lib/Old", ["/lib/New/Season 1"], id="another season"),
    pytest.param("/lib/Old", 1, ["/my/own folder"], "/lib/Old", ["/my/own folder"], id="a folder of the owner's"),
    pytest.param("/lib/Old", 1, [None], "/lib/Old", [None], id="no pin"),
])
def test_0027_turns_the_pins_an_edit_left_into_the_shows_folder(
        tmp_path, root, season, pins, root_after, pins_after):
    db, _ = _seeded(tmp_path)
    with closing(_connect(db)) as con, con:
        show = _insert(con, "series", canonical_title="Pinned", normalized_title="pinned", season=season,
                       root_path=root)
        for pin in pins:
            _insert(con, "bangumi", series_id=show, path_override=pin)

    _alembic(tmp_path, "upgrade", HEAD)

    with closing(_connect(db)) as con:
        assert con.execute("SELECT root_path FROM series WHERE id = ?", (show,)).fetchone() == (root_after,)
        assert [row[0] for row in con.execute(
            "SELECT path_override FROM bangumi WHERE series_id = ? ORDER BY id", (show,))] == pins_after


@pytest.mark.integration
def test_0027_freezes_the_scope_of_a_step_with_its_plan(tmp_path):
    db, ids = _seeded(tmp_path)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(_connect(db)) as con:
        con.execute("UPDATE ledger_step SET scope = '{}' WHERE id = ?", (ids["step"],))
        con.execute("UPDATE ledger_op SET state = 'running' WHERE id = ?", (ids["op"],))
        _raises(con, "UPDATE ledger_step SET scope = NULL WHERE id = ?", (ids["step"],), "keeps its plan")
        con.execute("UPDATE ledger_step SET state = 'sent' WHERE id = ?", (ids["step"],))


@pytest.mark.integration
@pytest.mark.parametrize("owed, sql", [
    ("live unwanted downloads", "UPDATE download_attempt SET unwanted = 1, torrent_id = NULL"),
    ("unfinished ops with a frozen scope", "UPDATE ledger_step SET scope = '{}'"),
    ("qBittorrent removals", "INSERT INTO downloader_removal(info_hash, name, folders)"
                             " VALUES ('" + "a" * 40 + "', 'Show - 01', '[\"/lib/Show/Season 1\"]')"),
    ("qBittorrent removals", "INSERT INTO downloader_removal(info_hash, name, folders, files, left_at)"
                             " VALUES ('" + "a" * 40 + "', 'Show - 01', '[]', '[\"/lib/x.mkv\"]', '2026-12-30')"),
    ("Mikan commands", "INSERT INTO mikan_command(login_id, mikan_bangumi_id, wanted, local)"
                       " VALUES ('login', 3519, 'unsubscribed', '{}')"),
])
def test_0027_down_refuses_while_something_is_owed(tmp_path, owed, sql):
    db, _ = _seeded(tmp_path)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(_connect(db)) as con, con:
        con.execute(sql)
    kept = _rows(db)

    assert owed in _alembic_fails(tmp_path, "downgrade", BEFORE)

    assert _version(db) == HEAD and _rows(db) == kept


@pytest.mark.integration
def test_0027_down_does_not_wait_for_a_mikan_request_of_a_choice_that_is_over(tmp_path):
    db, _ = _seeded(tmp_path)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(_connect(db)) as con, con:
        con.execute("INSERT INTO mikan_command(login_id, mikan_bangumi_id, wanted, local, state, sent_at)"
                    " VALUES ('login', 3519, 'unsubscribed', '{}', 'over', '2026-12-30 12:00:00')")

    _alembic(tmp_path, "downgrade", BEFORE)

    assert _version(db) == BEFORE
