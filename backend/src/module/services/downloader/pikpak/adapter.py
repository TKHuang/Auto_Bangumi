"""PikPak cloud storage downloader adapter.

Pure async implementation of PikPak downloader using pikpakapi library.
Implements DownloaderProtocol for compatibility with AutoBangumi's downloader interface.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field

import httpx

from module.concurrency.mutation import downloader_change, downloader_read

from ....conf import settings
from ....domain.value_objects import (
    OwnedTorrents,
    TrackedTorrent,
    folder_below,
    folder_key,
)
from ....network.proxy import proxy_url
from ..interface import (
    DownloaderCapabilities,
    FileIdentity,
    RenameOutcome,
    RetireAction,
    RetireOutcome,
    StagedStatus,
    StagedTask,
    TorrentInfo,
)
from .cloud_fs import CloudFs
from .session import (
    PikPakSession,
    is_revoked_session,
    is_transient,
    pikpak_retry_async,
    retry_briefly,
)
from .single_files import SingleFiles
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


@dataclass
class _DeletePlan:
    """What ``torrents_delete`` read before it changed anything."""

    hashes: list[str]
    tracked_by_hash: dict[str, TrackedTorrent]
    task_ids: dict[str, list[str]] = field(default_factory=dict)
    task_names: dict[str, list[str]] = field(default_factory=dict)
    task_file_ids: dict[str, list[str]] = field(default_factory=dict)
    unsure: set[str] = field(default_factory=set)


class PikPakDownloader:
    """PikPak cloud storage downloader with pure async implementation.

    All methods are async and use pikpakapi library directly without
    any threading or sync bridging.
    """

    supports_torrent_files: bool = False
    capabilities = DownloaderCapabilities(can_stage=True, retire_actions=frozenset({"trash", "delete"}))

    def __init__(self, username: str, password: str):
        self._session = PikPakSession(username, password)
        self._client = self._session.client
        self._fs = CloudFs(self._client)
        self._tasks = OfflineTasks(self._session)
        self._single = SingleFiles(self._session, self._fs, self._tasks)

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
            logger.info(f"Adding download to PikPak: {url[:80]}...")
            result = await self._client.offline_download(
                file_url=url, parent_id=folder_id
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
    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def torrents_rename_file(
        self, torrent: TorrentInfo, old_path: str, new_path: str
    ) -> RenameOutcome:
        """Rename (and optionally move) a file in PikPak cloud storage.

        If old_path and new_path have different parent directories, the file
        will be moved to the target folder before renaming.

        Returns:
            ``RenameOutcome.OK``       — rename succeeded (or file is already
                                          named ``new_path`` — idempotent).
            ``RenameOutcome.CONFLICT`` — PikPak rejected the rename because
                                          another file at ``new_path`` already
                                          exists. The source file is unchanged
                                          and remains at ``old_path``; the
                                          renamer will record the conflict so
                                          the user can resolve it manually
                                          instead of silently mis-marking the
                                          torrent as renamed.
            ``RenameOutcome.ERROR``    — transient/unknown failure (network,
                                          token, file not found, ...). The
                                          renamer will retry on the next
                                          rename tick.
        """
        # Ensure token is valid before making API calls
        await self._session.ensure_valid_token()

        hash = torrent.hash
        base_path = torrent.save_path

        # Build full cloud paths
        full_old_path = f"{base_path}/{old_path}".replace("//", "/")
        full_new_path = f"{base_path}/{new_path}".replace("//", "/")

        logger.info(f"Renaming file in PikPak: {full_old_path} -> {full_new_path}")

        file_id = await self._fs.resolve_file_id(full_old_path)
        if not file_id:
            if await self._fs.resolve_file_id(full_new_path):
                logger.debug(f"File already has target name: {full_new_path}")
                return RenameOutcome.OK
            # Re-rename: file was previously renamed, use PikPak task's file_id.
            # A collection task's file is its root folder, never the episode.
            file_id = await self._tasks.file_id_for(hash)
            if file_id and await self._is_file(file_id):
                logger.info(f"Re-rename via task file_id for hash {hash[:16]}...")
            else:
                logger.warning(f"File not found for rename: {full_old_path}")
                return RenameOutcome.ERROR

        # A move followed by a failed rename leaves the source file stranded in
        # the destination folder under its old name. Probe the final path before
        # moving so a collision is a true no-op.
        target_file_id = await self._fs.resolve_file_id(full_new_path)
        if target_file_id:
            if target_file_id == file_id:
                logger.debug(f"File already has target name: {full_new_path}")
                return RenameOutcome.OK
            logger.warning(
                "File name conflict - '%s' already exists in folder. "
                "Source remains unchanged: %s",
                os.path.basename(full_new_path),
                os.path.basename(full_old_path),
            )
            return RenameOutcome.CONFLICT

        old_parent = os.path.dirname(full_old_path)
        new_parent = os.path.dirname(full_new_path)
        new_filename = os.path.basename(new_path)

        # If parents differ, we need to move the file first
        if old_parent != new_parent:
            logger.debug(f"File needs to be moved from {old_parent} to {new_parent}")
            target_folder_id = await self._fs.get_or_create_folder(new_parent)
            if not target_folder_id:
                logger.error(f"Failed to get/create target folder: {new_parent}")
                return RenameOutcome.ERROR

            try:
                # Move the file to the target folder
                result = await self._client.file_batch_move(
                    ids=[file_id], to_parent_id=target_folder_id
                )
                logger.debug(f"Move result: {result}")
                logger.info(f"Moved file to: {new_parent}")

                await self._remove_moved_out_folder(old_parent)
            except Exception as e:
                logger.error(f"Failed to move file in PikPak: {e}")
                return RenameOutcome.ERROR

        # Now rename the file (it's now in the correct folder)
        try:
            result = await self._client.file_rename(
                id=file_id, new_file_name=new_filename
            )
            logger.debug(f"Rename result: {result}")
            logger.info(f"Successfully renamed file to: {new_filename}")
            return RenameOutcome.OK
        except Exception as e:
            error_msg = str(e).lower()
            if "not changed" in error_msg:
                logger.info(f"File already has correct name: {new_filename}")
                return RenameOutcome.OK
            # "File name cannot be repeated" means a file with target name already exists.
            # Surface this as CONFLICT so the renamer can record it rather than
            # marking the torrent renamed (the file actually stays at its raw
            # name; lying to the upper layer caused silent data loss).
            if "cannot be repeated" in error_msg or "name already exists" in error_msg:
                logger.warning(
                    f"File name conflict - '{new_filename}' already exists in folder. "
                    f"Recording conflict for: {os.path.basename(full_old_path)}"
                )
                return RenameOutcome.CONFLICT
            logger.error(f"Failed to rename file in PikPak: {e}")
            return RenameOutcome.ERROR

    async def _cleanup_lingering_task_files(
        self,
        normalized_hash: str,
        current_path: str | None,
        task_names: list[str],
        task_file_ids: list[str] | None = None,
    ) -> bool:
        """Best-effort cleanup for files left behind after task deletion.

        PikPak may acknowledge task deletion with delete_files=true while leaving
        the actual file/folder in cloud storage. In that case, look in the
        torrent's save_path and remove direct entries whose names still match the
        deleted task payload.
        """
        deleted_any = False

        for file_id in {fid for fid in (task_file_ids or []) if fid}:
            try:
                await self._briefly(lambda: self._client.delete_to_trash(ids=[file_id]))
                deleted_any = True
                logger.info(
                    f"Deleted lingering cloud entry by file_id for torrent {normalized_hash}: {file_id}"
                )
            except Exception as e:
                logger.debug(f"Error deleting lingering file_id '{file_id}': {e}")

        if not current_path:
            return deleted_any

        for name in {n for n in task_names if n}:
            file_id, _kind = await self._fs.find_file_or_folder_id_by_name(
                current_path, name
            )
            if not file_id:
                continue
            try:
                await self._briefly(lambda: self._client.delete_to_trash(ids=[file_id]))
                deleted_any = True
                logger.info(
                    f"Deleted lingering cloud entry for torrent {normalized_hash}: {name}"
                )
            except Exception as e:
                logger.debug(f"Error deleting lingering cloud entry '{name}': {e}")

        return deleted_any

    async def _is_file(self, file_id: str) -> bool:
        """A throttled or revoked-session read raises, so the decorated
        rename retries it."""
        try:
            return await self._fs.is_file(file_id)
        except Exception as e:
            if is_transient(e) or is_revoked_session(e):
                raise
            logger.warning(f"Cannot read what {file_id} is: {e}")
            return False

    async def _cleanup_entire_save_path_if_safe(
        self, normalized_hash: str, torrent: TrackedTorrent | None, tracked: OwnedTorrents
    ) -> bool:
        """Trash the whole save_path, with what is in it, when the torrent
        owns that folder and it is strictly below the base path. For a
        torrent none of whose files was found to trash one by one (its task
        expired, or PikPak removed them with the task): only this bangumi's
        torrents can have files in a folder it owns.
        A throttled or revoked-session call is retried briefly; then, or on
        any other error, the folder is kept."""
        if not torrent:
            return False
        current_path = torrent.save_path
        if not folder_below(settings.downloader.path, current_path):
            logger.warning(
                f"Keeping save_path '{current_path}' of {normalized_hash}: "
                "it is not below the base path"
            )
            return False
        if not await tracked.owns_folder(torrent):
            logger.debug(
                f"Skipping full save_path cleanup for {normalized_hash}: "
                "path shared by other torrent(s)"
            )
            return False

        try:
            folder_id = await self._briefly(lambda: self._fs.folder_id(current_path))
            if not folder_id:
                return False
            await self._briefly(lambda: self._client.delete_to_trash(ids=[folder_id]))
            self._fs.invalidate_path_cache()
        except Exception as e:
            logger.warning(f"Could not trash save_path '{current_path}': {e}")
            return False
        logger.info(
            f"Deleted entire save_path for torrent {normalized_hash}: {current_path}"
        )
        return True

    async def _briefly(self, call):
        return await retry_briefly(self._session, call)

    async def _remove_emptied_folder(self, folder: str) -> None:
        """Trash ``folder`` and its parents a delete left empty, below the
        base path. Each throttled or revoked-session call is retried briefly
        where it failed; then, or on any other error, the folder is kept."""
        try:
            await self._fs.remove_empty_folders(
                folder, settings.downloader.path, step=self._briefly
            )
        except Exception as e:
            logger.warning(f"[PikPak] Keeping folder '{folder}': {e}")

    async def _remove_moved_out_folder(self, folder: str) -> None:
        """Trash ``folder`` and its parents a move left empty, below the base
        path. The files are already moved and the caller must record that,
        so after the brief retries any error only keeps the folder."""
        try:
            await self._fs.remove_empty_folders(
                folder, settings.downloader.path, retries=3, step=self._briefly
            )
        except Exception as e:
            logger.warning(f"[PikPak] Keeping moved-out folder '{folder}': {e}")

    async def _remove_owned_moved_out_folder(
        self, folder: str, movers: list[TrackedTorrent], tracked: OwnedTorrents
    ) -> None:
        """``_remove_moved_out_folder`` for a folder ``move_torrent`` moved
        the files of ``movers`` out of, only when each of them owns it. Asked
        after the move, so a torrent saved there meanwhile keeps it."""
        try:
            for torrent in movers:
                if not await tracked.owns_folder(torrent):
                    logger.debug(f"[PikPak] Keeping shared moved-out folder '{folder}'")
                    return
        except Exception as e:
            logger.warning(f"[PikPak] Keeping moved-out folder '{folder}': {e}")
            return
        await self._remove_moved_out_folder(folder)

    async def _task_location(
        self,
        task: dict,
        tracked_torrent,
        folder_ids: dict[str, str | None],
    ) -> str:
        """Where the task's file is, against the folder the caller tracks for
        its hash: "here", "elsewhere" or "unknown". The account may hold
        another task for the same torrent (the user's, or another
        AutoBangumi's), and a delete must leave it and its file alone.
        "here" also covers a task without a file, or whose file is gone.
        A throttled or revoked-session read raises, so the decorated delete
        retries before it deleted anything."""
        file_id = task.get("file_id")
        if not file_id or not tracked_torrent or not tracked_torrent.save_path:
            return "here"
        path = folder_key(tracked_torrent.save_path)
        try:
            parent = await self._fs.live_parent_id(file_id)
            if parent is None:
                return "here"
            if path not in folder_ids:
                folder_ids[path] = await self._fs.folder_id(path)
        except Exception as e:
            if is_transient(e) or is_revoked_session(e):
                raise
            logger.warning(
                f"Keeping task {task.get('id')}: cannot read where its file is: {e}"
            )
            return "unknown"
        return "here" if parent == folder_ids[path] else "elsewhere"

    @downloader_change
    async def torrents_delete(
        self,
        hashes: list[str],
        tracked: OwnedTorrents,
        delete_files: bool = True,
    ) -> bool:
        """Delete torrents and optionally their files from PikPak.

        Batch-deletes offline tasks in a single API call, then batch-trashes
        remaining files for hashes without tasks.

        Only the reads before the first delete are retried as a whole
        (``_plan_delete``). Once a task is deleted, a rerun would find it
        gone and take its folder for an expired task's, so every later step
        retries its own calls briefly and otherwise keeps what it could not
        clean.

        Args:
            hashes: List of torrent hashes to delete.
            tracked: Cloud folder of each tracked torrent, used to clean up
                files PikPak leaves behind. A folder is trashed whole only if
                none of its files was found to trash one by one and
                ``tracked.owns_folder`` says so right before.
            delete_files: If True, also delete the downloaded files.

        Returns:
            True on success; False when the batch task delete failed (PikPak
            may or may not have deleted them): the caller keeps its rows, and
            the files this call could clean are cleaned all the same.
        """
        if not hashes:
            return True
        plan = await self._plan_delete(hashes, tracked)
        return await self._carry_out_delete(plan, tracked, delete_files)

    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def _plan_delete(self, hashes: list[str], tracked: OwnedTorrents) -> _DeletePlan:
        """Read the tasks of ``hashes`` and where their files are. Changes
        nothing, so a throttled or revoked-session read retries it whole."""
        await self._session.ensure_valid_token()
        self._fs.invalidate_path_cache()

        plan = _DeletePlan(
            hashes=[h.lower() for h in hashes],
            tracked_by_hash=self._by_hash(tracked.torrents),
        )
        tasks = await self._tasks.get_all()
        folder_ids: dict[str, str | None] = {}
        for task in tasks:
            normalized = task_hash(task)
            if normalized and normalized in plan.hashes:
                location = await self._task_location(
                    task, plan.tracked_by_hash.get(normalized), folder_ids
                )
                if location == "elsewhere":
                    logger.info(
                        f"Keeping task {task.get('id')} of {normalized}: "
                        "its file is outside the tracked folder"
                    )
                    continue
                if location == "unknown":
                    plan.unsure.add(normalized)
                    continue
                task_id = task.get("id")
                if task_id:
                    plan.task_ids.setdefault(normalized, []).append(task_id)
                task_name = task.get("file_name") or task.get("name", "")
                if task_name:
                    plan.task_names.setdefault(normalized, []).append(task_name)
                task_file_id = task.get("file_id")
                if task_file_id:
                    plan.task_file_ids.setdefault(normalized, []).append(task_file_id)
        return plan

    async def _carry_out_delete(
        self, plan: _DeletePlan, tracked: OwnedTorrents, delete_files: bool
    ) -> bool:
        """Delete the planned tasks, then clean up their files and folders.
        Never raises a PikPak error into a rerun of the delete. False when
        the task delete itself failed."""
        tracked_by_hash = plan.tracked_by_hash
        unsure = plan.unsure
        tasks_deleted = True
        if plan.task_ids:
            task_ids = [
                task_id
                for ids in plan.task_ids.values()
                for task_id in ids
            ]
            logger.info(
                f"Batch deleting {len(task_ids)} offline tasks (delete_files={delete_files})"
            )
            try:
                await self._tasks.delete(task_ids, delete_files=delete_files)
            except Exception as e:
                tasks_deleted = False
                logger.error(f"Batch task deletion failed: {e}")

        hashes_without_task = [
            h for h in plan.hashes if h not in plan.task_ids
        ]
        if delete_files:
            kept_folders = {
                folder_key(tracked_by_hash[h].save_path)
                for h in unsure
                if h in tracked_by_hash
            }
            cleaned: set[str] = set()
            tried: set[str] = set()

            def holds_kept_folder(folder: str) -> bool:
                return any(
                    kept == folder or kept.startswith(f"{folder}/")
                    for kept in kept_folders
                )

            async def clean_folder(h: str) -> None:
                h_tracked = tracked_by_hash.get(h)
                folder = folder_key(h_tracked.save_path) if h_tracked else h
                if h in tried or folder in cleaned or holds_kept_folder(folder):
                    return
                tried.add(h)
                if await self._cleanup_entire_save_path_if_safe(h, h_tracked, tracked):
                    cleaned.add(folder)
                    await self._remove_emptied_folder(
                        os.path.dirname(h_tracked.save_path.rstrip("/"))
                    )

            async def remove_if_emptied(h: str) -> None:
                h_tracked = tracked_by_hash.get(h)
                if not h_tracked:
                    return
                folder = folder_key(h_tracked.save_path)
                if folder in cleaned or holds_kept_folder(folder):
                    return
                if await tracked.owns_folder(h_tracked):
                    await self._remove_emptied_folder(h_tracked.save_path)

            for h in plan.hashes:
                if h in unsure:
                    continue
                h_tracked = tracked_by_hash.get(h)
                deleted_any = await self._cleanup_lingering_task_files(
                    h,
                    h_tracked.save_path if h_tracked else None,
                    plan.task_names.get(h, []),
                    plan.task_file_ids.get(h, []),
                )
                if deleted_any:
                    logger.debug(f"Removed lingering cloud files for torrent: {h}")
                    await remove_if_emptied(h)
                else:
                    await clean_folder(h)

            for h in hashes_without_task:
                if h not in unsure:
                    await clean_folder(h)

        self._tasks.invalidate()
        return tasks_deleted

    @downloader_change
    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def move_torrent(
        self,
        hashes: list[str],
        tracked: OwnedTorrents,
        new_location: str,
    ) -> list[str] | None:
        """Move torrent files to a new location in PikPak cloud.

        Moves ALL files for each torrent (including multi-file torrents with
        subfolders) to the destination folder. After successful move, deletes
        empty source folders.

        Args:
            hashes: List of torrent hashes to move.
            tracked: Cloud folder of each tracked torrent. Untracked hashes
                are skipped. A folder is moved whole only if
                ``tracked.owns_folder`` says so right before.
            new_location: Destination folder path.

        Returns:
            The hashes whose files are now in ``new_location``, or None if
            the move failed.
        """
        # Ensure token is valid before making API calls
        await self._session.ensure_valid_token()

        logger.debug(
            f"[DEBUG] PikPak move_torrent called: hashes={hashes}, new_location={new_location}"
        )
        # Use new_location directly (already includes settings.downloader.path)
        full_path = new_location

        # Ensure destination folder exists
        dest_folder_id = await self._fs.get_or_create_folder(full_path)
        if not dest_folder_id:
            logger.error(f"Failed to create destination folder: {full_path}")
            return None

        # Collect file IDs to move (use set to avoid duplicates)
        file_ids: set[str] = set()
        hashes_to_update: list[str] = []
        # PikPak strips folder names, so "<base>/ X" is the folder "<base>/X".
        already_there: list[str] = []
        # Each source folder (by folder_key) this call moves files out of, with its torrents.
        moved_out_of: dict[str, list[TrackedTorrent]] = {}
        # Track which source folders we've already collected files from
        folders_collected: set[str] = set()
        tracked_by_hash = self._by_hash(tracked.torrents)

        for torrent_hash in hashes:
            normalized_hash = torrent_hash.lower()

            h_tracked = tracked_by_hash.get(normalized_hash)
            if not h_tracked:
                logger.warning(
                    f"Cannot move: path not found for hash {normalized_hash}"
                )
                continue
            current_path = h_tracked.save_path
            source_key = folder_key(current_path)
            logger.debug(
                f"[DEBUG] move_torrent: hash={normalized_hash[:8]}..., current_path={current_path}"
            )
            if source_key == folder_key(full_path):
                already_there.append(normalized_hash)
                continue

            # Find the torrent info to get the name
            torrents = await self.torrents_info(tracked.torrents)
            torrent_name = None
            for t in torrents:
                if t.hash == normalized_hash:
                    torrent_name = t.name
                    break

            if not torrent_name:
                logger.warning(
                    f"Cannot find torrent info for hash {normalized_hash}"
                )
                continue

            # Use list-then-match approach for reliable file lookup
            # (path_to_id can return wrong results for similar Chinese filenames)
            logger.debug(
                f"[DEBUG] move_torrent: looking for '{torrent_name}' in '{current_path}'"
            )

            source_id, kind = await self._fs.find_file_or_folder_id_by_name(
                current_path, torrent_name
            )
            logger.debug(f"[DEBUG] move_torrent: source_id={source_id}, kind={kind}")

            if source_id:
                # Found file or folder by exact name match - move it directly
                file_ids.add(source_id)
                hashes_to_update.append(normalized_hash)
                moved_out_of.setdefault(source_key, []).append(h_tracked)
            else:
                # File not found by name (likely renamed). Collect ALL files from
                # source folder. Skip path_to_id fallback as it's unreliable for
                # Chinese filenames and can return folder IDs instead of file IDs.
                if not await tracked.owns_folder(h_tracked):
                    # Folder holds other torrents (e.g. another subtitle group
                    # of the same series). Moving all of it would move theirs.
                    logger.warning(
                        f"Cannot move {torrent_name}: file not found by name and "
                        f"'{current_path}' is shared with other torrents"
                    )
                    continue
                if source_key not in folders_collected:
                    logger.debug(
                        f"[DEBUG] move_torrent: file not found by name, collecting all files from '{current_path}'"
                    )
                    sub_ids = await self._fs.list_all_file_ids_in_folder(current_path)
                    logger.debug(f"[DEBUG] move_torrent: sub_ids from folder={sub_ids}")
                    if sub_ids is None:
                        logger.error(
                            f"Cannot move {torrent_name}: '{current_path}' could not be listed"
                        )
                        return None
                    if sub_ids:
                        file_ids.update(sub_ids)
                        folders_collected.add(source_key)
                        moved_out_of.setdefault(source_key, []).append(h_tracked)
                    else:
                        logger.warning(f"No files found for torrent: {torrent_name}")
                else:
                    logger.debug(
                        f"[DEBUG] move_torrent: already collected files from '{current_path}'"
                    )
                    moved_out_of[source_key].append(h_tracked)
                hashes_to_update.append(normalized_hash)

        # Convert to list for API call
        file_ids_list = list(file_ids)
        logger.debug(
            f"[DEBUG] move_torrent: collected {len(file_ids_list)} unique file_ids, hashes_to_update={hashes_to_update}"
        )

        if not file_ids_list:
            if not already_there:
                logger.warning("No files found to move")
            return already_there  # No files to move is not an error

        # Move all files in one batch operation
        logger.info(f"Moving {len(file_ids_list)} files to: {full_path}")
        try:
            result = await self._client.file_batch_move(
                ids=file_ids_list, to_parent_id=dest_folder_id
            )
            logger.debug(f"Move result: {result}")

            logger.info(f"Successfully moved files to: {full_path}")
        except Exception as e:
            logger.error(f"Failed to move files in PikPak: {e}")
            return None

        for source_folder, movers in moved_out_of.items():
            await self._remove_owned_moved_out_folder(source_folder, movers, tracked)
        return [*already_there, *hashes_to_update]

    @downloader_read
    async def held_hashes(self, hashes: Sequence[str]) -> set[str]:
        """Which of ``hashes`` have an offline task, from the task list."""
        if not hashes:
            return set()
        wanted = {h.lower() for h in hashes}
        tasks = await self._tasks.get_all(fresh=True)
        return {h for h in (task_hash(task) for task in tasks) if h in wanted}

    @downloader_read
    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def list_folder(self, folder: str) -> list[FileIdentity]:
        await self._session.ensure_valid_token()
        return await self._single.list_folder(folder)

    @downloader_change
    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def retire_file(
        self, torrent: TrackedTorrent, target: FileIdentity, action: RetireAction
    ) -> tuple[RetireOutcome, str | None]:
        """Only through ``CloudFs`` and the file's own id: never
        ``torrents_delete``, never a folder. A retry reads the folder again,
        so it converges wherever the last attempt stopped."""
        await self._session.ensure_valid_token()
        return await self._single.retire_file(target, action)

    @downloader_change
    async def stage_torrent(self, url: str, staging_folder: str) -> StagedTask:
        """A new offline task in ``staging_folder``; unlike ``add_torrents``
        it deletes no task the account holds for the hash. Not retried: a
        retry after PikPak took the request would stage it twice, so the
        caller looks for it with ``inspect_staged`` before staging again."""
        return await self._single.stage_torrent(url, staging_folder)

    @downloader_read
    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def inspect_staged(
        self, staging_folder: str, torrent_hash: str, task_id: str | None = None
    ) -> StagedStatus:
        await self._session.ensure_valid_token()
        return await self._single.inspect_staged(staging_folder, torrent_hash, task_id)

    @downloader_change
    @pikpak_retry_async(max_retries=3, initial_delay=5.0)
    async def place_file(
        self, source: FileIdentity, dest_folder: str, dest_name: str
    ) -> RenameOutcome:
        await self._session.ensure_valid_token()
        return await self._single.place_file(source, dest_folder, dest_name)

    @downloader_change
    async def cleanup_staging(
        self,
        staging_folder: str,
        task_id: str | None = None,
        file_id: str | None = None,
    ) -> None:
        await self._single.cleanup_staging(staging_folder, task_id, file_id)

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

