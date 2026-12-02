"""add_rename_error

Revision ID: 0019_add_rename_error
Revises: 0018_version_triggers
Create Date: 2026-12-02

A rename that failed for a reason other than a name conflict left the row on
``rename_status='pending'``: the renamer retried it every tick and nothing told
the user it would never succeed (prod torrents 972, 993, 1036). The renamer
now writes ``rename_status='error'`` and the reason here, so the WebUI can say
why. Nullable, no data change: existing rows get their reason on the next
rename tick.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0019_add_rename_error"
down_revision: Union[str, Sequence[str], None] = "0018_version_triggers"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("torrent", sa.Column("rename_error", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("torrent", schema=None) as batch_op:
        batch_op.drop_column("rename_error")
