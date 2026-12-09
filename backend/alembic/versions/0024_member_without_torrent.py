"""member_without_torrent

Revision ID: 0024_member_without_torrent
Revises: 0023_member_release
Create Date: 2026-12-09

``slot_member.torrent_id`` may be NULL: the member of a file that already
held an episode's official name, which the owner kept over a new download
(Needs you: keep the existing file) and the ledger then took as the
episode's official video after reading it back (``services/name_holder.py``).
No torrent brought that file, and a member bound to the duplicate the owner
threw away would show that release as the one playing and go with it when
its torrent is deleted.

SQLite cannot drop a NOT NULL, so ``slot_member`` is rebuilt the documented
way, as 0017 rebuilds its tables: foreign keys off (a rebuild with them on
would fire ``ON DELETE`` and clear every slot's active member and every
legacy audit), then in one transaction the new table from the old one's own
SQL with only that NOT NULL gone, every row copied with its id, the old
table dropped, the new one renamed, its indexes and its trigger
(``ledger_member_release``) made again from their saved SQL, and a check
that no foreign key broke. env.py turns foreign keys back on.

The downgrade first deletes the members with no torrent, with foreign keys
on (their slots lose their active member, ``ledger_member_release`` lets go
of their official videos: the files stay in the cloud), then rebuilds the
table with the NOT NULL back.
"""
import re
from typing import Sequence, Union

from alembic import op

revision: str = "0024_member_without_torrent"
down_revision: Union[str, Sequence[str], None] = "0023_member_release"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "slot_member"
TMP = "_rebuild_slot_member"

_REQUIRED = re.compile(r"(\btorrent_id\s+INTEGER)\s+NOT\s+NULL\b", re.I)
_OPTIONAL = re.compile(r"(\btorrent_id\s+INTEGER)(?!\s+NOT\s+NULL)\b", re.I)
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
        raise RuntimeError("cannot turn foreign keys off to rebuild slot_member")


def _begin() -> None:
    """One transaction for the whole rebuild; Alembic commits it with the
    version row, or rolls it back."""
    bind = op.get_bind()
    if not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")


def _optional(sql: str) -> str:
    return _REQUIRED.sub(r"\1", sql, count=1)


def _required(sql: str) -> str:
    return _OPTIONAL.sub(r"\1 NOT NULL", sql, count=1)


def _rebuild(transform) -> None:
    if op.get_context().as_sql:
        raise RuntimeError("0024 rebuilds slot_member from the database's own SQL; run it online")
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
    bind.exec_driver_sql(f"DROP TABLE IF EXISTS {TMP}")
    bind.exec_driver_sql(_NAME.sub(f"CREATE TABLE {TMP}", new_sql, count=1))
    columns = ", ".join(f'"{row[1]}"' for row in _rows(f'PRAGMA table_info("{TABLE}")'))
    bind.exec_driver_sql(f'INSERT INTO {TMP} ({columns}) SELECT {columns} FROM "{TABLE}"')
    bind.exec_driver_sql(f'DROP TABLE "{TABLE}"')
    bind.exec_driver_sql(f'ALTER TABLE {TMP} RENAME TO "{TABLE}"')
    for (extra,) in extras:
        bind.exec_driver_sql(extra)
    broken_after = set(_rows("PRAGMA foreign_key_check"))
    if broken_after - broken_before:
        raise RuntimeError(f"rebuilding slot_member broke foreign keys: {sorted(broken_after - broken_before)[:5]}")


def upgrade() -> None:
    _rebuild(_optional)


def downgrade() -> None:
    op.execute("DELETE FROM slot_member WHERE torrent_id IS NULL")
    _rebuild(_required)
