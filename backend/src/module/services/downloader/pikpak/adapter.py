"""PikPak cloud storage downloader adapter.

Pure async implementation of PikPak downloader using pikpakapi library.
Implements DownloaderProtocol for compatibility with AutoBangumi's downloader interface.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import httpx

from module.concurrency.mutation import downloader_read

from ....conf import settings
from ....domain.value_objects import TrackedTorrent
from ....network.proxy import proxy_url
from ..cloud_drive import DriveError
from ..interface import TorrentInfo
from .cloud_fs import CloudFs
from .drive import PikPakDrive, pikpak_account_key
from .session import (
    PikPakSession,
    pikpak_retry_async,
)
from .tasks import (
    PHASE_STATE_MAP,
    OfflineTasks,
    file_state,
    held_task_state,
    normalize_task_state,
    outranks,
    resolve_task_files,
    task_hash,
)

logger = logging.getLogger(__name__)


class PikPakDownloader:
    """PikPak cloud storage: sign-in and where offline downloads stand.

    All methods are async and use pikpakapi library directly without
    any threading or sync bridging.

    It is a ``DownloaderProtocol`` and never a ``PathDownloaderProtocol``:
    nothing here adds, renames, moves or removes a download by its hash, name
    or folder, because the file ledger does all of that by file ID
    (``services/inbox.py``, ``services/tidy.py``,
    ``services/ledger_executor.py``). A file found by its path or by the
    hash's task was the wrong file (#1, #2, #4), so was a file or folder
    deleted that way (#2, #4, #7), and a Season folder is no source of files
    (#1).
    """


    def __init__(self, username: str, password: str):
        self._session = PikPakSession(username, password)
        self._client = self._session.client
        self._fs = CloudFs(self._client)
        self._tasks = OfflineTasks(self._session)
        self._drive = PikPakDrive(self._session, pikpak_account_key(username))

    @pikpak_retry_async(max_retries=3, initial_delay=10.0)
    async def auth(self) -> bool:
        """Authenticate with PikPak API.

        First checks if a valid token already exists (loaded from pikpak_token.json).
        If the token is still valid, returns True immediately without API call.
        Otherwise, calls the PikPak login API and saves the token on success.

        Includes retry logic for rate limiting and temporary failures.

        Returns:
            True if authentication succeeded (either existing token or new login).

        Raises:
            Exception: If login fails due to invalid credentials or network error.
        """
        await self._session.ensure_valid_token()
        return True

    async def logout(self) -> None:
        """No-op for PikPak - tokens are preserved between operations.

        Unlike session-based downloaders (qBittorrent), PikPak uses OAuth tokens
        that should persist to avoid rate-limiting on frequent re-authentication.
        The token file is kept for reuse across operations.
        """
        # Intentionally do nothing - preserve tokens for reuse
        logger.debug("PikPak logout called (no-op, tokens preserved)")

    async def check_host(self) -> bool:
        """Check if PikPak API server is reachable.

        Makes a simple HTTP request to verify network connectivity to PikPak.
        Does NOT authenticate - that happens separately in auth().

        Returns:
            True if PikPak API is reachable.
        """
        try:
            async with httpx.AsyncClient(proxy=proxy_url(settings.proxy)) as client:
                response = await client.get(
                    "https://user.mypikpak.com/",
                    timeout=5,
                )
                # Any response (even 404) means server is reachable
                logger.debug(f"PikPak API reachable (status: {response.status_code})")
            return True
        except httpx.HTTPError as e:
            logger.error(f"PikPak API not reachable: {e}")
            return False

    @staticmethod
    def _by_hash(tracked: Sequence[TrackedTorrent]) -> dict[str, TrackedTorrent]:
        """The torrents from before the ledger, matched by hash."""
        return {t.hash.lower(): t for t in tracked if t.hash and not t.task_id and not t.file_id}

    @staticmethod
    def _matches(task: dict, tracked: TrackedTorrent | None) -> bool:
        """Whether a task of its hash may speak for ``tracked``: none that a
        download attempt holds."""
        return tracked is None or task.get("id") not in tracked.held_tasks

    @downloader_read
    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def torrents_info(
        self,
        tracked: Sequence[TrackedTorrent],
        status_filter: str | None = None,
        category: str | None = None,
        tag: str | None = None,
    ) -> list[TorrentInfo]:
        """Get info about offline download tasks in PikPak.

        Maps PikPak offline task phases to qBittorrent-compatible states.

        A torrent tracked by ``task_id`` is answered by that task alone, with
        no files, and left out when the list does not show it or its root file
        cannot be read. The others are matched by hash; tasks whose hash is
        not tracked, or has no save path, are skipped: their files cannot be
        located.

        Args:
            tracked: The torrents the caller tracks.
            status_filter: Filter by status (all, completed, downloading, etc.).
                          For PikPak, maps to phase types.
            category: Unused (PikPak uses folders, not categories).
            tag: Unused (PikPak doesn't support tags).

        Returns:
            List of TorrentInfo objects with hash, name, state, progress, save_path, files.
        """
        self._fs.invalidate_path_cache()

        all_tasks = await self._tasks.get_all()
        torrents: list[TorrentInfo] = []
        tracked_by_hash = self._by_hash(tracked)

        def wanted(state: str) -> bool:
            if status_filter == "completed":
                return state in {"completed", "missing"}
            if status_filter == "downloading":
                return state in {"downloading", "stalledDL"}
            return status_filter != "error" or state == "error"

        by_id = {task.get("id"): task for task in all_tasks}
        held: dict[str, TorrentInfo] = {}
        for t in tracked:
            task = by_id.get(t.task_id) if t.task_id else None
            if task is None or t.task_id in held:
                continue
            state = await held_task_state(self._drive, task)
            if state is not None and wanted(state):
                held[t.task_id] = TorrentInfo(
                    hash=t.hash.lower(), name=task.get("name", "Unknown"), state=state, progress=_progress(task),
                    save_path=t.save_path, size=0, files=[], task_id=t.task_id,
                )

        skipped_untracked: list[str] = []

        for task in all_tasks:
            torrent_hash = task_hash(task)

            if not torrent_hash:
                # Try to extract from task ID or other fields
                task_id = task.get("id", "")
                torrent_hash = task_id[:40] if len(task_id) >= 40 else task_id

            # Map PikPak phase to qBittorrent-compatible state
            phase = task.get("phase", "")
            state = PHASE_STATE_MAP.get(phase, "unknown")

            torrent_hash_lower = torrent_hash.lower() if torrent_hash else ""
            tracked_torrent = tracked_by_hash.get(torrent_hash_lower)
            if not tracked_torrent or not tracked_torrent.save_path or not self._matches(task, tracked_torrent):
                skipped_untracked.append(task.get("name", "Unknown"))
                continue
            save_path = tracked_torrent.save_path

            files = await resolve_task_files(self._fs, task, save_path, state)
            state = normalize_task_state(task, state, files)

            if not wanted(state):
                continue

            torrent_info = TorrentInfo(
                hash=torrent_hash.lower() if torrent_hash else "",
                name=task.get("name", "Unknown"),
                state=state,
                progress=_progress(task),
                save_path=save_path,
                size=0,  # PikPak doesn't expose size easily
                files=files,
            )
            torrents.append(torrent_info)

        # Deduplicate by hash: when multiple PikPak tasks share the same hash
        # (e.g. a completed task + an error retry), prefer the best state.
        # Priority: completed > downloading/stalledDL > unknown > error/missing
        deduped: dict[str, TorrentInfo] = {}
        for ti in torrents:
            key = ti.hash.lower()
            if key not in deduped or outranks(ti.state, deduped[key].state):
                deduped[key] = ti
        torrents = [*held.values(), *deduped.values()]

        if skipped_untracked:
            sample = ", ".join(skipped_untracked[:3])
            suffix = " ..." if len(skipped_untracked) > 3 else ""
            logger.debug(
                "Skipped %d untracked PikPak tasks: %s%s",
                len(skipped_untracked),
                sample,
                suffix,
            )

        logger.debug(f"Found {len(torrents)} offline tasks in PikPak (after dedup)")
        return torrents

    @downloader_read
    async def get_hash_status_map(
        self, tracked: Sequence[TrackedTorrent], category: str | None = None
    ) -> dict[str, str]:
        """Get a mapping of ``TrackedTorrent.key`` to its PikPak state.

        Returns:
            Dict mapping each tracked video, by its task or file ID, and each
            lowercase torrent hash to state string (e.g. 'completed',
            'error', 'missing', 'downloading', 'stalledDL'). A task the list
            does not show is left out.

        Raises when PikPak cannot answer, or one tracked torrent's files
        cannot be read.
        """
        tasks = await self._tasks.get_all()
        result = await self._held_states(tracked, tasks)
        tracked_by_hash = self._by_hash(tracked)

        for task in tasks:
            torrent_hash = task_hash(task)
            h_tracked = tracked_by_hash.get(torrent_hash) if torrent_hash else None
            if torrent_hash and self._matches(task, h_tracked):
                phase = task.get("phase", "")
                state = PHASE_STATE_MAP.get(phase, "unknown")
                if h_tracked and h_tracked.save_path:
                    files = await resolve_task_files(
                        self._fs, task, h_tracked.save_path, state, raise_on_error=True
                    )
                    state = normalize_task_state(task, state, files)
                # Same hash may appear in multiple tasks (error + completed).
                # Keep the best state (completed > error).
                if torrent_hash not in result or outranks(state, result[torrent_hash]):
                    result[torrent_hash] = state

        logger.debug(f"Found {len(result)} status entries in PikPak")
        return result

    async def _held_states(self, tracked: Sequence[TrackedTorrent], tasks: list[dict]) -> dict[str, str]:
        """The state of each torrent tracked by its task or its file. A file
        its folder's listing shows is there; any other is read by its own ID,
        for a listing may leave one out. Raises when a read does not say."""
        by_id = {task.get("id"): task for task in tasks}
        listed: dict[str, set[str]] = {}
        result: dict[str, str] = {}
        for t in tracked:
            state: str | None
            if t.file_id:
                if t.folder_id and t.folder_id not in listed:
                    folder = await self._drive.children(t.folder_id)
                    listed[t.folder_id] = {entry.file_id for _, entry in folder.entries}
                there = t.file_id in listed.get(t.folder_id or "", ())
                state = "completed" if there else await file_state(self._drive, t.file_id)
            elif t.task_id and t.task_id in by_id:
                state = await held_task_state(self._drive, by_id[t.task_id])
            else:
                continue
            if state is None:
                raise DriveError(f"PikPak does not say whether {t.key} is there")
            result[t.key] = state
        return result


def _progress(task: dict) -> float:
    """0.0 to 1.0."""
    progress = task.get("progress", 0)
    return progress / 100.0 if isinstance(progress, int) else progress

