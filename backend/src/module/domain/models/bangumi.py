"""Bangumi domain model (post-0008 lockdown).

Identity is driven by (series_id, mikan_subgroup_id) for Mikan-sourced rows
and (series_id, rss_id) for fallback rows. Display-side fields like
canonical_title, year, poster_url live on Series. The read properties
``title``, ``season``, ``year``, ``poster`` and ``save_path`` compute them from
``series`` and ``path_override``; callers must load ``Bangumi.series``.
"""

import enum
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Optional

from sqlalchemy import (
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from . import versioning
from .base import Base, TimestampMixin, VersionMixin

if TYPE_CHECKING:
    from .series import Series


class ReadOwed(str, enum.Enum):
    """Why a card still owes the first read of its own feed."""

    SUBSCRIBED = "subscribed"  # a filter that leaves nothing sends it to review
    ACTIVATED = "activated"  # the owner reviewed it: it stays on whatever the filter leaves


class Bangumi(Base, TimestampMixin, VersionMixin):
    __tablename__ = "bangumi"

    __table_args__ = (
        Index(
            "uq_bangumi_series_subgroup",
            "series_id", "mikan_subgroup_id",
            unique=True,
            sqlite_where=text("deleted = 0"),
        ),
        Index(
            "uq_bangumi_series_rss_fallback",
            "series_id", "rss_id",
            unique=True,
            sqlite_where=text(
                "mikan_subgroup_id IS NULL AND deleted = 0"
            ),
        ),
        Index(
            "uq_bangumi_mikan_url",
            "mikan_bangumi_url",
            unique=True,
            sqlite_where=text(
                "mikan_bangumi_url IS NOT NULL AND deleted = 0"
            ),
        ),
        # An id names one row forever (migration 0017).
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rss_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("rssitem.id"), nullable=True
    )
    series_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("series.id"), nullable=False, index=True
    )
    mikan_subgroup_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )

    # Subscription + filter behaviour
    group_name: Mapped[str] = mapped_column(
        String, nullable=False, default="Unknown"
    )
    dpi: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    subtitle: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    eps_collect: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    offset: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    filter: Mapped[str] = mapped_column(
        String, nullable=False, default="720,\\d+-\\d+"
    )
    rss_link: Mapped[str] = mapped_column(String, nullable=False, default="")
    read_owed: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    """A ``ReadOwed`` from the turn that subscribes or activates the card to
    the one that stores what its feed listed: a refresh reads it until then."""
    added: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    rule_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pending_review: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    global_filter_matches: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )

    # New v2 fields
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    path_override: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    observed_groups: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Canonical Mikan bangumi-page URL (e.g.
    # "https://mikanani.me/Home/Bangumi/3901#1243"). Populated when the
    # bangumi is resolved via the pending-resolution flow; lets later RSS
    # items for the same show short-circuit the parser/Mikan-resolver path.
    mikan_bangumi_url: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )

    series: Mapped["Series"] = relationship("Series", lazy="select")

    @property
    def title(self) -> str:
        return self.series.canonical_title or ""

    @property
    def season(self) -> int:
        return self.series.season if self.series.season is not None else 1

    @property
    def year(self) -> Optional[int]:
        return self.series.year

    @property
    def poster(self) -> Optional[str]:
        return self.series.poster_url

    @property
    def save_path(self) -> str:
        """``path_override`` when set, else ``<series.root_path>/Season N``."""
        if self.path_override:
            return self.path_override
        return str(PurePosixPath(self.series.root_path) / f"Season {self.season}")


versioning.install(Bangumi.__table__)
