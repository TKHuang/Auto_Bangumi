"""owed_outside

Revision ID: 0027_owed_outside
Revises: 0026_jellyfin_titles
Create Date: 2026-12-30

A change the owner makes is decided in one database turn; what it still
owes outside (the downloader, PikPak, Mikan) is kept here until it reads
back done, so a crash, a timeout or another write in between leaves nothing
half done (``.scratch/decide-then-do/spec.md``):

* ``download_attempt.unwanted``: the owner removed what this attempt
  downloads while it was live. It has no torrent any more; the files it ends
  with go to the trash.
* ``ledger_step.scope``: what a PURGE step may touch, frozen when the op
  opened (JSON): the rows it was read from may go in that same turn. Part of
  the step's plan, so ``ledger_step_frozen_edit`` guards it too.
* ``downloader_removal``: a torrent qBittorrent has to delete, where
  AutoBangumi put it and which files it had; one whose files are still on the
  disk after qBittorrent let the torrent go (``left_at``) waits for the owner.
* ``mikan_command``: a subscribe or unsubscribe sent, or about to be sent, to
  Mikan, with the local half it still owes and whether its request may still
  arrive there.
* ``torrent.picked``: the owner chose this very release, so the rule's filter
  does not drop it before it is sent.

An edit of a title or season used to pin the folder it moved to in
``bangumi.path_override`` (qBittorrent), which also reads as "the owner's own
folder" and turned version management off. Where every card of a show has the
same ``<folder>/Season <season>``, that folder becomes ``series.root_path`` and
the pins go: each card's save path stays the same. Any other pin stays. No
other row changes.

The downgrade refuses while anything is owed: the program of 0026 would
forget it. It keeps ``root_path`` (the save paths are the same) and drops
``picked`` (the filter decides again). Rolling back is not downgrading a live
database: stop the service and restore the pre-upgrade binary together with
its cold database backup.
"""
from pathlib import PurePosixPath
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0027_owed_outside"
down_revision: Union[str, Sequence[str], None] = "0026_jellyfin_titles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FROZEN_EDIT = (
    "CREATE TRIGGER ledger_step_frozen_edit BEFORE UPDATE ON ledger_step\n"
    "WHEN ((SELECT state FROM ledger_op WHERE id = OLD.op_id) <> 'planned'\n"
    "      OR (SELECT state FROM ledger_op WHERE id = NEW.op_id) <> 'planned')\n"
    "  AND (NEW.id IS NOT OLD.id OR NEW.op_id IS NOT OLD.op_id OR NEW.seq IS NOT OLD.seq\n"
    "       OR NEW.file_ref IS NOT OLD.file_ref\n"
    "       OR NEW.action IS NOT OLD.action OR NEW.from_parent_id IS NOT OLD.from_parent_id\n"
    "       OR NEW.from_name IS NOT OLD.from_name OR NEW.to_parent_id IS NOT OLD.to_parent_id\n"
    "       OR NEW.to_name IS NOT OLD.to_name OR NEW.to_placement IS NOT OLD.to_placement\n"
    "       OR NEW.target_slot_id IS NOT OLD.target_slot_id OR NEW.required IS NOT OLD.required\n"
    "       OR NEW.compensates IS NOT OLD.compensates{scope})\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step keeps its plan once its op leaves planned');\n"
    "END"
)

_OWED = {
    "live unwanted downloads": "SELECT id FROM download_attempt WHERE unwanted = 1"
                               " AND state IN ('submitting', 'downloading', 'inventorying')",
    "unfinished ops with a frozen scope": "SELECT DISTINCT o.id FROM ledger_op AS o JOIN ledger_step AS s"
                                          " ON s.op_id = o.id WHERE s.scope IS NOT NULL"
                                          " AND o.state NOT IN ('committed', 'rolled_back')",
    "qBittorrent removals": "SELECT info_hash FROM downloader_removal",
    "Mikan commands": "SELECT id FROM mikan_command WHERE state <> 'over'",
}


def _freeze_edit(scope: str) -> None:
    op.execute("DROP TRIGGER IF EXISTS ledger_step_frozen_edit")
    op.execute(_FROZEN_EDIT.format(scope=scope))


def _unpin_shows() -> None:
    bind = op.get_bind()
    shows: dict[tuple[int, int, str], list[str | None]] = {}
    for series_id, season, root_path, pin in bind.execute(sa.text(
        "SELECT s.id, s.season, s.root_path, b.path_override FROM series AS s JOIN bangumi AS b ON b.series_id = s.id"
    )):
        shows.setdefault((series_id, season, root_path), []).append(pin)
    for (series_id, season, root_path), pins in shows.items():
        leaf = f"Season {season}"
        folders = {PurePosixPath(pin) if pin else PurePosixPath(root_path) / leaf for pin in pins}
        folder = folders.pop()
        if folders or folder.name != leaf or not any(pins):
            continue
        bind.execute(sa.text("UPDATE series SET root_path = :root WHERE id = :id"),
                     {"root": str(folder.parent), "id": series_id})
        bind.execute(sa.text("UPDATE bangumi SET path_override = NULL WHERE series_id = :id"), {"id": series_id})


def upgrade() -> None:
    op.add_column("torrent", sa.Column("picked", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.add_column("download_attempt", sa.Column("unwanted", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.add_column("ledger_step", sa.Column("scope", sa.String(), nullable=True))
    _freeze_edit(" OR NEW.scope IS NOT OLD.scope")
    op.create_table(
        "downloader_removal",
        sa.Column("info_hash", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("folders", sa.String(), nullable=False),
        sa.Column("may_arrive_until", sa.DateTime(), nullable=True),
        sa.Column("files", sa.String(), nullable=True),
        sa.Column("left_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "mikan_command",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("login_id", sa.String(), nullable=False),
        sa.Column("mikan_bangumi_id", sa.Integer(), nullable=False),
        sa.Column("mikan_subgroup_id", sa.Integer(), nullable=True),
        sa.Column("wanted", sa.String(), nullable=False),
        sa.Column("local", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False, server_default="asked"),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False,
                  server_default=sa.text("(strftime('%Y-%m-%d %H:%M:%f','now'))")),
        sa.CheckConstraint("wanted IN ('subscribed', 'unsubscribed')", name="mikan_wanted"),
        sa.CheckConstraint("state IN ('asked', 'on_mikan', 'in_force', 'over')", name="mikan_command_state"),
        sqlite_autoincrement=True,
    )
    _unpin_shows()


def downgrade() -> None:
    bind = op.get_bind()
    owed = {what: ids for what, sql in _OWED.items() if (ids := [row[0] for row in bind.execute(sa.text(sql))])}
    if owed:
        raise RuntimeError(
            f"0027 downgrade refused: {owed} are still owed outside, and the program of 0026 would forget "
            "them. Nothing was changed. To roll back, stop the service and restore the pre-upgrade binary "
            "with its cold database backup."
        )
    op.drop_table("mikan_command")
    op.drop_table("downloader_removal")
    op.execute("DROP TRIGGER ledger_step_frozen_edit")
    op.execute("ALTER TABLE ledger_step DROP COLUMN scope")
    _freeze_edit("")
    op.execute("ALTER TABLE download_attempt DROP COLUMN unwanted")
    op.execute("ALTER TABLE torrent DROP COLUMN picked")
