"""Migration 0021: ``slot_member.kept_current_at``, the owner's "keep current"
over a release waiting in the inbox. Up, down and up again keep every row of
every table, and the downgrade forgets only those answers."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.test_migrations.test_0020_file_ledger import _alembic, _health, _seed

COLUMN = "kept_current_at"


def _tables(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return [name for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            " AND name != 'alembic_version' ORDER BY name")]


def _digest(path: Path) -> dict[str, tuple[int, str]]:
    """Every row of every table, without the added column."""
    with closing(sqlite3.connect(path)) as db:
        out = {}
        for table in _tables(path):
            columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[1] != COLUMN]
            rows = db.execute(f'SELECT {", ".join(columns)} FROM "{table}" ORDER BY rowid').fetchall()
            out[table] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
        return out


def _columns(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return [r[1] for r in db.execute("PRAGMA table_info(slot_member)")]


def _version(path: Path) -> str:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT version_num FROM alembic_version").fetchone()[0]


@pytest.mark.integration
def test_0021_up_down_up_keeps_every_row(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    ids = _seed(db)
    _alembic(tmp_path, "upgrade", "0020_file_ledger")
    before = _digest(db)
    assert COLUMN not in _columns(db)

    _alembic(tmp_path, "upgrade", "0021_member_kept_current")
    assert _version(db) == "0021_member_kept_current" and COLUMN in _columns(db)
    assert _digest(db) == before
    assert _health(db) == ([], [("ok",)])
    with closing(sqlite3.connect(db)) as con, con:
        assert con.execute(f"SELECT count(*) FROM slot_member WHERE {COLUMN} IS NOT NULL").fetchone() == (0,)
        con.execute(f"UPDATE slot_member SET {COLUMN} = '2026-12-05 00:00:00' WHERE id = ?", (ids["held"],))

    _alembic(tmp_path, "downgrade", "0020_file_ledger")
    assert _version(db) == "0020_file_ledger" and COLUMN not in _columns(db)
    assert _digest(db) == before
    assert _health(db) == ([], [("ok",)])

    _alembic(tmp_path, "upgrade", "head")
    at_head = _digest(db)  # a later revision may add tables
    assert COLUMN in _columns(db) and {table: at_head[table] for table in before} == before
    assert _health(db) == ([], [("ok",)])
    with closing(sqlite3.connect(db)) as con:
        assert con.execute(f"SELECT count(*) FROM slot_member WHERE {COLUMN} IS NOT NULL").fetchone() == (0,)
        assert con.execute("SELECT disposition FROM slot_member WHERE id = ?", (ids["held"],)).fetchone() == (
            "awaiting_owner",)
