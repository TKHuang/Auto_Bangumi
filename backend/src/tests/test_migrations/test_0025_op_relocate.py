"""Migration 0025: ``ledger_op.kind`` may be ``relocate`` and an op keeps
its ``relocation``. The table is rebuilt with foreign keys off: up keeps
every row of every table and the op's four triggers, which still freeze a
running op; down refuses while a relocate op exists, and otherwise puts the
CHECK of 0024 back."""

from __future__ import annotations

import hashlib
import importlib.util
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.test_migrations.test_0020_file_ledger import (
    BACKEND_DIR,
    _alembic,
    _alembic_fails,
    _connect,
    _health,
    _raises,
    _seed,
)
from tests.test_migrations.test_0021_member_kept_current import _tables, _version

BEFORE = "0024_member_without_torrent"
HEAD = "0025_op_relocate"
OP_TRIGGERS = {"ledger_op_never_replanned", "ledger_op_frozen_delete", "ledger_op_frozen_replace",
               "ledger_op_frozen_update_replace"}


def _migration():
    path = BACKEND_DIR / "alembic" / "versions" / "0025_op_relocate.py"
    spec = importlib.util.spec_from_file_location("op_relocate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _digest(path: Path) -> dict[str, tuple[int, str]]:
    with closing(sqlite3.connect(path)) as db:
        out = {}
        for table in _tables(path):
            columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[1] != "relocation"]
            rows = db.execute(f'SELECT {", ".join(columns)} FROM "{table}" ORDER BY rowid').fetchall()
            out[table] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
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
        ids["op"] = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                                " VALUES ('legacy', 'switch', 'owner', 'planned')").lastrowid
        file = con.execute("SELECT id FROM cloud_file ORDER BY id").fetchone()[0]
        con.execute("INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement)"
                    " VALUES (?, 1, ?, 'move', 'shelf')", (ids["op"], file))
        con.execute("UPDATE ledger_op SET state = 'running' WHERE id = ?", (ids["op"],))
        con.execute("UPDATE episode_slot SET op_id = ? WHERE id = ?", (ids["op"], ids["slot_one"]))
    return db, ids


def _relocate(con: sqlite3.Connection) -> int:
    return con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state, relocation)"
                       " VALUES ('pikpak:a', 'relocate', 'owner', 'planned', '{}')").lastrowid


@pytest.mark.integration
def test_0025_up_keeps_every_row_link_and_trigger_and_takes_a_relocate(tmp_path):
    db, ids = _seeded(tmp_path)
    before, triggers = _digest(db), _triggers(db)
    with closing(_connect(db)) as con:
        _raises(con, "INSERT INTO ledger_op(account_key, kind, trigger, state)"
                " VALUES ('pikpak:a', 'relocate', 'owner', 'planned')", match="CHECK constraint failed")

    _alembic(tmp_path, "upgrade", HEAD)

    assert _version(db) == HEAD
    assert _digest(db) == before
    assert _triggers(db) == triggers and OP_TRIGGERS <= set(triggers)
    assert _health(db) == ([], [("ok",)])
    with closing(_connect(db)) as con:
        assert con.execute("SELECT op_id FROM episode_slot WHERE id = ?", (ids["slot_one"],)).fetchone() == (
            ids["op"],)
        op = _relocate(con)
        assert con.execute("SELECT kind, relocation FROM ledger_op WHERE id = ?", (op,)).fetchone() == (
            "relocate", "{}")
        _raises(con, "UPDATE ledger_op SET state = 'planned' WHERE id = ?", (ids["op"],),
                "never goes back to planned")
        _raises(con, "DELETE FROM ledger_op WHERE id = ?", (ids["op"],))
        _raises(con, "INSERT INTO ledger_op(account_key, kind, trigger, state)"
                " VALUES ('pikpak:a', 'rename', 'owner', 'planned')", match="CHECK constraint failed")
        con.rollback()


@pytest.mark.integration
def test_0025_down_refuses_while_a_relocate_op_exists(tmp_path):
    db, _ = _seeded(tmp_path)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(_connect(db)) as con, con:
        op = _relocate(con)
        con.execute("UPDATE ledger_op SET state = 'rolled_back' WHERE id = ?", (op,))
    kept = _digest(db)

    assert f"relocate ops [{op}]" in _alembic_fails(tmp_path, "downgrade", BEFORE)
    assert _version(db) == HEAD and _digest(db) == kept


@pytest.mark.integration
def test_0025_down_without_a_relocate_op_puts_the_old_check_back(tmp_path):
    db, _ = _seeded(tmp_path)
    before, triggers = _digest(db), _triggers(db)
    _alembic(tmp_path, "upgrade", HEAD)

    _alembic(tmp_path, "downgrade", BEFORE)

    assert _version(db) == BEFORE and _health(db) == ([], [("ok",)])
    assert _digest(db) == before and _triggers(db) == triggers
    with closing(_connect(db)) as con:
        assert "relocation" not in [r[1] for r in con.execute("PRAGMA table_info(ledger_op)")]
        _raises(con, "INSERT INTO ledger_op(account_key, kind, trigger, state)"
                " VALUES ('pikpak:a', 'relocate', 'owner', 'planned')", match="CHECK constraint failed")

    _alembic(tmp_path, "upgrade", "head")
    assert _version(db) == HEAD and _health(db) == ([], [("ok",)])


@pytest.mark.unit
@pytest.mark.parametrize("sql", [
    "CREATE TABLE ledger_op (\n  kind TEXT NOT NULL CHECK (kind IN ('place','replace','reject','switch',"
    "'purge','restore')),\n  state TEXT NOT NULL CHECK (state IN ('planned','restore_x')))",
    'CREATE TABLE ledger_op (\n\tkind VARCHAR(8) NOT NULL, \n\tCONSTRAINT op_kind CHECK (kind IN (\'place\', '
    "'replace', 'reject', 'switch', 'purge', 'restore')))",
])
def test_0025_adds_relocate_to_the_check_0020_or_create_all_wrote(sql):
    migration = _migration()
    added = migration._with_relocate(sql)
    assert added.count("'relocate'") == 1 and "'restore', 'relocate')" in added
    assert migration._with_relocate(added) == added
    assert migration._without_relocate(added) == sql
