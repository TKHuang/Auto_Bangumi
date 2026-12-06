"""member_release

Revision ID: 0023_member_release
Revises: 0022_op_season_scope
Create Date: 2026-12-06

A deleted torrent deletes its slot members (``ON DELETE CASCADE``) and the
slot's ``active_member_id`` goes NULL, but the member's official video stayed
``official`` in the slot. The tidy then took the episode for occupied (a new
release of it waited for the owner) while the version center had no official
video to replace it with: a dead end (Item 27, slot 923).

``ledger_member_release`` lets go of the official video of a member that is
deleted, as ``ledger_slot_release`` does for a deleted slot: ``placement``
``gone``, no slot. The file stays in the cloud; ``gone`` says AutoBangumi
holds it nowhere. A file an op holds is left to that op.

The upgrade also lets go of every official video already stranded so: an
official video of a slot that has no active member, held by no op, in a slot
no op is changing. The downgrade drops the trigger and leaves those rows as
they are (they are true: the ledger holds those files nowhere).
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0023_member_release"
down_revision: Union[str, Sequence[str], None] = "0022_op_season_scope"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MEMBER_RELEASE_TRIGGER = (
    "CREATE TRIGGER ledger_member_release BEFORE DELETE ON slot_member\n"
    "WHEN OLD.file_ref IS NOT NULL\n"
    "BEGIN\n"
    "  UPDATE cloud_file SET placement = 'gone', slot_id = NULL\n"
    "  WHERE id = OLD.file_ref AND slot_id = OLD.slot_id AND placement = 'official' AND kind = 'video'\n"
    "    AND op_id IS NULL;\n"
    "END"
)

STRANDED = (
    "UPDATE cloud_file SET placement = 'gone', slot_id = NULL"
    " WHERE placement = 'official' AND kind = 'video' AND op_id IS NULL"
    " AND slot_id IN (SELECT id FROM episode_slot WHERE active_member_id IS NULL AND op_id IS NULL)"
)


def upgrade() -> None:
    op.execute(MEMBER_RELEASE_TRIGGER)
    op.execute(STRANDED)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS ledger_member_release")
