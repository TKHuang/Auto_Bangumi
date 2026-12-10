"""op_relocate

Revision ID: 0025_op_relocate
Revises: 0024_member_without_torrent
Create Date: 2026-12-10

A card edit of a show's title, season, year or offset moves its placed
files by one ledger op, ``relocate`` (Item 37 Wave 2). ``ledger_op.kind``
is limited by a CHECK, so the table is rebuilt the way 0024 rebuilds
``slot_member``: foreign keys off (``cloud_file``, ``ledger_step`` and
``episode_slot`` point at it), then in one transaction the new table from
the old one's own SQL with ``'relocate'`` added to that CHECK (written by
0020 or by ``create_all``), every row copied with its id, the old table
dropped, the new one renamed, its four triggers (``ledger_op_never_replanned``,
``ledger_op_frozen_delete``, ``ledger_op_frozen_replace``,
``ledger_op_frozen_update_replace``) made again from their saved SQL, and a
check that no foreign key broke. ``ledger_op.relocation`` (``Relocation``
JSON, NULL for every other op) is added after it.

The downgrade refuses while any ``relocate`` op exists, finished or not:
the CHECK of 0024 cannot hold its row, and the program of 0024 cannot
finish or undo it. Rolling back is not downgrading a live database: stop
the service and restore the pre-upgrade binary together with its cold
database backup.
"""
import re
from typing import Sequence, Union

from alembic import op

revision: str = "0025_op_relocate"
down_revision: Union[str, Sequence[str], None] = "0024_member_without_torrent"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "ledger_op"
TMP = "_rebuild_ledger_op"

_WITHOUT = re.compile(r"(\bkind\s+IN\s*\([^)]*'restore')(\s*\))", re.I)
_WITH = re.compile(r"(\bkind\s+IN\s*\([^)]*'restore')\s*,\s*'relocate'(\s*\))", re.I)
_NAME = re.compile(r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\"?)(\w+)\1", re.I)


def _scalar(sql: str, *params):
    return op.get_bind().exec_driver_sql(sql, params).scalar()


def _rows(sql: str, *params):
    return op.get_bind().exec_driver_sql(sql, params).fetchall()


def _foreign_keys_off() -> None:
    """``PRAGMA foreign_keys`` is ignored inside a transaction: end the one
    an earlier write of the run opened first (as 0017)."""
    bind = op.get_bind()
    bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
    if _scalar("PRAGMA foreign_keys"):
        bind.exec_driver_sql("COMMIT")
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
    if _scalar("PRAGMA foreign_keys"):
        raise RuntimeError("cannot turn foreign keys off to rebuild ledger_op")


def _begin() -> None:
    bind = op.get_bind()
    if not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")


def _with_relocate(sql: str) -> str:
    if _WITH.search(sql):
        return sql
    return _WITHOUT.sub(lambda m: f"{m.group(1)}, 'relocate'{m.group(2)}", sql, count=1)


def _without_relocate(sql: str) -> str:
    return _WITH.sub(r"\1\2", sql, count=1)


def _columns() -> list[str]:
    return [row[1] for row in _rows(f'PRAGMA table_info("{TABLE}")')]


def _rebuild(transform) -> None:
    if op.get_context().as_sql:
        raise RuntimeError("0025 rebuilds ledger_op from the database's own SQL; run it online")
    sql = _scalar("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", TABLE)
    if sql is None:
        return
    new_sql = transform(sql)
    if new_sql == sql:
        return
    _foreign_keys_off()
    _begin()
    broken_before = set(_rows("PRAGMA foreign_key_check"))
    extras = _rows("SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index', 'trigger') "
                   "AND sql IS NOT NULL", TABLE)
    bind = op.get_bind()
    bind.exec_driver_sql("PRAGMA legacy_alter_table=ON")
    bind.exec_driver_sql(f"DROP TABLE IF EXISTS {TMP}")
    bind.exec_driver_sql(_NAME.sub(f"CREATE TABLE {TMP}", new_sql, count=1))
    columns = ", ".join(f'"{name}"' for name in _columns())
    bind.exec_driver_sql(f'INSERT INTO {TMP} ({columns}) SELECT {columns} FROM "{TABLE}"')
    bind.exec_driver_sql(f'DROP TABLE "{TABLE}"')
    bind.exec_driver_sql(f'ALTER TABLE {TMP} RENAME TO "{TABLE}"')
    bind.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
    for (extra,) in extras:
        bind.exec_driver_sql(extra)
    broken_after = set(_rows("PRAGMA foreign_key_check"))
    if broken_after - broken_before:
        raise RuntimeError(f"rebuilding ledger_op broke foreign keys: {sorted(broken_after - broken_before)[:5]}")


def upgrade() -> None:
    _rebuild(_with_relocate)
    if "relocation" not in _columns():
        op.execute("ALTER TABLE ledger_op ADD COLUMN relocation VARCHAR")


def downgrade() -> None:
    ops = [row[0] for row in _rows("SELECT id FROM ledger_op WHERE kind = 'relocate' ORDER BY id")]
    if ops:
        raise RuntimeError(
            f"0025 downgrade refused: relocate ops {ops} exist, and the program of 0024 can neither hold, "
            "finish nor undo them. Nothing was changed. To roll back, stop the service and restore the "
            "pre-upgrade binary with its cold database backup."
        )
    if "relocation" in _columns():
        op.execute("ALTER TABLE ledger_op DROP COLUMN relocation")
    _rebuild(_without_relocate)
