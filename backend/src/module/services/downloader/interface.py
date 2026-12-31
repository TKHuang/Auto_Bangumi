"""Abstract downloader interface and data models.

Defines the contract for downloader implementations (qBittorrent, PikPak, etc.)
using Protocol for structural subtyping.
"""

import posixpath
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Literal, NamedTuple, Optional, Protocol

from module.domain.show_layout import is_video
from module.domain.value_objects import TrackedTorrent

RetireAction = Literal["trash", "delete"]

CATEGORY = "Bangumi"
"""The category every torrent AutoBangumi adds gets."""

PutIn = Mapping[str, Collection[str]]
"""By lowercase info-hash, the folders AutoBangumi named for that torrent
(``TorrentRepository.put_in``): with ``CATEGORY`` this says whose a torrent is
(``HeldTorrent.ours``)."""
NOWHERE: PutIn = MappingProxyType({})


class DownloaderRefused(RuntimeError):
    """A change did not happen, or not all of it (of a retire, the file may be
    gone). The caller keeps its rows and tries again."""


class LibraryAway(DownloaderRefused):
    """Files are not found, and the folder they belong in cannot be seen: its
    disk may not be mounted. That says nothing about the files, so the read
    has no answer and the change was not made. The caller writes nothing and
    asks again later."""

    def __init__(self, folder: str):
        super().__init__(f"qBittorrent shows nothing in {folder}; its disk may be away")
        self.folder = folder


class RenameOutcome(str, Enum):
    """Outcome of a single rename request against the downloader.

    The renamer used to receive a bare ``bool`` here, which forced the PikPak
    adapter to lie ("name conflict" → ``True``) so the upper layer wouldn't
    delete the torrent. The DB then marked those files as renamed even though
    they were still sitting under their raw filenames in PikPak — silent data
    loss for any media-library scraper.

    The outcomes, of a rename and of a move:
      * ``OK``       — renamer marks ``renamed_at`` and bumps the file count.
      * ``CONFLICT`` — renamer keeps the torrent unrenamed AND records the
                       collision so a UI can show it. Will not auto-retry.
      * ``SHARED``   — another torrent that may have written there names the
                       same file: nobody can tell whose content it is, and it
                       would be taken from both. Nothing was touched.
      * ``ERROR``    — transient/unknown failure; renamer retries next tick.
    """

    OK = "ok"
    CONFLICT = "conflict"
    SHARED = "shared"
    ERROR = "error"


class Moved(NamedTuple):
    """What became of the move of one torrent."""

    outcome: RenameOutcome
    taken: Optional[str] = None
    """With ``CONFLICT``: the name of one of its files, in the torrent, that
    another file has in the new folder."""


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


class Presence(str, Enum):
    """Whether a file is there. The disk says that; its torrent says only
    whose it is and whether it is complete: qBittorrent goes on listing a file
    it lost as complete.

    * ``THERE``  on the disk, and complete.
    * ``COMING`` its torrent still downloads it (or again after a recheck), or
                 moves it, or found a file missing when qBittorrent started
                 and was not rechecked since: whether it is whole is not known.
    * ``GONE``   its torrent is complete, and the file is not on the disk:
                 somebody deleted or moved it, or deselected it before it was
                 downloaded, so it never comes. Said only while the folder it
                 belongs in is seen: a disk that is not mounted raises
                 ``LibraryAway`` instead.
    * ``UNSEEN`` complete for its torrent, and not looked for: the downloader
                 cannot list a folder (qBittorrent before 5.0), or the torrent
                 is not AutoBangumi's. Good enough to move or name the file;
                 never enough to delete another one for it.
    """

    THERE = "there"
    COMING = "coming"
    GONE = "gone"
    UNSEEN = "unseen"


@dataclass(frozen=True)
class HeldFile:
    """One file of a torrent the downloader holds: its place in the
    ``.torrent`` (``index``, which no rename changes) and its path in the
    torrent's folder now."""

    index: int
    name: str
    size: int
    presence: Presence


@dataclass(frozen=True)
class HeldTorrent:
    """A torrent as the downloader holds it now."""

    hash: str
    folder: str
    complete: bool
    """It has all it is to have, without the files that are deselected, or
    all of it is gone. Whether a file is still there is that file's
    ``presence``."""
    moving: bool
    """A move was accepted and has not landed: ``folder`` is still the old
    one."""
    files: tuple[HeldFile, ...]
    """Empty until a magnet's metadata arrived."""
    ours: bool
    """AutoBangumi put it there: it is in its category, or in a folder it
    named for this very torrent. Else it is the owner's own, whatever its
    hash: nothing moves, renames, replaces or deletes it."""

    @property
    def paths(self) -> tuple[str, ...]:
        """The full path of each file."""
        return tuple(f"{self.folder}/{file.name}" for file in self.files)

    @property
    def videos(self) -> tuple[HeldFile, ...]:
        return tuple(file for file in self.files if is_video(file.name))

    def videos_of(self, official_name: str) -> tuple[HeldFile, ...]:
        """Its videos that may be the episode of that name: the one that has
        the name, else those directly in the folder, else all. A menu in a
        subfolder is not the episode."""
        named = tuple(file for file in self.videos if posixpath.splitext(file.name)[0] == official_name)
        return named or tuple(file for file in self.videos if "/" not in file.name) or self.videos


@dataclass(frozen=True)
class Deleted:
    """What a delete of torrents with their files left behind."""

    held: frozenset[str] = frozenset()
    """The torrents still there, by lowercase hash: qBittorrent did not delete
    them, or they were not as the caller wrote them down any more and it was
    not asked to. Look at them again."""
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
    ``shared``: another torrent in the folder may have written this very file
    too, so nobody can tell whose content it is.
    While ``presence`` is ``COMING`` the size is only what the torrent
    announced, not what is on disk.
    """

    folder: str
    name: str
    file_id: Optional[str] = None
    size: Optional[int] = None
    owner_hash: Optional[str] = field(default=None, compare=False)
    presence: Presence = field(default=Presence.UNSEEN, compare=False)
    shared: bool = field(default=False, compare=False)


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

    Every call that reads whether files are there, or changes some, raises
    ``LibraryAway`` when the folder they belong in cannot be seen.
    ``put_in`` says which torrents without AutoBangumi's category are its own.
    """

    capabilities: DownloaderCapabilities

    async def whole_folders(self, folders: Collection[str]) -> dict[str, str]:
        """Each of ``folders`` as the downloader names it: from its root, for
        one the settings give relative to the downloader's own default folder.
        Two folders are one only when these are equal (``same_folder``)."""
        ...

    async def add_torrent(self, url: str, save_path: str) -> bool:
        """Ask the downloader to download ``url`` (a magnet or a ``.torrent``
        link) into ``save_path``. One at a time: for several, qBittorrent does
        not say which it refused.

        False when it refused it (a magnet it already holds, a link that is
        none). True says only that it took it: it fetches a ``.torrent``
        afterwards, and that can fail. ``held_hashes`` says what is there.
        """
        ...

    async def held(self, hashes: Sequence[str], put_in: PutIn = NOWHERE) -> dict[str, HeldTorrent]:
        """Those of ``hashes`` the downloader holds, in any state or
        category, by lowercase hash, each with its files, whether each is
        there and whether the torrent is AutoBangumi's. Raises when the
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
        self, torrent: TorrentInfo, old_path: str, new_path: str, put_in: PutIn = NOWHERE
    ) -> RenameOutcome:
        """Rename a file within a torrent.

        Args:
            torrent: The torrent, as ``torrents_info`` returned it.
            old_path: Current file path within the torrent.
            new_path: New file path.
            put_in: The folders named for the torrents that may still have
                the name of a file that is gone.

        Returns:
            ``RenameOutcome.OK`` on success (or no-op when already named),
            ``RenameOutcome.CONFLICT`` when ``new_path`` is already taken by
            another file in the destination folder, ``RenameOutcome.SHARED``
            when another torrent may have written the file, or
            ``RenameOutcome.ERROR`` for any other failure, a file that is gone
            included. A name only a file that is gone still has in a torrent
            of AutoBangumi's is free.
        """
        ...

    async def torrents_delete(self, files: Mapping[str, Collection[str]], put_in: PutIn = NOWHERE) -> Deleted:
        """Delete the torrents ``files`` names, each with its files (their
        full paths, as ``held`` says them). A file another torrent has is
        never deleted. Right before the delete each torrent is looked at once
        more: one that is not AutoBangumi's by then, or has a file at a path
        ``files`` does not name, stays, and is told in ``Deleted.held``.
        Answers once all of it reads back gone, or after some seconds with
        what does not.
        """
        ...

    async def files_left(self, paths: Collection[str], *, going: bool) -> Optional[set[str]]:
        """Those of ``paths`` still on the disk that no torrent has. With
        ``going`` an earlier delete may still be taking them: it gets some
        seconds to. None when the downloader cannot look at the disk.
        """
        ...

    async def move_torrent(
        self, hashes: list[str], new_location: str, put_in: PutIn = NOWHERE
    ) -> dict[str, Moved]:
        """Move the torrents of ``hashes`` to the folder ``new_location``, and
        say what became of each the downloader holds, by lowercase hash.

        ``OK``: it is there or on its way; the downloader answers before it
        moves them, and ``held`` says where they are. ``CONFLICT``: another
        file has the name of one of its files there, in that folder or in one
        below (``Moved.taken`` says which). ``SHARED``: another
        torrent may have written one of its files. ``ERROR``: it is not
        AutoBangumi's. These stay where they are. Raises when the downloader
        refused or cannot answer.
        """
        ...

    async def list_folder(self, folder: str) -> list[FileIdentity]:
        """Every file directly in ``folder``, downloads in progress included,
        each with the torrent it belongs to when the downloader knows it. A
        file that is gone from the disk is not listed, whatever its torrent
        says (``held`` tells it as ``GONE``). A file of no torrent has no
        ``file_id`` and no ``size``; qBittorrent lists those from 5.0 on.

        Empty when the folder does not exist. Raises when the downloader
        cannot answer.
        """
        ...

    async def retire_file(
        self, torrent: TrackedTorrent, target: FileIdentity, action: RetireAction, instead: FileIdentity
    ) -> tuple[RetireOutcome, Optional[str]]:
        """Move the release whose video ``target`` names, that video and the
        other files of its torrent, to the recycle bin (``action="trash"``)
        or delete it for good (``"delete"``), while ``instead``, the video
        that takes its place, is ``THERE`` and no other torrent's too: looked
        at right before, as the last thing.

        Acts only when ``target.folder`` is strictly below the base path and
        ``torrent``'s only video is there under ``target.name``, with
        ``target.file_id`` and ``target.size`` when given. qBittorrent
        deletes ``torrent``'s download task with it. ``UNSUPPORTED`` for a
        torrent with several videos or none, and for an ``action`` outside
        ``capabilities``. Returns the outcome and the id of the file it
        removed. Raises when the downloader cannot answer, and
        ``DownloaderRefused`` when ``instead`` is not there; a rerun
        converges from wherever the last one stopped.
        """
        ...

    async def place_file(
        self, source: FileIdentity, dest_folder: str, dest_name: str, put_in: PutIn = NOWHERE
    ) -> RenameOutcome:
        """Move ``source`` into ``dest_folder`` and name it ``dest_name``.

        ``OK`` also when it is already there under that name; ``CONFLICT``
        when another entry holds ``dest_name``, ``SHARED`` when another
        torrent may have written ``source`` (nothing moved); ``ERROR`` when
        ``source`` cannot be found or the call failed.
        """
        ...
