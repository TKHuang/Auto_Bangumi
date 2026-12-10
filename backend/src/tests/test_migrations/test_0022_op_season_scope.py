"""Migration 0022: ``ledger_op.season_scope``, the Season folder an owner's
``legacy-fill`` approved. Up, down and up again keep every row of every
table; the downgrade forgets only the scopes, and an op that left
``planned`` still keeps its triggers. The downgrade refuses, changing
nothing, while a fill is unfinished: the program of 0021 would run it as a
plain PLACE without the folder it approved."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing

import pytest

from tests.test_migrations.test_0020_file_ledger import (
    _alembic,
    _alembic_fails,
    _health,
    _insert,
    _seed,
)
from tests.test_migrations.test_0021_member_kept_current import _tables, _version

COLUMN = "season_scope"
SCOPE = ('{"account_key": "pikpak:a", "season_path": "/Bangumi/Show/Season 1", "season_folder_id": "D1",'
         ' "slot_id": 1, "official_name": "Show S01E01.mkv"}')


def _columns(path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return [r[1] for r in db.execute("PRAGMA table_info(ledger_op)")]


def _digest(path) -> dict[str, tuple[int, str]]:
    """Every row of every table, without the added column."""
    with closing(sqlite3.connect(path)) as db:
        out = {}
        for table in _tables(path):
            columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[1] != COLUMN]
            rows = db.execute(f'SELECT {", ".join(columns)} FROM "{table}" ORDER BY rowid').fetchall()
            out[table] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
        return out


@pytest.mark.integration
def test_0022_up_down_up_keeps_every_row(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    _seed(db)
    _alembic(tmp_path, "upgrade", "0021_member_kept_current")
    with closing(sqlite3.connect(db)) as con, con:
        op = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                         " VALUES ('pikpak:a', 'place', 'owner', 'committed')").lastrowid
    before = _digest(db)
    assert COLUMN not in _columns(db)

    _alembic(tmp_path, "upgrade", "0022_op_season_scope")
    assert _version(db) == "0022_op_season_scope" and COLUMN in _columns(db)
    assert _digest(db) == before
    assert _health(db) == ([], [("ok",)])
    with closing(sqlite3.connect(db)) as con, con:
        assert con.execute(f"SELECT count(*) FROM ledger_op WHERE {COLUMN} IS NOT NULL").fetchone() == (0,)
        con.execute(f"UPDATE ledger_op SET {COLUMN} = '{{}}' WHERE id = ?", (op,))

    _alembic(tmp_path, "downgrade", "0021_member_kept_current")
    assert _version(db) == "0021_member_kept_current" and COLUMN not in _columns(db)
    assert _digest(db) == before
    assert _health(db) == ([], [("ok",)])
    with closing(sqlite3.connect(db)) as con:
        with pytest.raises(sqlite3.IntegrityError, match="never deleted"):
            with con:
                con.execute("DELETE FROM ledger_op WHERE id = ?", (op,))

    _alembic(tmp_path, "upgrade", "0022_op_season_scope")
    assert COLUMN in _columns(db) and _digest(db) == before
    assert _health(db) == ([], [("ok",)])


def _op(con, *, kind: str, trigger: str, state: str, files: tuple[str, ...], scope=None) -> int:
    """One op with one original step per file kind in ``files``, written
    while ``planned`` (the frozen triggers), then put in ``state``."""
    op = _insert(con, "ledger_op", account_key="pikpak:a", kind=kind, trigger=trigger, state="planned")
    for seq, file_kind in enumerate(files, start=1):
        ref = _insert(con, "cloud_file", account_key="pikpak:a", file_id=f"F{op}-{seq}", origin="attempt",
                      kind=file_kind, placement="inbox")
        _insert(con, "ledger_step", op_id=op, seq=seq, file_ref=ref, action="move", to_placement="prepared")
    con.execute(f"UPDATE ledger_op SET state = ?, {COLUMN} = ? WHERE id = ?", (state, scope, op))
    return op


def _at_0022(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    _seed(db)
    _alembic(tmp_path, "upgrade", "0022_op_season_scope")
    return db


@pytest.mark.integration
@pytest.mark.parametrize("state,scope,files", [
    ("needs_owner", SCOPE, ("video",)),
    ("planned", SCOPE, ("video",)),
    ("running", SCOPE, ("video",)),
    ("needs_owner", None, ("video",)),
    ("planned", None, ("video", "subtitle")),
])
def test_0022_downgrade_refuses_while_a_fill_is_unfinished(tmp_path, state, scope, files):
    db = _at_0022(tmp_path)
    with closing(sqlite3.connect(db)) as con, con:
        op = _op(con, kind="place", trigger="owner", state=state, files=files, scope=scope)
        _op(con, kind="place", trigger="owner", state="committed", files=("video",), scope=SCOPE)
    before = _digest(db)

    stderr = _alembic_fails(tmp_path, "downgrade", "0021_member_kept_current")

    assert "0022 downgrade refused" in stderr and f"[{op}]" in stderr
    assert _version(db) == "0022_op_season_scope" and COLUMN in _columns(db)
    assert _digest(db) == before
    with closing(sqlite3.connect(db)) as con:
        assert con.execute(f"SELECT {COLUMN} FROM ledger_op WHERE id = ?", (op,)).fetchone() == (scope,)
    assert _health(db) == ([], [("ok",)])


@pytest.mark.integration
def test_0022_downgrade_goes_on_with_no_unfinished_fill(tmp_path):
    """Ordinary PLACEs left unfinished (a tidy's, the owner's subtitles) and
    fills already finished do not hold the downgrade."""
    db = _at_0022(tmp_path)
    with closing(sqlite3.connect(db)) as con, con:
        _op(con, kind="place", trigger="auto", state="needs_owner", files=("video", "subtitle"))
        _op(con, kind="place", trigger="owner", state="needs_owner", files=("subtitle",))
        _op(con, kind="replace", trigger="owner", state="needs_owner", files=("video",))
        _op(con, kind="place", trigger="owner", state="committed", files=("video",), scope=SCOPE)
        _op(con, kind="place", trigger="owner", state="rolled_back", files=("video",))
    before = _digest(db)

    _alembic(tmp_path, "downgrade", "0021_member_kept_current")

    assert _version(db) == "0021_member_kept_current" and COLUMN not in _columns(db)
    assert _digest(db) == before
    assert _health(db) == ([], [("ok",)])
