"""PikPak cloud drive: folder paths, file lookup, listing, and folder cleanup."""

from __future__ import annotations

import asyncio
import logging
import os

from pikpakapi import PikPakApi

from ..interface import TorrentFile

logger = logging.getLogger(__name__)

# Maximum folder recursion depth to prevent infinite loops
MAX_FOLDER_DEPTH = 20


def folder_key(path: str) -> str:
    """The folder ``path`` names, as pikpakapi's ``path_to_id`` reads and
    creates it: no empty parts, each part stripped of spaces."""
    return "/".join(part.strip() for part in path.split("/") if part)


class CloudFs:
    """Path-based file and folder operations on one PikPak client."""

    def __init__(self, client: PikPakApi):
        self._client = client

    def invalidate_path_cache(self):
        """Clear pikpakapi's internal folder-path-to-ID cache.

        A PikPakDownloader uses one pikpakapi client for all its calls. The
        client's ``_path_id_cache`` maps cloud folder paths to IDs and
        never expires, so after a folder is deleted and recreated the cache
        still holds the old (now-invalid) folder ID.

        Call this at the start of every rename/listing cycle so that
        ``path_to_id`` will re-query PikPak for fresh IDs.
        """
        if hasattr(self._client, "_path_id_cache"):
            self._client._path_id_cache.clear()
            logger.debug("[PikPak] Cleared _path_id_cache")

    async def folder_id(self, path: str) -> str | None:
        """ID of the folder at ``path``, or None when it does not exist.
        Raises when PikPak cannot answer.

        ``path_to_id`` resolves a missing folder to its nearest existing
        parent, so the resolved names must spell the whole path."""
        requested = folder_key(path)
        path_info = await self._client.path_to_id(f"/{requested}", create=False)
        if not path_info:
            return None
        if "/".join(p.get("name", "") for p in path_info) != requested:
            return None
        return path_info[-1].get("id")

    async def live_parent_id(self, file_id: str) -> str | None:
        """Folder that holds ``file_id`` now, or None when the file is gone
        or trashed. Raises when PikPak cannot answer."""
        try:
            info = await self._client._request_get(
                f"https://{self._client.PIKPAK_API_HOST}/drive/v1/files/{file_id}"
            )
        except Exception as e:
            text = str(e).lower()
            if "not found" in text or "not_found" in text or "不存在" in text:
                return None
            raise
        if not isinstance(info, dict) or info.get("trashed"):
            return None
        return info.get("parent_id")

    async def get_or_create_folder(self, path: str) -> str | None:
        """Get or create nested folder structure in PikPak cloud.

        Creates all intermediate folders if they don't exist.

        Args:
            path: Folder path like "/downloads/Bangumi/Anime/SeriesName".

        Returns:
            Folder ID of the leaf folder, or None if creation fails.
        """
        # Ensure path starts with / for path_to_id
        if not path.startswith("/"):
            path = f"/{path}"

        logger.debug(f"Getting or creating folder: {path}")
        try:
            path_ids = await self._client.path_to_id(path, create=True)
        except Exception as e:
            if "cannot be repeated" in str(e):
                logger.debug(f"Folder already exists (concurrent create): {path}")
                path_ids = await self._client.path_to_id(path, create=False)
            else:
                raise

        if path_ids:
            folder_id = path_ids[-1].get("id")
            logger.debug(f"Folder ready: {path} -> {folder_id}")
            return folder_id

        logger.error(f"Failed to get or create folder: {path}")
        return None

    async def find_file_id_by_path(
        self,
        cloud_path: str,
        *,
        warn_on_miss: bool = True,
    ) -> str | None:
        """Find a file ID by its full cloud path.

        Validates full path resolution to avoid returning a parent folder ID
        when the target file doesn't exist (which would cause file_rename to
        rename the folder, corrupting directory structure).

        Args:
            cloud_path: Full path like "/downloads/Bangumi/Series/S01E01.mkv".

        Args:
            warn_on_miss: When False, partial/missing resolution is logged at
                debug level instead of warning. Use this for probe-style checks
                where the caller has a fallback path and doesn't want noisy logs.

        Returns:
            File ID if found, None otherwise.
        """
        # Ensure path starts with /
        if not cloud_path.startswith("/"):
            cloud_path = f"/{cloud_path}"

        # Use path_to_id to resolve the path - it returns list of {id, name} dicts
        logger.debug(f"Looking up file ID for path: {cloud_path}")
        try:
            path_info = await self._client.path_to_id(cloud_path, create=False)
            if path_info:
                returned_path = "/".join([p.get("name", "") for p in path_info])
                requested_path = "/".join(part for part in cloud_path.split("/") if part)

                if returned_path != requested_path:
                    log_fn = logger.warning if warn_on_miss else logger.debug
                    log_fn(
                        f"Partial path resolution in find_file_id_by_path: "
                        f"requested '{cloud_path}' but resolved to "
                        f"'/{returned_path}'. Returning None to prevent "
                        f"operating on wrong file/folder."
                    )
                    return None

                file_id = path_info[-1].get("id")
                logger.debug(f"Found file ID: {file_id} for path: {cloud_path}")
                return file_id
        except Exception as e:
            logger.debug(f"path_to_id failed for {cloud_path}: {e}")

        log_fn = logger.warning if warn_on_miss else logger.debug
        log_fn(f"Could not find file ID for path: {cloud_path}")
        return None

    async def find_file_or_folder_id_by_name(
        self, parent_folder_path: str, name: str
    ) -> tuple[str | None, str]:
        """Find a file or folder ID by exact name match in parent folder.

        More reliable than path_to_id for similar filenames, especially
        with Chinese characters where path_to_id may return incorrect results.

        Args:
            parent_folder_path: Parent folder path (e.g., "AB" or "/AB").
            name: Exact filename or folder name to find.

        Returns:
            Tuple of (file_id, kind) where kind is 'drive#file' or 'drive#folder'.
            Returns (None, "") if not found.
        """
        # Ensure path starts with /
        if not parent_folder_path.startswith("/"):
            parent_folder_path = f"/{parent_folder_path}"

        logger.debug(
            f"Looking up file/folder by name: '{name}' in folder: {parent_folder_path}"
        )

        try:
            # Get folder ID first
            path_info = await self._client.path_to_id(
                parent_folder_path, create=False
            )
            if not path_info:
                logger.debug(f"Parent folder not found: {parent_folder_path}")
                return None, ""

            folder_id = path_info[-1].get("id")
            if not folder_id:
                return None, ""

            # List files in folder
            result = await self._client.file_list(parent_id=folder_id)
            files = result.get("files", [])

            # Match by exact filename
            for f in files:
                if f.get("name") == name:
                    file_id = f.get("id")
                    kind = f.get("kind", "")
                    logger.debug(f"Found {kind}: id={file_id} for name='{name}'")
                    return file_id, kind

            logger.debug(f"File/folder not found: '{name}' in {parent_folder_path}")
            return None, ""

        except Exception as e:
            logger.debug(f"Error finding file by name: {e}")
            return None, ""

    async def resolve_file_id(self, path: str) -> str | None:
        """Find the file at ``path`` by full path, then by name in its folder.

        Returns None when nothing is found or the name match is a folder.
        """
        file_id = await self.find_file_id_by_path(path, warn_on_miss=False)
        if file_id:
            return file_id
        file_id, kind = await self.find_file_or_folder_id_by_name(
            os.path.dirname(path),
            os.path.basename(path),
        )
        return file_id if kind == "drive#file" else None

    async def list_files_in_folder(
        self,
        folder_path: str,
        _visited_ids: set[str] | None = None,
        _depth: int = 0,
    ) -> list[TorrentFile]:
        """List all files in a PikPak cloud folder.

        Recursively lists files, returning media/subtitle files for the Renamer.
        Includes cycle detection to prevent infinite recursion from circular
        folder references.

        Args:
            folder_path: Cloud folder path like "/downloads/Bangumi/Series Name/Season 1".
            _visited_ids: Internal set of already-visited folder IDs (for cycle detection).
            _depth: Internal recursion depth counter.

        Returns:
            List of TorrentFile objects with file names.
        """
        if _visited_ids is None:
            _visited_ids = set()

        # Safety: prevent infinite recursion
        if _depth > MAX_FOLDER_DEPTH:
            logger.warning(
                f"Max folder depth ({MAX_FOLDER_DEPTH}) exceeded at: {folder_path}"
            )
            return []

        files: list[TorrentFile] = []

        try:
            # Get folder ID from path
            if not folder_path.startswith("/"):
                folder_path = f"/{folder_path}"

            path_info = await self._client.path_to_id(folder_path, create=False)
            if not path_info:
                logger.debug(f"Folder not found: {folder_path}")
                return files

            # Validate we got the full path, not a partial match (stale path detection)
            returned_path = "/".join([p.get("name", "") for p in path_info])
            requested_path = folder_path.lstrip("/")

            if returned_path != requested_path:
                logger.warning(
                    f"Stale path detected: requested '{folder_path}' "
                    f"but PikPak only resolved to '/{returned_path}'. "
                    f"Folder may have been moved or deleted."
                )
                return files  # Fail fast - don't list wrong folder

            folder_id = path_info[-1].get("id")
            if not folder_id:
                return files

            # Cycle detection: skip if we've already visited this folder
            if folder_id in _visited_ids:
                logger.warning(
                    f"Circular folder reference detected: {folder_path} "
                    f"(folder_id={folder_id} already visited)"
                )
                return files

            _visited_ids.add(folder_id)

            # List files in the folder
            result = await self._client.file_list(parent_id=folder_id)
            file_list = result.get("files", [])

            for f in file_list:
                file_name = f.get("name", "")
                file_kind = f.get("kind", "")

                # Include files (not folders)
                if file_kind == "drive#file":
                    files.append(
                        TorrentFile(name=file_name, size=0, path=file_name)
                    )
                elif file_kind == "drive#folder":
                    # Recursively list files in subfolders
                    sub_path = f"{folder_path}/{file_name}"
                    sub_files = await self.list_files_in_folder(
                        sub_path, _visited_ids, _depth + 1
                    )
                    # Prepend subfolder name to file paths
                    for sf in sub_files:
                        files.append(
                            TorrentFile(
                                name=f"{file_name}/{sf.name}", size=0, path=f"{file_name}/{sf.path}"
                            )
                        )

        except Exception as e:
            logger.warning(f"[PikPak] Error listing files in {folder_path}: {e}")

        return files

    async def list_direct_files_in_folder(
        self, folder_path: str
    ) -> list[TorrentFile]:
        """List only direct (non-recursive) files in a PikPak cloud folder.

        Unlike list_files_in_folder, this does NOT recurse into subfolders.
        Used to find media files that were moved from a collection subfolder
        to the save_path root by a previous rename cycle.

        Args:
            folder_path: Cloud folder path to list.

        Returns:
            List of TorrentFile objects for files directly in the folder.
        """
        files: list[TorrentFile] = []
        try:
            if not folder_path.startswith("/"):
                folder_path = f"/{folder_path}"

            path_info = await self._client.path_to_id(folder_path, create=False)
            if not path_info:
                return files

            folder_id = path_info[-1].get("id")
            if not folder_id:
                return files

            result = await self._client.file_list(parent_id=folder_id)
            for f in result.get("files", []):
                if f.get("kind") == "drive#file":
                    file_name = f.get("name", "")
                    files.append(
                        TorrentFile(name=file_name, size=0, path=file_name)
                    )
        except Exception as e:
            logger.debug(f"[PikPak] Error listing direct files in {folder_path}: {e}")

        return files

    async def list_all_file_ids_in_folder(
        self,
        folder_path: str,
        _visited_ids: set[str] | None = None,
        _depth: int = 0,
    ) -> list[str]:
        """Recursively collect all file IDs in a folder and its subfolders.

        Unlike list_files_in_folder which returns TorrentFile objects,
        this returns the actual PikPak file IDs needed for move/delete operations.
        Includes cycle detection to prevent infinite recursion from circular
        folder references.

        Args:
            folder_path: Cloud folder path like "/downloads/Bangumi/Series Name/Season 1".
            _visited_ids: Internal set of already-visited folder IDs (for cycle detection).
            _depth: Internal recursion depth counter.

        Returns:
            List of file IDs for all files (not folders) in the tree.
        """
        if _visited_ids is None:
            _visited_ids = set()

        # Safety: prevent infinite recursion
        if _depth > MAX_FOLDER_DEPTH:
            logger.warning(
                f"Max folder depth ({MAX_FOLDER_DEPTH}) exceeded at: {folder_path}"
            )
            return []

        file_ids: list[str] = []

        try:
            # Ensure path starts with /
            if not folder_path.startswith("/"):
                folder_path = f"/{folder_path}"

            path_info = await self._client.path_to_id(folder_path, create=False)
            if not path_info:
                logger.debug(f"Folder not found: {folder_path}")
                return file_ids

            folder_id = path_info[-1].get("id")
            if not folder_id:
                return file_ids

            # Cycle detection: skip if we've already visited this folder
            if folder_id in _visited_ids:
                logger.warning(
                    f"Circular folder reference detected: {folder_path} "
                    f"(folder_id={folder_id} already visited)"
                )
                return file_ids

            _visited_ids.add(folder_id)

            # List files in the folder
            result = await self._client.file_list(parent_id=folder_id)
            file_list = result.get("files", [])

            for f in file_list:
                file_id = f.get("id")
                file_kind = f.get("kind", "")
                file_name = f.get("name", "")

                if file_kind == "drive#file":
                    # It's a file - collect its ID
                    if file_id:
                        file_ids.append(file_id)
                elif file_kind == "drive#folder":
                    # It's a folder - recurse into it
                    sub_path = f"{folder_path}/{file_name}"
                    sub_ids = await self.list_all_file_ids_in_folder(
                        sub_path, _visited_ids, _depth + 1
                    )
                    file_ids.extend(sub_ids)

        except Exception as e:
            logger.debug(f"Error listing file IDs in {folder_path}: {e}")

        return file_ids

    async def delete_empty_folder(
        self, folder_path: str, retries: int = 3, delay: float = 1.0
    ) -> bool:
        """Delete a folder if it's empty.

        Checks if the folder has any files or subfolders, and deletes it
        only if it's completely empty. Used for cleanup after move operations.

        Since PikPak's batch move is async, this method retries with delays
        to allow the move operation to complete before checking.

        Args:
            folder_path: Cloud folder path to check and potentially delete.
            retries: Number of times to retry if folder is not empty.
            delay: Seconds to wait between retries.

        Returns:
            True if folder was deleted or didn't exist, False if not empty.
        """
        # Ensure path starts with /
        if not folder_path.startswith("/"):
            folder_path = f"/{folder_path}"

        for attempt in range(retries):
            try:
                # Get folder ID
                path_info = await self._client.path_to_id(folder_path, create=False)
                if not path_info:
                    logger.debug(f"Folder not found (already deleted?): {folder_path}")
                    return True

                folder_id = path_info[-1].get("id")
                if not folder_id:
                    return True

                # Check if folder is empty
                result = await self._client.file_list(parent_id=folder_id)
                files = result.get("files", [])

                if files:
                    if attempt < retries - 1:
                        # PikPak move is async, wait and retry
                        logger.debug(
                            f"Folder not empty yet ({len(files)} items), "
                            f"waiting {delay}s for async move to complete... "
                            f"(attempt {attempt + 1}/{retries})"
                        )
                        await asyncio.sleep(delay)
                        continue
                    else:
                        logger.debug(
                            f"Folder not empty, skipping deletion: {folder_path} ({len(files)} items)"
                        )
                        return False

                # Folder is empty, delete it
                logger.info(f"Deleting empty source folder: {folder_path}")
                await self._client.delete_to_trash(ids=[folder_id])
                logger.debug(f"Successfully deleted empty folder: {folder_path}")
                return True

            except Exception as e:
                logger.debug(f"Error checking/deleting folder {folder_path}: {e}")
                return False

        return False
