"""One file at a time, for version swaps: list a folder, retire one file,
stage a release in its own folder, and put a staged file in place.

Nothing here deletes an offline task's files or a folder the caller named:
a file is removed only by its own id, after its folder, name, kind, id and
size all matched (``retire_file``). A staged download is a new task in its
own folder (``stage_torrent``), so the tasks the account already holds for
the hash stay as they are.
"""

from __future__ import annotations

import logging
from typing import Optional

from ....conf import settings
from ....domain.value_objects import folder_below
from ..interface import (
    FileIdentity,
    RenameOutcome,
    RetireAction,
    RetireOutcome,
    StagedStatus,
    StagedTask,
    StagingState,
)
from .cloud_fs import FILE_GONE, FILE_KIND, FILE_LIVE, FILE_TRASHED, CloudFs
from .session import PikPakSession, retry_briefly
from .tasks import OfflineTasks, task_hash

logger = logging.getLogger(__name__)

_DOWNLOADING_PHASES = ("PHASE_TYPE_PENDING", "PHASE_TYPE_RUNNING")
_PHASE_RANK = {"PHASE_TYPE_COMPLETE": 0, "PHASE_TYPE_RUNNING": 1, "PHASE_TYPE_PENDING": 2}


def entry_size(entry: dict) -> Optional[int]:
    try:
        return int(entry.get("size"))
    except (TypeError, ValueError):
        return None


def _identity(folder: str, entry: dict, owner_hash: Optional[str] = None) -> FileIdentity:
    """A listed file; ``complete`` unless PikPak says it is still downloading
    (an entry's ``phase`` other than complete)."""
    return FileIdentity(
        folder=folder,
        name=entry.get("name", ""),
        file_id=entry.get("id"),
        size=entry_size(entry),
        owner_hash=owner_hash,
        complete=entry.get("phase", "PHASE_TYPE_COMPLETE") == "PHASE_TYPE_COMPLETE",
    )


class SingleFiles:
    def __init__(self, session: PikPakSession, fs: CloudFs, tasks: OfflineTasks):
        self._session = session
        self._client = session.client
        self._fs = fs
        self._tasks = tasks

    async def list_folder(self, folder: str) -> list[FileIdentity]:
        """The files in ``folder``; a file's owner is the hash of the offline
        task whose file it is (None once that task is gone)."""
        entries = await self._fs.direct_entries(folder)
        files = [e for e in entries or [] if e.get("kind") == FILE_KIND and e.get("id")]
        owners = {
            task.get("file_id"): task_hash(task)
            for task in (await self._tasks.get_all() if files else [])
            if task.get("file_id")
        }
        return [_identity(folder, entry, owners.get(entry["id"])) for entry in files]

    async def retire_file(
        self, target: FileIdentity, action: RetireAction
    ) -> tuple[RetireOutcome, Optional[str]]:
        if not folder_below(settings.downloader.path, target.folder):
            logger.warning(f"[PikPak] Refusing to retire outside the base path: {target}")
            return RetireOutcome.REFUSED, None
        if not target.name or "/" in target.name:
            return RetireOutcome.REFUSED, None
        self._fs.invalidate_path_cache_older_than()
        entries = await self._fs.direct_entries(target.folder)
        matches = [entry for entry in entries or [] if entry.get("name") == target.name]
        if not matches:
            return await self._finish_gone(target, action)
        if len(matches) != 1:
            logger.warning(f"[PikPak] Refusing to retire: {len(matches)} entries named {target.name!r}")
            return RetireOutcome.REFUSED, None
        entry = matches[0]
        file_id = entry.get("id")
        if (
            entry.get("kind") != FILE_KIND
            or not file_id
            or (target.file_id is not None and file_id != target.file_id)
            or (target.size is not None and entry_size(entry) != target.size)
        ):
            logger.warning(f"[PikPak] Refusing to retire: {target} does not match {entry}")
            return RetireOutcome.REFUSED, None
        await self._client.delete_to_trash(ids=[file_id])
        logger.info(f"[PikPak] Moved {target.folder}/{target.name} to the recycle bin")
        if action == "delete":
            await self._delete_forever(file_id)
        return RetireOutcome.RETIRED, file_id

    async def _finish_gone(
        self, target: FileIdentity, action: RetireAction
    ) -> tuple[RetireOutcome, Optional[str]]:
        if action == "delete" and target.file_id:
            status, _ = await self._fs.file_status(target.file_id)
            if status == FILE_TRASHED:
                await self._delete_forever(target.file_id)
                return RetireOutcome.RETIRED, target.file_id
        return RetireOutcome.ALREADY_GONE, None

    async def _delete_forever(self, file_id: str) -> None:
        """Delete ``file_id`` for good. PikPak answers 200 however often it
        is asked, so this reads the file again and raises unless it is gone."""
        await self._client.delete_forever(ids=[file_id])
        status, _ = await self._fs.file_status(file_id)
        if status != FILE_GONE:
            raise RuntimeError(f"PikPak still has file {file_id} after deleting it ({status})")
        logger.info(f"[PikPak] Deleted file {file_id} for good")

    async def stage_torrent(self, url: str, staging_folder: str) -> StagedTask:
        await self._session.ensure_valid_token()
        folder_id = await self._fs.get_or_create_folder(staging_folder)
        if not folder_id:
            raise RuntimeError(f"Failed to create staging folder: {staging_folder}")
        result = await self._client.offline_download(file_url=url, parent_id=folder_id)
        task = (result or {}).get("task") or {}
        self._tasks.invalidate()
        task_id = task.get("id")
        if not task_id:
            raise RuntimeError(f"PikPak returned no task for the staged download: {result}")
        logger.info(f"[PikPak] Staged {url[:60]}... into {staging_folder} as task {task_id}")
        return StagedTask(task_id=task_id, file_id=task.get("file_id") or None)

    async def inspect_staged(
        self, staging_folder: str, torrent_hash: str, task_id: Optional[str] = None
    ) -> StagedStatus:
        self._fs.invalidate_path_cache()
        folder_id = await self._fs.folder_id(staging_folder)
        if folder_id is None:
            return StagedStatus(StagingState.MISSING, task_id, detail="no staging folder")
        tasks = await self._tasks.get_all(fresh=True)
        if task_id:
            found = [task for task in tasks if task.get("id") == task_id]
        else:
            wanted = torrent_hash.lower()
            found = []
            for task in tasks:
                file_id = task.get("file_id")
                if task_hash(task) == wanted and file_id:
                    status, info = await self._fs.file_status(file_id)
                    if status == FILE_LIVE and info.get("parent_id") == folder_id:
                        found.append(task)
            found.sort(key=lambda task: _PHASE_RANK.get(task.get("phase", ""), 9))
        if not found:
            return StagedStatus(StagingState.MISSING, task_id, detail="no staged task")
        task = found[0]
        found_id = task.get("id")
        phase = task.get("phase", "")
        if phase in _DOWNLOADING_PHASES:
            return StagedStatus(StagingState.DOWNLOADING, found_id)
        if phase != "PHASE_TYPE_COMPLETE":
            return StagedStatus(
                StagingState.FAILED, found_id, detail=task.get("message") or phase or "task failed"
            )
        entries = await self._fs.direct_entries(staging_folder) or []
        entry = next((e for e in entries if e.get("id") == task.get("file_id")), None)
        if entry is None:
            return StagedStatus(StagingState.FAILED, found_id, detail="staged file is gone")
        if entry.get("kind") != FILE_KIND:
            return StagedStatus(StagingState.FAILED, found_id, detail="not a single-file release")
        return StagedStatus(StagingState.READY, found_id, file=_identity(staging_folder, entry))

    async def place_file(
        self, source: FileIdentity, dest_folder: str, dest_name: str
    ) -> RenameOutcome:
        self._fs.invalidate_path_cache()
        file_id = source.file_id
        if not file_id:
            files = [f for f in await self.list_folder(source.folder) if f.name == source.name]
            if len(files) != 1:
                return RenameOutcome.ERROR
            file_id = files[0].file_id
        status, info = await self._fs.file_status(file_id)
        if status != FILE_LIVE or info.get("kind") != FILE_KIND:
            logger.warning(f"[PikPak] Cannot place {source}: the file is {status}")
            return RenameOutcome.ERROR
        dest_id = await self._fs.get_or_create_folder(dest_folder)
        if not dest_id:
            return RenameOutcome.ERROR
        occupants = [e for e in await self._fs.direct_entries(dest_folder) or [] if e.get("name") == dest_name]
        if any(entry.get("id") != file_id for entry in occupants):
            logger.warning(f"[PikPak] Cannot place {source}: {dest_folder}/{dest_name} is taken")
            return RenameOutcome.CONFLICT
        if occupants:
            return RenameOutcome.OK
        if info.get("parent_id") != dest_id:
            await self._client.file_batch_move(ids=[file_id], to_parent_id=dest_id)
        try:
            await self._client.file_rename(id=file_id, new_file_name=dest_name)
        except Exception as e:
            text = str(e).lower()
            if "cannot be repeated" in text or "name already exists" in text:
                return RenameOutcome.CONFLICT
            if "not changed" not in text:
                raise
        self._fs.invalidate_path_cache()
        logger.info(f"[PikPak] Placed {source.folder}/{source.name} as {dest_folder}/{dest_name}")
        return RenameOutcome.OK

    async def cleanup_staging(
        self, staging_folder: str, task_id: Optional[str], file_id: Optional[str]
    ) -> None:
        try:
            if task_id and not file_id:
                tasks = await self._tasks.get_all(fresh=True)
                task = next((t for t in tasks if t.get("id") == task_id), None)
                file_id = task.get("file_id") if task else None
            if task_id:
                await self._briefly(lambda: self._tasks.delete([task_id], delete_files=False))
            if file_id:
                folder_id = await self._briefly(lambda: self._fs.folder_id(staging_folder))
                status, info = await self._briefly(lambda: self._fs.file_status(file_id))
                if folder_id and status == FILE_LIVE and info.get("parent_id") == folder_id:
                    await self._briefly(lambda: self._client.delete_to_trash(ids=[file_id]))
            self._fs.invalidate_path_cache()
            await self._fs.remove_empty_folders(
                staging_folder, settings.downloader.path, step=self._briefly
            )
        except Exception as e:
            logger.warning(f"[PikPak] Keeping part of staging folder '{staging_folder}': {e}")

    async def _briefly(self, call):
        return await retry_briefly(self._session, call)
