"""Migration 0022: ``ledger_op.season_scope``, the Season folder an owner's
``legacy-fill`` approved. Up, down and up again keep every row of every
table; the downgrade forgets only the scopes, and an op that left
``planned`` still keeps its triggers."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing

import pytest

from tests.test_migrations.test_0020_file_ledger import _alembic, _health, _seed
from tests.test_migrations.test_0021_member_kept_current import _tables, _version

COLUMN = "season_scope"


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
                         " VALUES ('pikpak:a', 'place', 'owner', 'needs_owner')").lastrowid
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

    _alembic(tmp_path, "upgrade", "head")
    assert COLUMN in _columns(db) and _digest(db) == before
    assert _health(db) == ([], [("ok",)])
