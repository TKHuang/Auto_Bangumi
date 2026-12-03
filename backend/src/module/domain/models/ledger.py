"""The file ledger: one row per cloud file, the attempts that brought them,
the manifests that say what an attempt should hold, and the operations that
move them.

``cloud_file.placement`` is where AutoBangumi put a file (written only after
a read-back by file id shows it there); ``seen*`` is what the cloud last
showed. A ``ledger_op`` names every file it may touch in its steps before it
runs: two triggers freeze that set once the op leaves ``planned``, and let a
compensating step name only a file already in it. Migration
``0020_file_ledger`` creates the same tables, indexes and triggers.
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
    "  AND NOT EXISTS (SELECT 1 FROM ledger_step WHERE op_id = NEW.op_id AND file_ref = NEW.file_ref)\n"
    "BEGIN\n"
    "  SELECT RAISE(ABORT, 'compensation step may only reference an already-authorized file_ref');\n"
    "END"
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

    info_hash: Mapped[str] = mapped_column(String, primary_key=True)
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
    """One submit of a torrent to the cloud, into its own inbox folder."""

    __tablename__ = "download_attempt"
    __table_args__ = (
        Index("uq_attempt_inbox_folder", "account_key", "inbox_folder_id", unique=True,
              sqlite_where=text("inbox_folder_id IS NOT NULL")),
        Index("uq_attempt_task", "account_key", "pikpak_task_id", unique=True,
              sqlite_where=text("pikpak_task_id IS NOT NULL")),
        Index("uq_attempt_live", "torrent_id", unique=True,
              sqlite_where=text("state IN ('submitting','downloading','inventorying')")),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    torrent_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("torrent.id", ondelete="RESTRICT"), nullable=False
    )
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
    """One cloud change of an op; the op's steps' ``file_ref`` set is all it may touch."""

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
    to_placement: Mapped[Placement] = mapped_column(_plain(Placement), nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("1"))
    compensates: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("ledger_step.id"))
    state: Mapped[StepState] = mapped_column(
        _checked(StepState, "step_state"), nullable=False,
        default=StepState.PENDING, server_default=StepState.PENDING.value,
    )
    detail: Mapped[Optional[str]] = mapped_column(String)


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


for _trigger in (FROZEN_ADD_TRIGGER, FROZEN_COMP_TRIGGER):
    event.listen(LedgerStep.__table__, "after_create", DDL(_trigger).execute_if(dialect="sqlite"))
