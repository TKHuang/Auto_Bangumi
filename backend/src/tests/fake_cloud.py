"""An in-memory downloader for version-swap tests.

Folders hold files by name; a file carries the hash of the torrent that
downloaded it. ``retire_file`` keeps the same guards as PikPak (strictly below
the base path, one entry with the name, id and size match). Staged downloads
are tasks that a test finishes with ``finish_staged``. ``crash_on`` makes the
n-th call that changes the cloud raise right after it took effect, as a
process killed before it could record the result.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Optional

from module.concurrency.mutation import downloader_change, downloader_read
from module.conf import settings
from module.domain.value_objects import folder_below, folder_key
from module.services.downloader.interface import (
    DownloaderCapabilities,
    FileIdentity,
    RenameOutcome,
    RetireOutcome,
    StagedStatus,
    StagedTask,
    StagingState,
    TorrentFile,
    TorrentInfo,
)
from module.services.downloader.pikpak.tasks import extract_hash


class Crash(Exception):
    pass


@dataclass
class CloudFile:
    file_id: str
    folder: str
    name: str
    size: int
    torrent_hash: str
    state: str = "live"
    complete: bool = True


class FakeCloud:
    capabilities = DownloaderCapabilities(can_stage=True, retire_actions=frozenset({"trash", "delete"}))

    def __init__(self):
        self.files: dict[str, CloudFile] = {}
        self.tasks: dict[str, dict] = {}
        self.retired: list[tuple[str, str]] = []
        self.staged_urls: list[str] = []
        self.renames: list[tuple[str, str]] = []
        self.mutations = 0
        self.crash_at: Optional[int] = None
        self._next = 0

    def _id(self, prefix: str) -> str:
        self._next += 1
        return f"{prefix}{self._next}"

    def put(self, folder: str, name: str, torrent_hash: str, size: int = 1000) -> str:
        file_id = self._id("f")
        self.files[file_id] = CloudFile(file_id, folder_key(folder), name, size, torrent_hash.lower())
        return file_id

    def live(self, folder: str) -> dict[str, CloudFile]:
        key = folder_key(folder)
        return {f.name: f for f in self.files.values() if f.folder == key and f.state == "live"}

    def names(self, folder: str) -> list[str]:
        return sorted(self.live(folder))

    def finish_staged(self, task_id: str, name: str, size: int = 1000) -> str:
        task = self.tasks[task_id]
        file_id = self.put(task["folder"], name, task["hash"], size)
        task.update(phase="PHASE_TYPE_COMPLETE", file_id=file_id)
        return file_id

    def fail_staged(self, task_id: str) -> None:
        self.tasks[task_id]["phase"] = "PHASE_TYPE_ERROR"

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

    @downloader_change
    async def torrents_rename_file(self, torrent, old_path, new_path):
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
                owner_hash=f.torrent_hash, complete=f.complete,
            )
            for f in self.live(folder).values()
        ]

    @downloader_change
    async def retire_file(self, torrent, target, action):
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
        match.state = "trashed"
        self.retired.append((match.file_id, match.name))
        self._changed()
        if action == "delete":
            match.state = "gone"
            self._changed()
        return RetireOutcome.RETIRED, match.file_id

    @downloader_change
    async def stage_torrent(self, url, staging_folder):
        task_id = self._id("t")
        self.tasks[task_id] = {
            "id": task_id, "hash": extract_hash(url) or "", "folder": folder_key(staging_folder),
            "phase": "PHASE_TYPE_RUNNING", "file_id": None,
        }
        self.staged_urls.append(url)
        self._changed()
        return StagedTask(task_id=task_id)

    @downloader_read
    async def inspect_staged(self, staging_folder, torrent_hash, task_id=None):
        folder = folder_key(staging_folder)
        if task_id:
            task = self.tasks.get(task_id)
        else:
            task = next(
                (t for t in self.tasks.values() if t["hash"] == torrent_hash.lower() and t["folder"] == folder),
                None,
            )
        if task is None:
            return StagedStatus(StagingState.MISSING, task_id)
        if task["phase"] == "PHASE_TYPE_RUNNING":
            return StagedStatus(StagingState.DOWNLOADING, task["id"])
        if task["phase"] != "PHASE_TYPE_COMPLETE":
            return StagedStatus(StagingState.FAILED, task["id"], detail="task failed")
        file = self.files.get(task["file_id"])
        if file is None or file.state != "live" or file.folder != folder:
            return StagedStatus(StagingState.FAILED, task["id"], detail="staged file is gone")
        return StagedStatus(
            StagingState.READY, task["id"],
            file=FileIdentity(staging_folder, file.name, file.file_id, file.size),
        )

    @downloader_change
    async def place_file(self, source, dest_folder, dest_name):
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

    @downloader_change
    async def cleanup_staging(self, staging_folder, task_id=None, file_id=None):
        folder = folder_key(staging_folder)
        if task_id and task_id in self.tasks:
            file_id = file_id or self.tasks[task_id]["file_id"]
            del self.tasks[task_id]
        file = self.files.get(file_id) if file_id else None
        if file is not None and file.state == "live" and file.folder == folder:
            file.state = "trashed"

    def staging_has_files(self, slot_id: int) -> bool:
        base = settings.downloader.path.rstrip("/")
        return bool(self.live(posixpath.join(base, ".ab-staging", str(slot_id))))
