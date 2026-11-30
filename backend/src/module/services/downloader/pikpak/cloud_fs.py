"""PikPak cloud drive: folder paths, file lookup, listing, and folder cleanup."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time

from pikpakapi import PikPakApi

from ....domain.value_objects import folder_below
from ..interface import TorrentFile

logger = logging.getLogger(__name__)

# Maximum folder recursion depth to prevent infinite loops
MAX_FOLDER_DEPTH = 20

# pikpakapi's ``file_list`` always adds ``phase == PHASE_TYPE_COMPLETE``, and
# ``additional_filters`` can only replace that key. A file or batch folder an
# offline task still writes is left out of it, so emptiness reads this.
EVERY_PHASE_FILTER = json.dumps({"trashed": {"eq": False}})

FILE_KIND = "drive#file"
FILE_LIVE = "live"
FILE_TRASHED = "trashed"
FILE_GONE = "gone"

PATH_CACHE_MAX_AGE = 10.0


async def _now(call):
    return await call()


def _parts(path: str) -> list[str]:
    return [part for part in path.split("/") if part]


class CloudFs:
    """Path-based file and folder operations on one PikPak client."""

    def __init__(self, client: PikPakApi):
        self._client = client
        self._path_cache_cleared_at = time.monotonic()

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
        self._path_cache_cleared_at = time.monotonic()

    def invalidate_path_cache_older_than(self, max_age: float = PATH_CACHE_MAX_AGE):
        """Clear the path cache unless it was cleared within ``max_age``
        seconds. Every folder ID in it was read after that clear, so none is
        older than ``max_age``."""
        if time.monotonic() - self._path_cache_cleared_at > max_age:
            self.invalidate_path_cache()

    async def folder_id(self, path: str) -> str | None:
        """ID of the folder at ``path``, or None when it does not exist.
        Raises when PikPak cannot answer."""
        return await self._folder(_parts(path), create=False)

    async def _folder(self, parts: list[str], create: bool) -> str | None:
        """ID of the folder ``parts`` names; with ``create``, make the missing ones.

        pikpakapi's ``path_to_id`` reads its cache first, so it is asked
        first. It strips every part, answers a missing folder with its
        nearest existing parent, and, below a folder it found on a later page,
        lists the next folder from that page's token and misses. So its
        answer is kept only as far as each name is exactly the part; the rest
        is listed here in full and remembered in its cache. Below a folder
        made here nothing exists, so nothing is listed.
        """
        if not parts:
            return None
        resolved = await self._client.path_to_id("/" + "/".join(parts), create=False)
        folder, depth = None, 0
        for record, part in zip(resolved or [], parts):
            if record.get("file_type") == "file" or record.get("name") != part:
                break
            folder, depth = record.get("id"), depth + 1
        made = False
        for index in range(depth, len(parts)):
            part = parts[index]
            entry = None if made else await self._child_folder(folder, part)
            if entry is None:
                if not create:
                    return None
                entry = await self._create_folder(folder, part)
                made = True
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

    async def _create_folder(self, parent_id: str | None, part: str) -> dict:
        name = part.strip()
        if not name:
            raise ValueError(f"Cannot create a folder named {part!r}")
        try:
            created = await self._client.create_folder(name=name, parent_id=parent_id)
            return {"id": created["file"]["id"], "name": name}
        except Exception as e:
            if "cannot be repeated" not in str(e):
                raise
        existing = await self._child_folder(parent_id, name)
        if existing is None:
            raise RuntimeError(f"PikPak says folder {name!r} exists but does not list it")
        return existing

    async def is_file(self, file_id: str) -> bool:
        """True when ``file_id`` is a file (not a folder), not trashed.
        Raises when PikPak cannot answer."""
        info = await self._client._request_get(
            f"https://{self._client.PIKPAK_API_HOST}/drive/v1/files/{file_id}"
        )
        return (
            isinstance(info, dict)
            and info.get("kind") == "drive#file"
            and not info.get("trashed")
        )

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

    async def file_status(self, file_id: str) -> tuple[str, dict]:
        """Whether ``file_id`` is ``live``, ``trashed`` or ``gone``, with
        what PikPak says about it (empty unless live).

        PikPak answers a file in the recycle bin with HTTP 400
        ``file_in_recycle_bin`` and a deleted one with 404 ``file_not_found``;
        pikpakapi keeps only the description of an error, so this reads the
        response itself. Raises on any other answer.
        """
        client = self._client
        response = await client.httpx_client.request(
            "GET",
            f"https://{client.PIKPAK_API_HOST}/drive/v1/files/{file_id}",
            headers=client.get_headers(),
        )
        try:
            body = response.json() or {}
        except ValueError:
            body = {}
        error = body.get("error", "") if isinstance(body, dict) else ""
        if response.status_code == 200 and not error:
            return (FILE_TRASHED if body.get("trashed") else FILE_LIVE), body
        if error == "file_in_recycle_bin":
            return FILE_TRASHED, {}
        if response.status_code == 404 or error == "file_not_found":
            return FILE_GONE, {}
        raise RuntimeError(
            f"PikPak answered {response.status_code} for file {file_id}: "
            f"{error} {body.get('error_description', '') if isinstance(body, dict) else ''}"
        )

    async def direct_entries(self, folder_path: str) -> list[dict] | None:
        """Every entry directly in the folder at ``folder_path``, in any
        phase, read from all pages; None when the folder does not exist.
        Raises when PikPak cannot answer."""
        folder_id = await self.folder_id(folder_path)
        if folder_id is None:
            return None
        return await self._children(folder_id, every_phase=True)

    async def get_or_create_folder(self, path: str) -> str | None:
        """ID of the folder at ``path``, creating the missing folders.
        None for an empty path. Raises when PikPak cannot answer."""
        folder_id = await self._folder(_parts(path), create=True)
        if folder_id is None:
            logger.error(f"Failed to get or create folder: {path}")
        return folder_id

    async def _children(self, folder_id: str | None, every_phase: bool = False) -> list[dict]:
        """Every complete entry directly in ``folder_id``, read from all pages.
        With ``every_phase``, also the files and folders still downloading."""
        entries: list[dict] = []
        token = None
        seen: set[str] = set()
        while True:
            if every_phase:
                page = await self._client._request_get(
                    f"https://{self._client.PIKPAK_API_HOST}/drive/v1/files",
                    {
                        "parent_id": folder_id,
                        "thumbnail_size": "SIZE_MEDIUM",
                        "limit": 100,
                        "with_audit": "true",
                        "page_token": token,
                        "filters": EVERY_PHASE_FILTER,
                    },
                )
            else:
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

        Asks pikpakapi's cache-backed ``path_to_id``, so a rename cycle over
        one folder lists it once. It strips every part and stops at the
        nearest existing parent, so every name must be its part exactly and
        the last one not a folder; otherwise this would return a parent
        folder, a sibling whose name differs only by spaces, or a folder.
        ``resolve_file_id`` falls back to ``find_file_or_folder_id_by_name``.
        """
        parts = _parts(cloud_path)
        if not parts:
            return None
        try:
            resolved = await self._client.path_to_id("/" + "/".join(parts), create=False)
        except Exception as e:
            logger.debug(f"path_to_id failed for {cloud_path}: {e}")
            return None
        if (
            not resolved
            or len(resolved) != len(parts)
            or resolved[-1].get("file_type") == "folder"
            or any(record.get("name") != part for record, part in zip(resolved, parts))
        ):
            logger.debug(f"No file at {cloud_path}")
            return None
        return resolved[-1].get("id")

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
        """``_walk_files`` of the folder at ``folder_path``: empty when it is
        missing, None when it or a subfolder cannot be read."""
        try:
            folder_id = await self.folder_id(folder_path)
            if not folder_id:
                logger.debug(f"Folder not found: {folder_path}")
                return []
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

    async def list_all_file_ids_in_folder(self, folder_path: str) -> list[str] | None:
        """IDs of every file under ``folder_path``, recursively, for a move.
        Empty when the folder is missing; None when it cannot be read in full,
        so the caller does not take part of it for all of it."""
        tree = await self._tree(folder_path)
        if tree is None:
            return None
        return [entry["id"] for _, entry in tree if entry.get("id")]

    async def remove_empty_folders(
        self,
        folder_path: str,
        base_path: str,
        retries: int = 1,
        delay: float = 1.0,
        step=_now,
    ) -> None:
        """Trash the folder at ``folder_path`` if it is empty, then each
        parent that is empty once its child is gone, up to but not including
        ``base_path``. Only folders strictly below ``base_path`` (by
        ``folder_key``) are trashed, and nothing at all when ``base_path`` is
        the root.

        Each folder is listed right before it is trashed, entries still
        downloading included. A missing folder stops the walk, so its parent
        stays. PikPak finishes a batch move later, so the first folder is
        listed up to ``retries`` times, ``delay`` apart, before it counts as
        not empty. Each PikPak call runs through ``step`` (``step(call)``
        awaits ``call()``), so a caller can retry one call where it failed.
        Raises when PikPak cannot answer.
        """
        parts = _parts(folder_path)
        while parts:
            path = "/" + "/".join(parts)
            if not folder_below(base_path, path):
                return
            folder_id = await step(lambda: self.folder_id(path))
            if folder_id is None:
                return
            for attempt in range(retries):
                if not await step(lambda: self._children(folder_id, every_phase=True)):
                    break
                if attempt < retries - 1:
                    await asyncio.sleep(delay)
            else:
                logger.debug(f"[PikPak] Keeping folder that is not empty: {path}")
                return
            await step(lambda: self._client.delete_to_trash(ids=[folder_id]))
            self.invalidate_path_cache()
            logger.info(f"[PikPak] Trashed empty folder: {path}")
            parts, retries = parts[:-1], 1
