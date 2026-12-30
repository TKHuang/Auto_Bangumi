"""Abstract downloader interface and data models.

Defines the contract for downloader implementations (qBittorrent, PikPak, etc.)
using Protocol for structural subtyping.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Optional, Protocol

from module.domain.value_objects import TrackedTorrent

RetireAction = Literal["trash", "delete"]

CATEGORY = "Bangumi"
"""The category every torrent AutoBangumi adds gets."""


class DownloaderRefused(RuntimeError):
    """A retire did not happen, or not all of it (the file may be gone). The
    caller keeps its rows and tries again."""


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
    task_id: str | None = None
    """PikPak: the offline task, for a torrent asked for by it."""

    @property
    def key(self) -> str:
        """``TrackedTorrent.key`` of the torrent it answers."""
        return self.task_id or self.hash.lower()


@dataclass(frozen=True)
class HeldFile:
    """One file of a torrent the downloader holds: its place in the
    ``.torrent`` (``index``, which no rename changes) and its path in the
    torrent's folder now."""

    index: int
    name: str
    size: int


@dataclass(frozen=True)
class HeldTorrent:
    """A torrent as the downloader holds it now."""

    hash: str
    folder: str
    complete: bool
    moving: bool
    """A move was accepted and has not landed: ``folder`` is still the old
    one."""
    files: tuple[HeldFile, ...]
    """Empty until a magnet's metadata arrived."""
    category: str = ""

    @property
    def paths(self) -> tuple[str, ...]:
        """The full path of each file."""
        return tuple(f"{self.folder}/{file.name}" for file in self.files)


@dataclass(frozen=True)
class Deleted:
    """What a delete of torrents with their files left behind."""

    held: frozenset[str] = frozenset()
    """The torrents still there, by lowercase hash."""
    shared: frozenset[str] = frozenset()
    """The files another torrent has too. A torrent with one of them went
    without any of its files."""
    there: frozenset[str] = frozenset()
    """The files still on the disk that no torrent has."""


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
    """How a downloader can remove one replaced file in a version swap."""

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


class DownloaderUnsupported(Exception):
    """The downloader cannot do this at all."""


class DownloaderProtocol(Protocol):
    """What every downloader does: sign in, and say where downloads stand.

    qBittorrent and PikPak implement it. Adding, renaming, moving and removing
    downloads is ``PathDownloaderProtocol``; with PikPak the file ledger does
    that, by file ID.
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

    async def torrents_info(
        self,
        tracked: Sequence[TrackedTorrent],
        status_filter: str | None = None,
        category: str | None = None,
        tag: str | None = None,
    ) -> list[TorrentInfo]:
        """Get information about torrents.

        Args:
            tracked: The torrents to report on, with their files. A
                downloader may return others too, without files, so callers
                match results by ``key``.
            status_filter: Filter by torrent state (e.g., "completed", "downloading").
            category: Filter by category name.
            tag: Filter by tag.

        Returns:
            List of TorrentInfo objects matching the filters.
        """
        ...

    async def get_hash_status_map(
        self, tracked: Sequence[TrackedTorrent], category: str | None = None
    ) -> dict[str, str]:
        """Get a mapping of torrents to their current state, as the
        downloader reports it (e.g. 'completed', 'error', 'downloading').

        Args:
            tracked: The torrents asked for, and where the database says
                their files are.
            category: Optional category/folder filter.

        Returns:
            Dict mapping ``TrackedTorrent.key`` to state string: the
            lowercase torrent hash, or with PikPak the task or file ID.

        Raises when the downloader cannot answer: an empty map would say the
        downloader holds none of them, and the homepage cards keep their last
        scan instead (``services/card_status.py``).
        """
        ...


class PathDownloaderProtocol(DownloaderProtocol, Protocol):
    """A downloader the app drives by torrent hash and file path: qBittorrent
    only (``factory.path_downloader``).
    """

    capabilities: DownloaderCapabilities

    async def add_torrents(
        self,
        urls: list[str],
        save_path: str,
    ) -> bool:
        """Ask the downloader to download ``urls`` (magnets or ``.torrent``
        links) into ``save_path``.

        False when it refused one (a magnet it already holds, a link that is
        none). True says only that it took them: it fetches a ``.torrent``
        afterwards, and that can fail. ``held_hashes`` says what is there.
        """
        ...

    async def held(self, hashes: Sequence[str]) -> dict[str, HeldTorrent]:
        """Those of ``hashes`` the downloader holds, in any state or
        category, by lowercase hash, each with its files. Raises when the
        downloader cannot answer.
        """
        ...

    async def original_names(self, torrent_hash: str) -> dict[int, str]:
        """The path each file has in the ``.torrent``, by index: what the
        release group named it, whatever it was renamed to since. Raises when
        the downloader cannot tell (not held, no metadata yet).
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

    async def torrents_delete(self, files: Mapping[str, Collection[str]]) -> Deleted:
        """Delete the torrents ``files`` names, each with its files (their
        full paths, as ``held`` says them). A file another torrent has is
        never deleted. Answers once all of it reads back gone, or after some
        seconds with what does not.
        """
        ...

    async def files_left(self, paths: Collection[str], *, going: bool) -> Optional[set[str]]:
        """Those of ``paths`` still on the disk that no torrent has. With
        ``going`` an earlier delete may still be taking them: it gets some
        seconds to. None when the downloader cannot look at the disk.
        """
        ...

    async def move_torrent(self, hashes: list[str], new_location: str) -> bool:
        """Move the torrents of ``hashes`` to the folder ``new_location``.

        False when one was left where it is because another file has the name
        of one of its files there. The others are on their way: the
        downloader answers before it moves them, and ``held`` says where they
        are. Raises when the downloader refused or cannot answer.
        """
        ...

    async def list_folder(self, folder: str) -> list[FileIdentity]:
        """Every file directly in ``folder``, downloads in progress included,
        each with the torrent it belongs to when the downloader knows it. A
        file of no torrent has no ``file_id`` and no ``size``; qBittorrent
        lists those from 5.0 on.

        Empty when the folder does not exist. Raises when the downloader
        cannot answer.
        """
        ...

    async def retire_file(
        self, torrent: TrackedTorrent, target: FileIdentity, action: RetireAction
    ) -> tuple[RetireOutcome, Optional[str]]:
        """Move the one file ``target`` names to the recycle bin
        (``action="trash"``) or delete it for good (``"delete"``).

        Acts only when ``target.folder`` is strictly below the base path and
        ``torrent``'s file there is named ``target.name``, with
        ``target.file_id`` and ``target.size`` when given. Never removes a
        folder. qBittorrent removes a file only with its torrent: it deletes
        ``torrent``'s download task together with the file, so it acts only
        on a single-file torrent and answers ``UNSUPPORTED`` for any other,
        and for an ``action`` outside ``capabilities``. Returns the outcome
        and the id of the file it removed. Raises when the downloader cannot
        answer; a rerun converges from wherever the last one stopped.
        """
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
