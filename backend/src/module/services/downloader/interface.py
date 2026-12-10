"""Abstract downloader interface and data models.

Defines the contract for downloader implementations (qBittorrent, PikPak, etc.)
using Protocol for structural subtyping.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Optional, Protocol

from module.domain.value_objects import OwnedTorrents, TrackedTorrent

RetireAction = Literal["trash", "delete"]


class DownloaderRefused(RuntimeError):
    """The downloader answered False to a delete: it did not do it, or not
    all of it (PikPak: the task delete failed, some files may be gone). The
    caller keeps its rows so the user sees what is left and can retry."""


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


@dataclass(frozen=True)
class FileIdentity:
    """One file directly in a folder, as a version swap names it.

    ``file_id`` and ``size`` are what the caller saw earlier; a downloader
    acts on the file only when the file at ``folder/name`` still matches them.
    ``owner_hash`` is the torrent whose download this file is, when the
    downloader can tell (``list_folder`` sets it); None when it cannot.
    ``complete`` is False while the file is still downloading (or being
    downloaded again after a recheck): its size is then only what the
    torrent announced, not what is on disk.
    """

    folder: str
    name: str
    file_id: Optional[str] = None
    size: Optional[int] = None
    owner_hash: Optional[str] = field(default=None, compare=False)
    complete: bool = field(default=True, compare=False)


@dataclass(frozen=True)
class DownloaderCapabilities:
    """What a downloader can do for a version swap: download a release again
    into a staging folder, and how it can remove one replaced file."""

    can_stage: bool
    retire_actions: frozenset[RetireAction]


class RetireOutcome(str, Enum):
    """Outcome of removing one file that a newer release replaced.

    * ``RETIRED``      — the file is in the recycle bin (or deleted for good).
    * ``ALREADY_GONE`` — no file had that name (a rerun after it was retired).
    * ``REFUSED``      — a guard did not hold; nothing was touched.
    * ``UNSUPPORTED``  — this downloader cannot remove one file safely.
    """

    RETIRED = "retired"
    ALREADY_GONE = "already_gone"
    REFUSED = "refused"
    UNSUPPORTED = "unsupported"


class StagingState(str, Enum):
    MISSING = "missing"
    DOWNLOADING = "downloading"
    READY = "ready"
    FAILED = "failed"


@dataclass(frozen=True)
class StagedTask:
    """The download one ``stage_torrent`` call created."""

    task_id: str
    file_id: Optional[str] = None


@dataclass(frozen=True)
class StagedStatus:
    """How far a staged download got. ``file`` is set only when ``READY``:
    one file, complete, directly in the staging folder."""

    state: StagingState
    task_id: Optional[str] = None
    file: Optional[FileIdentity] = None
    detail: str = ""


class DownloaderUnsupported(Exception):
    """The downloader cannot do this version-swap step at all."""


class DownloaderProtocol(Protocol):
    """Abstract protocol for downloader implementations.

    All methods are async and must be implemented by concrete downloaders
    (qBittorrent, PikPak, etc.).
    """

    capabilities: DownloaderCapabilities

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

        Raises when the downloader cannot answer: an empty map would say the
        downloader holds none of them, and the homepage cards keep their last
        scan instead (``services/card_status.py``).
        """
        ...

    async def list_folder(self, folder: str) -> list[FileIdentity]:
        """Every file directly in ``folder``, downloads in progress included,
        each with the torrent it belongs to when the downloader knows it.

        Empty when the folder does not exist. Raises when the downloader
        cannot answer, or ``DownloaderUnsupported``.
        """
        ...

    async def retire_file(
        self, torrent: TrackedTorrent, target: FileIdentity, action: RetireAction
    ) -> tuple[RetireOutcome, Optional[str]]:
        """Move the one file ``target`` names to the recycle bin
        (``action="trash"``) or delete it for good (``"delete"``).

        Acts only when ``target.folder`` is strictly below the base path and
        holds exactly one entry named ``target.name``, a file, with
        ``target.file_id`` and ``target.size`` when given. Never removes a
        folder or a download task. Returns the outcome and the id of the file
        it removed. Raises when the downloader cannot answer; a rerun
        converges from wherever the last one stopped.
        """
        ...

    async def stage_torrent(self, url: str, staging_folder: str) -> StagedTask:
        """Download ``url`` into ``staging_folder`` as a new task, leaving
        every task the account already holds for its hash alone.
        Raises ``DownloaderUnsupported`` when it cannot."""
        ...

    async def inspect_staged(
        self, staging_folder: str, torrent_hash: str, task_id: Optional[str] = None
    ) -> StagedStatus:
        """How the download of ``torrent_hash`` into ``staging_folder`` is
        doing: by ``task_id`` when given, else the task whose file is in
        that folder. ``MISSING`` when there is none."""
        ...

    async def place_file(
        self, source: FileIdentity, dest_folder: str, dest_name: str
    ) -> RenameOutcome:
        """Move ``source`` into ``dest_folder`` and name it ``dest_name``.

        ``OK`` also when it is already there under that name; ``CONFLICT``
        when another entry holds ``dest_name`` (nothing moved); ``ERROR`` when
        ``source`` cannot be found or the call failed.
        """
        ...

    async def cleanup_staging(
        self,
        staging_folder: str,
        task_id: Optional[str] = None,
        file_id: Optional[str] = None,
    ) -> None:
        """Remove what one swap staged: the file ``file_id`` when it is still
        in ``staging_folder``, the task ``task_id`` (never its files), then
        ``staging_folder`` and its parents when empty, below the base path.
        Logs and keeps anything it cannot remove."""
        ...
