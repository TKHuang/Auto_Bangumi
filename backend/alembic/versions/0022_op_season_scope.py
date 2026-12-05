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
revision, has none (the executor tells such a fill by its op and stops it
``fill_scope_missing`` before any new write; only the unreleased 9c184671
opened one). The downgrade drops the column, and with it the check, so it
refuses while any fill is unfinished (``_UNFINISHED_FILLS``): the program
of 0021 would run it as a plain PLACE into whatever folder now has the ID.
With every fill finished it only forgets their scopes. Rolling back is not
downgrading a live database: stop the service and restore the pre-upgrade
binary together with its cold database backup.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0022_op_season_scope"
down_revision: Union[str, Sequence[str], None] = "0021_member_kept_current"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_UNFINISHED_FILLS = sa.text(
    "SELECT o.id FROM ledger_op AS o"
    " WHERE o.state NOT IN ('committed', 'rolled_back')"
    " AND (o.season_scope IS NOT NULL"
    " OR (o.kind = 'place' AND o.trigger = 'owner' AND EXISTS ("
    " SELECT 1 FROM ledger_step AS s JOIN cloud_file AS f ON f.id = s.file_ref"
    " WHERE s.op_id = o.id AND s.compensates IS NULL AND f.kind = 'video')))"
    " ORDER BY o.id"
)
"""An owner's ``legacy-fill`` not finished: an op with a scope, or a PLACE
the owner started that moves a video (``ledger_executor._fill_of``)."""


def upgrade() -> None:
    op.add_column("ledger_op", sa.Column("season_scope", sa.String(), nullable=True))


def downgrade() -> None:
    unfinished = [row[0] for row in op.get_bind().execute(_UNFINISHED_FILLS)]
    if unfinished:
        raise RuntimeError(
            f"0022 downgrade refused: legacy-fill ops {unfinished} are not finished, and the program of 0021 "
            "would run them without the Season folder they approved. Nothing was changed. To roll back, stop "
            "the service and restore the pre-upgrade binary with its cold database backup."
        )
    op.execute("ALTER TABLE ledger_op DROP COLUMN season_scope")
