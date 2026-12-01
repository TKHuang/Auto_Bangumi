"""add_torrent_indexes

Revision ID: 0016_add_torrent_indexes
Revises: 0015_opencc_normalized_title
Create Date: 2026-12-01

Every read of a bangumi's or a feed's torrents filters ``torrent`` by
``bangumi_id`` (with ``state != 'excluded'``) or by ``rss_id``. The only
index that names ``bangumi_id`` starts with ``hash``, so those reads scanned
the whole table. Two plain indexes, no data change.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0016_add_torrent_indexes"
down_revision: Union[str, Sequence[str], None] = "0015_opencc_normalized_title"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_torrent_bangumi_state", "torrent", ["bangumi_id", "state"], if_not_exists=True
    )
    op.create_index("ix_torrent_rss_id", "torrent", ["rss_id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_torrent_rss_id", table_name="torrent", if_exists=True)
    op.drop_index("ix_torrent_bangumi_state", table_name="torrent", if_exists=True)
