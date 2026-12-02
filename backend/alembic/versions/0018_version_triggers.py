"""version_triggers

Revision ID: 0018_version_triggers
Revises: 0017_ids_never_reused
Create Date: 2026-12-02

A card, a feed or a series moves its ``version`` with every change of a
column that decides what it does (Wave 3B re-check H1-H5): the WebUI sends
back the versions it showed, and a delete, rebuild or rebind runs only
while they still hold. Code moved the version by hand in some writes and
not in others, so a trigger now does it for every UPDATE that sets one of
those columns without moving the version itself. Existing versions stay.

The SQL is a frozen copy of ``module/domain/models/versioning.py`` at this
revision; ``test_0018_version_triggers.py`` checks they create the same
triggers.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0018_version_triggers"
down_revision: Union[str, Sequence[str], None] = "0017_ids_never_reused"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = {
    "bangumi": (
        "rss_id", "series_id", "mikan_subgroup_id", "group_name", "offset", "filter",
        "rss_link", "deleted", "pending_review", "active", "path_override", "mikan_bangumi_url",
    ),
    "rssitem": ("url", "enabled", "aggregate", "parser"),
    "series": ("mikan_bangumi_id", "canonical_title", "season", "year", "root_path"),
}


def _sql(table: str) -> str:
    columns = ", ".join(f'"{column}"' for column in _COLUMNS[table])
    return (
        f"CREATE TRIGGER {table}_version_moves "
        f"AFTER UPDATE OF {columns} ON {table} "
        f"WHEN NEW.version = OLD.version "
        f"BEGIN UPDATE {table} SET version = OLD.version + 1 WHERE id = NEW.id; END"
    )


def upgrade() -> None:
    for table in _COLUMNS:
        op.execute(f"DROP TRIGGER IF EXISTS {table}_version_moves")
        op.execute(_sql(table))


def downgrade() -> None:
    for table in _COLUMNS:
        op.execute(f"DROP TRIGGER IF EXISTS {table}_version_moves")
