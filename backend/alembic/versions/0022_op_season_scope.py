"""op_season_scope

Revision ID: 0022_op_season_scope
Revises: 0021_member_kept_current
Create Date: 2026-12-05

An owner's ``legacy-fill`` approved one Season folder, by its ID, at the path
its fresh read found it, under the season's rules then. The op only stored
the folder ID in its steps, so a retry after a refused move could put the
video into that folder after it was renamed or moved whole (Item 20 review).
``ledger_op.season_scope`` keeps what the fill approved (``FillScope``
JSON); the executor reads that folder again before each write of the op.
Nullable, no data change: every other op, and a fill opened before this
revision, has none. The downgrade drops the column, and with it the check.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0022_op_season_scope"
down_revision: Union[str, Sequence[str], None] = "0021_member_kept_current"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ledger_op", sa.Column("season_scope", sa.String(), nullable=True))


def downgrade() -> None:
    op.execute("ALTER TABLE ledger_op DROP COLUMN season_scope")
