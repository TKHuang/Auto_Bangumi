"""Keep the previous title before sending an edit to Jellyfin."""

import sqlalchemy as sa

from alembic import op

revision = "0026_jellyfin_titles"
down_revision = "0025_op_relocate"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jellyfin_title_change",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("library_id", sa.String(), nullable=False),
        sa.Column("item_id", sa.String(), nullable=False),
        sa.Column("series", sa.String(), nullable=False),
        sa.Column("episode", sa.String(), nullable=False),
        sa.Column("before", sa.String(), nullable=False),
        sa.Column("after", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sqlite_autoincrement=True,
    )


def downgrade() -> None:
    op.drop_table("jellyfin_title_change")
