"""An in-memory downloader for version-swap tests.

Folders hold files by name; a file carries the hash of the torrent that
downloaded it. ``retire_file`` keeps the same guards as qBittorrent's
(strictly below the base path, one entry with the name, id and size match,
one video in the torrent) and takes the torrent's other files along.
``crash_on`` makes the n-th call that changes the cloud raise right after it
took effect, as a process killed before it could record the result.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from module.concurrency.mutation import downloader_change, downloader_read
from module.conf import settings
from module.domain.value_objects import folder_below, folder_key
from module.services.downloader.interface import (
    NOWHERE,
    DownloaderCapabilities,
    DownloaderRefused,
    FileIdentity,
    HeldFile,
    HeldTorrent,
    Moved,
    Presence,
    RenameOutcome,
    RetireOutcome,
    TorrentFile,
    TorrentInfo,
)


class Crash(Exception):
    pass


@dataclass
class CloudFile:
    file_id: str
    folder: str
    name: str
    size: int
    torrent_hash: str
    first_name: str
    """What the ``.torrent`` calls it."""
    state: str = "live"
    complete: bool = True

    @property
    def presence(self) -> Presence:
        return Presence.THERE if self.complete else Presence.COMING


class FakeCloud:
    capabilities = DownloaderCapabilities(retire_actions=frozenset({"trash", "delete"}))

    def __init__(self):
        self.files: dict[str, CloudFile] = {}
        self.retired: list[tuple[str, str]] = []
        self.renames: list[tuple[str, str]] = []
        self.mutations = 0
        self.crash_at: Optional[int] = None
        self._next = 0

    def put(
        self, folder: str, name: str, torrent_hash: str, size: int = 1000, *, first_name: Optional[str] = None
    ) -> str:
        """``first_name``: the name the release group gave a file that was
        renamed since."""
        self._next += 1
        file_id = f"f{self._next}"
        self.files[file_id] = CloudFile(
            file_id, folder_key(folder), name, size, torrent_hash.lower(), first_name or name)
        return file_id

    def live(self, folder: str) -> dict[str, CloudFile]:
        key = folder_key(folder)
        return {f.name: f for f in self.files.values() if f.folder == key and f.state == "live"}

    def names(self, folder: str) -> list[str]:
        return sorted(self.live(folder))

    def crash_on(self, nth: int) -> None:
        self.mutations, self.crash_at = 0, nth

    def _changed(self) -> None:
        self.mutations += 1
        if self.crash_at is not None and self.mutations == self.crash_at:
            raise Crash(f"crash after change #{self.mutations}")

    @downloader_read
    async def torrents_info(self, tracked, status_filter=None, category=None, tag=None):
        infos = []
        for torrent in tracked:
            files = [
                f for f in self.live(torrent.save_path).values()
                if f.torrent_hash == torrent.hash.lower()
            ]
            if files:
                infos.append(TorrentInfo(
                    hash=torrent.hash.lower(), name=files[0].name, state="completed",
                    progress=1.0, save_path=torrent.save_path, size=0,
                    files=[TorrentFile(name=f.name, size=f.size, path=f.name) for f in files],
                ))
        return infos

    def _of(self, torrent_hash: str) -> list[CloudFile]:
        """The files of one torrent, in the order they were put."""
        return [f for f in self.files.values() if f.state == "live" and f.torrent_hash == torrent_hash.lower()]

    @downloader_read
    async def whole_folders(self, folders):
        return {folder: folder for folder in folders}

    @downloader_read
    async def held(self, hashes, put_in=NOWHERE):
        found = {}
        for torrent_hash in {h.lower() for h in hashes}:
            files = self._of(torrent_hash)
            if files:
                found[torrent_hash] = HeldTorrent(
                    hash=torrent_hash, folder=files[0].folder, complete=all(f.complete for f in files),
                    moving=False,
                    files=tuple(HeldFile(i, f.name, f.size, f.presence) for i, f in enumerate(files)),
                    ours=True,
                )
        return found

    @downloader_read
    async def held_hashes(self, hashes):
        return {h.lower() for h in hashes if self._of(h)}

    @downloader_read
    async def original_names(self, torrent_hash):
        return {i: f.first_name for i, f in enumerate(self._of(torrent_hash))}

    @downloader_change
    async def move_torrent(self, hashes, new_location, put_in=NOWHERE):
        moved = {}
        for torrent_hash in hashes:
            files = self._of(torrent_hash)
            if taken := {f.name for f in files if f.folder != folder_key(new_location)} & set(self.live(new_location)):
                moved[torrent_hash] = Moved(RenameOutcome.CONFLICT, min(taken))
                continue
            for file in files:
                file.folder = folder_key(new_location)
            moved[torrent_hash] = Moved(RenameOutcome.OK)
        self._changed()
        return moved

    @downloader_change
    async def torrents_rename_file(self, torrent, old_path, new_path, put_in=NOWHERE):
        files = self.live(torrent.save_path)
        source = files.get(old_path)
        if source is None:
            return RenameOutcome.OK if new_path in files else RenameOutcome.ERROR
        if new_path in files:
            return RenameOutcome.CONFLICT
        source.name = new_path
        self.renames.append((old_path, new_path))
        self._changed()
        return RenameOutcome.OK

    @downloader_read
    async def list_folder(self, folder):
        return [
            FileIdentity(
                folder=folder, name=f.name, file_id=f.file_id, size=f.size,
                owner_hash=f.torrent_hash, presence=f.presence,
            )
            for f in self.live(folder).values()
        ]

    @downloader_change
    async def retire_file(self, torrent, target, action, instead):
        if not folder_below(settings.downloader.path, target.folder):
            return RetireOutcome.REFUSED, None
        match = self.live(target.folder).get(target.name)
        if match is None:
            if action == "delete" and target.file_id in self.files:
                gone = self.files[target.file_id]
                if gone.state == "trashed":
                    gone.state = "gone"
                    self._changed()
                    return RetireOutcome.RETIRED, gone.file_id
            return RetireOutcome.ALREADY_GONE, None
        if (target.file_id and match.file_id != target.file_id) or (
            target.size is not None and match.size != target.size
        ):
            return RetireOutcome.REFUSED, None
        release = [match, *(f for f in self._of(match.torrent_hash) if f is not match)]
        if sum(f.name.endswith((".mp4", ".mkv")) for f in release) != 1:
            return RetireOutcome.UNSUPPORTED, None
        new = self.live(instead.folder).get(instead.name)
        if new is None or not new.complete:
            raise DownloaderRefused(f"{instead.name} is not there")
        for file in release:
            file.state = "trashed"
            self.retired.append((file.file_id, file.name))
        self._changed()
        if action == "delete":
            for file in release:
                file.state = "gone"
            self._changed()
        return RetireOutcome.RETIRED, match.file_id

    @downloader_change
    async def place_file(self, source, dest_folder, dest_name, put_in=NOWHERE):
        file = self.files.get(source.file_id) if source.file_id else self.live(source.folder).get(source.name)
        if file is None or file.state != "live":
            return RenameOutcome.ERROR
        occupant = self.live(dest_folder).get(dest_name)
        if occupant is not None:
            return RenameOutcome.OK if occupant.file_id == file.file_id else RenameOutcome.CONFLICT
        if file.folder != folder_key(dest_folder):
            file.folder = folder_key(dest_folder)
            self._changed()
        file.name = dest_name
        self._changed()
        return RenameOutcome.OK
