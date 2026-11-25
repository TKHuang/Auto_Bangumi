"""Abstract downloader interface and data models.

Defines the contract for downloader implementations (qBittorrent, PikPak, etc.)
using Protocol for structural subtyping.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from module.domain.value_objects import OwnedTorrents, TrackedTorrent


class RenameOutcome(str, Enum):
    """Outcome of a single rename request against the downloader.

    The renamer used to receive a bare ``bool`` here, which forced the PikPak
    adapter to lie ("name conflict" → ``True``) so the upper layer wouldn't
    delete the torrent. The DB then marked those files as renamed even though
    they were still sitting under their raw filenames in PikPak — silent data
    loss for any media-library scraper.

    A three-state outcome lets:
      * ``OK``       — renamer marks ``renamed_at`` and bumps the file count.
      * ``CONFLICT`` — renamer keeps the torrent unrenamed AND records the
                       collision so a UI can show it. Will not auto-retry.
      * ``ERROR``    — transient/unknown failure; renamer retries next tick.
    """

    OK = "ok"
    CONFLICT = "conflict"
    ERROR = "error"


@dataclass
class TorrentFile:
    """Represents a single file within a torrent."""

    name: str
    size: int
    path: str


@dataclass
class TorrentInfo:
    """Represents torrent metadata and status."""

    hash: str
    name: str
    state: str
    progress: float
    save_path: str
    size: int
    files: list[TorrentFile]


class DownloaderProtocol(Protocol):
    """Abstract protocol for downloader implementations.

    All methods are async and must be implemented by concrete downloaders
    (qBittorrent, PikPak, etc.).
    """

    async def auth(self) -> bool:
        """Authenticate with the downloader service.

        Returns:
            True if authentication successful, False otherwise.
        """
        ...

    async def check_host(self) -> bool:
        """Check if the downloader host is reachable and responsive.

        Returns:
            True if host is reachable, False otherwise.
        """
        ...

    async def add_torrents(
        self,
        urls: list[str] | None = None,
        save_path: str | None = None,
        torrent_files: list[bytes] | None = None,
        tracked: Sequence[TrackedTorrent] = (),
    ) -> bool:
        """Add torrents to the downloader.

        Args:
            urls: List of torrent URLs or magnet links.
            save_path: Directory to save downloaded files.
            torrent_files: List of torrent file contents (bytes).
            tracked: Where earlier downloads of these torrents were saved.

        Returns:
            True if torrents were added successfully, False otherwise.
        """
        ...

    async def torrents_info(
        self,
        tracked: Sequence[TrackedTorrent],
        status_filter: str | None = None,
        category: str | None = None,
        tag: str | None = None,
    ) -> list[TorrentInfo]:
        """Get information about torrents.

        Args:
            tracked: The torrents to report on. A downloader may return
                others too, so callers match results by hash.
            status_filter: Filter by torrent state (e.g., "completed", "downloading").
            category: Filter by category name.
            tag: Filter by tag.

        Returns:
            List of TorrentInfo objects matching the filters.
        """
        ...

    async def torrents_rename_file(
        self, torrent: TorrentInfo, old_path: str, new_path: str
    ) -> RenameOutcome:
        """Rename a file within a torrent.

        Args:
            torrent: The torrent, as ``torrents_info`` returned it.
            old_path: Current file path within the torrent.
            new_path: New file path.

        Returns:
            ``RenameOutcome.OK`` on success (or no-op when already named),
            ``RenameOutcome.CONFLICT`` when ``new_path`` is already taken by
            another file in the destination folder, or ``RenameOutcome.ERROR``
            for any other failure.
        """
        ...

    async def torrents_delete(
        self,
        hashes: list[str],
        tracked: OwnedTorrents,
        delete_files: bool = True,
    ) -> bool:
        """Delete torrents from the downloader.

        Args:
            hashes: List of torrent hashes to delete.
            tracked: Where the database says those torrents' files are, and
                whether a torrent's whole folder may be trashed with it.
            delete_files: If True, also delete downloaded files.

        Returns:
            True if deletion was successful, False otherwise.
        """
        ...

    async def move_torrent(
        self,
        hashes: list[str],
        tracked: OwnedTorrents,
        new_location: str,
    ) -> list[str] | None:
        """Move torrent to a new location.

        Args:
            hashes: List of torrent hashes to move.
            tracked: Where the database says those torrents' files are, and
                whether a torrent's whole folder may be moved with it.
            new_location: New save path for the torrents.

        Returns:
            The hashes whose tracked save path is now ``new_location``, so the
            caller can record it. A downloader that tracks its own paths
            (qBittorrent) returns []. None if the move failed.
        """
        ...

    async def held_hashes(self, hashes: Sequence[str]) -> set[str]:
        """Which of ``hashes`` the downloader already holds, in any state or
        category, as lowercase hashes.

        Raises when the downloader cannot answer: callers that roll back
        removes only hashes it did not hold before, and guessing "none" would
        remove the user's own tasks.
        """
        ...

    async def get_hash_status_map(
        self, tracked: Sequence[TrackedTorrent], category: str | None = None
    ) -> dict[str, str]:
        """Get a mapping of torrent hashes to their current state.

        Unlike held_hashes() which only returns hash presence,
        this method includes the downloader-reported state for each torrent
        (e.g. 'completed', 'error', 'downloading').

        Args:
            tracked: Where the database says the torrents' files are.
            category: Optional category/folder filter.

        Returns:
            Dict mapping lowercase torrent hash to state string.
        """
        ...
