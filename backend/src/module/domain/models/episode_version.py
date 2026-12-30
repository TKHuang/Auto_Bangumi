"""Episode slots: one official name per episode, the releases that fit it, and swaps.

``EpisodeSlot`` owns which member is active, which one the user pinned and
which one started the slot's version line; each is one column, so a slot
cannot be "pinned" without a member. ``VersionSwap`` owns how far one switch
got and is the swap history. See ``module.domain.episode_versions`` for the
decisions over them.
"""

import enum
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from module.domain.editions import EditionKind
from module.domain.episode_versions import HoldReason
from module.domain.ledger_states import MemberBinding, MemberDisposition

from .base import Base, TimestampMixin, VersionMixin


class MemberFileState(str, enum.Enum):
    PENDING = "pending"
    READY = "ready"
    TRASHED = "trashed"
    MISSING = "missing"


class SwapTrigger(str, enum.Enum):
    AUTO_UPGRADE = "auto_upgrade"
    MANUAL_SWITCH = "manual_switch"
    FOLLOW_LATEST = "follow_latest"
    CONFLICT_RESOLVE = "conflict_resolve"
    MANUAL_ASSIGN = "manual_assign"


class SwapStep(str, enum.Enum):
    REQUESTED = "requested"
    FETCHING = "fetching"
    STAGED = "staged"
    OLD_RETIRED = "old_retired"
    PLACED = "placed"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


GONE_FILE_STATES = (MemberFileState.TRASHED, MemberFileState.MISSING)
FINISHED_SWAP_STEPS = (SwapStep.DONE, SwapStep.FAILED, SwapStep.CANCELLED)
_INFLIGHT_WHERE = "step NOT IN ('done', 'failed', 'cancelled')"


def _enum(enum_class: type[enum.Enum]) -> Enum:
    return Enum(enum_class, values_callable=lambda e: [x.value for x in e])


class EpisodeSlot(Base, TimestampMixin, VersionMixin):
    """One episode (or the movie) of a series season, named ``official_name`` plus an extension."""

    __tablename__ = "episode_slot"

    __table_args__ = (
        UniqueConstraint("series_id", "season", "episode_key", name="uq_slot_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    series_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("series.id", ondelete="CASCADE"), nullable=False
    )
    season: Mapped[int] = mapped_column(Integer, nullable=False)
    episode_key: Mapped[str] = mapped_column(String, nullable=False)
    official_name: Mapped[str] = mapped_column(String, nullable=False)
    active_member_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("slot_member.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )
    pinned_member_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("slot_member.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )
    lineage_member_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("slot_member.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )
    op_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("ledger_op.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )
    """The ledger op that is changing this episode now, if any."""


class SlotMember(Base, TimestampMixin, VersionMixin):
    """One file of one torrent that fits a slot; ``file_path`` is '' for a single-file torrent.

    ``cloud_file_id`` is the downloader's id of the file AutoBangumi put
    under the official name for this member (None until then, and again once
    that file is retired): the file stays this member's after the download
    task that made it is gone.

    ``file_ref`` is the member's ledger file once its id is known
    (``binding='verified'``); ``disposition`` is what the owner or the version
    rules decided for it. Migration 0020 sets both from the rows before it and
    never guesses a file for a member that had no id.

    ``torrent_id`` is None only for a file that already held the episode's
    official name, which the owner kept over a new download and the ledger
    took as the official video after reading it back
    (``services/name_holder.py``, migration 0024): no torrent brought it.
    """

    __tablename__ = "slot_member"

    __table_args__ = (
        UniqueConstraint("slot_id", "torrent_id", "file_path", name="uq_slot_member"),
        Index("ix_slot_member_torrent", "torrent_id"),
        Index("uq_member_file", "file_ref", unique=True, sqlite_where=text("file_ref IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slot_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("episode_slot.id", ondelete="CASCADE"), nullable=False
    )
    torrent_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("torrent.id", ondelete="CASCADE"), nullable=True
    )
    file_path: Mapped[str] = mapped_column(
        String, nullable=False, default="", server_default=""
    )
    release_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    version_marked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    title_key: Mapped[str] = mapped_column(String, nullable=False)
    episode_token: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    group_key: Mapped[str] = mapped_column(String, nullable=False)
    shape: Mapped[str] = mapped_column(String, nullable=False)
    file_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    file_state: Mapped[MemberFileState] = mapped_column(
        _enum(MemberFileState),
        nullable=False,
        default=MemberFileState.PENDING,
        server_default=MemberFileState.PENDING.value,
    )
    cloud_file_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    hold_reason: Mapped[Optional[HoldReason]] = mapped_column(
        _enum(HoldReason), nullable=True
    )
    hold_detail: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    file_ref: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("cloud_file.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )
    binding: Mapped[MemberBinding] = mapped_column(
        Enum(MemberBinding, name="member_binding", create_constraint=True,
             values_callable=lambda e: [x.value for x in e]),
        nullable=False,
        default=MemberBinding.UNVERIFIED,
        server_default=MemberBinding.UNVERIFIED.value,
    )
    edition_kind: Mapped[Optional[EditionKind]] = mapped_column(_enum(EditionKind), nullable=True)
    edition_label: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    disposition: Mapped[MemberDisposition] = mapped_column(
        Enum(MemberDisposition, name="member_disposition", create_constraint=True,
             values_callable=lambda e: [x.value for x in e]),
        nullable=False,
        default=MemberDisposition.KEPT,
        server_default=MemberDisposition.KEPT.value,
    )
    kept_current_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    """When the owner kept the official video over this release waiting in
    the inbox (``keep``): it leaves the prompt and the waiting count and
    stays in the inbox, to replace or reject later. Only an
    ``awaiting_owner`` member's counts; a take back clears it."""

    @property
    def file_gone(self) -> bool:
        """Its file is no longer in the Season folder, so nothing can switch
        to it until the owner downloads its torrent again."""
        return MemberFileState(self.file_state) in GONE_FILE_STATES


class VersionSwap(Base, TimestampMixin):
    """One switch of a slot to another member, and where it got to.

    ``staging_file_id`` is the id of the file it switches to, found by it and
    not by hash: the account may hold the same hash elsewhere. Only rows from
    when a release could be downloaded again hold a ``staging_task_id``.

    ``retired_action`` is how the replaced file was removed, fixed when its
    id is recorded. ``old_subtitles_retired`` is set once the replaced
    release's subtitles are retired in ``placed``, before the new release's
    subtitles take the official name, so a rerun never retires those.
    """

    __tablename__ = "version_swap"

    __table_args__ = (
        Index(
            "uq_swap_inflight",
            "slot_id",
            unique=True,
            sqlite_where=text(_INFLIGHT_WHERE),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slot_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("episode_slot.id", ondelete="CASCADE"), nullable=False
    )
    from_member_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("slot_member.id", ondelete="SET NULL"), nullable=True
    )
    to_member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("slot_member.id", ondelete="CASCADE"), nullable=False
    )
    trigger: Mapped[SwapTrigger] = mapped_column(_enum(SwapTrigger), nullable=False)
    step: Mapped[SwapStep] = mapped_column(
        _enum(SwapStep),
        nullable=False,
        default=SwapStep.REQUESTED,
        server_default=SwapStep.REQUESTED.value,
    )
    staged_path: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    staging_task_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    staging_file_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    retired_file_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    retired_action: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    old_subtitles_retired: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    error_code: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    error_detail: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
