"""qBittorrent downloader adapter implementing PathDownloaderProtocol.

Wraps qbittorrent-api Client with async methods using asyncio.to_thread().

qBittorrent answers most calls before it does them, and answers some it never
does. Measured on 4.6.7, 5.1.4 and 5.3.2 (``scripts/qbittorrent/check.sh``
runs ``tests/test_services/test_qbittorrent_contract.py`` against all three):

* an add by URL is accepted whatever the URL gives, a 404 or a torrent it
  already holds included: only ``held`` says whether a torrent is there;
* a rename or a move onto a name another file has in the folder is accepted
  too. Before 5.2 the rename overwrites that file; the move leaves the
  torrent's own file behind and points the torrent at the other one. So both
  look at the folder first, and a rename is ``OK`` only once it reads back;
* before 5.2 a delete is answered up to 0.3 s before the files go, and what
  goes is whatever has the name by then: a new file renamed onto it in between
  was lost in 4 of 6 tries. So a delete answers once the disk lost the files;
* 5.3 lists a file's new name before the disk has it, and for 1.5 s after a
  rename a delete leaves the renamed file behind. So a rename reads the disk
  back, and a delete waits until ``RENAME_COOLS``.

Before 5.0 qBittorrent cannot list a folder. There a file that belongs to no
torrent is not seen, a retired file first gets a name of its own, which the
late delete then takes, and any other delete waits ``DELETE_GRACE``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from qbittorrentapi import Client, LoginFailed
from qbittorrentapi.exceptions import (
    APIConnectionError,
    Conflict409Error,
    Forbidden403Error,
    NotFound404Error,
)

from module.concurrency.mutation import downloader_change, downloader_read
from module.conf import settings
from module.domain.torrent_manifest import original_paths
from module.domain.value_objects import folder_below, folder_key

from .interface import (
    DownloaderCapabilities,
    DownloaderRefused,
    DownloaderUnsupported,
    FileIdentity,
    HeldFile,
    HeldTorrent,
    RenameOutcome,
    RetireAction,
    RetireOutcome,
    TorrentFile,
    TorrentInfo,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from module.domain.value_objects import TrackedTorrent

logger = logging.getLogger(__name__)

SETTLES = 5.0
"""Seconds a rename or a delete may take to read back (0.3 at most when
measured)."""
DELETE_GRACE = 1.0
"""Seconds given to a delete whose files cannot be looked for."""
RENAME_COOLS = 3.0
"""Seconds after a rename from which a delete surely takes the renamed file."""
_READ_BACK_EVERY = 0.05

_last_rename = float("-inf")


async def _settled(landed: Callable[[], Awaitable[bool]]) -> bool:
    deadline = time.monotonic() + SETTLES
    while not await landed():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_READ_BACK_EVERY)
    return True


def _progress(item: Any, missing: float) -> float:
    try:
        return float(item.get("progress", missing))
    except (TypeError, ValueError):
        return 0.0


def _held_files(files: Sequence[Any]) -> tuple[HeldFile, ...]:
    return tuple(
        HeldFile(int(file.get("index", place)), str(file["name"]), int(file.get("size", 0) or 0))
        for place, file in enumerate(files)
    )


class QBittorrentDownloader:
    """qBittorrent downloader implementation using qbittorrent-api library."""

    capabilities = DownloaderCapabilities(retire_actions=frozenset({"delete"}))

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
        urls: list[str],
        save_path: str,
    ) -> bool:
        try:
            answer: Any = await asyncio.to_thread(
                self._client.torrents_add,
                is_paused=False,
                urls=urls,
                save_path=save_path,
                category="Bangumi",
                use_auto_torrent_management=False,
                content_layout="NoSubfolder",
            )
        except Conflict409Error:
            return False
        if isinstance(answer, str):
            return answer == "Ok."
        return int(answer.get("failure_count", 0) or 0) == 0

    @downloader_read
    async def torrents_info(
        self,
        tracked: Sequence[TrackedTorrent],
        status_filter: str | None = None,
        category: str | None = None,
        tag: str | None = None,
    ) -> list[TorrentInfo]:
        """Every torrent the filters match. ``files`` is read (one call each)
        for the ``tracked`` ones only."""
        torrents: Any = await asyncio.to_thread(
            self._client.torrents_info,
            status_filter=status_filter,  # type: ignore[arg-type]
            category=category,
            tag=tag,
        )
        wanted = {t.hash.lower() for t in tracked}
        result: list[TorrentInfo] = []
        for torrent in torrents:
            torrent_hash = str(torrent.get("hash", ""))
            files = await self._files(torrent_hash) if torrent_hash.lower() in wanted else None
            result.append(
                TorrentInfo(
                    hash=torrent_hash,
                    name=str(torrent.get("name", "")),
                    state=str(torrent.get("state", "")),
                    progress=_progress(torrent, 0.0),
                    save_path=str(torrent.get("save_path", "")),
                    size=int(torrent.get("size", 0) or 0),
                    files=[
                        TorrentFile(name=file.name, size=file.size, path=file.name)
                        for file in _held_files(files or ())
                    ],
                )
            )
        return result

    @downloader_change
    async def torrents_rename_file(
        self, torrent: TorrentInfo, old_path: str, new_path: str
    ) -> RenameOutcome:
        """Rename a file within a torrent, ``OK`` once it reads back.

        ``CONFLICT`` when another file has ``new_path`` in the torrent's
        folder; every other refusal is ``ERROR``, and the next try reads the
        folder again.
        """
        torrent_hash = torrent.hash.lower()
        try:
            found = await self._with_files([torrent_hash])
            if not found:
                logger.warning("[qBittorrent] rename: %s is not held", torrent_hash[:12])
                return RenameOutcome.ERROR
            info, files = found[0]
            folder = str(info.get("save_path", ""))
            index_of = {file.name: file.index for file in _held_files(files)}
            index = index_of.get(old_path)
            if index is None or old_path == new_path:
                return RenameOutcome.OK if new_path in index_of else RenameOutcome.ERROR
            owners = await self._owners(folder)
            if new_path in index_of or owners.get(new_path, torrent_hash) != torrent_hash:
                logger.warning(
                    "[qBittorrent] Rename conflict: '%s' already exists, skipping rename of '%s'",
                    new_path,
                    old_path,
                )
                return RenameOutcome.CONFLICT
            if await self._rename(torrent_hash, folder, index, old_path, new_path):
                return RenameOutcome.OK
            logger.warning("[qBittorrent] '%s' still does not read as '%s'", old_path, new_path)
            return RenameOutcome.ERROR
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
        delete_files: bool = True,
    ) -> bool:
        """False when a torrent or one of its files is still there after
        ``SETTLES`` seconds."""
        return await self._delete(hashes, delete_files)

    async def _delete(self, hashes: list[str], delete_files: bool) -> bool:
        names: dict[str, set[str]] = {}
        held = list(await self._with_files(hashes)) if delete_files and hashes else []
        for torrent, files in held:
            names.setdefault(str(torrent.get("save_path", "")), set()).update(f.name for f in _held_files(files))
        blind = any(["/" in path for paths in names.values() for path in paths]
                    + [await self._on_disk(folder) is None for folder in names])
        if names and not blind:
            await asyncio.sleep(max(0.0, _last_rename + RENAME_COOLS - time.monotonic()))
        await asyncio.to_thread(
            self._client.torrents_delete,
            delete_files=delete_files,
            torrent_hashes=hashes,
        )

        async def gone() -> bool:
            if await self.held_hashes(hashes):
                return False
            return not any([names[folder] & set(await self._on_disk(folder) or ()) for folder in names])

        if not await _settled(gone):
            return False
        # The files of a torrent it no longer holds may still be going: an
        # earlier delete whose answer was lost took it.
        if blind or (delete_files and len(held) < len(hashes)):
            await asyncio.sleep(DELETE_GRACE)
        return True

    @downloader_change
    async def move_torrent(self, hashes: list[str], new_location: str) -> bool:
        """A folder qBittorrent cannot make raises."""
        owners = await self._owners(new_location)
        free: list[str] = []
        refused = False
        for torrent, files in await self._with_files(hashes):
            torrent_hash = str(torrent.get("hash", "")).lower()
            if folder_key(str(torrent.get("save_path", ""))) == folder_key(new_location):
                continue
            names = [file.name for file in _held_files(files)]
            taken = next((name for name in names if owners.get(name, torrent_hash) != torrent_hash), None)
            if taken is not None:
                logger.warning("[qBittorrent] '%s' already exists in '%s', not moving %s",
                               taken, new_location, torrent_hash[:12])
                refused = True
                continue
            owners.update(dict.fromkeys(names, torrent_hash))
            free.append(torrent_hash)
        if free:
            await asyncio.to_thread(self._client.torrents_set_location, new_location, free)
        return not refused

    @downloader_read
    async def held_hashes(self, hashes: Sequence[str]) -> set[str]:
        if not hashes:
            return set()
        torrents: Any = await asyncio.to_thread(
            self._client.torrents_info, torrent_hashes=list(hashes)
        )
        return {str(torrent.get("hash", "")).lower() for torrent in torrents}

    @downloader_read
    async def held(self, hashes: Sequence[str]) -> dict[str, HeldTorrent]:
        if not hashes:
            return {}
        held: dict[str, HeldTorrent] = {}
        for torrent, files in await self._with_files(list(hashes)):
            torrent_hash = str(torrent.get("hash", "")).lower()
            held[torrent_hash] = HeldTorrent(
                hash=torrent_hash,
                folder=str(torrent.get("save_path", "")),
                complete=_progress(torrent, 0.0) >= 1.0,
                moving=torrent.get("state") == "moving",
                files=_held_files(files),
            )
        return held

    @downloader_read
    async def original_names(self, torrent_hash: str) -> dict[int, str]:
        data = await asyncio.to_thread(self._client.torrents_export, torrent_hash=torrent_hash)
        # qBittorrent counts the files it lists: no padding file has an index.
        return dict(enumerate(original_paths(data, torrent_hash)))

    @downloader_read
    async def get_hash_status_map(
        self, tracked: Sequence[TrackedTorrent], category: str = "Bangumi"
    ) -> dict[str, str]:
        """Get a mapping of torrent hashes to their qBittorrent state.

        Raises when qBittorrent cannot answer."""
        torrents: Any = await asyncio.to_thread(
            self._client.torrents_info,
            category=category,
        )
        return {str(torrent["hash"]).lower(): str(torrent.get("state", "unknown")) for torrent in torrents}

    # qBittorrent removes a file only with its torrent, and knows only the
    # files of its torrents. So a file is one single-file torrent: its id is
    # the torrent hash, and retiring it deletes that torrent with its file.

    async def _files(self, torrent_hash: str) -> list[Any] | None:
        """None when qBittorrent does not hold the torrent."""
        try:
            files: Any = await asyncio.to_thread(self._client.torrents_files, torrent_hash=torrent_hash)
        except NotFound404Error:
            return None
        return list(files)

    async def _on_disk(self, folder: str) -> list[str] | None:
        """The names of the files directly in ``folder``; None before 5.0,
        which cannot say."""
        try:
            paths: Any = await asyncio.to_thread(
                self._client.app_get_directory_content, folder, mode="files"
            )
        except NotFound404Error:
            return []
        return None if paths is None else [str(path).rsplit("/", 1)[-1] for path in paths]

    async def _rename(self, torrent_hash: str, folder: str, index: int, old_path: str, new_path: str) -> bool:
        """Whether the torrent and the disk both say the new name."""
        await asyncio.to_thread(
            self._client.torrents_rename_file,
            torrent_hash=torrent_hash,
            old_path=old_path,
            new_path=new_path,
        )

        async def landed() -> bool:
            now = _held_files(await self._files(torrent_hash) or ())
            if not any(file.index == index and file.name == new_path for file in now):
                return False
            on_disk = None if "/" in new_path else await self._on_disk(folder)
            return on_disk is None or new_path in on_disk

        global _last_rename
        landed_in_time = await _settled(landed)
        _last_rename = time.monotonic()
        return landed_in_time

    async def _owners(self, folder: str) -> dict[str, str | None]:
        """Whose file each path in ``folder`` is: the hash of the torrent
        saved there, None for a file of no torrent."""
        owners: dict[str, str | None] = dict.fromkeys(await self._on_disk(folder) or ())
        for torrent, files in await self._with_files(folder=folder):
            torrent_hash = str(torrent.get("hash", "")).lower()
            owners.update((file.name, torrent_hash) for file in _held_files(files))
        return owners

    async def _with_files(
        self, hashes: list[str] | None = None, folder: str | None = None
    ) -> list[tuple[Any, list]]:
        """The torrents of ``hashes`` (all when None) saved in ``folder`` (any
        when None), each with its files: the file list is read only for those."""
        kwargs = {"torrent_hashes": hashes} if hashes else {}
        torrents: Any = await asyncio.to_thread(self._client.torrents_info, **kwargs)
        result = []
        for torrent in torrents:
            if folder is not None and folder_key(str(torrent.get("save_path", ""))) != folder_key(folder):
                continue
            files = await self._files(torrent.get("hash"))
            if files is not None:
                result.append((torrent, files))
        return result

    @downloader_read
    async def list_folder(self, folder: str) -> list[FileIdentity]:
        """The files of the torrents saved in ``folder``, then the files
        there of no torrent. A torrent's file is ``complete`` only when its
        torrent reports progress 1 (and the file too, when it reports its
        own): a rechecked torrent downloading again still reports the full
        size of its file."""
        found: list[FileIdentity] = []
        for torrent, files in await self._with_files(folder=folder):
            torrent_hash = str(torrent.get("hash", "")).lower()
            torrent_done = _progress(torrent, 0.0) >= 1.0
            for file in files:
                name = str(file.get("name", ""))
                if name and "/" not in name:
                    found.append(
                        FileIdentity(
                            folder=folder,
                            name=name,
                            file_id=torrent_hash,
                            size=int(file.get("size", 0) or 0),
                            owner_hash=torrent_hash,
                            complete=torrent_done and _progress(file, 1.0) >= 1.0,
                        )
                    )
        owned = {file.name for file in found}
        strangers = [name for name in await self._on_disk(folder) or () if name not in owned]
        return found + [FileIdentity(folder, name) for name in strangers]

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
        held = await self._with_files([torrent_hash])
        if not held:
            return RetireOutcome.ALREADY_GONE, None
        info, files = held[0]
        if len(files) != 1:
            return RetireOutcome.UNSUPPORTED, None
        [file] = files
        away = f"{torrent_hash}.old"
        if (
            folder_key(str(info.get("save_path", ""))) != folder_key(target.folder)
            or str(file.get("name", "")) not in (target.name, away)
            or (target.size is not None and int(file.get("size", 0) or 0) != target.size)
        ):
            return RetireOutcome.REFUSED, None
        folder = str(info.get("save_path", ""))
        # Not seen going, the late delete must not find the file that takes
        # ``target.name`` next. A rerun finds the old one under ``away``.
        if file["name"] != away and await self._on_disk(folder) is None:
            if not await self._rename(torrent_hash, folder, 0, target.name, away):
                raise DownloaderRefused(f"qBittorrent did not set {target.name} aside")
        if not await self._delete([torrent_hash], delete_files=True):
            raise DownloaderRefused(f"qBittorrent still has {target.name} after deleting it")
        return RetireOutcome.RETIRED, torrent_hash

    @downloader_change
    async def place_file(
        self, source: FileIdentity, dest_folder: str, dest_name: str
    ) -> RenameOutcome:
        """Rename a single-file torrent's file in its own folder."""
        if folder_key(source.folder) != folder_key(dest_folder) or not source.file_id:
            raise DownloaderUnsupported("qBittorrent renames a file only inside its torrent")
        info = TorrentInfo(
            hash=source.file_id, name="", state="", progress=1.0,
            save_path=dest_folder, size=0, files=[],
        )
        return await self.torrents_rename_file(info, source.name, dest_name)
