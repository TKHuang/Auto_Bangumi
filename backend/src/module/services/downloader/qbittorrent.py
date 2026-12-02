"""qBittorrent downloader adapter implementing DownloaderProtocol.

Wraps qbittorrent-api Client with async methods using asyncio.to_thread().
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, cast

from qbittorrentapi import Client, LoginFailed
from qbittorrentapi.exceptions import (
    APIConnectionError,
    Conflict409Error,
    Forbidden403Error,
)

from module.concurrency.mutation import downloader_change, downloader_read
from module.conf import settings
from module.domain.value_objects import folder_below, folder_key

from .interface import (
    DownloaderCapabilities,
    DownloaderUnsupported,
    FileIdentity,
    RenameOutcome,
    RetireAction,
    RetireOutcome,
    StagedStatus,
    StagedTask,
    TorrentFile,
    TorrentInfo,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from qbittorrentapi.torrents import TorrentDictionary

    from module.domain.value_objects import OwnedTorrents, TrackedTorrent

logger = logging.getLogger(__name__)

_NO_STAGING = (
    "qBittorrent holds one copy of a torrent, so a release cannot be downloaded "
    "again into a staging folder"
)


def _field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    try:
        return item[name]
    except (KeyError, TypeError):
        return getattr(item, name, default)


def _progress(item: Any, missing: float) -> float:
    try:
        return float(_field(item, "progress", missing))
    except (TypeError, ValueError):
        return 0.0


class QBittorrentDownloader:
    """qBittorrent downloader implementation using qbittorrent-api library."""

    supports_torrent_files: bool = True
    capabilities = DownloaderCapabilities(can_stage=False, retire_actions=frozenset({"delete"}))

    def __init__(self, host: str, username: str, password: str, ssl: bool):
        self._client: Client = Client(
            host=host,
            username=username,
            password=password,
            VERIFY_WEBUI_CERTIFICATE=ssl,
            DISABLE_LOGGING_DEBUG_OUTPUT=True,
            REQUESTS_ARGS={"timeout": (3.1, 10)},
        )
        self.host: str = host
        self.username: str = username

    async def auth(self, retry: int = 3) -> bool:
        """Authenticate with qBittorrent server with retry logic."""
        times = 0
        while times < retry:
            try:
                await asyncio.to_thread(self._client.auth_log_in)
                return True
            except LoginFailed:
                logger.error(
                    f"Can't login qBittorrent Server {self.host} by {self.username}, retry in 5 seconds."
                )
                await asyncio.sleep(5)
                times += 1
            except Forbidden403Error:
                logger.error("Login refused by qBittorrent Server")
                logger.info("Please release the IP in qBittorrent Server")
                break
            except APIConnectionError:
                logger.error("Cannot connect to qBittorrent Server")
                logger.info("Please check the IP and port in WebUI settings")
                await asyncio.sleep(10)
                times += 1
            except Exception as e:
                logger.error(f"Unknown error: {e}")
                break
        return False

    async def logout(self) -> None:
        """Logout from qBittorrent server."""
        await asyncio.to_thread(self._client.auth_log_out)

    async def check_host(self) -> bool:
        """Check if qBittorrent host is reachable."""
        try:
            await asyncio.to_thread(self._client.app_version)
            return True
        except APIConnectionError:
            return False

    @downloader_change
    async def add_torrents(
        self,
        urls: list[str] | None = None,
        save_path: str | None = None,
        torrent_files: list[bytes] | None = None,
        tracked: Sequence[TrackedTorrent] = (),
    ) -> bool:
        """Add torrents to qBittorrent."""
        resp = await asyncio.to_thread(
            self._client.torrents_add,
            is_paused=False,
            urls=urls,
            torrent_files=torrent_files,
            save_path=save_path,
            category="Bangumi",
            use_auto_torrent_management=False,
            content_layout="NoSubFolder",
        )
        return resp == "Ok."

    @downloader_read
    async def torrents_info(
        self,
        tracked: Sequence[TrackedTorrent],
        status_filter: str | None = None,
        category: str | None = None,
        tag: str | None = None,
    ) -> list[TorrentInfo]:
        """Get torrent information from qBittorrent.

        qBittorrent knows its own save paths, so ``tracked`` is not used.
        """
        torrents: Any = await asyncio.to_thread(
            self._client.torrents_info,
            status_filter=status_filter,  # type: ignore[arg-type]
            category=category,
            tag=tag,
        )

        result: list[TorrentInfo] = []
        for t in torrents:
            try:
                t_dict = dict(t)
                if not t_dict:
                    raise ValueError("Empty dict")
            except (TypeError, ValueError):
                t_dict = {
                    "hash": getattr(t, "hash", ""),
                    "name": getattr(t, "name", ""),
                    "state": getattr(t, "state", ""),
                    "progress": getattr(t, "progress", 0.0),
                    "save_path": getattr(t, "save_path", ""),
                    "size": getattr(t, "size", 0),
                    "files": getattr(t, "files", []),
                }

            files_data = t_dict.get("files", [])
            files: list[TorrentFile] = []
            if isinstance(files_data, list):
                for f in files_data:
                    try:
                        f_dict = dict(f)
                        if not f_dict:
                            raise ValueError("Empty dict")
                    except (TypeError, ValueError):
                        f_dict = {
                            "name": getattr(f, "name", ""),
                            "size": getattr(f, "size", 0),
                        }
                    files.append(
                        TorrentFile(
                            name=str(f_dict.get("name", "")),
                            size=int(f_dict.get("size", 0)),
                            path=str(f_dict.get("name", "")),
                        )
                    )

            result.append(
                TorrentInfo(
                    hash=str(t_dict.get("hash", "")),
                    name=str(t_dict.get("name", "")),
                    state=str(t_dict.get("state", "")),
                    progress=float(t_dict.get("progress", 0.0)),
                    save_path=str(t_dict.get("save_path", "")),
                    size=int(t_dict.get("size", 0)),
                    files=files,
                )
            )
        return result

    @downloader_change
    async def torrents_rename_file(
        self, torrent: TorrentInfo, old_path: str, new_path: str
    ) -> RenameOutcome:
        """Rename a file within a torrent.

        qBittorrent returns ``Conflict409`` when ``new_path`` is already taken
        by another file in the same torrent or save location. We surface that
        as ``CONFLICT`` so the renamer can record it instead of silently
        dropping the file. Any other exception bubbles up as ``ERROR``.
        """
        try:
            await asyncio.to_thread(
                self._client.torrents_rename_file,
                torrent_hash=torrent.hash,
                old_path=old_path,
                new_path=new_path,
            )
            return RenameOutcome.OK
        except Conflict409Error:
            logger.warning(
                "[qBittorrent] Rename conflict: '%s' already exists, skipping rename of '%s'",
                new_path,
                old_path,
            )
            return RenameOutcome.CONFLICT
        except Exception as exc:  # noqa: BLE001 — adapter boundary
            logger.error(
                "[qBittorrent] rename failed: '%s' -> '%s': %s",
                old_path,
                new_path,
                exc,
            )
            return RenameOutcome.ERROR

    @downloader_change
    async def torrents_delete(
        self,
        hashes: list[str],
        tracked: OwnedTorrents,
        delete_files: bool = True,
    ) -> bool:
        """Delete torrents from qBittorrent."""
        await asyncio.to_thread(
            self._client.torrents_delete,
            delete_files=delete_files,
            torrent_hashes=hashes,
        )
        return True

    @downloader_change
    async def move_torrent(
        self,
        hashes: list[str],
        tracked: OwnedTorrents,
        new_location: str,
    ) -> list[str] | None:
        """Move torrent to a new location.

        qBittorrent tracks its own paths, so there is nothing for the caller
        to record: return no hashes.
        """
        await asyncio.to_thread(
            self._client.torrents_set_location,
            new_location,
            hashes,
        )
        return []

    @downloader_read
    async def held_hashes(self, hashes: Sequence[str]) -> set[str]:
        if not hashes:
            return set()
        torrents: Any = await asyncio.to_thread(
            self._client.torrents_info, torrent_hashes=list(hashes)
        )
        held: set[str] = set()
        for t in torrents:
            hash_val = t.get("hash") if isinstance(t, dict) else getattr(t, "hash", None)
            if hash_val:
                held.add(str(hash_val).lower())
        return held

    @downloader_read
    async def get_hash_status_map(
        self, tracked: Sequence[TrackedTorrent], category: str = "Bangumi"
    ) -> dict[str, str]:
        """Get a mapping of torrent hashes to their qBittorrent state."""
        try:
            torrents: Any = await asyncio.to_thread(
                self._client.torrents_info,
                category=category,
            )
            result: dict[str, str] = {}
            for t in torrents:
                try:
                    t_dict = dict(t)
                    if not t_dict:
                        raise ValueError("Empty dict")
                    hash_val = t_dict.get("hash")
                    state_val = t_dict.get("state", "unknown")
                except (TypeError, ValueError):
                    hash_val = getattr(t, "hash", None)
                    state_val = getattr(t, "state", "unknown")
                if hash_val:
                    result[str(hash_val)] = str(state_val)
            return result
        except Exception as e:
            logger.warning(f"[Downloader] Failed to get hash status map: {e}")
            return {}

    # qBittorrent removes a file only with its torrent, and knows only the
    # files of its torrents. So a file is one single-file torrent: its id is
    # the torrent hash, and retiring it deletes that torrent with its file.

    async def _single_file_torrents(
        self, hashes: list[str] | None = None, folder: str | None = None
    ) -> list[tuple[Any, list]]:
        """The torrents of ``hashes`` (all when None) saved in ``folder`` (any
        when None), each with its files: the file list is read only for those."""
        kwargs = {"torrent_hashes": hashes} if hashes else {}
        torrents: Any = await asyncio.to_thread(self._client.torrents_info, **kwargs)
        result = []
        for torrent in torrents:
            if folder is not None and folder_key(str(_field(torrent, "save_path", ""))) != folder_key(folder):
                continue
            files: Any = await asyncio.to_thread(
                self._client.torrents_files, torrent_hash=_field(torrent, "hash")
            )
            result.append((torrent, list(files)))
        return result

    @downloader_read
    async def list_folder(self, folder: str) -> list[FileIdentity]:
        """The files of the single-file torrents saved in ``folder``. A file
        is ``complete`` only when its torrent reports progress 1 (and the
        file too, when it reports its own): a rechecked torrent downloading
        again still reports the full size of its file."""
        found: list[FileIdentity] = []
        for torrent, files in await self._single_file_torrents(folder=folder):
            torrent_hash = str(_field(torrent, "hash", "")).lower()
            torrent_done = _progress(torrent, 0.0) >= 1.0
            for file in files:
                name = str(_field(file, "name", ""))
                if name and "/" not in name:
                    found.append(
                        FileIdentity(
                            folder=folder,
                            name=name,
                            file_id=torrent_hash,
                            size=int(_field(file, "size", 0) or 0),
                            owner_hash=torrent_hash,
                            complete=torrent_done and _progress(file, 1.0) >= 1.0,
                        )
                    )
        return found

    @downloader_change
    async def retire_file(
        self, torrent: TrackedTorrent, target: FileIdentity, action: RetireAction
    ) -> tuple[RetireOutcome, str | None]:
        if action != "delete":
            return RetireOutcome.UNSUPPORTED, None
        if not folder_below(settings.downloader.path, target.folder):
            return RetireOutcome.REFUSED, None
        torrent_hash = torrent.hash.lower()
        if target.file_id is not None and target.file_id.lower() != torrent_hash:
            return RetireOutcome.REFUSED, None
        held = await self._single_file_torrents([torrent_hash])
        if not held:
            return RetireOutcome.ALREADY_GONE, None
        info, files = held[0]
        if len(files) != 1:
            return RetireOutcome.UNSUPPORTED, None
        file = files[0]
        if (
            folder_key(str(_field(info, "save_path", ""))) != folder_key(target.folder)
            or str(_field(file, "name", "")) != target.name
            or (target.size is not None and int(_field(file, "size", 0) or 0) != target.size)
        ):
            return RetireOutcome.REFUSED, None
        await asyncio.to_thread(
            self._client.torrents_delete, delete_files=True, torrent_hashes=[torrent_hash]
        )
        return RetireOutcome.RETIRED, torrent_hash

    @downloader_change
    async def stage_torrent(self, url: str, staging_folder: str) -> StagedTask:
        raise DownloaderUnsupported(_NO_STAGING)

    @downloader_read
    async def inspect_staged(
        self, staging_folder: str, torrent_hash: str, task_id: str | None = None
    ) -> StagedStatus:
        raise DownloaderUnsupported(_NO_STAGING)

    @downloader_change
    async def place_file(
        self, source: FileIdentity, dest_folder: str, dest_name: str
    ) -> RenameOutcome:
        """Rename a single-file torrent's file in its own folder."""
        if folder_key(source.folder) != folder_key(dest_folder) or not source.file_id:
            raise DownloaderUnsupported("qBittorrent renames a file only inside its torrent")
        occupants = [f for f in await self.list_folder(dest_folder) if f.name == dest_name]
        if any(f.file_id != source.file_id.lower() for f in occupants):
            return RenameOutcome.CONFLICT
        if occupants:
            return RenameOutcome.OK
        info = TorrentInfo(
            hash=source.file_id, name="", state="", progress=1.0,
            save_path=dest_folder, size=0, files=[],
        )
        return await self.torrents_rename_file(info, source.name, dest_name)

    @downloader_change
    async def cleanup_staging(
        self,
        staging_folder: str,
        task_id: str | None = None,
        file_id: str | None = None,
    ) -> None:
        return None
