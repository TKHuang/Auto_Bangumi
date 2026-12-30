"""PikPak cloud drive read by folder path: folder lookup and listing."""

from __future__ import annotations

import json
import logging

from pikpakapi import PikPakApi

from ..interface import TorrentFile

logger = logging.getLogger(__name__)

# Maximum folder recursion depth to prevent infinite loops
MAX_FOLDER_DEPTH = 20

# pikpakapi's ``file_list`` always adds ``phase == PHASE_TYPE_COMPLETE``, and
# ``additional_filters`` can only replace that key. A file or batch folder an
# offline task still writes is left out of it, so emptiness reads this.
EVERY_PHASE_FILTER = json.dumps({"trashed": {"eq": False}})


class CloudFs:
    """Path-based folder reads on one PikPak client."""

    def __init__(self, client: PikPakApi):
        self._client = client

    def invalidate_path_cache(self):
        """Clear pikpakapi's internal folder-path-to-ID cache.

        A PikPakDownloader uses one pikpakapi client for all its calls. The
        client's ``_path_id_cache`` maps cloud folder paths to IDs and
        never expires, so after a folder is deleted and recreated the cache
        still holds the old (now-invalid) folder ID.

        Call this at the start of every listing cycle so that
        ``path_to_id`` will re-query PikPak for fresh IDs.
        """
        if hasattr(self._client, "_path_id_cache"):
            self._client._path_id_cache.clear()
            logger.debug("[PikPak] Cleared _path_id_cache")

    async def folder_id(self, path: str) -> str | None:
        """ID of the folder at ``path``, or None when it does not exist or
        ``path`` is empty. Raises when PikPak cannot answer.

        pikpakapi's ``path_to_id`` reads its cache first, so it is asked
        first. It strips every part, answers a missing folder with its
        nearest existing parent, and, below a folder it found on a later page,
        lists the next folder from that page's token and misses. So its
        answer is kept only as far as each name is exactly the part; the rest
        is listed here in full and remembered in its cache.
        """
        parts = [part for part in path.split("/") if part]
        if not parts:
            return None
        resolved = await self._client.path_to_id("/" + "/".join(parts), create=False)
        folder, depth = None, 0
        for record, part in zip(resolved or [], parts):
            if record.get("file_type") == "file" or record.get("name") != part:
                break
            folder, depth = record.get("id"), depth + 1
        for index in range(depth, len(parts)):
            entry = await self._child_folder(folder, parts[index])
            if entry is None:
                return None
            folder = entry["id"]
            self._remember(parts[: index + 1], entry)
        return folder

    def _remember(self, parts: list[str], entry: dict) -> None:
        """Put a folder in pikpakapi's path cache, keyed as ``path_to_id``
        reads it. Only a path whose parts carry no outer spaces: ``path_to_id``
        strips them, so it would also read such a key for another folder."""
        cache = getattr(self._client, "_path_id_cache", None)
        if not isinstance(cache, dict):
            return
        if entry.get("name") != parts[-1] or any(p != p.strip() for p in parts):
            return
        cache["/" + "/".join(parts)] = {
            "id": entry["id"], "name": entry["name"], "file_type": "folder",
        }

    async def _child_folder(self, parent_id: str | None, part: str) -> dict | None:
        """The folder in ``parent_id`` named ``part``, else named ``part``
        stripped, as pikpakapi creates it."""
        folders = [
            entry
            for entry in await self._children(parent_id)
            if "folder" in entry.get("kind", "") and entry.get("id")
        ]
        for name in (part, part.strip()):
            for entry in folders:
                if entry.get("name") == name:
                    return entry
        return None

    async def _children(self, folder_id: str | None) -> list[dict]:
        """Every complete entry directly in ``folder_id``, read from all pages."""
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

    async def _tree(self, folder_path: str) -> list[tuple[str, dict]]:
        """``_walk_files`` of the folder at ``folder_path``: empty when it is
        missing. Raises when it or a subfolder cannot be read."""
        folder_id = await self.folder_id(folder_path)
        if not folder_id:
            logger.debug(f"Folder not found: {folder_path}")
            return []
        return await self._walk_files(folder_id, folder_path, set(), 0)

    async def list_files_in_folder(
        self, folder_path: str, raise_on_error: bool = False
    ) -> list[TorrentFile]:
        """Media and subtitle files under ``folder_path``, recursively, with
        paths relative to it, for the Renamer. Empty when the folder is
        missing, and when it cannot be read unless ``raise_on_error``."""
        try:
            tree = await self._tree(folder_path)
        except Exception as e:
            if raise_on_error:
                raise
            logger.warning(f"[PikPak] Error listing files in {folder_path}: {e}")
            return []
        return [TorrentFile(name=rel, size=0, path=rel) for rel, _ in tree]

    async def list_direct_files_in_folder(
        self, folder_path: str, raise_on_error: bool = False
    ) -> list[TorrentFile]:
        """Files directly in ``folder_path``, not in its subfolders.

        Used to find media files that were moved from a collection subfolder
        to the save_path root by a previous rename cycle. Empty when the
        folder is missing, and when it cannot be read unless ``raise_on_error``.
        """
        try:
            folder_id = await self.folder_id(folder_path)
            if not folder_id:
                return []
            entries = await self._children(folder_id)
        except Exception as e:
            if raise_on_error:
                raise
            logger.debug(f"[PikPak] Error listing direct files in {folder_path}: {e}")
            return []
        return [
            TorrentFile(name=entry.get("name", ""), size=0, path=entry.get("name", ""))
            for entry in entries
            if entry.get("kind") == "drive#file"
        ]
