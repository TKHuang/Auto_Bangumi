"""Torrent domain model."""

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
from sqlalchemy.orm import Mapped, mapped_column, validates

from .base import Base, TimestampMixin, VersionMixin


def normalize_hash(value: Optional[str]) -> Optional[str]:
    """Canonical info-hash form for storage and lookup.

    Different sources hand us mixed-case BitTorrent hashes (qBittorrent
    returns lowercase, some Mikan feeds emit uppercase, manual paste in the
    UI may be either). The DB UNIQUE ``(hash, bangumi_id)`` constraint and
    every ``hash == ?`` lookup is case-sensitive in SQLite, so without
    normalization we end up with two rows for the same torrent.
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return stripped
    return stripped.lower()


class TorrentState(str, enum.Enum):
    """Torrent lifecycle states.

    Note: Most states are unused (all records default to PENDING).
    Real-time status comes from downloader API queries.
    EXCLUDED is actively used to mark manually-excluded sentinel rows
    that exist solely to prevent cronjob re-downloads.
    QUEUED marks a PikPak row the owner asked to download (Download, or a
    collection's download again): a refused send of a collection then waits
    for the owner instead of the next refresh.
    Any query returning user-visible torrents must filter state != EXCLUDED.
    """

    PENDING = "pending"
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    RENAMING = "renaming"
    RENAMED = "renamed"
    ERROR = "error"
    STALE = "stale"
    MISSING = "missing"
    EXCLUDED = "excluded"


class RenameStatus(str, enum.Enum):
    """Outcome of the latest rename attempt for this torrent.

    Distinct from ``state`` (lifecycle) and ``renamed_at`` (timestamp). The
    renamer transitions through these:

      * ``PENDING``  — to be named. ``renamed_at`` says whether it is there
                       to watch: NULL is not; a time is named and playable,
                       but for an older title, season or offset of its rule.
      * ``DONE``     — nothing is left to do: the files are in place under
                       their names, or the release has none any more (a
                       newer one replaced it, the owner put it away or let
                       it go; its slot member says so).
      * ``STANDBY``  — the file is there under its own name and another
                       release has the episode. It is decided again only
                       once a switch, an edit or a new release asks, or the
                       episode has no file in use.
      * ``CONFLICT`` — at least one file collided with an existing name in
                       the destination folder. ``rename_conflict_target``
                       holds the contested filename so the UI can show it
                       and the user can decide what to do (delete one of
                       the duplicates, rename with a quality suffix, etc.).
                       It is not tried again by itself; the user must act.
                       With a ``rename_error`` it is not the name of the
                       video that is in the way: ``NOT_HELD``, ``OWNERS``,
                       ``FILE_GONE``, ``SHARED``, or ``SUBTITLE`` (the video
                       is in place).
      * ``ERROR``    — the rename failed for another reason; ``rename_error``
                       holds why (``RenameError``). The renamer retries it
                       on every tick, and the WebUI lists it with the
                       reason until a rename succeeds.
    """

    PENDING = "pending"
    DONE = "done"
    STANDBY = "standby"
    CONFLICT = "conflict"
    ERROR = "error"


class RenameError(str, enum.Enum):
    """Why the latest rename of a torrent failed (``rename_error``)."""

    NO_MEDIA = "no_media"  # the downloader lists no video file for it
    UNPARSED = "unparsed"  # no episode number could be read from its names
    DOWNLOADER = "downloader"  # the downloader refused or failed the rename
    MOVE = "move"  # the downloader did not move it to the show's folder
    SUBTITLE = "subtitle"  # the video is in place, a subtitle beside it has not got its name
    NOT_HELD = "not_held"  # the downloader has the torrent no more: its file stays where it was
    OWNERS = "owners"  # the downloader has it as a torrent of the owner's own, which nothing touches
    SAME_FILE = "same_file"  # another torrent may have written the same file: nobody can tell whose content it is
    FILE_GONE = "file_gone"  # the downloader has the torrent, and a video of it is not on the disk
    SHARED = "shared"  # a card of another show has this very torrent and names its files


class Torrent(Base, TimestampMixin, VersionMixin):
    """Torrent entity.

    Represents a torrent file associated with a bangumi episode.
    """

    __tablename__ = "torrent"

    __table_args__ = (
        UniqueConstraint(
            "hash",
            "bangumi_id",
            name="uq_torrent_hash_bangumi",
        ),
        Index(
            "uq_torrent_hash_unbound",
            "hash",
            unique=True,
            sqlite_where=text("hash IS NOT NULL AND bangumi_id IS NULL"),
        ),
        Index("ix_torrent_bangumi_state", "bangumi_id", "state"),
        Index("ix_torrent_rss_id", "rss_id"),
        # An id names one torrent row forever (migration 0017).
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bangumi_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("bangumi.id"), nullable=True
    )
    rss_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("rssitem.id"), nullable=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False, default="")
    url: Mapped[str] = mapped_column(
        String, nullable=False, default="https://example.com/torrent"
    )
    homepage: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    hash: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    state: Mapped[TorrentState] = mapped_column(
        Enum(TorrentState, values_callable=lambda e: [x.value for x in e]),
        nullable=False, default=TorrentState.PENDING,
        server_default=TorrentState.PENDING.value,
    )
    downloaded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    held: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    """Whether qBittorrent has the torrent for this row: True since it was
    seen there; False once a decision says that it is not this row's; NULL
    while nobody looked. One a decision took away (another release replaced it,
    or was kept over it: ``was_put_away``) says ``downloaded`` still, so that
    nothing sends it again, and nothing settles, counts or hands it over until
    it is downloaded again. One that only waits says False when the card that
    had the torrent went and left it to the owner, until its own card is on."""
    picked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    """The owner chose this very release, so its rule's filter does not drop it."""
    renamed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    """Since when an episode of it is there to watch; NULL before, and again
    once the settle finds none of its videos. Of a release of one episode the
    slot says whether it is the one to watch."""
    renamed_file_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    """How many of its videos have their names: 0 once all of them are gone,
    NULL while the download was never seen in place (``was_named``)."""
    rename_status: Mapped[RenameStatus] = mapped_column(
        Enum(RenameStatus, values_callable=lambda e: [x.value for x in e]),
        nullable=False,
        default=RenameStatus.PENDING,
        server_default=RenameStatus.PENDING.value,
    )
    rename_conflict_target: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    rename_error: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    pikpak_cloud_path: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    """The folder it was sent to, then the one it was last seen in."""
    moving_to: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    """qBittorrent: the folder the settle is about to have it moved to, until
    it is seen there. Both name where AutoBangumi put the torrent."""
    pikpak_task_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    mikan_bangumi_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    mikan_subgroup_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    @validates("hash")
    def _normalize_hash(self, _key: str, value: Optional[str]) -> Optional[str]:
        return normalize_hash(value)

    @property
    def was_put_away(self) -> bool:
        """A decision took its torrent away (``held``)."""
        return self.downloaded and self.held is False

    @property
    def was_named(self) -> bool:
        """Its files were in place once, whether any is still there or not."""
        return self.renamed_at is not None or self.renamed_file_count is not None
