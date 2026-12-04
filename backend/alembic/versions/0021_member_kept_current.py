"""member_kept_current

Revision ID: 0021_member_kept_current
Revises: 0020_file_ledger
Create Date: 2026-12-05

"Keep current" in the version center wrote nothing, so a release the owner
had already looked at and passed on stayed a new version for ever (U5b
review #6). ``slot_member.kept_current_at`` records when the owner kept the
official video over a release waiting in the inbox: it leaves the prompt and
the waiting count, and its file stays in the inbox where the owner can still
replace or reject it. Nullable, no data change: every waiting release stays
waiting until the owner answers it. The downgrade drops the column and with
it those answers, so those releases wait again.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0021_member_kept_current"
down_revision: Union[str, Sequence[str], None] = "0020_file_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("slot_member", sa.Column("kept_current_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.execute("ALTER TABLE slot_member DROP COLUMN kept_current_at")
