"""The file ledger: one row per cloud file, the attempts that brought them,
the manifests that say what an attempt should hold, and the operations that
move them.

``cloud_file.placement`` is where AutoBangumi put a file (written only after
a read-back by file id shows it there); ``seen*`` is what the cloud last
showed. A ``ledger_op`` names every file it may touch in its steps before it
runs: triggers freeze that set and every step's plan once the op leaves
``planned`` (no new step, no edited step, no way back to ``planned``), and
let a compensating step name only a file already in it. Deleting an episode
slot (a card's last rule, its feed) gives up the official name its files
held: they become ``gone``, AutoBangumi's no longer, and keep no slot.
Deleting the member of an official video (its torrent deleted, which
deletes the member by ``ON DELETE CASCADE``) does the same for that video:
the slot keeps no official video it has no member for.
Migration ``0020_file_ledger`` creates the same tables, indexes and triggers.
"""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    DDL,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from module.domain.editions import EditionKind
from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    AuditState,
    CloudOrigin,
    FileKind,
    ManifestSource,
    OpKind,
    OpState,
    OpTrigger,
    Placement,
    Seen,
    StepAction,
    StepState,
    TargetState,
)

from .base import Base
from .episode_version import SlotMember

_NOW = text("(strftime('%Y-%m-%d %H:%M:%f','now'))")

FROZEN_ADD_TRIGGER = (
    "CREATE TRIGGER ledger_step_frozen_add BEFORE INSERT ON ledger_step\n"
    "WHEN (SELECT state FROM ledger_op WHERE id = NEW.op_id) <> 'planned' AND NEW.compensates IS NULL\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'authorized id set is frozen once an op leaves planned');\n"
    "END"
)
FROZEN_COMP_TRIGGER = (
    "CREATE TRIGGER ledger_step_frozen_comp BEFORE INSERT ON ledger_step\n"
    "WHEN NEW.compensates IS NOT NULL\n"
    "  AND (NOT EXISTS (SELECT 1 FROM ledger_step WHERE op_id = NEW.op_id AND file_ref = NEW.file_ref)\n"
    "       OR NOT EXISTS (SELECT 1 FROM ledger_step AS orig\n"
    "                      WHERE orig.id = NEW.compensates AND orig.op_id = NEW.op_id\n"
    "                        AND orig.file_ref = NEW.file_ref))\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'compensation step may only reference an already-authorized file_ref and its own step');\n"
    "END"
)
FROZEN_REPLACE_TRIGGER = (
    "CREATE TRIGGER ledger_step_frozen_replace BEFORE INSERT ON ledger_step\n"
    "WHEN EXISTS (SELECT 1 FROM ledger_step AS prior\n"
    "             WHERE (prior.id = NEW.id OR (prior.op_id = NEW.op_id AND prior.seq = NEW.seq))\n"
    "               AND ((SELECT state FROM ledger_op WHERE id = prior.op_id) <> 'planned'\n"
    "                    OR (SELECT state FROM ledger_op WHERE id = NEW.op_id) <> 'planned'))\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step of an op that left planned is never replaced');\n"
    "END"
)
"""With ``recursive_triggers`` off, ``INSERT OR REPLACE`` deletes the row it
replaces without running ``ledger_step_frozen_delete``: the insert itself
refuses to replace a step of an op that left planned."""
FROZEN_UPDATE_REPLACE_TRIGGER = (
    "CREATE TRIGGER ledger_step_frozen_update_replace BEFORE UPDATE ON ledger_step\n"
    "WHEN EXISTS (SELECT 1 FROM ledger_step AS prior\n"
    "             WHERE prior.id <> OLD.id\n"
    "               AND (prior.id = NEW.id OR (prior.op_id = NEW.op_id AND prior.seq = NEW.seq))\n"
    "               AND (SELECT state FROM ledger_op WHERE id = prior.op_id) <> 'planned')\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step of an op that left planned is never replaced');\n"
    "END"
)
"""``UPDATE OR REPLACE`` moving a step onto another step's id or
``(op_id, seq)`` deletes that step the same way."""
FROZEN_DELETE_TRIGGER = (
    "CREATE TRIGGER ledger_step_frozen_delete BEFORE DELETE ON ledger_step\n"
    "WHEN (SELECT state FROM ledger_op WHERE id = OLD.op_id) <> 'planned'\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step of an op that left planned is never deleted');\n"
    "END"
)
OP_FROZEN_DELETE_TRIGGER = (
    "CREATE TRIGGER ledger_op_frozen_delete BEFORE DELETE ON ledger_op\n"
    "WHEN OLD.state <> 'planned'\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'an op that left planned is never deleted');\n"
    "END"
)
"""Deleting the op would delete its steps by ``ON DELETE CASCADE``, after the
op row is gone and ``ledger_step_frozen_delete`` can no longer read its
state."""
OP_FROZEN_REPLACE_TRIGGER = (
    "CREATE TRIGGER ledger_op_frozen_replace BEFORE INSERT ON ledger_op\n"
    "WHEN EXISTS (SELECT 1 FROM ledger_op AS prior WHERE prior.id = NEW.id AND prior.state <> 'planned')\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'an op that left planned is never replaced');\n"
    "END"
)
OP_FROZEN_UPDATE_REPLACE_TRIGGER = (
    "CREATE TRIGGER ledger_op_frozen_update_replace BEFORE UPDATE ON ledger_op\n"
    "WHEN NEW.id IS NOT OLD.id\n"
    "  AND (OLD.state <> 'planned'\n"
    "       OR EXISTS (SELECT 1 FROM ledger_op AS prior WHERE prior.id = NEW.id AND prior.state <> 'planned'))\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'an op that left planned is never replaced');\n"
    "END"
)
"""With ``recursive_triggers`` off, ``INSERT OR REPLACE`` or ``UPDATE OR
REPLACE`` onto an op's id deletes that op, and its steps by cascade,
without running ``ledger_op_frozen_delete``."""
FROZEN_EDIT_TRIGGER = (
    "CREATE TRIGGER ledger_step_frozen_edit BEFORE UPDATE ON ledger_step\n"
    "WHEN ((SELECT state FROM ledger_op WHERE id = OLD.op_id) <> 'planned'\n"
    "      OR (SELECT state FROM ledger_op WHERE id = NEW.op_id) <> 'planned')\n"
    "  AND (NEW.id IS NOT OLD.id OR NEW.op_id IS NOT OLD.op_id OR NEW.seq IS NOT OLD.seq\n"
    "       OR NEW.file_ref IS NOT OLD.file_ref\n"
    "       OR NEW.action IS NOT OLD.action OR NEW.from_parent_id IS NOT OLD.from_parent_id\n"
    "       OR NEW.from_name IS NOT OLD.from_name OR NEW.to_parent_id IS NOT OLD.to_parent_id\n"
    "       OR NEW.to_name IS NOT OLD.to_name OR NEW.to_placement IS NOT OLD.to_placement\n"
    "       OR NEW.target_slot_id IS NOT OLD.target_slot_id OR NEW.required IS NOT OLD.required\n"
    "       OR NEW.compensates IS NOT OLD.compensates OR NEW.scope IS NOT OLD.scope)\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'a step keeps its plan once its op leaves planned');\n"
    "END"
)
NEVER_REPLANNED_TRIGGER = (
    "CREATE TRIGGER ledger_op_never_replanned BEFORE UPDATE OF state ON ledger_op\n"
    "WHEN OLD.state <> 'planned' AND NEW.state = 'planned'\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'an op that left planned never goes back to planned');\n"
    "END"
)
SLOT_RELEASE_TRIGGER = (
    "CREATE TRIGGER ledger_slot_release BEFORE DELETE ON episode_slot\n"
    "BEGIN\n"
    "  UPDATE cloud_file SET placement = 'gone', slot_id = NULL\n"
    "  WHERE slot_id = OLD.id AND placement = 'official';\n"
    "END"
)
"""SQLite runs it for a slot an ``ON DELETE CASCADE`` of its series deletes
too, before ``cloud_file.slot_id``'s ``SET NULL``: without it that SET NULL
would leave an official video with no slot, which the CHECK refuses."""
MEMBER_RELEASE_TRIGGER = (
    "CREATE TRIGGER ledger_member_release BEFORE DELETE ON slot_member\n"
    "WHEN OLD.file_ref IS NOT NULL\n"
    "BEGIN\n"
    "  UPDATE cloud_file SET placement = 'gone', slot_id = NULL\n"
    "  WHERE id = OLD.file_ref AND slot_id = OLD.slot_id AND placement = 'official' AND kind = 'video'\n"
    "    AND op_id IS NULL;\n"
    "END"
)
"""A deleted torrent deletes its members (``ON DELETE CASCADE``) and the
slot's ``active_member_id`` goes NULL: without this the member's official
video stayed official in the slot with no member, so the tidy took the
episode for occupied (the new release waited) while the version center had
no official video to replace (migration 0023). The file stays in the cloud;
the ledger only stops holding it, as ``ledger_slot_release`` does. A file an
op holds is left to that op."""

LEDGER_TRIGGERS = (
    FROZEN_ADD_TRIGGER, FROZEN_COMP_TRIGGER, FROZEN_REPLACE_TRIGGER, FROZEN_UPDATE_REPLACE_TRIGGER,
    FROZEN_DELETE_TRIGGER, FROZEN_EDIT_TRIGGER, NEVER_REPLANNED_TRIGGER, OP_FROZEN_DELETE_TRIGGER,
    OP_FROZEN_REPLACE_TRIGGER, OP_FROZEN_UPDATE_REPLACE_TRIGGER, SLOT_RELEASE_TRIGGER, MEMBER_RELEASE_TRIGGER,
)


def _checked(enum_class: type[enum.Enum], name: str) -> Enum:
    """A string column limited to the enum's values by a CHECK, as in 0020."""
    return Enum(
        enum_class, name=name, create_constraint=True, values_callable=lambda e: [x.value for x in e]
    )


def _plain(enum_class: type[enum.Enum]) -> Enum:
    return Enum(enum_class, values_callable=lambda e: [x.value for x in e])


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime, nullable=False, server_default=_NOW)


class TorrentManifest(Base):
    """The files one info-hash promises: from its ``.torrent`` (hash checked) or as the owner confirmed them."""

    __tablename__ = "torrent_manifest"

    info_hash: Mapped[str] = mapped_column(String, primary_key=True, nullable=False)
    source: Mapped[ManifestSource] = mapped_column(_checked(ManifestSource, "manifest_source"), nullable=False)
    root_name: Mapped[str] = mapped_column(String, nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = _created_at()


class ManifestEntry(Base):
    """One file of a manifest; padding files are never entries."""

    __tablename__ = "manifest_entry"
    __table_args__ = (
        PrimaryKeyConstraint("info_hash", "file_index"),
        UniqueConstraint("info_hash", "rel_path"),
    )

    info_hash: Mapped[str] = mapped_column(
        String, ForeignKey("torrent_manifest.info_hash", ondelete="CASCADE"), nullable=False
    )
    file_index: Mapped[int] = mapped_column(Integer, nullable=False)
    rel_path: Mapped[str] = mapped_column(String, nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[FileKind] = mapped_column(_checked(FileKind, "file_kind"), nullable=False)


class DownloadAttempt(Base):
    """One submit of a torrent to the cloud, into its own inbox folder.

    ``torrent_id`` becomes NULL when the torrent row is deleted (a card or a
    feed deleted): the attempt, its hash and its files stay in the ledger."""

    __tablename__ = "download_attempt"
    __table_args__ = (
        Index("uq_attempt_inbox_folder", "account_key", "inbox_folder_id", unique=True,
              sqlite_where=text("inbox_folder_id IS NOT NULL")),
        Index("uq_attempt_task", "account_key", "pikpak_task_id", unique=True,
              sqlite_where=text("pikpak_task_id IS NOT NULL")),
        Index("uq_attempt_live", "torrent_id", unique=True,
              sqlite_where=text("torrent_id IS NOT NULL AND state IN ('submitting','downloading','inventorying')")),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    torrent_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("torrent.id", ondelete="SET NULL"))
    info_hash: Mapped[str] = mapped_column(String, nullable=False)
    account_key: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[AttemptState] = mapped_column(_checked(AttemptState, "attempt_state"), nullable=False)
    inbox_folder_id: Mapped[Optional[str]] = mapped_column(String)
    pikpak_task_id: Mapped[Optional[str]] = mapped_column(String)
    root_file_id: Mapped[Optional[str]] = mapped_column(String)
    problem: Mapped[Optional[AttemptProblem]] = mapped_column(_plain(AttemptProblem))
    problem_detail: Mapped[Optional[str]] = mapped_column(String)
    next_check_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    legacy_rename_status: Mapped[Optional[str]] = mapped_column(String)
    legacy_save_path: Mapped[Optional[str]] = mapped_column(String)
    created_at: Mapped[datetime] = _created_at()
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    unwanted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    """The owner removed what it downloads while it was live: it has no
    torrent any more, and the files it ends with go to the trash."""


class LedgerOp(Base):
    """One owner decision or one automatic tidy, and how far it got."""

    __tablename__ = "ledger_op"
    __table_args__ = ({"sqlite_autoincrement": True},)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_key: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[OpKind] = mapped_column(_checked(OpKind, "op_kind"), nullable=False)
    trigger: Mapped[OpTrigger] = mapped_column(_checked(OpTrigger, "op_trigger"), nullable=False)
    attempt_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("download_attempt.id", ondelete="RESTRICT")
    )
    state: Mapped[OpState] = mapped_column(_checked(OpState, "op_state"), nullable=False)
    shown_slot_version: Mapped[Optional[int]] = mapped_column(Integer)
    prepared_folder_id: Mapped[Optional[str]] = mapped_column(String)
    recovery_folder_id: Mapped[Optional[str]] = mapped_column(String)
    error_code: Mapped[Optional[str]] = mapped_column(String)
    error_detail: Mapped[Optional[str]] = mapped_column(String)
    legacy_swap_id: Mapped[Optional[int]] = mapped_column(Integer)
    season_scope: Mapped[Optional[str]] = mapped_column(String)
    """The Season folder a PLACE may put files in, read again before it does:
    a ``legacy-fill``'s (``FillScope`` JSON), or a tidy's (each folder's ID
    to its path, ``op_kinds.folders_text``); None for any other op."""
    relocation: Mapped[Optional[str]] = mapped_column(String)
    """A ``relocate``'s from and to (``Relocation`` JSON, ``domain/relocate.py``);
    None for any other op."""
    created_at: Mapped[datetime] = _created_at()
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class CloudFile(Base):
    """One cloud file (one ``file_id`` per account) and what the ledger knows of it."""

    __tablename__ = "cloud_file"
    __table_args__ = (
        UniqueConstraint("account_key", "file_id"),
        CheckConstraint(
            "NOT (placement = 'official' AND kind = 'video') OR slot_id IS NOT NULL",
            name="official_video_has_slot",
        ),
        Index("uq_attempt_relpath", "attempt_id", "source_rel_path", unique=True,
              sqlite_where=text("attempt_id IS NOT NULL AND source_rel_path <> ''")),
        Index("uq_attempt_manifest", "attempt_id", "manifest_index", unique=True,
              sqlite_where=text("attempt_id IS NOT NULL AND manifest_index IS NOT NULL")),
        Index("uq_one_official_video", "slot_id", unique=True,
              sqlite_where=text("placement = 'official' AND kind = 'video'")),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_key: Mapped[str] = mapped_column(String, nullable=False)
    file_id: Mapped[str] = mapped_column(String, nullable=False)
    origin: Mapped[CloudOrigin] = mapped_column(_checked(CloudOrigin, "cloud_origin"), nullable=False)
    attempt_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("download_attempt.id", ondelete="RESTRICT")
    )
    manifest_index: Mapped[Optional[int]] = mapped_column(Integer)
    source_rel_path: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    size: Mapped[Optional[int]] = mapped_column(Integer)
    mime_type: Mapped[Optional[str]] = mapped_column(String)
    kind: Mapped[FileKind] = mapped_column(_checked(FileKind, "file_kind"), nullable=False)
    slot_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("episode_slot.id", ondelete="SET NULL")
    )
    edition_kind: Mapped[Optional[EditionKind]] = mapped_column(_plain(EditionKind))
    edition_label: Mapped[Optional[str]] = mapped_column(String)
    episode_note: Mapped[Optional[str]] = mapped_column(String)
    placement: Mapped[Placement] = mapped_column(_checked(Placement, "placement"), nullable=False)
    seen: Mapped[Seen] = mapped_column(
        _checked(Seen, "seen"), nullable=False, default=Seen.LIVE, server_default=Seen.LIVE.value
    )
    seen_parent_id: Mapped[Optional[str]] = mapped_column(String)
    seen_name: Mapped[Optional[str]] = mapped_column(String)
    seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    op_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("ledger_op.id", ondelete="SET NULL"))


class OfficialTarget(Base):
    """Who holds an official name in a Season folder: one slot per
    (account, folder, name stem), whichever rule or path override leads there."""

    __tablename__ = "official_target"
    __table_args__ = (
        PrimaryKeyConstraint("account_key", "season_folder_id", "stem_key"),
        Index("uq_official_target_current", "slot_id", unique=True, sqlite_where=text("state = 'current'")),
        Index("uq_official_target_reserved", "slot_id", unique=True, sqlite_where=text("state = 'reserved'")),
    )

    account_key: Mapped[str] = mapped_column(String, nullable=False)
    season_folder_id: Mapped[str] = mapped_column(String, nullable=False)
    stem_key: Mapped[str] = mapped_column(String, nullable=False)
    slot_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("episode_slot.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[TargetState] = mapped_column(_checked(TargetState, "target_state"), nullable=False)


class LedgerStep(Base):
    """One cloud change of an op; the op's steps' ``file_ref`` set is all it may touch.

    ``target_slot_id``: the slot the file belongs to once the step is
    verified (a step into an episode's Season folder or ``.versions/``).
    The step that puts a video there as ``official`` is where the slot
    switches to it. No foreign key: slot ids are never reused, and a step
    keeps its plan after its slot is deleted."""

    __tablename__ = "ledger_step"
    __table_args__ = (
        UniqueConstraint("op_id", "seq"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    op_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ledger_op.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    file_ref: Mapped[int] = mapped_column(
        Integer, ForeignKey("cloud_file.id", ondelete="RESTRICT"), nullable=False
    )
    action: Mapped[StepAction] = mapped_column(_checked(StepAction, "step_action"), nullable=False)
    from_parent_id: Mapped[Optional[str]] = mapped_column(String)
    from_name: Mapped[Optional[str]] = mapped_column(String)
    to_parent_id: Mapped[Optional[str]] = mapped_column(String)
    to_name: Mapped[Optional[str]] = mapped_column(String)
    to_placement: Mapped[Placement] = mapped_column(_checked(Placement, "step_placement"), nullable=False)
    target_slot_id: Mapped[Optional[int]] = mapped_column(Integer)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("1"))
    compensates: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("ledger_step.id"))
    state: Mapped[StepState] = mapped_column(
        _checked(StepState, "step_state"), nullable=False,
        default=StepState.PENDING, server_default=StepState.PENDING.value,
    )
    detail: Mapped[Optional[str]] = mapped_column(String)
    scope: Mapped[Optional[str]] = mapped_column(String)
    """JSON: what a PURGE step may touch, frozen when the op opened, for a
    file whose own rows (slot, member, rule) may go in that same turn."""


class LegacyBindCandidate(Base):
    """A cloud file that may be an old member's file. Grants nothing until the owner confirms it."""

    __tablename__ = "legacy_bind_candidate"
    __table_args__ = ({"sqlite_autoincrement": True},)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slot_member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("slot_member.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    candidate_file_id: Mapped[Optional[str]] = mapped_column(String)
    candidate_name: Mapped[Optional[str]] = mapped_column(String)
    candidate_size: Mapped[Optional[int]] = mapped_column(Integer)
    candidate_parent_id: Mapped[Optional[str]] = mapped_column(String)
    audit_state: Mapped[AuditState] = mapped_column(_checked(AuditState, "audit_state"), nullable=False)
    evidence_note: Mapped[Optional[str]] = mapped_column(String)
    audited_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=_NOW)


for _trigger in (FROZEN_ADD_TRIGGER, FROZEN_COMP_TRIGGER, FROZEN_REPLACE_TRIGGER, FROZEN_UPDATE_REPLACE_TRIGGER,
                 FROZEN_DELETE_TRIGGER, FROZEN_EDIT_TRIGGER):
    event.listen(LedgerStep.__table__, "after_create", DDL(_trigger).execute_if(dialect="sqlite"))
for _trigger in (NEVER_REPLANNED_TRIGGER, OP_FROZEN_DELETE_TRIGGER, OP_FROZEN_REPLACE_TRIGGER,
                 OP_FROZEN_UPDATE_REPLACE_TRIGGER):
    event.listen(LedgerOp.__table__, "after_create", DDL(_trigger).execute_if(dialect="sqlite"))
event.listen(CloudFile.__table__, "after_create", DDL(SLOT_RELEASE_TRIGGER).execute_if(dialect="sqlite"))
event.listen(SlotMember.__table__, "after_create", DDL(MEMBER_RELEASE_TRIGGER).execute_if(dialect="sqlite"))
