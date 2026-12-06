"""PikPak cloud storage downloader adapter.

Pure async implementation of PikPak downloader using pikpakapi library.
Implements DownloaderProtocol for compatibility with AutoBangumi's downloader interface.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

import httpx

from module.concurrency.mutation import downloader_change, downloader_read

from ....conf import settings
from ....domain.torrent_manifest import offline_link
from ....domain.value_objects import (
    OwnedTorrents,
    TrackedTorrent,
)
from ....network.proxy import proxy_url
from ..interface import (
    DownloaderCapabilities,
    DownloaderUnsupported,
    FileIdentity,
    RenameOutcome,
    RetireAction,
    RetireOutcome,
    StagedStatus,
    StagedTask,
    StagingState,
    TorrentInfo,
)
from .cloud_fs import CloudFs
from .session import (
    PikPakSession,
    pikpak_retry_async,
)
from .tasks import (
    PHASE_STATE_MAP,
    OfflineTasks,
    extract_hash,
    normalize_task_state,
    outranks,
    resolve_task_files,
    task_hash,
)

logger = logging.getLogger(__name__)


class PikPakDownloader:
    """PikPak cloud storage downloader with pure async implementation.

    All methods are async and use pikpakapi library directly without
    any threading or sync bridging.
    """

    supports_torrent_files: bool = False
    capabilities = DownloaderCapabilities(can_stage=False, retire_actions=frozenset())
    """No version swap: the file ledger replaces PikPak files (U5)."""

    def __init__(self, username: str, password: str):
        self._session = PikPakSession(username, password)
        self._client = self._session.client
        self._fs = CloudFs(self._client)
        self._tasks = OfflineTasks(self._session)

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
        return {t.hash.lower(): t for t in tracked if t.hash and t.save_path}

    async def _delete_existing_tasks_for_redownload(
        self, hashes: list[str], tracked: dict[str, TrackedTorrent]
    ) -> None:
        """Delete existing offline tasks with error status to allow redownload.

        When user explicitly requests redownload, any existing task with the same
        hash (especially in error state like "file deleted") needs to be removed
        first before PikPak will accept a new download request.

        Args:
            hashes: List of lowercase torrent hashes to check for existing tasks.
            tracked: Where earlier downloads of those hashes were saved.
        """
        if not hashes:
            return

        hash_set = set(hashes)

        try:
            all_tasks = await self._tasks.get_all()
            tasks = [
                t for t in all_tasks
                if t.get("phase", "") in ("PHASE_TYPE_ERROR", "PHASE_TYPE_COMPLETE")
            ]
            tasks_to_delete: list[str] = []

            for task in tasks:
                torrent_hash = task_hash(task)

                if torrent_hash and torrent_hash in hash_set:
                    task_id = task.get("id")
                    phase = task.get("phase", "")

                    # Always delete error tasks (allows redownload)
                    # For complete tasks, check if files actually exist
                    if phase == "PHASE_TYPE_ERROR":
                        if task_id:
                            tasks_to_delete.append(task_id)
                            logger.info(
                                f"Will delete error task for redownload: {torrent_hash[:16]}..."
                            )
                    elif phase == "PHASE_TYPE_COMPLETE":
                        # Check if files still exist for this task
                        earlier = tracked.get(torrent_hash)
                        if earlier:
                            files = await self._fs.list_files_in_folder(earlier.save_path)
                            if not files:
                                # Files deleted, allow redownload
                                if task_id:
                                    tasks_to_delete.append(task_id)
                                    logger.info(
                                        f"Will delete task (files missing) for redownload: "
                                        f"{torrent_hash[:16]}..."
                                    )

            if tasks_to_delete:
                logger.info(
                    f"Deleting {len(tasks_to_delete)} existing tasks for redownload"
                )
                await self._tasks.delete(
                    task_ids=tasks_to_delete, delete_files=False
                )
                self._tasks.invalidate()

        except Exception as e:
            logger.debug(f"Error checking/deleting existing tasks: {e}")

    @downloader_change
    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def add_torrents(
        self,
        urls: list[str] | None = None,
        save_path: str | None = None,
        torrent_files: list[bytes] | None = None,
        tracked: Sequence[TrackedTorrent] = (),
    ) -> bool:
        """Add torrent/magnet URLs for download to PikPak cloud.

        Interface matches DownloaderProtocol for compatibility.

        Args:
            urls: Magnet URL(s) to download. Can be a single URL string
                or a list of URLs.
            save_path: Destination folder path within configured download folder.
            torrent_files: Ignored - PikPak doesn't support torrent file uploads,
                only magnet URLs.
            tracked: Where earlier downloads of these torrents were saved.
                A completed task whose folder is now empty is deleted so
                PikPak accepts the new download.

        Returns:
            True if all downloads were added successfully.
            False if no URLs provided.

        Raises:
            Exception: If any download fails to start.
        """
        # Ensure token is valid before making API calls
        await self._session.ensure_valid_token()

        # Handle torrent_files parameter
        if torrent_files is not None:
            logger.warning(
                "[PikPak] Torrent files not supported, only magnet URLs. "
                "Skipping download."
            )
            return False

        if urls is None:
            logger.warning("[PikPak] No URLs provided for download")
            return False

        # Normalize to list
        url_list = urls if isinstance(urls, list) else [urls]

        if not url_list:
            logger.warning("[PikPak] No URLs provided for download")
            return False

        # Use save_path directly (already includes settings.downloader.path from _gen_save_path)
        full_path = save_path or settings.downloader.path

        # Create folder structure first
        folder_id = await self._fs.get_or_create_folder(full_path)
        if not folder_id:
            raise RuntimeError(f"Failed to create folder: {full_path}")

        # Collect hashes to track (extracted before API calls for safety)
        hashes_to_track: list[str] = []
        for url in url_list:
            torrent_hash = extract_hash(url)
            if torrent_hash:
                hashes_to_track.append(torrent_hash.lower())
                logger.debug(f"Will track torrent hash: {torrent_hash}")
            else:
                logger.warning(f"Could not extract hash from URL: {url[:50]}...")

        if hashes_to_track:
            await self._delete_existing_tasks_for_redownload(
                hashes_to_track, self._by_hash(tracked)
            )

        async def _add_single(url: str) -> None:
            link = offline_link(url, extract_hash(url))
            logger.info(f"Adding download to PikPak: {link[:80]}...")
            result = await self._client.offline_download(
                file_url=link, parent_id=folder_id
            )
            logger.debug(f"Download added, result: {result}")

        await asyncio.gather(*[_add_single(url) for url in url_list])

        self._tasks.invalidate()
        return True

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

        Tasks whose hash is not in ``tracked`` are skipped: their files
        cannot be located.

        Args:
            tracked: Cloud folder of each torrent the caller tracks.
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

            # Calculate progress (0.0 to 1.0)
            progress = task.get("progress", 0)
            if isinstance(progress, int):
                progress = progress / 100.0

            torrent_hash_lower = torrent_hash.lower() if torrent_hash else ""
            tracked_torrent = tracked_by_hash.get(torrent_hash_lower)
            if not tracked_torrent:
                skipped_untracked.append(task.get("name", "Unknown"))
                continue
            save_path = tracked_torrent.save_path

            files = await resolve_task_files(self._fs, task, save_path, state)
            state = normalize_task_state(task, state, files)

            if status_filter == "completed" and state not in {"completed", "missing"}:
                continue
            if status_filter == "downloading" and state not in {"downloading", "stalledDL"}:
                continue
            if status_filter == "error" and state != "error":
                continue

            torrent_info = TorrentInfo(
                hash=torrent_hash.lower() if torrent_hash else "",
                name=task.get("name", "Unknown"),
                state=state,
                progress=progress,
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
        torrents = list(deduped.values())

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

    @downloader_change
    async def torrents_rename_file(
        self, torrent: TorrentInfo, old_path: str, new_path: str
    ) -> RenameOutcome:
        """Never: the file ledger places PikPak files by their IDs
        (``services/tidy.py``, ``services/ledger_executor.py``). The old
        lookup by path and by the hash's task picked the wrong file (#1,
        #2, #4); the renamer does not run for PikPak."""
        logger.warning(
            "[PikPak] refused to rename %s by path: the file ledger places PikPak files", old_path
        )
        return RenameOutcome.ERROR


    @downloader_change
    async def torrents_delete(
        self,
        hashes: list[str],
        tracked: OwnedTorrents,
        delete_files: bool = True,
    ) -> bool:
        """PikPak downloads are the file ledger's: nothing is asked of the
        cloud here. Their files go to the trash by a ledger PURGE op, by file
        ID (``services/download_removal.py``), and their tasks are forgotten
        only by the inbox, for a task proven its own. A file or folder is
        never looked up by name, path or hash to delete it (#2, #4, #7)."""
        return True

    @downloader_change
    async def move_torrent(
        self,
        hashes: list[str],
        tracked: OwnedTorrents,
        new_location: str,
    ) -> list[str] | None:
        """Moves nothing: a PikPak file is never found by its torrent's name
        or folder to move it (#2). The ledger keeps every file it placed by
        its ID wherever it is; a rule's new folder takes the downloads from
        now on. Returns [] (no tracked save path changed)."""
        return []

    async def held_hashes(self, hashes: Sequence[str]) -> set[str]:
        """Which of ``hashes`` have an offline task, from the task list."""
        if not hashes:
            return set()
        wanted = {h.lower() for h in hashes}
        tasks = await self._tasks.get_all(fresh=True)
        return {h for h in (task_hash(task) for task in tasks) if h in wanted}

    @downloader_read
    async def list_folder(self, folder: str) -> list[FileIdentity]:
        """Never: a Season folder is no source of files (#1). The file ledger
        and ``PikPakDrive`` read files by ID."""
        raise DownloaderUnsupported("PikPak files are read by ID through the file ledger")

    @downloader_change
    async def retire_file(
        self, torrent: TrackedTorrent, target: FileIdentity, action: RetireAction
    ) -> tuple[RetireOutcome, str | None]:
        """Never: a PikPak file leaves the official name only through a
        ledger op (U5); nothing is removed by name."""
        return RetireOutcome.UNSUPPORTED, None

    @downloader_change
    async def stage_torrent(self, url: str, staging_folder: str) -> StagedTask:
        raise DownloaderUnsupported("PikPak downloads go to the inbox through the file ledger")

    @downloader_read
    async def inspect_staged(
        self, staging_folder: str, torrent_hash: str, task_id: str | None = None
    ) -> StagedStatus:
        return StagedStatus(StagingState.MISSING, detail="PikPak stages nothing")

    @downloader_change
    async def place_file(
        self, source: FileIdentity, dest_folder: str, dest_name: str
    ) -> RenameOutcome:
        return RenameOutcome.ERROR

    @downloader_change
    async def cleanup_staging(
        self,
        staging_folder: str,
        task_id: str | None = None,
        file_id: str | None = None,
    ) -> None:
        return None

    @downloader_read
    async def get_hash_status_map(
        self, tracked: Sequence[TrackedTorrent], category: str | None = None
    ) -> dict[str, str]:
        """Get a mapping of torrent hashes to their PikPak phase state.

        Returns:
            Dict mapping lowercase torrent hash to state string
            (e.g. 'completed', 'error', 'downloading', 'stalledDL').
        """
        try:
            tasks = await self._tasks.get_all()
            result: dict[str, str] = {}
            tracked_by_hash = self._by_hash(tracked)

            for task in tasks:
                torrent_hash = task_hash(task)
                if torrent_hash:
                    phase = task.get("phase", "")
                    state = PHASE_STATE_MAP.get(phase, "unknown")
                    h_tracked = tracked_by_hash.get(torrent_hash)
                    if h_tracked:
                        files = await resolve_task_files(
                            self._fs, task, h_tracked.save_path, state
                        )
                        state = normalize_task_state(task, state, files)
                    # Same hash may appear in multiple tasks (error + completed).
                    # Keep the best state (completed > error).
                    if torrent_hash not in result or outranks(state, result[torrent_hash]):
                        result[torrent_hash] = state

            logger.debug(f"Found {len(result)} hash-status entries in PikPak")
            return result

        except Exception as e:
            logger.warning(f"[Downloader] Failed to get hash status map: {e}")
            return {}

