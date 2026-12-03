"""file_ledger

Revision ID: 0020_file_ledger
Revises: 0019_add_rename_error
Create Date: 2026-12-03

The file ledger (``module/domain/models/ledger.py``): one row per cloud file
by its id, the download attempts that brought them, the manifests that say
what an attempt should hold, official-name reservations, and the operations
that move files with their steps. Triggers freeze an operation's files and
steps once it leaves ``planned``, and give up the official name of a slot's
files when the slot is deleted. Nothing runs on these tables yet.

Deleting rows the ledger points at keeps working as before 0020: a deleted
torrent leaves its attempts with ``torrent_id`` NULL, a deleted slot (its
series deleted with a card's last rule or its feed) leaves its official
files ``gone`` with no slot.

Data, without one guess:

* every torrent that is not ``excluded`` and has a hash gets one
  ``download_attempt(state='legacy')`` holding its old rename status and path;
* every member that recorded a cloud file id no other member recorded gets
  that file as ``cloud_file(origin='legacy_known', seen='not_visible')``
  (official when it is the slot's active member, trash when it was trashed,
  else shelf) and ``binding='verified'``; every other member, those sharing
  one id included, stays ``unverified`` with no file and keeps its old
  ``cloud_file_id`` for the owner to confirm;
* ``disposition`` is ``awaiting_owner`` for a held member, ``retired`` for a
  trashed one, else ``kept``. ``version_swap`` is left as it is.

The upgrade and the downgrade each run in one SQLite transaction with the
revision's version row: the driver starts none before DDL, so ``_atomic``
begins it. A failure leaves the database as it was and the run can be
repeated.

The SQL is the DDL verified on the production copy
(``tests/test_migrations/test_0020_file_ledger.py`` checks that it matches
what ``create_all`` makes). The downgrade drops the added columns in place
(SQLite 3.35+): rebuilding ``slot_member`` or ``episode_slot`` with foreign
keys on would fire ``ON DELETE`` and clear every slot's active member.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0020_file_ledger"
down_revision: Union[str, Sequence[str], None] = "0019_add_rename_error"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NOW = "(strftime('%Y-%m-%d %H:%M:%f','now'))"
_PLACEMENTS = "('inbox','prepared','recovery','official','shelf','trash','gone')"

_TABLES = (
    f"""CREATE TABLE torrent_manifest (
  info_hash TEXT PRIMARY KEY NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('torrent_file','owner_confirmed')),
  root_name TEXT NOT NULL,
  file_count INTEGER NOT NULL,
  total_size INTEGER NOT NULL,
  created_at DATETIME NOT NULL DEFAULT {_NOW}
)""",
    """CREATE TABLE manifest_entry (
  info_hash TEXT NOT NULL REFERENCES torrent_manifest(info_hash) ON DELETE CASCADE,
  file_index INTEGER NOT NULL,
  rel_path TEXT NOT NULL,
  size INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('video','subtitle','other','unknown')),
  PRIMARY KEY (info_hash, file_index),
  UNIQUE (info_hash, rel_path)
)""",
    f"""CREATE TABLE download_attempt (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  torrent_id INTEGER REFERENCES torrent(id) ON DELETE SET NULL,
  info_hash TEXT NOT NULL,
  account_key TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('legacy','submitting','downloading','inventorying','complete','failed','abandoned')),
  inbox_folder_id TEXT,
  pikpak_task_id TEXT,
  root_file_id TEXT,
  problem TEXT,
  problem_detail TEXT,
  next_check_at DATETIME,
  legacy_rename_status TEXT,
  legacy_save_path TEXT,
  created_at DATETIME NOT NULL DEFAULT {_NOW},
  finished_at DATETIME
)""",
    """CREATE UNIQUE INDEX uq_attempt_inbox_folder ON download_attempt(account_key, inbox_folder_id)
  WHERE inbox_folder_id IS NOT NULL""",
    """CREATE UNIQUE INDEX uq_attempt_task ON download_attempt(account_key, pikpak_task_id)
  WHERE pikpak_task_id IS NOT NULL""",
    """CREATE UNIQUE INDEX uq_attempt_live ON download_attempt(torrent_id)
  WHERE torrent_id IS NOT NULL AND state IN ('submitting','downloading','inventorying')""",
    f"""CREATE TABLE ledger_op (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_key TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('place','replace','reject','switch','purge','restore')),
  trigger TEXT NOT NULL CHECK (trigger IN ('auto','owner')),
  attempt_id INTEGER REFERENCES download_attempt(id) ON DELETE RESTRICT,
  state TEXT NOT NULL CHECK (state IN ('planned','running','placed','committed','rolling_back','rolled_back','needs_owner')),
  shown_slot_version INTEGER,
  prepared_folder_id TEXT,
  recovery_folder_id TEXT,
  error_code TEXT,
  error_detail TEXT,
  legacy_swap_id INTEGER,
  created_at DATETIME NOT NULL DEFAULT {_NOW},
  finished_at DATETIME
)""",
    f"""CREATE TABLE cloud_file (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_key TEXT NOT NULL,
  file_id TEXT NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('attempt','owner_confirmed','legacy_known')),
  attempt_id INTEGER REFERENCES download_attempt(id) ON DELETE RESTRICT,
  manifest_index INTEGER,
  source_rel_path TEXT NOT NULL DEFAULT '',
  size INTEGER,
  mime_type TEXT,
  kind TEXT NOT NULL CHECK (kind IN ('video','subtitle','other','unknown')),
  slot_id INTEGER REFERENCES episode_slot(id) ON DELETE SET NULL,
  edition_kind TEXT,
  edition_label TEXT,
  episode_note TEXT,
  placement TEXT NOT NULL CHECK (placement IN {_PLACEMENTS}),
  seen TEXT NOT NULL DEFAULT 'live' CHECK (seen IN ('live','not_visible','trashed','confirmed_gone')),
  seen_parent_id TEXT,
  seen_name TEXT,
  seen_at DATETIME,
  op_id INTEGER REFERENCES ledger_op(id) ON DELETE SET NULL,
  UNIQUE (account_key, file_id),
  CHECK (NOT (placement = 'official' AND kind = 'video') OR slot_id IS NOT NULL)
)""",
    """CREATE UNIQUE INDEX uq_attempt_relpath ON cloud_file(attempt_id, source_rel_path)
  WHERE attempt_id IS NOT NULL AND source_rel_path <> ''""",
    """CREATE UNIQUE INDEX uq_attempt_manifest ON cloud_file(attempt_id, manifest_index)
  WHERE attempt_id IS NOT NULL AND manifest_index IS NOT NULL""",
    """CREATE UNIQUE INDEX uq_one_official_video ON cloud_file(slot_id)
  WHERE placement = 'official' AND kind = 'video'""",
    """CREATE TABLE official_target (
  account_key TEXT NOT NULL,
  season_folder_id TEXT NOT NULL,
  stem_key TEXT NOT NULL,
  slot_id INTEGER NOT NULL REFERENCES episode_slot(id) ON DELETE CASCADE,
  state TEXT NOT NULL CHECK (state IN ('current','reserved')),
  PRIMARY KEY (account_key, season_folder_id, stem_key)
)""",
    "CREATE UNIQUE INDEX uq_official_target_current ON official_target(slot_id) WHERE state = 'current'",
    "CREATE UNIQUE INDEX uq_official_target_reserved ON official_target(slot_id) WHERE state = 'reserved'",
    f"""CREATE TABLE ledger_step (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  op_id INTEGER NOT NULL REFERENCES ledger_op(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  file_ref INTEGER NOT NULL REFERENCES cloud_file(id) ON DELETE RESTRICT,
  action TEXT NOT NULL CHECK (action IN ('move','rename','trash','untrash')),
  from_parent_id TEXT,
  from_name TEXT,
  to_parent_id TEXT,
  to_name TEXT,
  to_placement TEXT NOT NULL CHECK (to_placement IN {_PLACEMENTS}),
  target_slot_id INTEGER,
  required INTEGER NOT NULL DEFAULT 1,
  compensates INTEGER REFERENCES ledger_step(id),
  state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','sent','verified','failed','skipped')),
  detail TEXT,
  UNIQUE (op_id, seq)
)""",
    f"""CREATE TABLE legacy_bind_candidate (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  slot_member_id INTEGER NOT NULL UNIQUE REFERENCES slot_member(id) ON DELETE CASCADE,
  candidate_file_id TEXT,
  candidate_name TEXT,
  candidate_size INTEGER,
  candidate_parent_id TEXT,
  audit_state TEXT NOT NULL CHECK (audit_state IN ('candidate','ambiguous','missing','confirmed','dismissed')),
  evidence_note TEXT,
  audited_at DATETIME NOT NULL DEFAULT {_NOW}
)""",
)

# Frozen copies of module/domain/models/ledger.py LEDGER_TRIGGERS at this
# revision.
_TRIGGERS = (
    "CREATE TRIGGER ledger_step_frozen_add BEFORE INSERT ON ledger_step\n"
    "WHEN (SELECT state FROM ledger_op WHERE id = NEW.op_id) <> 'planned' AND NEW.compensates IS NULL\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'authorized id set is frozen once an op leaves planned');\n"
    "END",
    "CREATE TRIGGER ledger_step_frozen_comp BEFORE INSERT ON ledger_step\n"
    "WHEN NEW.compensates IS NOT NULL\n"
    "  AND (NOT EXISTS (SELECT 1 FROM ledger_step WHERE op_id = NEW.op_id AND file_ref = NEW.file_ref)\n"
    "       OR NOT EXISTS (SELECT 1 FROM ledger_step AS orig\n"
    "                      WHERE orig.id = NEW.compensates AND orig.op_id = NEW.op_id\n"
    "                        AND orig.file_ref = NEW.file_ref))\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'compensation step may only reference an already-authorized file_ref and its own step');\n"
    "END",
    "CREATE TRIGGER ledger_step_frozen_replace BEFORE INSERT ON ledger_step\n"
    "WHEN EXISTS (SELECT 1 FROM ledger_step AS prior\n"
    "             WHERE (prior.id = NEW.id OR (prior.op_id = NEW.op_id AND prior.seq = NEW.seq))\n"
    "               AND ((SELECT state FROM ledger_op WHERE id = prior.op_id) <> 'planned'\n"
    "                    OR (SELECT state FROM ledger_op WHERE id = NEW.op_id) <> 'planned'))\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step of an op that left planned is never replaced');\n"
    "END",
    "CREATE TRIGGER ledger_step_frozen_update_replace BEFORE UPDATE ON ledger_step\n"
    "WHEN EXISTS (SELECT 1 FROM ledger_step AS prior\n"
    "             WHERE prior.id <> OLD.id\n"
    "               AND (prior.id = NEW.id OR (prior.op_id = NEW.op_id AND prior.seq = NEW.seq))\n"
    "               AND (SELECT state FROM ledger_op WHERE id = prior.op_id) <> 'planned')\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step of an op that left planned is never replaced');\n"
    "END",
    "CREATE TRIGGER ledger_step_frozen_delete BEFORE DELETE ON ledger_step\n"
    "WHEN (SELECT state FROM ledger_op WHERE id = OLD.op_id) <> 'planned'\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step of an op that left planned is never deleted');\n"
    "END",
    "CREATE TRIGGER ledger_step_frozen_edit BEFORE UPDATE ON ledger_step\n"
    "WHEN ((SELECT state FROM ledger_op WHERE id = OLD.op_id) <> 'planned'\n"
    "      OR (SELECT state FROM ledger_op WHERE id = NEW.op_id) <> 'planned')\n"
    "  AND (NEW.id IS NOT OLD.id OR NEW.op_id IS NOT OLD.op_id OR NEW.seq IS NOT OLD.seq\n"
    "       OR NEW.file_ref IS NOT OLD.file_ref\n"
    "       OR NEW.action IS NOT OLD.action OR NEW.from_parent_id IS NOT OLD.from_parent_id\n"
    "       OR NEW.from_name IS NOT OLD.from_name OR NEW.to_parent_id IS NOT OLD.to_parent_id\n"
    "       OR NEW.to_name IS NOT OLD.to_name OR NEW.to_placement IS NOT OLD.to_placement\n"
    "       OR NEW.target_slot_id IS NOT OLD.target_slot_id OR NEW.required IS NOT OLD.required\n"
    "       OR NEW.compensates IS NOT OLD.compensates)\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step keeps its plan once its op leaves planned');\n"
    "END",
    "CREATE TRIGGER ledger_op_never_replanned BEFORE UPDATE OF state ON ledger_op\n"
    "WHEN OLD.state <> 'planned' AND NEW.state = 'planned'\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'an op that left planned never goes back to planned');\n"
    "END",
    "CREATE TRIGGER ledger_op_frozen_delete BEFORE DELETE ON ledger_op\n"
    "WHEN OLD.state <> 'planned'\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'an op that left planned is never deleted');\n"
    "END",
    "CREATE TRIGGER ledger_op_frozen_replace BEFORE INSERT ON ledger_op\n"
    "WHEN EXISTS (SELECT 1 FROM ledger_op AS prior WHERE prior.id = NEW.id AND prior.state <> 'planned')\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'an op that left planned is never replaced');\n"
    "END",
    "CREATE TRIGGER ledger_op_frozen_update_replace BEFORE UPDATE ON ledger_op\n"
    "WHEN NEW.id IS NOT OLD.id\n"
    "  AND (OLD.state <> 'planned'\n"
    "       OR EXISTS (SELECT 1 FROM ledger_op AS prior WHERE prior.id = NEW.id AND prior.state <> 'planned'))\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'an op that left planned is never replaced');\n"
    "END",
    "CREATE TRIGGER ledger_slot_release BEFORE DELETE ON episode_slot\n"
    "BEGIN\n"
    "  UPDATE cloud_file SET placement = 'gone', slot_id = NULL\n"
    "  WHERE slot_id = OLD.id AND placement = 'official';\n"
    "END",
)

_COLUMNS = (
    "ALTER TABLE episode_slot ADD COLUMN op_id INTEGER REFERENCES ledger_op(id) ON DELETE SET NULL",
    "ALTER TABLE slot_member ADD COLUMN file_ref INTEGER REFERENCES cloud_file(id) ON DELETE SET NULL",
    "ALTER TABLE slot_member ADD COLUMN binding TEXT NOT NULL DEFAULT 'unverified'"
    " CHECK (binding IN ('verified','candidate','unverified'))",
    "ALTER TABLE slot_member ADD COLUMN edition_kind TEXT",
    "ALTER TABLE slot_member ADD COLUMN edition_label TEXT",
    "ALTER TABLE slot_member ADD COLUMN disposition TEXT NOT NULL DEFAULT 'kept'"
    " CHECK (disposition IN ('kept','awaiting_owner','rejected','retired'))",
    "CREATE UNIQUE INDEX uq_member_file ON slot_member(file_ref) WHERE file_ref IS NOT NULL",
)

# A cloud file id one member alone recorded. An empty id names no file; an id
# two members share is the owner's to settle (U6), never a guess here.
_SOLE_ID = """SELECT cloud_file_id FROM slot_member
  WHERE cloud_file_id IS NOT NULL AND cloud_file_id <> ''
  GROUP BY cloud_file_id HAVING count(*) = 1"""

_DATA = (
    """INSERT INTO download_attempt(torrent_id, info_hash, account_key, state, legacy_rename_status,
                             legacy_save_path, created_at)
  SELECT id, hash, 'legacy', 'legacy', rename_status, pikpak_cloud_path, created_at
  FROM torrent WHERE hash IS NOT NULL AND state <> 'excluded'""",
    f"""INSERT INTO cloud_file(account_key, file_id, origin, attempt_id, source_rel_path, size, kind, slot_id,
                       placement, seen)
  SELECT 'legacy', m.cloud_file_id, 'legacy_known', NULL, '', m.file_size, 'video', m.slot_id,
         CASE WHEN m.file_state = 'trashed' THEN 'trash'
              WHEN s.active_member_id = m.id THEN 'official' ELSE 'shelf' END,
         CASE WHEN m.file_state = 'trashed' THEN 'trashed' ELSE 'not_visible' END
  FROM slot_member m JOIN episode_slot s ON s.id = m.slot_id
  WHERE m.cloud_file_id IN ({_SOLE_ID})""",
    """UPDATE slot_member
  SET file_ref = (SELECT c.id FROM cloud_file c
                  WHERE c.account_key = 'legacy' AND c.file_id = slot_member.cloud_file_id),
      binding = 'verified'
  WHERE EXISTS (SELECT 1 FROM cloud_file c
                WHERE c.account_key = 'legacy' AND c.file_id = slot_member.cloud_file_id)""",
    """UPDATE slot_member SET disposition = CASE
  WHEN hold_reason IS NOT NULL THEN 'awaiting_owner'
  WHEN file_state = 'trashed' THEN 'retired'
  ELSE 'kept' END""",
)


def _atomic() -> None:
    """Begin a real SQLite transaction unless one is open: the driver
    commits each DDL statement on its own otherwise, and a failure would
    leave half the tables behind under the old version row. Alembic commits
    it with the version row, or rolls it back."""
    if op.get_context().as_sql:
        return
    bind = op.get_bind()
    if not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    _atomic()
    for statement in (*_TABLES, *_TRIGGERS, *_COLUMNS, *_DATA):
        op.execute(statement)


def downgrade() -> None:
    _atomic()
    for statement in (
        "DROP TRIGGER IF EXISTS ledger_slot_release",
        "DROP TRIGGER IF EXISTS ledger_op_frozen_update_replace",
        "DROP TRIGGER IF EXISTS ledger_op_frozen_replace",
        "DROP TRIGGER IF EXISTS ledger_op_frozen_delete",
        "DROP TRIGGER IF EXISTS ledger_op_never_replanned",
        "DROP TRIGGER IF EXISTS ledger_step_frozen_edit",
        "DROP TRIGGER IF EXISTS ledger_step_frozen_delete",
        "DROP TRIGGER IF EXISTS ledger_step_frozen_update_replace",
        "DROP TRIGGER IF EXISTS ledger_step_frozen_replace",
        "DROP TRIGGER IF EXISTS ledger_step_frozen_comp",
        "DROP TRIGGER IF EXISTS ledger_step_frozen_add",
        "DROP INDEX IF EXISTS uq_member_file",
        "ALTER TABLE slot_member DROP COLUMN disposition",
        "ALTER TABLE slot_member DROP COLUMN edition_label",
        "ALTER TABLE slot_member DROP COLUMN edition_kind",
        "ALTER TABLE slot_member DROP COLUMN binding",
        "ALTER TABLE slot_member DROP COLUMN file_ref",
        "ALTER TABLE episode_slot DROP COLUMN op_id",
        "DROP TABLE IF EXISTS legacy_bind_candidate",
        "DROP TABLE IF EXISTS ledger_step",
        "DROP TABLE IF EXISTS official_target",
        "DROP TABLE IF EXISTS cloud_file",
        "DROP TABLE IF EXISTS ledger_op",
        "DROP TABLE IF EXISTS download_attempt",
        "DROP TABLE IF EXISTS manifest_entry",
        "DROP TABLE IF EXISTS torrent_manifest",
    ):
        op.execute(statement)
