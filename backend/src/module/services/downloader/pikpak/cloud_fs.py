"""PikPak cloud drive: folder paths, file lookup, listing, and folder cleanup."""

from __future__ import annotations

import asyncio
import logging
import os

from pikpakapi import PikPakApi

from module.domain.value_objects import folder_key

from ..interface import TorrentFile

logger = logging.getLogger(__name__)

# Maximum folder recursion depth to prevent infinite loops
MAX_FOLDER_DEPTH = 20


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

    async def _children(self, folder_id: str) -> list[dict]:
        """Every entry directly in ``folder_id``, read from all pages."""
        entries: list[dict] = []
        token = None
        seen: set[str] = set()
        while True:
            page = await self._client.file_list(
                parent_id=folder_id, next_page_token=token
            )
            entries.extend(page.get("files", []))
            token = page.get("next_page_token")
            if not token:
                return entries
            if token in seen:
                raise RuntimeError(
                    f"PikPak repeated a page token listing folder {folder_id}"
                )
            seen.add(token)

    async def find_file_id_by_path(self, cloud_path: str) -> str | None:
        """ID of the file at ``cloud_path``, or None.

        pikpakapi's ``path_to_id`` reads its cache before it lists, so a
        rename cycle over one folder lists it once. It strips every part and
        stops at the nearest existing parent, so the resolved names must spell
        the folder as ``folder_key`` reads it and the file name exactly;
        otherwise this would return a parent folder, or a file whose name
        differs only by spaces.
        """
        folder, name = os.path.split(cloud_path)
        key = folder_key(folder)
        requested = f"{key}/{name}" if key else name
        try:
            path_info = await self._client.path_to_id(f"/{requested}", create=False)
        except Exception as e:
            logger.debug(f"path_to_id failed for {cloud_path}: {e}")
            return None
        if not path_info or "/".join(p.get("name", "") for p in path_info) != requested:
            logger.debug(f"No file at {cloud_path}")
            return None
        return path_info[-1].get("id")

    async def find_file_or_folder_id_by_name(
        self, parent_folder_path: str, name: str
    ) -> tuple[str | None, str]:
        """ID and kind (``drive#file`` or ``drive#folder``) of the entry named
        exactly ``name`` in the folder ``parent_folder_path``, or (None, "").

        Reads the whole listing, so it finds names ``path_to_id`` cannot (a
        name with surrounding spaces, similar Chinese names).
        """
        try:
            folder_id = await self.folder_id(parent_folder_path)
            if not folder_id:
                logger.debug(f"Parent folder not found: {parent_folder_path}")
                return None, ""
            for entry in await self._children(folder_id):
                if entry.get("name") == name:
                    return entry.get("id"), entry.get("kind", "")
        except Exception as e:
            logger.debug(f"Error finding '{name}' in {parent_folder_path}: {e}")
            return None, ""
        logger.debug(f"File/folder not found: '{name}' in {parent_folder_path}")
        return None, ""

    async def resolve_file_id(self, path: str) -> str | None:
        """Find the file at ``path`` by full path, then by name in its folder.

        Returns None when nothing is found or the name match is a folder.
        """
        file_id = await self.find_file_id_by_path(path)
        if file_id:
            return file_id
        file_id, kind = await self.find_file_or_folder_id_by_name(
            os.path.dirname(path),
            os.path.basename(path),
        )
        return file_id if kind == "drive#file" else None

    async def _walk_files(
        self, folder_id: str, label: str, visited: set[str], depth: int
    ) -> list[tuple[str, dict]]:
        """Each file under ``folder_id`` with its path relative to it.
        Walks by folder ID, so a subfolder name with spaces is read too."""
        if depth > MAX_FOLDER_DEPTH:
            logger.warning(f"Max folder depth ({MAX_FOLDER_DEPTH}) exceeded at: {label}")
            return []
        if folder_id in visited:
            logger.warning(
                f"Circular folder reference detected: {label} "
                f"(folder_id={folder_id} already visited)"
            )
            return []
        visited.add(folder_id)
        found: list[tuple[str, dict]] = []
        for entry in await self._children(folder_id):
            name = entry.get("name", "")
            kind = entry.get("kind", "")
            if kind == "drive#file":
                found.append((name, entry))
            elif kind == "drive#folder" and entry.get("id"):
                for rel, sub in await self._walk_files(
                    entry["id"], f"{label}/{name}", visited, depth + 1
                ):
                    found.append((f"{name}/{rel}", sub))
        return found

    async def _tree(self, folder_path: str) -> list[tuple[str, dict]] | None:
        """``_walk_files`` of the folder at ``folder_path``; None when it is
        missing or cannot be read."""
        try:
            folder_id = await self.folder_id(folder_path)
            if not folder_id:
                logger.debug(f"Folder not found: {folder_path}")
                return None
            return await self._walk_files(folder_id, folder_path, set(), 0)
        except Exception as e:
            logger.warning(f"[PikPak] Error listing files in {folder_path}: {e}")
            return None

    async def list_files_in_folder(self, folder_path: str) -> list[TorrentFile]:
        """Media and subtitle files under ``folder_path``, recursively, with
        paths relative to it, for the Renamer. Empty when the folder is missing."""
        return [
            TorrentFile(name=rel, size=0, path=rel)
            for rel, _ in await self._tree(folder_path) or []
        ]

    async def list_direct_files_in_folder(
        self, folder_path: str
    ) -> list[TorrentFile]:
        """Files directly in ``folder_path``, not in its subfolders.

        Used to find media files that were moved from a collection subfolder
        to the save_path root by a previous rename cycle.
        """
        try:
            folder_id = await self.folder_id(folder_path)
            if not folder_id:
                return []
            entries = await self._children(folder_id)
        except Exception as e:
            logger.debug(f"[PikPak] Error listing direct files in {folder_path}: {e}")
            return []
        return [
            TorrentFile(name=entry.get("name", ""), size=0, path=entry.get("name", ""))
            for entry in entries
            if entry.get("kind") == "drive#file"
        ]

    async def list_all_file_ids_in_folder(self, folder_path: str) -> list[str]:
        """IDs of every file under ``folder_path``, recursively, for a move or
        delete. Empty when the folder is missing or cannot be read in full."""
        return [
            entry["id"]
            for _, entry in await self._tree(folder_path) or []
            if entry.get("id")
        ]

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
                folder_id = await self.folder_id(folder_path)
                if not folder_id:
                    logger.debug(f"Folder not found (already deleted?): {folder_path}")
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
