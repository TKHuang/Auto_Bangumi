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
* ``downloader_add``: until when an add of a torrent may still bring it to
  qBittorrent, which answers before it fetched the link.
* ``downloader_removal``: a torrent qBittorrent has to delete, where
  AutoBangumi put it and which files it had; one whose files are still on the
  disk after qBittorrent let the torrent go (``left_at``) waits for the owner.
* ``mikan_command``: a subscribe or unsubscribe sent, or about to be sent, to
  Mikan, with the local half it still owes and whether its request may still
  arrive there.
* ``torrent.picked``: the owner chose this very release, so the rule's filter
  does not drop it before it is sent.
* ``torrent.moving_to``: the folder qBittorrent is asked to move this torrent
  to, until it is seen there. Its folders say that a torrent is AutoBangumi's.
* ``torrent.held``: whether qBittorrent has it for this card. That a decision
  took a torrent away was only on its ``slot_member`` (``trashed``), which a
  merge of two shows took away, and which stayed when the torrent was
  downloaded again. So the settle looks at each of those once, and nothing is
  known of any other row until it is looked at.
* ``bangumi.read_owed``: the card was subscribed or activated and its own feed
  was not read since. A card from before owes nothing.

``torrent.rename_status`` has a new value, ``standby``: another release has the
episode and nobody is asked about this one. A ``conflict`` over a name whose
release is in no question any more becomes that: until now such a row was on no
page, and "Files not renamed" would show it. ``version_swap.old_subtitles_retired``
goes: a release leaves with its own subtitles, so there is nothing to remember.

An old folder of a moved show whose trash PikPak did not take
(``ledger_op.relocation``, ``cleanup``) was kept for good; it is looked at
again, as one whose trash is not taken from now on.

An edit of a title or season used to pin the folder it moved to in
``bangumi.path_override`` (qBittorrent) and left the episode slots with their
old names. This revision leaves both as they are: what puts them right names
files by the settings, so the app does it on its next start, before anything
acts on the show (``services/show_edit.py`` ``unpin_shows``). Until then the
pin keeps versions of the show unmanaged, as before.

The downgrade refuses while anything is owed: the program of 0026 would
forget it. It drops ``picked`` (the filter decides again) and ``moving_to``
(that program looks for nothing by it) and ``held``, and makes ``standby``
``pending``, as that program wrote it. An add that may still arrive (``downloader_add``) owes
nothing by itself: the row it was asked for knows it, or a removal is owed.
Rolling back is not downgrading a live
database: stop the service and restore the pre-upgrade binary together with
its cold database backup.
"""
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
    "first reads of a card's feed": "SELECT id FROM bangumi WHERE read_owed IS NOT NULL",
}


#: A release whose name was taken, with no hold, and with another release in
#: use in every episode it is in: nobody is asked about it. An older program
#: left some in two episodes. One that is in use in either, or in one that has
#: no file in use, does not stand by.
_STANDS_BY = """
UPDATE torrent SET rename_status = 'standby', rename_conflict_target = NULL
WHERE rename_status = 'conflict' AND rename_error IS NULL
  AND EXISTS (SELECT 1 FROM slot_member AS m WHERE m.torrent_id = torrent.id)
  AND NOT EXISTS (SELECT 1 FROM slot_member AS m JOIN episode_slot AS s ON s.id = m.slot_id
                  LEFT JOIN slot_member AS used ON used.id = s.active_member_id
                  WHERE m.torrent_id = torrent.id AND (used.id IS NULL OR used.torrent_id = torrent.id))
  AND NOT EXISTS (SELECT 1 FROM slot_member AS m WHERE m.torrent_id = torrent.id AND m.hold_reason IS NOT NULL)
"""


#: Every version of the torrent of ``{row}`` had its file deleted.
_DELETED = """{row}.downloaded = 1 AND {row}.state <> 'excluded' AND {row}.hash IS NOT NULL
  AND EXISTS (SELECT 1 FROM slot_member AS m WHERE m.torrent_id = {row}.id)
  AND NOT EXISTS (SELECT 1 FROM slot_member AS m WHERE m.torrent_id = {row}.id AND m.file_state <> 'trashed')"""

#: 0026 downloaded none again that another row had, so where another has the
#: torrent it is there for that one.
_ANOTHERS = f"""
UPDATE torrent SET held = 0, rename_status = 'done', rename_conflict_target = NULL, rename_error = NULL
WHERE {_DELETED.format(row="torrent")}
  AND EXISTS (SELECT 1 FROM torrent AS other WHERE other.hash = torrent.hash AND other.id <> torrent.id
              AND other.downloaded = 1 AND other.state <> 'excluded' AND NOT ({_DELETED.format(row="other")}))
"""

#: 0026 went by ``renamed_at``: a torrent it downloaded again has none, and
#: still the status from before.
_TO_SETTLE = f"""
UPDATE torrent SET rename_status = 'pending', rename_conflict_target = NULL, rename_error = NULL
WHERE held IS NULL AND ({_DELETED.format(row="torrent")}
  OR downloaded = 1 AND state <> 'excluded' AND rename_status = 'done'
     AND renamed_at IS NULL AND renamed_file_count IS NULL)
"""


#: What the cleanup of a moved show's old folders noted when it gave up a
#: trash, and what it goes on from: the Season folder, the old show folder.
_LOOKS_AGAIN = """
UPDATE ledger_op SET relocation = json_set(relocation, '$.empty_at', NULL, '$.cleanup',
  CASE json_extract(relocation, '$.cleanup') WHEN 'kept:trash_not_taken' THEN 'pending:trash_not_taken'
       ELSE 'pending:show_folder' END)
WHERE json_valid(relocation) AND json_extract(relocation, '$.cleanup')
  IN ('kept:trash_not_taken', 'trashed (old show folder kept:trash_not_taken)')
"""


def _atomic() -> None:
    """One SQLite transaction for the whole revision, as in 0020: the driver
    commits each DDL statement on its own otherwise."""
    if op.get_context().as_sql:
        return
    bind = op.get_bind()
    if not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")


def _freeze_edit(scope: str) -> None:
    op.execute("DROP TRIGGER IF EXISTS ledger_step_frozen_edit")
    op.execute(_FROZEN_EDIT.format(scope=scope))


def upgrade() -> None:
    _atomic()
    op.add_column("torrent", sa.Column("picked", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.add_column("torrent", sa.Column("moving_to", sa.String(), nullable=True))
    op.add_column("torrent", sa.Column("held", sa.Boolean(), nullable=True))
    op.add_column("bangumi", sa.Column("read_owed", sa.String(), nullable=True))
    op.add_column("download_attempt", sa.Column("unwanted", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.add_column("ledger_step", sa.Column("scope", sa.String(), nullable=True))
    _freeze_edit(" OR NEW.scope IS NOT OLD.scope")
    op.create_table(
        "downloader_add",
        sa.Column("info_hash", sa.String(), primary_key=True),
        sa.Column("may_arrive_until", sa.DateTime(), nullable=False),
        sa.Column("several", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "downloader_removal",
        sa.Column("info_hash", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("folders", sa.String(), nullable=False),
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
    op.execute("ALTER TABLE version_swap DROP COLUMN old_subtitles_retired")
    op.execute(_STANDS_BY)
    op.execute(_ANOTHERS)
    op.execute(_TO_SETTLE)
    op.execute(_LOOKS_AGAIN)


def downgrade() -> None:
    _atomic()
    bind = op.get_bind()
    owed = {what: ids for what, sql in _OWED.items() if (ids := [row[0] for row in bind.execute(sa.text(sql))])}
    if owed:
        raise RuntimeError(
            f"0027 downgrade refused: {owed} are still owed outside, and the program of 0026 would forget "
            "them. Nothing was changed. To roll back, stop the service and restore the pre-upgrade binary "
            "with its cold database backup."
        )
    op.execute("UPDATE torrent SET rename_status = 'pending' WHERE rename_status = 'standby'")
    op.add_column("version_swap", sa.Column("old_subtitles_retired", sa.Boolean(), nullable=False,
                                            server_default=sa.text("0")))
    op.drop_table("mikan_command")
    op.drop_table("downloader_removal")
    op.drop_table("downloader_add")
    op.execute("DROP TRIGGER ledger_step_frozen_edit")
    op.execute("ALTER TABLE ledger_step DROP COLUMN scope")
    _freeze_edit("")
    op.execute("ALTER TABLE download_attempt DROP COLUMN unwanted")
    op.execute("ALTER TABLE torrent DROP COLUMN picked")
    op.execute("ALTER TABLE torrent DROP COLUMN held")
    op.execute("ALTER TABLE torrent DROP COLUMN moving_to")
    op.execute("ALTER TABLE bangumi DROP COLUMN read_owed")
