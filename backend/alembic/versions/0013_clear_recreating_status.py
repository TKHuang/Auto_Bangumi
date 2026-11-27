"""clear_recreating_rss_status

Revision ID: 0013_clear_recreating_status
Revises: 0012_add_rename_status
Create Date: 2026-11-27

``collector.subscribe`` used to commit ``rssitem.last_status = "Recreating"``
while it re-subscribed a feed, and the refresh skipped every feed with that
status. A restart in the middle left the status behind, so the feed was never
refreshed again. The re-subscribe now holds an in-memory per-feed lock
instead and never writes "Recreating"; this clears the rows a restart left
stuck. NULL means "not refreshed yet": the next refresh writes the real
status. Rerunning it is a no-op; downgrade keeps the cleared rows.
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0013_clear_recreating_status"
down_revision: Union[str, Sequence[str], None] = "0012_add_rename_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(sa.text(
        "UPDATE rssitem SET last_status = NULL WHERE last_status = 'Recreating'"
    ))


def downgrade() -> None:
    pass
