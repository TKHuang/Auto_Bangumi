"""add_episode_versions

Revision ID: 0014_add_episode_versions
Revises: 0013_clear_recreating_status
Create Date: 2026-11-30

An episode used to be whatever torrent last renamed into its name: a v2
became ``S01E06v2.mp4`` beside ``S01E06.mp4``, and a misread episode number
only surfaced as a rename conflict. These tables make the episode the unit:

* ``episode_slot``  — one official name per (series, season, episode); owns
                      the active, pinned and lineage member.
* ``slot_member``   — one file of one torrent that fits a slot, with the
                      release facts the version decision compares.
* ``version_swap``  — one switch of a slot to another member and how far it
                      got. ``uq_swap_inflight`` allows one unfinished swap per
                      slot.

The tables start empty; ``module.services.episode_backfill`` fills them from
the renamed torrents without touching the downloader. Downgrade drops them.
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0014_add_episode_versions"
down_revision: Union[str, Sequence[str], None] = "0013_clear_recreating_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_FILE_STATE = sa.Enum("pending", "ready", "trashed", "missing", name="memberfilestate")
_HOLD_REASON = sa.Enum(
    "other_group",
    "title_mismatch",
    "token_mismatch",
    "shape_mismatch",
    "multi_candidates",
    "parse_disagree",
    "size_anomaly",
    "unmanaged_name",
    "pre_existing",
    name="holdreason",
)
_TRIGGER = sa.Enum(
    "auto_upgrade",
    "manual_switch",
    "follow_latest",
    "conflict_resolve",
    "manual_assign",
    name="swaptrigger",
)
_STEP = sa.Enum(
    "requested",
    "fetching",
    "staged",
    "old_retired",
    "placed",
    "done",
    "failed",
    "cancelled",
    name="swapstep",
)
_NOW = sa.text("(strftime('%Y-%m-%d %H:%M:%f', 'now'))")


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), server_default=_NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=_NOW, nullable=False),
    ]


def _version() -> sa.Column:
    return sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False)


def upgrade() -> None:
    op.create_table(
        "episode_slot",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("series_id", sa.Integer(), nullable=False),
        sa.Column("season", sa.Integer(), nullable=False),
        sa.Column("episode_key", sa.String(), nullable=False),
        sa.Column("official_name", sa.String(), nullable=False),
        sa.Column("active_member_id", sa.Integer(), nullable=True),
        sa.Column("pinned_member_id", sa.Integer(), nullable=True),
        sa.Column("lineage_member_id", sa.Integer(), nullable=True),
        *_timestamps(),
        _version(),
        sa.ForeignKeyConstraint(
            ["series_id"], ["series.id"],
            name=op.f("fk_episode_slot_series_id_series"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["active_member_id"], ["slot_member.id"],
            name=op.f("fk_episode_slot_active_member_id_slot_member"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["pinned_member_id"], ["slot_member.id"],
            name=op.f("fk_episode_slot_pinned_member_id_slot_member"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["lineage_member_id"], ["slot_member.id"],
            name=op.f("fk_episode_slot_lineage_member_id_slot_member"), ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_episode_slot")),
        sa.UniqueConstraint("series_id", "season", "episode_key", name="uq_slot_key"),
    )
    op.create_table(
        "slot_member",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("slot_id", sa.Integer(), nullable=False),
        sa.Column("torrent_id", sa.Integer(), nullable=False),
        sa.Column("file_path", sa.String(), server_default="", nullable=False),
        sa.Column("release_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("version_marked", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("title_key", sa.String(), nullable=False),
        sa.Column("episode_token", sa.String(), nullable=True),
        sa.Column("group_key", sa.String(), nullable=False),
        sa.Column("shape", sa.String(), nullable=False),
        sa.Column("file_size", sa.Integer(), nullable=True),
        sa.Column("file_state", _FILE_STATE, server_default="pending", nullable=False),
        sa.Column("cloud_file_id", sa.String(), nullable=True),
        sa.Column("hold_reason", _HOLD_REASON, nullable=True),
        sa.Column("hold_detail", sa.String(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        *_timestamps(),
        _version(),
        sa.ForeignKeyConstraint(
            ["slot_id"], ["episode_slot.id"],
            name=op.f("fk_slot_member_slot_id_episode_slot"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["torrent_id"], ["torrent.id"],
            name=op.f("fk_slot_member_torrent_id_torrent"), ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_slot_member")),
        sa.UniqueConstraint("slot_id", "torrent_id", "file_path", name="uq_slot_member"),
    )
    op.create_index("ix_slot_member_torrent", "slot_member", ["torrent_id"], unique=False)
    op.create_table(
        "version_swap",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("slot_id", sa.Integer(), nullable=False),
        sa.Column("from_member_id", sa.Integer(), nullable=True),
        sa.Column("to_member_id", sa.Integer(), nullable=False),
        sa.Column("trigger", _TRIGGER, nullable=False),
        sa.Column("step", _STEP, server_default="requested", nullable=False),
        sa.Column("staged_path", sa.String(), nullable=True),
        sa.Column("staging_task_id", sa.String(), nullable=True),
        sa.Column("staging_file_id", sa.String(), nullable=True),
        sa.Column("retired_file_id", sa.String(), nullable=True),
        sa.Column("retired_action", sa.String(), nullable=True),
        sa.Column(
            "old_subtitles_retired", sa.Boolean(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("error_detail", sa.String(), nullable=True),
        sa.Column("deadline_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ["slot_id"], ["episode_slot.id"],
            name=op.f("fk_version_swap_slot_id_episode_slot"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["from_member_id"], ["slot_member.id"],
            name=op.f("fk_version_swap_from_member_id_slot_member"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["to_member_id"], ["slot_member.id"],
            name=op.f("fk_version_swap_to_member_id_slot_member"), ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_version_swap")),
    )
    op.create_index(
        "uq_swap_inflight",
        "version_swap",
        ["slot_id"],
        unique=True,
        sqlite_where=sa.text("step NOT IN ('done', 'failed', 'cancelled')"),
    )


def downgrade() -> None:
    op.drop_index("uq_swap_inflight", table_name="version_swap")
    op.drop_table("version_swap")
    op.drop_index("ix_slot_member_torrent", table_name="slot_member")
    op.drop_table("episode_slot")
    op.drop_table("slot_member")
