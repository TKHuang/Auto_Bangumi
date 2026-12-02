"""ids_never_reused

Revision ID: 0017_ids_never_reused
Revises: 0016_add_torrent_indexes
Create Date: 2026-12-02

SQLite gives a new row the id of the last deleted one (``max(id) + 1``), so
a request that named card 1 could act on another card that took id 1
meanwhile (Wave 3B re-check G1, G4, G5). ``AUTOINCREMENT`` keeps the
highest id ever used in ``sqlite_sequence`` and never hands it out again.

SQLite cannot add it to a table, so each table is rebuilt the documented
way (https://sqlite.org/lang_altertable.html#otheralter): foreign keys off,
create the new table from the old one's own SQL with the id column made
``INTEGER PRIMARY KEY AUTOINCREMENT``, copy every row with its id, drop the
old table, rename the new one, recreate its indexes and triggers from their
saved SQL, and check that no foreign key broke. Every row, id, column,
partial index and reference stays as it was. The sequence starts at the
highest id the table holds; an id deleted just before the upgrade and
higher than every id left may be used once more (the card keys a shared-
feed confirmation compares carry the creation time for that).
"""
import re
from typing import Sequence, Union

from alembic import op

revision: str = "0017_ids_never_reused"
down_revision: Union[str, Sequence[str], None] = "0016_add_torrent_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("rssitem", "series", "bangumi", "torrent", "bangumi_merge_history")

_TABLE_PK = re.compile(r",\s*(?:CONSTRAINT\s+\"?\w+\"?\s+)?PRIMARY\s+KEY\s*\(\s*\"?id\"?\s*\)", re.I)
_ID_COLUMN = re.compile(r"([(,]\s*\"?id\"?\s+INTEGER)(\s+NOT\s+NULL)?(\s+PRIMARY\s+KEY)?", re.I)
_AUTO = re.compile(r"\s+AUTOINCREMENT\b", re.I)
_NAME = re.compile(r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\"?)(\w+)\1", re.I)


def _scalar(sql: str, *params):
    return op.get_bind().exec_driver_sql(sql, params).scalar()


def _rows(sql: str, *params):
    return op.get_bind().exec_driver_sql(sql, params).fetchall()


def _foreign_keys_off() -> None:
    """``PRAGMA foreign_keys`` is ignored inside a transaction, and an
    earlier migration of the same run may have opened one with a write.
    End it first; Alembic's own commit at the end is then a no-op. env.py
    turns foreign keys back on after the run."""
    bind = op.get_bind()
    bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
    if _scalar("PRAGMA foreign_keys"):
        bind.exec_driver_sql("COMMIT")
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
    if _scalar("PRAGMA foreign_keys"):
        raise RuntimeError("cannot turn foreign keys off to rebuild the tables")


def _with_autoincrement(sql: str) -> str:
    if _AUTO.search(sql):
        return sql
    head, _, body = sql.partition("(")
    body = "(" + body
    if _TABLE_PK.search(body):
        body = _TABLE_PK.sub("", body, count=1)
    match = _ID_COLUMN.search(body)
    if match is None:
        raise RuntimeError(f"no integer id column in: {sql[:120]}")
    body = _ID_COLUMN.sub(lambda m: f"{m.group(1)} NOT NULL PRIMARY KEY AUTOINCREMENT", body, count=1)
    return head + body


def _without_autoincrement(sql: str) -> str:
    return _AUTO.sub("", sql, count=1)


def _rebuild(table: str, transform) -> None:
    sql = _scalar("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", table)
    if sql is None:
        return
    new_sql = transform(sql)
    if new_sql == sql:
        return
    extras = _rows(
        "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index', 'trigger') "
        "AND sql IS NOT NULL",
        table,
    )
    tmp = f"_ids_{table}"
    bind = op.get_bind()
    bind.exec_driver_sql(f"DROP TABLE IF EXISTS {tmp}")
    bind.exec_driver_sql(_NAME.sub(f"CREATE TABLE {tmp}", new_sql, count=1))
    columns = ", ".join(f'"{row[1]}"' for row in _rows(f'PRAGMA table_info("{table}")'))
    bind.exec_driver_sql(f'INSERT INTO {tmp} ({columns}) SELECT {columns} FROM "{table}"')
    bind.exec_driver_sql(f'DROP TABLE "{table}"')
    bind.exec_driver_sql(f'ALTER TABLE {tmp} RENAME TO "{table}"')
    for (extra,) in extras:
        bind.exec_driver_sql(extra)
    if _AUTO.search(new_sql):
        top = _scalar(f'SELECT max(id) FROM "{table}"') or 0
        bind.exec_driver_sql("DELETE FROM sqlite_sequence WHERE name IN (?, ?)", (tmp, table))
        bind.exec_driver_sql("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, top))
    elif _scalar("SELECT count(*) FROM sqlite_master WHERE name='sqlite_sequence'"):
        bind.exec_driver_sql("DELETE FROM sqlite_sequence WHERE name IN (?, ?)", (tmp, table))


def _run(transform) -> None:
    _foreign_keys_off()
    broken_before = set(_rows("PRAGMA foreign_key_check"))
    for table in TABLES:
        _rebuild(table, transform)
    broken_after = set(_rows("PRAGMA foreign_key_check"))
    if broken_after - broken_before:
        raise RuntimeError(f"rebuilding the tables broke foreign keys: {sorted(broken_after - broken_before)[:5]}")


def upgrade() -> None:
    _run(_with_autoincrement)


def downgrade() -> None:
    _run(_without_autoincrement)
