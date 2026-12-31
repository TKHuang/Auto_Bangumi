"""moved_show_folder

Revision ID: 0028_moved_show_folder
Revises: 0027_owed_outside
Create Date: 2026-12-31

A RELOCATE (an edit of a show's title, season or year with PikPak) moved the
files and left ``torrent.pikpak_cloud_path`` with the old Season folder: it
looked for the path from the root (``/Bangumi/...``), and the rows spell it as
the settings do (``Bangumi/...``). A download from before the ledger whose task
names a folder is looked for in that path.

Each row that still names a folder its show was moved out of names the one the
show has now. A card with a folder of its own (``path_override``) is left as it
is: that was set after the move, which clears it.

The downgrade changes nothing: the program of 0027 reads the right folder too.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0028_moved_show_folder"
down_revision: Union[str, Sequence[str], None] = "0027_owed_outside"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NAME_THE_NEW_FOLDER = """
UPDATE torrent SET pikpak_cloud_path = (
  SELECT s.root_path || '/Season ' || s.season FROM bangumi AS b JOIN series AS s ON s.id = b.series_id
  WHERE b.id = torrent.bangumi_id)
WHERE id IN (
  SELECT t.id FROM torrent AS t JOIN bangumi AS b ON b.id = t.bangumi_id JOIN ledger_op AS o
    ON o.kind = 'relocate' AND o.state = 'committed' AND json_valid(o.relocation)
    AND json_extract(o.relocation, '$.series_id') = b.series_id
    AND json_extract(o.relocation, '$.src.season_path') = '/' || trim(t.pikpak_cloud_path, '/')
  WHERE b.path_override IS NULL)
"""


def upgrade() -> None:
    op.execute(_NAME_THE_NEW_FOLDER)


def downgrade() -> None:
    pass
