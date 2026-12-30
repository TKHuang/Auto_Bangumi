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
  rename a delete leaves the renamed file behind, wherever it is in the
  torrent. So a rename reads the disk back, and a delete waits until
  ``RENAME_COOLS``;
* two torrents may name one file: both are accepted, one reads complete, and
  the other writes over it as it downloads. A delete, a rename or a move of
  the one takes the file from the other without a word. So a torrent that
  shares a file goes without its files, and a file that two torrents may have
  written is neither renamed nor moved (``_claims``, ``RenameOutcome.SHARED``);
* a file somebody deletes on the disk stays in its torrent, complete, until
  qBittorrent looks at it again. So whether a file is there is read from the
  disk, in one place (``_look``), and every read answers with that
  (``Presence``). The name such a file still has in its torrent is given to
  the next file that needs it (``_set_aside``);
* a disk that is away changes nothing in what the torrents say either, its
  folders list as not there or as empty (an empty mount point), and a move or
  a rename is accepted: the torrent then names a place its file is not in, and
  the file comes back in the old one. Started without the disk qBittorrent
  reads its torrents as ``missingFiles`` and 0 %, also once the disk is back,
  until they are rechecked. So a file that is not found is gone only while
  the place it belongs in is seen (``_must_see``); else the call raises
  ``LibraryAway`` before it changes anything.

Before 5.0 qBittorrent cannot list a folder. There a file that belongs to no
torrent is not seen, and a delete waits ``DELETE_GRACE``. Whether a file is
there is not known either (``Presence.UNSEEN``): it is moved and named on its
torrent's word, and nothing is deleted because of it. A switch that would
delete the old file, and "keep the current one", tell the owner so instead.

A path has one form on this side: with ``/``, whatever qBittorrent on Windows
answers or the owner typed. A folder below qBittorrent's own default one may
be asked for by its relative path, which qBittorrent takes for a torrent and
refuses for a listing. It is made whole here, at the edge (``_whole``), as
qBittorrent does it, and folders are compared whole.

A torrent is AutoBangumi's when it is in ``CATEGORY`` or in a folder
AutoBangumi named for it (``_ours``, the one place that says so). Any other
with the hash of a release is the owner's own: nothing here changes it, and
its files are not looked for.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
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
from module.domain.show_layout import (
    is_relative,
    is_video,
    one_form,
    same_folder,
)
from module.domain.torrent_manifest import original_paths
from module.domain.value_objects import folder_below, folder_contains

from .interface import (
    CATEGORY,
    NOWHERE,
    Deleted,
    DownloaderCapabilities,
    DownloaderRefused,
    DownloaderUnsupported,
    FileIdentity,
    HeldFile,
    HeldTorrent,
    LibraryAway,
    Presence,
    PutIn,
    RenameOutcome,
    RetireAction,
    RetireOutcome,
    TorrentFile,
    TorrentInfo,
)

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Collection,
        Iterable,
        Mapping,
        Sequence,
    )

    from module.domain.value_objects import TrackedTorrent

logger = logging.getLogger(__name__)

SETTLES = 5.0
"""Seconds a rename or a delete may take to read back (0.3 at most when
measured)."""
DELETE_GRACE = 1.0
"""Seconds given to a delete whose files cannot be seen going: qBittorrent
before 5.0 shows none, and one that is gone already goes no more. The delete
takes what has their names 0.3 seconds later at most when measured."""
RENAME_COOLS = 3.0
"""Seconds after a rename from which a delete surely takes the renamed file."""
RENAME_LANDS = 1.0
"""Seconds after a rename in which the torrent and the disk may name its file
differently (0.3 at most when measured)."""
_READ_BACK_EVERY = 0.05
_SEASON = re.compile(r"Season \d+")

_last_rename = float("-inf")


async def _settled(landed: Callable[[], Awaitable[bool]]) -> bool:
    deadline = time.monotonic() + SETTLES
    while not await landed():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_READ_BACK_EVERY)
    return True


async def _change(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """``call`` changes something in qBittorrent. A caller that gives up on
    it still waits until its thread ended (the client's own timeouts bound
    that), and so keeps the downloader lane: a change that is still under way
    never lands after a later one."""
    running = asyncio.ensure_future(asyncio.to_thread(call, *args, **kwargs))
    given_up: asyncio.CancelledError | None = None
    while not running.done():
        try:
            await asyncio.wait({running})
        except asyncio.CancelledError as cancelled:
            given_up = given_up or cancelled
    if given_up is not None:
        if error := running.exception():
            logger.warning("[qBittorrent] a change nobody waits for any more failed: %r", error)
        raise given_up
    return running.result()


def _folder(torrent: Any) -> str:
    return one_form(str(torrent.get("save_path", ""))).rstrip("/")


def _hash(torrent: Any) -> str:
    return str(torrent.get("hash", "")).lower()


def _progress(item: Any, missing: float) -> float:
    try:
        return float(item.get("progress", missing))
    except (TypeError, ValueError):
        return 0.0


def _lacks_files(torrent: Any) -> bool:
    """qBittorrent did not find its files when it started: it reads 0 % until
    it is rechecked, whatever is on the disk by now."""
    return torrent.get("state") == "missingFiles"


def _was_whole(torrent: Any) -> bool:
    """It had files on the disk once, all of them."""
    return _progress(torrent, 0.0) >= 1.0 or _lacks_files(torrent) or int(torrent.get("completion_on") or 0) > 0


def _wrote(torrent: Any) -> bool:
    """It may have written into the files it names. One that never received
    anything has not: its files are another torrent's, or not there."""
    return _progress(torrent, 0.0) > 0 or int(torrent.get("downloaded") or 0) > 0 or _was_whole(torrent)


@dataclass(frozen=True)
class _Listed:
    """One file as its torrent lists it: nothing about the disk."""

    index: int
    name: str
    size: int
    complete: bool
    wanted: bool
    """Not deselected in qBittorrent."""


@dataclass
class _Names:
    """The names in a folder."""

    owners: dict[str, str | None]
    """Whose file each is: the hash of its torrent, None for a file of no
    torrent."""
    lost: dict[str, list[tuple[str, int]]] = field(default_factory=lambda: defaultdict(list))
    """Those only files of AutoBangumi's torrents that are gone still have:
    the hash of each torrent and the index of the file in it."""


def _presence(torrent: Any, file: _Listed, on_disk: Collection[str] | None) -> Presence:
    """The one place that says whether a torrent's file is there. ``on_disk``:
    the paths a look at the disk found, None when it cannot be looked at."""
    lacks = _lacks_files(torrent) and file.wanted
    if torrent.get("state") == "moving" or not lacks and (_progress(torrent, 0.0) < 1.0 or not file.complete):
        return Presence.COMING
    if on_disk is None:
        return Presence.COMING if lacks else Presence.UNSEEN
    if f"{_folder(torrent)}/{file.name}" not in on_disk:
        return Presence.GONE
    return Presence.COMING if lacks else Presence.THERE


def _expected(torrent: Any, file: _Listed) -> bool:
    """The disk is to have it: when it does not, the file is gone."""
    return _presence(torrent, file, ()) is Presence.GONE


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
        self._default_folder: str | None = None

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
    async def add_torrent(self, url: str, save_path: str) -> bool:
        try:
            answer: Any = await _change(
                self._client.torrents_add,
                is_paused=False,
                urls=[url],
                save_path=save_path,
                category=CATEGORY,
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
                    save_path=_folder(torrent),
                    size=int(torrent.get("size", 0) or 0),
                    files=[
                        TorrentFile(name=file.name, size=file.size, path=file.name)
                        for file in files or ()
                    ],
                )
            )
        return result

    async def _whole(self, folder: str) -> str:
        """``folder`` as qBittorrent reports it: a relative one, or none, from
        its default folder, with no ``.``, ``..`` or empty part."""
        folder = one_form(folder)
        if is_relative(folder):
            if self._default_folder is None:
                self._default_folder = one_form(await asyncio.to_thread(self._client.app_default_save_path))
            folder = posixpath.join(self._default_folder, folder)
        return posixpath.normpath(folder)

    @downloader_read
    async def whole_folders(self, folders: Collection[str]) -> dict[str, str]:
        return {folder: await self._whole(folder) for folder in folders}

    async def _ours(self, torrent: Any, put_in: PutIn) -> bool:
        """The one place that says whose a torrent is (``HeldTorrent.ours``)."""
        if str(torrent.get("category", "")) == CATEGORY:
            return True
        named = [await self._whole(folder) for folder in put_in.get(_hash(torrent), ())]
        return any(same_folder(_folder(torrent), folder) for folder in named)

    @downloader_change
    async def torrents_rename_file(
        self, torrent: TorrentInfo, old_path: str, new_path: str, put_in: PutIn = NOWHERE
    ) -> RenameOutcome:
        """Rename a file within a torrent, ``OK`` once it reads back.

        ``CONFLICT`` when another file has ``new_path`` in the torrent's
        folder, ``SHARED`` when the file may be another torrent's too; every
        other refusal is ``ERROR``, and the next try reads the folder again.
        """
        torrent_hash = torrent.hash.lower()
        try:
            found = await self._look([torrent_hash])
            if not found:
                logger.warning("[qBittorrent] rename: %s is not held", torrent_hash[:12])
                return RenameOutcome.ERROR
            info, files = found[0]
            if not await self._ours(info, put_in):
                logger.warning("[qBittorrent] rename: %s is the owner's own", torrent_hash[:12])
                return RenameOutcome.ERROR
            folder = _folder(info)
            index_of = {file.name: file.index for file in files if file.presence is not Presence.GONE}
            index = index_of.get(old_path)
            if index is None or old_path == new_path:
                return RenameOutcome.OK if new_path in index_of else RenameOutcome.ERROR
            names = await self._names(folder, put_in)
            if new_path in index_of or names.owners.get(new_path, torrent_hash) != torrent_hash:
                logger.warning(
                    "[qBittorrent] Rename conflict: '%s' already exists, skipping rename of '%s'",
                    new_path,
                    old_path,
                )
                return RenameOutcome.CONFLICT
            if await self._written_by_others({f"{folder}/{old_path}"}, torrent_hash):
                logger.warning("[qBittorrent] '%s' may be another torrent's too, not renaming it", old_path)
                return RenameOutcome.SHARED
            await self._set_aside(folder, [new_path], names)
            if await self._rename(torrent_hash, folder, index, old_path, new_path):
                return RenameOutcome.OK
            logger.warning("[qBittorrent] '%s' still does not read as '%s'", old_path, new_path)
            return RenameOutcome.ERROR
        except LibraryAway:
            raise
        except Exception as exc:  # noqa: BLE001 — adapter boundary
            logger.error(
                "[qBittorrent] rename failed: '%s' -> '%s': %s",
                old_path,
                new_path,
                exc,
            )
            return RenameOutcome.ERROR

    @downloader_change
    async def torrents_delete(self, files: Mapping[str, Collection[str]]) -> Deleted:
        return await self._delete(files)

    @staticmethod
    async def _cooled() -> None:
        """From here on a delete takes a file renamed before it."""
        await asyncio.sleep(max(0.0, _last_rename + RENAME_COOLS - time.monotonic()))

    async def _delete(self, files: Mapping[str, Collection[str]]) -> Deleted:
        """Files that cannot be seen are not deleted with their torrent: they
        would come back with their disk, and no torrent would name them."""
        shared = set(await self._claims({path for paths in files.values() for path in paths}, but=files))
        whole = {h: paths for h, paths in files.items() if shared.isdisjoint(paths)}
        bare = [h for h in files if h not in whole]
        going = {path for paths in whole.values() for path in paths}
        if going:
            await self._cooled()
        before = await self._surely_on_disk(going)
        for hashes, with_files in ((list(whole), True), (bare, False)):
            if hashes:
                await _change(self._client.torrents_delete, delete_files=with_files, torrent_hashes=hashes)

        async def gone() -> bool:
            return not await self.held_hashes(list(files)) and not await self._on_disk(going)

        held = frozenset() if await _settled(gone) else frozenset(await self.held_hashes(list(files)))
        kept = {path for h in bare for path in files[h]} - shared
        if going and before != going:
            # Not all of it is seen going, and what takes such a name before
            # the delete lands would go with it.
            await asyncio.sleep(DELETE_GRACE)
        there = await self._surely_on_disk(going | kept)
        return Deleted(held, frozenset(shared), frozenset(kept if there is None else there))

    @downloader_read
    async def files_left(self, paths: Collection[str], *, going: bool) -> set[str] | None:
        async def gone() -> bool:
            return not await self._on_disk(paths)

        if await self._on_disk(paths) is None:
            if going:
                await asyncio.sleep(DELETE_GRACE)
            return None
        if going:
            await _settled(gone)
        there = await self._surely_on_disk(paths) or set()
        return there - set(await self._claims(there))

    async def _claims(self, paths: Collection[str], but: Collection[str] = (),
                      known: Iterable[tuple[Any, Sequence[_Listed]]] = ()) -> dict[str, dict[str, bool]]:
        """Which torrents other than ``but`` name each of ``paths``, by hash,
        and whether each may have written it. Only the files of one whose
        content is there are read, and not again of those ``known``."""
        found: dict[str, dict[str, bool]] = defaultdict(dict)
        if not paths:
            return found
        read = {_hash(torrent): files for torrent, files in known}
        torrents: Any = await asyncio.to_thread(self._client.torrents_info)
        for torrent in torrents:
            torrent_hash = _hash(torrent)
            content = one_form(str(torrent.get("content_path") or _folder(torrent))).rstrip("/")
            if torrent_hash in but or not any(p == content or p.startswith(f"{content}/") for p in paths):
                continue
            files = read[torrent_hash] if torrent_hash in read else await self._files(torrent_hash)
            for file in files or ():
                path = f"{_folder(torrent)}/{file.name}"
                if path in paths:
                    found[path][torrent_hash] = _wrote(torrent)
        return found

    async def _written_by_others(self, paths: Collection[str], torrent_hash: str) -> bool:
        """Another torrent may have written one of these files."""
        return any(wrote for claims in (await self._claims(paths, but=(torrent_hash,))).values()
                   for wrote in claims.values())

    @downloader_change
    async def move_torrent(
        self, hashes: list[str], new_location: str, put_in: PutIn = NOWHERE
    ) -> dict[str, RenameOutcome]:
        """A folder qBittorrent cannot make raises."""
        new_location = await self._whole(new_location)
        outcomes: dict[str, RenameOutcome] = {}
        away: list[tuple[Any, list[_Listed]]] = []
        for torrent, files in await self._with_files(hashes):
            if same_folder(_folder(torrent), new_location):
                outcomes[_hash(torrent)] = RenameOutcome.OK
            elif await self._ours(torrent, put_in):
                away.append((torrent, files))
            else:
                outcomes[_hash(torrent)] = RenameOutcome.ERROR
        if not away:
            return outcomes
        await self._must_see({new_location, *(_folder(torrent) for torrent, _ in away)})
        paths = {_hash(torrent): {f"{_folder(torrent)}/{file.name}" for file in files} for torrent, files in away}
        claims = await self._claims(set().union(*paths.values()), known=away)
        there = await self._names(new_location, put_in)
        free: list[str] = []
        for torrent, files in away:
            torrent_hash = _hash(torrent)
            names = [file.name for file in files]
            taken = next((name for name in names if there.owners.get(name, torrent_hash) != torrent_hash), None)
            if any(wrote for path in paths[torrent_hash]
                   for other, wrote in claims[path].items() if other != torrent_hash):
                logger.warning("[qBittorrent] a file of %s may be another torrent's too, not moving it",
                               torrent_hash[:12])
                outcomes[torrent_hash] = RenameOutcome.SHARED
            elif taken is not None:
                logger.warning("[qBittorrent] '%s' already exists in '%s', not moving %s",
                               taken, new_location, torrent_hash[:12])
                outcomes[torrent_hash] = RenameOutcome.CONFLICT
            else:
                await self._set_aside(new_location, names, there)
                there.owners.update(dict.fromkeys(names, torrent_hash))
                free.append(torrent_hash)
        if free:
            await _change(self._client.torrents_set_location, new_location, free)
        return outcomes | dict.fromkeys(free, RenameOutcome.OK)

    @downloader_read
    async def held_hashes(self, hashes: Sequence[str]) -> set[str]:
        if not hashes:
            return set()
        torrents: Any = await asyncio.to_thread(
            self._client.torrents_info, torrent_hashes=list(hashes)
        )
        return {_hash(torrent) for torrent in torrents}

    @downloader_read
    async def held(self, hashes: Sequence[str], put_in: PutIn = NOWHERE) -> dict[str, HeldTorrent]:
        if not hashes:
            return {}
        held: dict[str, HeldTorrent] = {}
        for torrent, files in await self._look(list(hashes), put_in=put_in):
            held[_hash(torrent)] = HeldTorrent(
                hash=_hash(torrent),
                folder=_folder(torrent),
                complete=_progress(torrent, 0.0) >= 1.0
                or bool(files) and all(file.presence is Presence.GONE for file in files),
                moving=torrent.get("state") == "moving",
                files=files,
                ours=await self._ours(torrent, put_in),
            )
        return held

    @downloader_read
    async def original_names(self, torrent_hash: str) -> dict[int, str]:
        data = await asyncio.to_thread(self._client.torrents_export, torrent_hash=torrent_hash)
        # qBittorrent counts the files it lists: no padding file has an index.
        return dict(enumerate(original_paths(data, torrent_hash)))

    @downloader_read
    async def get_hash_status_map(
        self, tracked: Sequence[TrackedTorrent], category: str = CATEGORY
    ) -> dict[str, str]:
        """Get a mapping of torrent hashes to their qBittorrent state.

        Raises when qBittorrent cannot answer."""
        torrents: Any = await asyncio.to_thread(
            self._client.torrents_info,
            category=category,
        )
        return {str(torrent["hash"]).lower(): str(torrent.get("state", "unknown")) for torrent in torrents}

    # qBittorrent removes a file only with its torrent, and knows only the
    # files of its torrents. So the id of a file is its torrent's hash, and a
    # release, one video with the subtitles that came with it, is retired as
    # a whole. A torrent with several videos is several releases: never. One
    # is retired only in the show's own folder, so it is AutoBangumi's.

    async def _files(self, torrent_hash: str) -> list[_Listed] | None:
        """None when qBittorrent does not hold the torrent."""
        try:
            files: Any = await asyncio.to_thread(self._client.torrents_files, torrent_hash=torrent_hash)
        except NotFound404Error:
            return None
        return [
            _Listed(int(file.get("index", place)), str(file["name"]), int(file.get("size", 0) or 0),
                    _progress(file, 1.0) >= 1.0, file.get("priority", 1) != 0)
            for place, file in enumerate(files)
        ]

    async def _names_in(self, folder: str, mode: str = "files") -> list[str] | None:
        """The names of the files directly in ``folder``, or with ``all`` of
        its folders too; None before 5.0, which cannot say. One that is empty
        and one that is not there read the same: what is not in it may be on a
        disk that is away (``_must_see``)."""
        try:
            paths: Any = await asyncio.to_thread(
                self._client.app_get_directory_content, folder, mode=mode
            )
        except NotFound404Error:
            return []
        return None if paths is None else [posixpath.basename(one_form(str(path))) for path in paths]

    async def _must_see(self, folders: Iterable[str]) -> None:
        """The one place that says whether a file that was not found is gone.
        It is, while the library its folder is in is there: it lists something,
        or qBittorrent has no torrent there that ever was whole, so there is
        nothing to miss. Raises for a disk that is away. Before 5.0 nothing is
        seen, and nothing is said of the disk."""
        for library in {await self._library_of(folder) for folder in folders}:
            entries = await self._names_in(library, "all")
            if entries is None or entries:
                continue
            torrents: Any = await asyncio.to_thread(self._client.torrents_info)
            if any(_was_whole(torrent) and folder_contains(library, _folder(torrent)) for torrent in torrents):
                raise LibraryAway(library)

    async def _library_of(self, folder: str) -> str:
        """The folder whose shows ``folder`` is one of: the library of the
        settings, or for a card with its files elsewhere the folder above that
        of its show."""
        library = await self._whole(settings.downloader.path)
        if folder_contains(library, folder):
            return library
        above, name = posixpath.split(folder)
        return posixpath.dirname(above) if _SEASON.fullmatch(name) else above

    async def _surely_on_disk(self, paths: Collection[str]) -> set[str] | None:
        """``_on_disk``, where those left out are gone and not away."""
        there = await self._on_disk(paths)
        if there is not None:
            await self._must_see({posixpath.dirname(path) for path in set(paths) - there})
        return there

    async def _on_disk(self, paths: Collection[str]) -> set[str] | None:
        """Those of ``paths`` that are seen; None before 5.0."""
        names: dict[str, set[str]] = defaultdict(set)
        for path in paths:
            folder, name = posixpath.split(path)
            names[folder].add(name)
        found: set[str] = set()
        for folder, wanted in names.items():
            there = await self._names_in(folder)
            if there is None:
                return None
            found.update(f"{folder}/{name}" for name in wanted.intersection(there))
        return found

    async def _rename(
        self, torrent_hash: str, folder: str, index: int, old_path: str, new_path: str, *, gone: bool = False
    ) -> bool:
        """Whether the torrent and the disk both say the new name (the
        torrent alone for a file that is ``gone``)."""
        async def landed() -> bool:
            now = await self._files(torrent_hash) or ()
            if not any(file.index == index and file.name == new_path for file in now):
                return False
            if gone:
                return True
            on_disk = await self._on_disk([f"{folder}/{new_path}"])
            return on_disk is None or bool(on_disk)

        global _last_rename
        try:
            await _change(
                self._client.torrents_rename_file,
                torrent_hash=torrent_hash,
                old_path=old_path,
                new_path=new_path,
            )
            return await _settled(landed)
        finally:
            # Also when no answer came: the rename may have landed.
            _last_rename = time.monotonic()

    async def _names(self, folder: str, put_in: PutIn) -> _Names:
        names = _Names(dict.fromkeys(await self._names_in(folder) or ()))
        for torrent, files in await self._look(folder=folder):
            ours = await self._ours(torrent, put_in)
            for file in files:
                if file.presence is Presence.GONE and ours:
                    names.lost[file.name].append((_hash(torrent), file.index))
                else:
                    names.owners[file.name] = _hash(torrent)
        return names

    async def _set_aside(self, folder: str, wanted: Iterable[str], names: _Names) -> None:
        """Take the ``wanted`` names from files that are gone. Two torrents
        with one name would each delete, or download again over, the other
        one's file. The disk cannot say when such a rename landed, and a late
        one would take along the file that has the name by then."""
        lost = [(name, *file) for name in wanted for file in names.lost.pop(name, ())]
        for name, torrent_hash, index in lost:
            if not await self._rename(torrent_hash, folder, index, name, f"{torrent_hash}-{index}.old", gone=True):
                raise DownloaderRefused(f"qBittorrent did not take the name {name} from a file that is gone")
        if lost:
            await asyncio.sleep(RENAME_LANDS)

    async def _look(
        self, hashes: list[str] | None = None, folder: str | None = None, put_in: PutIn | None = None
    ) -> list[tuple[Any, tuple[HeldFile, ...]]]:
        """``_with_files``, each file with whether it is there. The torrents
        and the disk are two reads, and a rename or a move may land between
        them: a file is gone when a second look, after any rename landed,
        does not find it either, and its folder is seen. With ``put_in`` the
        files of a torrent that is not AutoBangumi's are not looked for."""
        def gone(looked: list[tuple[Any, tuple[HeldFile, ...]]]) -> set[str]:
            return {_folder(torrent) for torrent, files in looked if any(f.presence is Presence.GONE for f in files)}

        seen = await self._look_once(hashes, folder, put_in)
        if gone(seen):
            await asyncio.sleep(max(0.0, _last_rename + RENAME_LANDS - time.monotonic()))
            seen = await self._look_once(hashes, folder, put_in)
            await self._must_see(gone(seen))
        return seen

    async def _look_once(
        self, hashes: list[str] | None, folder: str | None, put_in: PutIn | None
    ) -> list[tuple[Any, tuple[HeldFile, ...]]]:
        found = await self._with_files(hashes, folder)
        theirs = set() if put_in is None else {
            _hash(torrent) for torrent, _ in found if not await self._ours(torrent, put_in)}
        on_disk = await self._on_disk({
            f"{_folder(torrent)}/{file.name}" for torrent, files in found if _hash(torrent) not in theirs
            for file in files if _expected(torrent, file)})
        return [
            (torrent, tuple(HeldFile(file.index, file.name, file.size, Presence.UNSEEN if _hash(torrent) in theirs
                                     else _presence(torrent, file, on_disk)) for file in files))
            for torrent, files in found
        ]

    async def _with_files(
        self, hashes: list[str] | None = None, folder: str | None = None
    ) -> list[tuple[Any, list[_Listed]]]:
        """The torrents of ``hashes`` (all when None) saved in ``folder`` (any
        when None), each with its files: the file list is read only for those."""
        kwargs = {"torrent_hashes": hashes} if hashes else {}
        torrents: Any = await asyncio.to_thread(self._client.torrents_info, **kwargs)
        result = []
        for torrent in torrents:
            if folder is not None and not same_folder(_folder(torrent), folder):
                continue
            files = await self._files(torrent.get("hash"))
            if files is not None:
                result.append((torrent, files))
        return result

    @downloader_read
    async def list_folder(self, folder: str) -> list[FileIdentity]:
        """The files of the torrents saved in ``folder``, then the files
        there of no torrent. A rechecked torrent downloading again still
        reports the full size of its file, which is ``COMING`` then."""
        folder = await self._whole(folder)
        looked = await self._look(folder=folder)
        names = await self._names_in(folder)
        if not names:
            await self._must_see([folder])
        wrote = Counter(file.name for torrent, files in looked if _wrote(torrent) for file in files)
        found = [
            FileIdentity(folder, file.name, _hash(torrent), file.size, _hash(torrent), file.presence,
                         shared=wrote[file.name] > _wrote(torrent))
            for torrent, files in looked
            for file in files if "/" not in file.name and file.presence is not Presence.GONE
        ]
        owned = {file.name for file in found}
        return found + [
            FileIdentity(folder, name, presence=Presence.THERE) for name in names or () if name not in owned
        ]

    @downloader_change
    async def retire_file(
        self, torrent: TrackedTorrent, target: FileIdentity, action: RetireAction, instead: FileIdentity
    ) -> tuple[RetireOutcome, str | None]:
        if action != "delete":
            return RetireOutcome.UNSUPPORTED, None
        season = await self._whole(target.folder)
        if not folder_below(await self._whole(settings.downloader.path), season):
            return RetireOutcome.REFUSED, None
        torrent_hash = torrent.hash.lower()
        if target.file_id is not None and target.file_id.lower() != torrent_hash:
            return RetireOutcome.REFUSED, None
        held = await self._with_files([torrent_hash])
        if not held:
            return RetireOutcome.ALREADY_GONE, None
        info, release = held[0]
        videos = [file for file in release if is_video(file.name)]
        if len(videos) != 1:
            return RetireOutcome.UNSUPPORTED, None
        [video] = videos
        folder = _folder(info)
        if (
            not same_folder(folder, season)
            or video.name != target.name
            or (target.size is not None and video.size != target.size)
            or await self._claims({f"{folder}/{file.name}" for file in release}, but=(torrent_hash,))
        ):
            return RetireOutcome.REFUSED, None
        # Looked at after the wait, so only the delete itself comes later.
        await self._cooled()
        if not await self._is_there(instead):
            raise DownloaderRefused(f"{instead.name} is not seen on the disk, so {target.name} stays")
        deleted = await self._delete({torrent_hash: [f"{folder}/{file.name}" for file in release]})
        if deleted.held or deleted.there:
            raise DownloaderRefused(f"qBittorrent still has {target.name} after deleting it")
        return RetireOutcome.RETIRED, torrent_hash

    async def _is_there(self, file: FileIdentity) -> bool:
        """Whole on the disk, and no other torrent's too."""
        folder = await self._whole(file.folder)
        there = any(
            held.name == file.name and held.presence is Presence.THERE
            for _, files in await self._look([file.file_id] if file.file_id else None, folder)
            for held in files
        )
        return there and not await self._written_by_others({f"{folder}/{file.name}"}, (file.file_id or "").lower())

    @downloader_change
    async def place_file(
        self, source: FileIdentity, dest_folder: str, dest_name: str, put_in: PutIn = NOWHERE
    ) -> RenameOutcome:
        """Rename a single-file torrent's file in its own folder."""
        if not same_folder(await self._whole(source.folder), await self._whole(dest_folder)) or not source.file_id:
            raise DownloaderUnsupported("qBittorrent renames a file only inside its torrent")
        info = TorrentInfo(
            hash=source.file_id, name="", state="", progress=1.0,
            save_path=dest_folder, size=0, files=[],
        )
        return await self.torrents_rename_file(info, source.name, dest_name, put_in)
