"""PikPak offline download tasks: the cached task list, task hashes, task states,
and the cloud files each task resolves to."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from ....domain.parser.episode import episode_key_for_name
from ....domain.value_objects import MEDIA_EXTENSIONS, SUBTITLE_EXTENSIONS
from ..interface import TorrentFile
from .cloud_fs import CloudFs
from .session import PikPakSession

logger = logging.getLogger(__name__)

# Regex pattern to extract torrent hash from magnet links
MAGNET_HASH_PATTERN = re.compile(r"urn:btih:([a-fA-F0-9]{40})", re.IGNORECASE)

TASK_CACHE_TTL = 60

DOWNLOAD_FILE_EXTENSIONS = MEDIA_EXTENSIONS + SUBTITLE_EXTENSIONS

ALL_PHASES = [
    "PHASE_TYPE_RUNNING",
    "PHASE_TYPE_ERROR",
    "PHASE_TYPE_COMPLETE",
    "PHASE_TYPE_PENDING",
]

# PikPak phase type to qBittorrent-compatible state mapping
PHASE_STATE_MAP = {
    "PHASE_TYPE_PENDING": "stalledDL",
    "PHASE_TYPE_RUNNING": "downloading",
    "PHASE_TYPE_COMPLETE": "completed",
    "PHASE_TYPE_ERROR": "error",
}


_TASK_STATE_PRIORITY = {
    "completed": 0,
    "downloading": 1,
    "stalledDL": 2,
    "unknown": 3,
    "missing": 4,
    "error": 5,
}


def extract_hash(url: str) -> str | None:
    """Extract torrent hash from a magnet URL or torrent download URL.

    Supports:
    - Magnet links: magnet:?xt=urn:btih:<hash>
    - Mikan torrent URLs: https://mikanani.me/Download/YYYYMMDD/<hash>.torrent

    Args:
        url: A magnet link or torrent download URL.

    Returns:
        40-character lowercase hex hash, or None if not found.
    """
    # Try magnet link pattern first
    match = MAGNET_HASH_PATTERN.search(url)
    if match:
        return match.group(1).lower()

    # Try Mikan/torrent URL pattern: .../hash.torrent
    # Hash is 40 hex characters before .torrent
    torrent_match = re.search(r"/([a-fA-F0-9]{40})\.t", url)
    if torrent_match:
        return torrent_match.group(1).lower()

    return None


def task_hash(task: dict[str, Any]) -> str | None:
    """The lowercase torrent hash in the URL an offline task was created from."""
    return extract_hash(task.get("file_url", "") or task.get("params", {}).get("url", ""))


def outranks(state: str, other: str) -> bool:
    """Whether ``state`` is a better view of a torrent than ``other``.

    One hash can have several tasks (a completed task and an error retry);
    callers keep the best state: completed, then downloading, then error.
    """
    return _TASK_STATE_PRIORITY.get(state, 99) < _TASK_STATE_PRIORITY.get(other, 99)


class OfflineTasks:
    """The account's offline download tasks, cached for TASK_CACHE_TTL seconds."""

    def __init__(self, session: PikPakSession):
        self._session = session
        self._task_cache: list[dict] | None = None
        self._task_cache_time: float = 0

    async def get_all(self, fresh: bool = False) -> list[dict]:
        """The task list, from the cache unless ``fresh``.

        ``fresh`` reads PikPak now. A rollback decides what it may delete from
        this list, so it cannot use a copy up to TASK_CACHE_TTL seconds old.
        """
        now = time.time()
        if (
            not fresh
            and self._task_cache is not None
            and (now - self._task_cache_time) < TASK_CACHE_TTL
        ):
            logger.debug(f"Using cached offline task list ({len(self._task_cache)} tasks)")
            return self._task_cache

        await self._session.ensure_valid_token()
        tasks: list[dict] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            result = await self._session.client.offline_list(
                phase=ALL_PHASES, next_page_token=page_token
            )
            tasks.extend(result.get("tasks", []))
            page_token = result.get("next_page_token") or None
            if page_token is None:
                break
            if page_token in seen_tokens:
                raise RuntimeError(f"PikPak returned page token {page_token!r} twice")
            seen_tokens.add(page_token)
        self._task_cache = tasks
        self._task_cache_time = time.time()
        logger.debug(f"Refreshed offline task cache: {len(tasks)} tasks")
        return tasks

    def invalidate(self):
        self._task_cache = None
        self._task_cache_time = 0

    async def delete(
        self, task_ids: list[str], delete_files: bool = False
    ) -> None:
        """Delete tasks using direct HTTP call with comma-separated task_ids.

        The pikpakapi library's delete_tasks passes task_ids as a list which httpx
        serializes incorrectly. This method joins them as comma-separated string.
        """
        url = f"https://{self._session.client.PIKPAK_API_HOST}/drive/v1/tasks"
        headers = self._session.client.get_headers()
        params = {
            "task_ids": ",".join(task_ids),
            "delete_files": str(delete_files).lower(),
        }
        logger.debug(f"Delete tasks request: url={url}, params={params}")
        response = await self._session.client.httpx_client.request(
            "DELETE",
            url,
            params=params,
            headers=headers,
        )
        if response.status_code != 200:
            logger.warning(
                f"Delete tasks returned status {response.status_code}: {response.text}"
            )
        else:
            logger.debug(f"Delete tasks response: {response.text}")
        self.invalidate()


def _task_display_name(task: dict[str, Any]) -> str:
    return task.get("file_name", "") or task.get("name", "")


def _task_represents_single_file(task: dict[str, Any]) -> bool:
    task_name = _task_display_name(task)
    basename = task_name.rsplit("/", 1)[-1] if task_name else ""
    return _name_has_download_file_extension(basename)


def _name_has_download_file_extension(name: str) -> bool:
    return bool(name) and name.lower().endswith(DOWNLOAD_FILE_EXTENSIONS)


def saved_torrent_file(task: dict[str, Any]) -> bool:
    """Whether PikPak fetched the ``.torrent`` URL as a plain file instead of
    downloading what it describes: the task completes holding only
    ``<hash>.torrent``, so the episode was never downloaded."""
    return _task_display_name(task).lower().endswith(".torrent")


def _filter_root_files_for_task(
    task: dict[str, Any],
    root_files: list[TorrentFile],
) -> list[TorrentFile]:
    if not root_files:
        return []

    task_name = _task_display_name(task)
    exact = [
        f for f in root_files
        if f.name.casefold() == task_name.casefold()
    ]
    if exact:
        return exact

    target_episode = episode_key_for_name(task_name)
    if target_episode is None:
        return []

    matched = [
        f for f in root_files
        if episode_key_for_name(f.name) == target_episode
    ]
    return matched


def normalize_task_state(
    task: dict[str, Any],
    state: str,
    files: list[TorrentFile],
) -> str:
    """Map stale PikPak task state to the user-visible status."""
    if state == "completed" and saved_torrent_file(task):
        return "error"

    if state == "completed" and not files:
        return "missing"

    if state == "error":
        error_detail = task.get("params", {}).get("error_detail", "")
        progress = task.get("progress", 0)
        progress_complete = progress == 100 or progress == 1.0
        if (
            error_detail == "task_file_deleted"
            and progress_complete
            and files
        ):
            return "completed"

    return state


async def resolve_task_files(
    fs: CloudFs,
    task: dict[str, Any],
    save_path: str,
    state: str,
    raise_on_error: bool = False,
) -> list[TorrentFile]:
    """Best-effort file resolution for a PikPak task. A folder PikPak cannot
    read counts as empty, unless ``raise_on_error``: then it raises, so an
    unreadable folder is never taken for missing files."""
    task_file_name = task.get("file_name", "")

    if state == "completed" and saved_torrent_file(task):
        logger.warning(
            f"[PikPak] Task '{task.get('name')}' saved the .torrent file, "
            "not its contents; re-download it"
        )
        return []

    if state == "completed":
        return await _resolve_completed_task_files(fs, task, save_path, raise_on_error)

    if state == "error":
        error_detail = task.get("params", {}).get("error_detail", "")
        progress = task.get("progress", 0)
        progress_complete = progress == 100 or progress == 1.0
        if error_detail == "task_file_deleted" and progress_complete:
            # After collection rename, PikPak's task may go stale because
            # its original folder/file_id disappeared, while the moved files
            # still exist in the save_path root.
            root_files = await fs.list_direct_files_in_folder(save_path, raise_on_error)
            if _task_represents_single_file(task):
                matched_root_files = _filter_root_files_for_task(task, root_files)
                if matched_root_files:
                    return matched_root_files
                return []
            if root_files:
                return root_files
            if task_file_name:
                collection_path = f"{save_path}/{task_file_name}"
                raw_files = await fs.list_files_in_folder(collection_path, raise_on_error)
                return [
                    TorrentFile(
                        name=f"{task_file_name}/{f.name}",
                        size=f.size,
                        path=f"{task_file_name}/{f.path}",
                    )
                    for f in raw_files
                ]
            return await fs.list_files_in_folder(save_path, raise_on_error)

    return []


async def _resolve_completed_task_files(
    fs: CloudFs,
    task: dict[str, Any],
    save_path: str,
    raise_on_error: bool,
) -> list[TorrentFile]:
    """Resolve files for a normal completed PikPak task."""
    # PikPak sets file_name to the folder name (no extension)
    # for collection torrents (合集) — detect via extension.
    task_file_name = task.get("file_name", "")
    task_file_size = int(task.get("file_size", 0) or 0)
    basename = task_file_name.rsplit("/", 1)[-1] if task_file_name else ""
    is_single_file = _name_has_download_file_extension(basename)

    # Every scan reads every completed task: at INFO these lines filled the log.
    logger.debug(
        "[PikPak] File detection: task_file_name='%s', is_single_file=%s, save_path='%s'",
        task_file_name, is_single_file, save_path,
    )

    if task_file_name and is_single_file:
        files = [TorrentFile(name=task_file_name, size=task_file_size, path=task_file_name)]
    elif task_file_name:
        collection_path = f"{save_path}/{task_file_name}"
        logger.info(f"[PikPak] Collection detected, listing: {collection_path}")
        raw_files = await fs.list_files_in_folder(collection_path, raise_on_error)
        files = [
            TorrentFile(
                name=f"{task_file_name}/{f.name}",
                size=f.size,
                path=f"{task_file_name}/{f.path}",
            )
            for f in raw_files
        ]
        # On retrigger, media files from a previous rename cycle
        # may have been moved to save_path root (parent folder).
        # Scan root for direct files and merge any not already found.
        root_files = await fs.list_direct_files_in_folder(save_path, raise_on_error)
        task_episode = episode_key_for_name(
            _task_display_name(task)
        )
        if task_episode is not None:
            root_files = _filter_root_files_for_task(task, root_files)
        seen_names = {f.name for f in files}
        for rf in root_files:
            if rf.name not in seen_names:
                files.append(rf)
    else:
        logger.info(f"[PikPak] No file_name, listing save_path: {save_path}")
        files = await fs.list_files_in_folder(save_path, raise_on_error)
    logger.debug("[PikPak] Task '%s': found %d files", task.get("name"), len(files))
    return files
