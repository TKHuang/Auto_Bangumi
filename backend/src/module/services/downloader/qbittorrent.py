"""qBittorrent downloader adapter implementing PathDownloaderProtocol.

Wraps qbittorrent-api Client with async methods using asyncio.to_thread().

qBittorrent answers most calls before it does them, and answers some it never
does. Measured on 4.6.7, 5.1.4 and 5.3.2 (``scripts/qbittorrent/check.sh``
runs ``tests/test_services/test_qbittorrent_contract.py`` against all three):

* an add by URL is accepted whatever the URL gives, a 404 or a torrent it
  already holds included: only ``held`` says whether a torrent is there;
* a rename or a move onto a name another file has is accepted too. Before 5.2
  the rename overwrites that file; the move leaves the torrent's own file
  behind and points the torrent at the other one. So both ask first who has
  each of the names, on the disk and in every torrent, in whatever folder of
  the torrent and wherever that is saved (``_names``), and a rename is ``OK``
  only once it reads back;
* before 5.2 a delete is answered up to 0.3 s before the files go, and what
  goes is whatever has the name by then: a new file renamed onto it in between
  was lost in 4 of 6 tries. So a delete answers once the disk lost the files.
  One whose answer was lost, or that the owner made, may land later: nobody is
  told a name is free before ``DELETE_GRACE`` after it (``_deletes_landed``);
* a delete goes by the hash alone, whatever became of the torrent since
  somebody looked at it. So the last read before it is of the torrent, and one
  that is not as the caller wrote it down stays (``_delete``);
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
* a file the owner deselected never comes, and its torrent is complete
  without it. One with no other file reads 0 %, a ``size`` of 0 and as
  completed at some time, though it never had anything (``_has_all``);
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
qBittorrent does it, and folders are compared whole (``same_folder``): a space
around the name of one is part of it.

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
from typing import TYPE_CHECKING, Any, NamedTuple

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
    folder_holds,
    is_relative,
    is_video,
    one_form,
    same_folder,
)
from module.domain.torrent_manifest import original_paths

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
    Moved,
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
"""Seconds given to a delete whose files were not seen going: its answer was
lost, the owner made it, qBittorrent before 5.0 shows none, or they were gone
already. It takes what has their names 0.3 seconds later at most when
measured."""
RENAME_COOLS = 3.0
"""Seconds after a rename from which a delete surely takes the renamed file."""
RENAME_LANDS = 1.0
"""Seconds after a rename in which the torrent and the disk may name its file
differently (0.3 at most when measured)."""
_READ_BACK_EVERY = 0.05
_SEASON = re.compile(r"Season \d+")

# What may still land, whichever adapter sent it: one lives for a tick only.
_NO_ANSWER = float("inf")
"""The time of a change that was sent and got no answer: qBittorrent may do it
only now. It did once it answered a call that was sent after it (``_ask``)."""
_last_rename = time.monotonic()
"""When a rename last got its answer; an AutoBangumi that was killed may have
sent one just before this one started."""
_last_delete = time.monotonic()
"""When files were last sent to be deleted, by whomever, and were not seen
going since. As for a rename, that may have been right before the start."""
_known: frozenset[str] | None = None
"""The torrents at the last look at all of them; None before the first."""


async def _settled(landed: Callable[[], Awaitable[bool]]) -> bool:
    deadline = time.monotonic() + SETTLES
    while not await landed():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_READ_BACK_EVERY)
    return True


async def _past(last: float, seconds: float) -> None:
    """Wait until ``seconds`` after ``last``."""
    now = time.monotonic()
    await asyncio.sleep(max(0.0, min(last, now) + seconds - now))


async def _deletes_landed() -> bool:
    """Wait until every delete sent before the last look took its files.
    Whether there was one to wait for."""
    if _last_delete + DELETE_GRACE <= time.monotonic():
        return False
    await _past(_last_delete, DELETE_GRACE)
    return True


async def _ask(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """``call`` reads. qBittorrent does one call after the other: a change
    that had no answer when this one was sent is done by the time this one is
    answered, or never will be."""
    global _last_rename, _last_delete
    renamed, deleted = _last_rename, _last_delete
    answer = await asyncio.to_thread(call, *args, **kwargs)
    if renamed == _last_rename == _NO_ANSWER:
        _last_rename = time.monotonic()
    if deleted == _last_delete == _NO_ANSWER:
        _last_delete = time.monotonic()
    return answer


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


def _has_nothing(torrent: Any) -> bool:
    """Every file of it is deselected, and none was downloaded before that."""
    return int(torrent.get("size") or 0) == 0 and int(torrent.get("total_size") or 0) > 0


def _has_all(torrent: Any) -> bool:
    """It has all it is to have: every file that is not deselected."""
    return _progress(torrent, 0.0) >= 1.0 or _has_nothing(torrent)


def _was_whole(torrent: Any) -> bool:
    """It had files on the disk once, all of them."""
    return _progress(torrent, 0.0) >= 1.0 or _lacks_files(torrent) or (
        int(torrent.get("completion_on") or 0) > 0 and not _has_nothing(torrent))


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


class _Lost(NamedTuple):
    """A file that is gone and still has its name in its torrent."""

    torrent: str
    index: int
    folder: str
    name: str


@dataclass
class _Names:
    """Who has each of some full paths; nobody has one that is in neither."""

    owners: dict[str, set[str | None]] = field(default_factory=lambda: defaultdict(set))
    """The torrents with a file there, by hash, or None: a file of no torrent."""
    lost: dict[str, list[_Lost]] = field(default_factory=lambda: defaultdict(list))
    """The files of AutoBangumi's torrents that are gone and still have it."""

    def taken(self, path: str, but: str) -> bool:
        """Somebody other than the torrent ``but`` has a file there."""
        return bool(self.owners.get(path, set()) - {but})


def _presence(torrent: Any, file: _Listed, on_disk: Collection[str] | None) -> Presence:
    """The one place that says whether a torrent's file is there. ``on_disk``:
    the paths a look at the disk found, None when it cannot be looked at."""
    lacks = _lacks_files(torrent) and file.wanted
    if torrent.get("state") == "moving" or not lacks and not _has_all(torrent):
        return Presence.COMING
    if not lacks and not file.complete:
        # One that is wanted was selected again between the two reads.
        return Presence.COMING if file.wanted else Presence.GONE
    if on_disk is None:
        return Presence.COMING if lacks else Presence.UNSEEN
    if f"{_folder(torrent)}/{file.name}" not in on_disk:
        return Presence.GONE
    return Presence.COMING if lacks else Presence.THERE


def _expected(torrent: Any, file: _Listed) -> bool:
    """The disk is to have it: when it does not, the file is gone."""
    return _presence(torrent, file, ()) is Presence.GONE


_Claims = dict[str, dict[str, bool]]
"""By full path the torrents that name it, and whether each may have written it."""


def _others_wrote(claims: _Claims, paths: Iterable[str], torrent_hash: str) -> bool:
    """Another torrent may have written one of these files."""
    return any(wrote for path in paths for other, wrote in claims.get(path, {}).items() if other != torrent_hash)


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
        torrents: Any = await _ask(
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
        its default folder, with no ``.``, ``..`` or empty part and no spaces
        around the whole of it."""
        folder = one_form(folder).strip()
        relative = is_relative(folder)
        # Two slashes at the start are a host on Windows, and one elsewhere.
        if relative or folder.startswith("//"):
            if self._default_folder is None:
                self._default_folder = one_form(await _ask(self._client.app_default_save_path))
            if relative:
                folder = posixpath.join(self._default_folder, folder)
            elif re.match(r"/(?!/)", self._default_folder):
                folder = f"/{folder.lstrip('/')}"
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

        def refused() -> RenameOutcome:
            logger.warning(
                "[qBittorrent] Rename conflict: '%s' already exists, skipping rename of '%s'", new_path, old_path)
            return RenameOutcome.CONFLICT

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
            here, there = f"{folder}/{old_path}", f"{folder}/{new_path}"
            claims = await self._claims({here, there}, coming=True)
            names = await self._names({there}, put_in, claims)
            if new_path in index_of or names.taken(there, torrent_hash):
                return refused()
            if _others_wrote(claims, [here], torrent_hash):
                logger.warning("[qBittorrent] '%s' may be another torrent's too, not renaming it", old_path)
                return RenameOutcome.SHARED
            if await self._set_aside([there], names, put_in) and (
                    await self._names({there}, put_in)).taken(there, torrent_hash):
                return refused()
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
    async def torrents_delete(self, files: Mapping[str, Collection[str]], put_in: PutIn = NOWHERE) -> Deleted:
        return await self._delete(files, put_in) if files else Deleted()

    async def _delete(
        self, files: Mapping[str, Collection[str]], put_in: PutIn, sure: Callable[[], Awaitable[None]] | None = None
    ) -> Deleted:
        """Files that cannot be seen are not deleted with their torrent: they
        would come back with their disk, and no torrent would name them.

        Nothing is waited for and nothing else is read between the last look
        at the torrents and the delete. One that is no longer AutoBangumi's by
        then, is on its way to another folder, or has a file the caller did
        not write down is not deleted, and is ``held``. ``sure`` looks after
        that, and raises to have nothing deleted."""
        global _last_delete, _known
        if any(files.values()):
            # From here on a delete takes a file renamed before it.
            await _past(_last_rename, RENAME_COOLS)
        shared = set(await self._claims({path for paths in files.values() for path in paths}, but=files))
        seen = await self._surely_on_disk({path for paths in files.values() for path in paths} - shared)
        lists = {h: await self._files(h) for h in files}
        torrents = {_hash(t): t for t in await _ask(self._client.torrents_info, torrent_hashes=list(files))}
        changed = {h for h, torrent in torrents.items()
                   if torrent.get("state") == "moving" or not await self._ours(torrent, put_in)
                   or not {f"{_folder(torrent)}/{file.name}" for file in lists[h] or ()} <= set(files[h])}
        going_too = [h for h in files if h not in changed]
        # What stays keeps its files, also those one that goes names too.
        shared |= {path for h in going_too for path in files[h]} & {
            f"{_folder(torrents[h])}/{file.name}" for h in changed for file in lists[h] or ()}
        whole = [h for h in going_too if shared.isdisjoint(files[h])]
        bare = [h for h in going_too if h not in whole]
        if sure is not None and going_too:
            await sure()
        earlier = _last_delete
        for hashes, with_files in ((whole, True), (bare, False)):
            if held := [h for h in hashes if h in torrents]:
                await self._send_delete(held, with_files=with_files)
        if len(torrents) < len(files):
            # The owner deletes them this very moment.
            _last_delete = max(_last_delete, time.monotonic())
        going = {path for h in whole for path in files[h]}
        kept = {path for h in bare for path in files[h]} - shared

        async def gone() -> bool:
            return not await self.held_hashes(going_too) and not await self._on_disk(going)

        went = await _settled(gone)
        if went and going <= (seen or set()):
            _last_delete = earlier
        else:
            # Not all of it is seen going, and what takes such a name before
            # the delete lands would go with it.
            await _deletes_landed()
        if _known is not None:
            _known -= set(going_too)
        held_still = changed if went else changed | await self.held_hashes(going_too)
        there = await self._surely_on_disk(going | kept)
        return Deleted(frozenset(held_still), frozenset(shared), frozenset(kept if there is None else there))

    async def _send_delete(self, hashes: list[str], *, with_files: bool) -> None:
        global _last_delete
        try:
            await _change(self._client.torrents_delete, delete_files=with_files, torrent_hashes=hashes)
        except BaseException:
            _last_delete = _NO_ANSWER
            raise
        if with_files:
            _last_delete = time.monotonic()

    @downloader_read
    async def files_left(self, paths: Collection[str], *, going: bool) -> set[str] | None:
        async def gone() -> bool:
            return not await self._on_disk(paths)

        if await self._on_disk(paths) is None:
            if going:
                await _deletes_landed()
            return None
        if going:
            await _settled(gone)
        there = await self._surely_on_disk(paths) or set()
        return there - set(await self._claims(there))

    async def _torrents(self) -> list[Any]:
        """All of them. One that is not there any more was deleted since the
        last look, by the owner or by a call that got no answer, and its files
        may still be going. The first look cannot tell."""
        global _known, _last_delete
        torrents: list[Any] = list(await _ask(self._client.torrents_info))
        now = frozenset(map(_hash, torrents))
        if _known is None or _known - now:
            _last_delete = max(_last_delete, time.monotonic())
        _known = now
        return torrents

    async def _claims(self, paths: Collection[str], but: Collection[str] = (),
                      known: Iterable[tuple[Any, Sequence[_Listed]]] = (), *, coming: bool = False) -> _Claims:
        """Which torrents other than ``but`` name each of ``paths``, by hash,
        and whether each may have written it. Only the files of one whose
        content is there are read, and not again of those ``known``.
        ``coming``: one that downloads into another folder and is saved there
        once it is complete counts too."""
        found: _Claims = defaultdict(dict)
        if not paths:
            return found
        read = {_hash(torrent): files for torrent, files in known}
        for torrent in await self._torrents():
            torrent_hash, folder = _hash(torrent), _folder(torrent)
            content = one_form(str(torrent.get("content_path") or folder)).rstrip("/")
            here = any(path == content or path.startswith(f"{content}/") for path in paths)
            lands = coming and not _has_all(torrent) and any(path.startswith(f"{folder}/") for path in paths)
            if torrent_hash in but or not (here or lands):
                continue
            files = read[torrent_hash] if torrent_hash in read else await self._files(torrent_hash)
            for file in files or ():
                path = f"{folder}/{file.name}"
                if path in paths:
                    found[path][torrent_hash] = here and _wrote(torrent)
        return found

    @downloader_change
    async def move_torrent(
        self, hashes: list[str], new_location: str, put_in: PutIn = NOWHERE
    ) -> dict[str, Moved]:
        """A folder qBittorrent cannot make raises."""
        new_location = await self._whole(new_location)
        outcomes: dict[str, Moved] = {}
        away: list[tuple[Any, list[_Listed]]] = []
        for torrent, files in await self._with_files(hashes):
            if same_folder(_folder(torrent), new_location):
                outcomes[_hash(torrent)] = Moved(RenameOutcome.OK)
            elif await self._ours(torrent, put_in):
                away.append((torrent, files))
            else:
                outcomes[_hash(torrent)] = Moved(RenameOutcome.ERROR)
        if not away:
            return outcomes
        await self._must_see({new_location, *(_folder(torrent) for torrent, _ in away)})
        here = {_hash(torrent): [f"{_folder(torrent)}/{file.name}" for file in files] for torrent, files in away}
        there = {_hash(torrent): {f"{new_location}/{file.name}": file.name for file in files}
                 for torrent, files in away}
        claims = await self._claims({path for paths in (*here.values(), *there.values()) for path in paths},
                                    known=away, coming=True)
        for torrent_hash, paths in here.items():
            if _others_wrote(claims, paths, torrent_hash):
                logger.warning("[qBittorrent] a file of %s may be another torrent's too, not moving it",
                               torrent_hash[:12])
                outcomes[torrent_hash] = Moved(RenameOutcome.SHARED)
                del there[torrent_hash]
        wanted = {path for paths in there.values() for path in paths}

        def in_the_way(names: _Names) -> dict[str, str]:
            """By hash, the name somebody else has. Of two torrents that want
            one name the first gets it."""
            found: dict[str, str] = {}
            given: set[str] = set()
            for torrent_hash, paths in there.items():
                taken = next((name for path, name in paths.items()
                              if path in given or names.taken(path, torrent_hash)), None)
                if taken is None:
                    given.update(paths)
                else:
                    found[torrent_hash] = taken
            return found

        names = await self._names(wanted, put_in, claims)
        refused = in_the_way(names)
        if await self._set_aside(
                [path for h, paths in there.items() if h not in refused for path in paths], names, put_in):
            refused = in_the_way(await self._names(wanted, put_in))
        for torrent_hash, taken in refused.items():
            logger.warning("[qBittorrent] '%s' already exists in '%s', not moving %s",
                           taken, new_location, torrent_hash[:12])
            outcomes[torrent_hash] = Moved(RenameOutcome.CONFLICT, taken)
        if free := [torrent_hash for torrent_hash in there if torrent_hash not in refused]:
            await _change(self._client.torrents_set_location, new_location, free)
        return outcomes | dict.fromkeys(free, Moved(RenameOutcome.OK))

    @downloader_read
    async def held_hashes(self, hashes: Sequence[str]) -> set[str]:
        if not hashes:
            return set()
        torrents: Any = await _ask(self._client.torrents_info, torrent_hashes=list(hashes))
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
                complete=_has_all(torrent) or bool(files) and all(file.presence is Presence.GONE for file in files),
                moving=torrent.get("state") == "moving",
                files=files,
                ours=await self._ours(torrent, put_in),
            )
        return held

    @downloader_read
    async def original_names(self, torrent_hash: str) -> dict[int, str]:
        data = await _ask(self._client.torrents_export, torrent_hash=torrent_hash)
        # qBittorrent counts the files it lists: no padding file has an index.
        return dict(enumerate(original_paths(data, torrent_hash)))

    @downloader_read
    async def get_hash_status_map(
        self, tracked: Sequence[TrackedTorrent], category: str = CATEGORY
    ) -> dict[str, str]:
        """Get a mapping of torrent hashes to their qBittorrent state.

        Raises when qBittorrent cannot answer."""
        torrents: Any = await _ask(self._client.torrents_info, category=category)
        return {str(torrent["hash"]).lower(): str(torrent.get("state", "unknown")) for torrent in torrents}

    # qBittorrent removes a file only with its torrent, and knows only the
    # files of its torrents. So the id of a file is its torrent's hash, and a
    # release, one video with the subtitles that came with it, is retired as
    # a whole. A torrent with several videos is several releases: never. One
    # is retired only in the show's own folder, so it is AutoBangumi's.

    async def _files(self, torrent_hash: str) -> list[_Listed] | None:
        """None when qBittorrent does not hold the torrent."""
        try:
            files: Any = await _ask(self._client.torrents_files, torrent_hash=torrent_hash)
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
            paths: Any = await _ask(self._client.app_get_directory_content, folder, mode=mode)
        except NotFound404Error:
            return []
        return None if paths is None else [posixpath.basename(one_form(str(path))) for path in paths]

    async def _must_see(self, folders: Iterable[str]) -> None:
        """The one place that says whether a file that was not found is gone.
        It is, while the folder its show is in is there: that lists something,
        or qBittorrent has no torrent there that ever was whole, so there is
        nothing to miss. Raises for a disk that is away. Before 5.0 nothing is
        seen, and nothing is said of the disk."""
        for library in {await self._library_of(folder) for folder in folders}:
            entries = await self._names_in(library, "all")
            if entries is None or entries:
                continue
            if any(_was_whole(torrent) and folder_holds(library, _folder(torrent)) for torrent in await self._torrents()):
                raise LibraryAway(library)

    async def _library_of(self, folder: str) -> str:
        """The folder above that of the show ``folder`` is of, whose disk may
        be mounted there, in the library of the settings or below it as well:
        two above its ``Season N``, whatever folder in that is asked about,
        else one above. Never one above the library for a folder in that."""
        parts = folder.split("/")
        season = next((i for i in range(len(parts) - 1, -1, -1) if _SEASON.fullmatch(parts[i])), len(parts))
        above = posixpath.dirname("/".join(parts[:season])) or "/"
        library = await self._whole(settings.downloader.path)
        return library if folder_holds(library, folder) and folder_holds(above, library) else above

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
        except BaseException:
            _last_rename = _NO_ANSWER
            raise
        try:
            return await _settled(landed)
        finally:
            _last_rename = time.monotonic()

    async def _names(self, paths: Collection[str], put_in: PutIn, claims: _Claims | None = None) -> _Names:
        """Who has each of these full paths: the torrents that name it, and
        the disk. The disk is the last look, after every delete landed that
        was sent before. ``claims``: ``_claims`` of them, when just read."""
        if claims is None:
            claims = await self._claims(paths, coming=True)
        await _deletes_landed()
        names = _Names()
        named = sorted({torrent_hash for path in paths for torrent_hash in claims.get(path, ())})
        for torrent, files in await self._look(named) if named else ():
            ours = await self._ours(torrent, put_in)
            for file in files:
                path = f"{_folder(torrent)}/{file.name}"
                if path not in paths:
                    continue
                if file.presence is Presence.GONE and ours:
                    names.lost[path].append(_Lost(_hash(torrent), file.index, _folder(torrent), file.name))
                else:
                    names.owners[path].add(_hash(torrent))
        for path in await self._on_disk(paths) or ():
            if path not in names.owners:
                names.owners[path].add(None)
        return names

    async def _set_aside(self, paths: Iterable[str], names: _Names, put_in: PutIn) -> bool:
        """Take these names from the files that are gone and still have them;
        whether there was one. Two torrents with one name would each delete,
        or download again over, the other one's file. The disk cannot say when
        such a rename landed, and a late one would take along the file that has
        the name by then."""
        lost = [file for path in paths for file in names.lost.get(path, ())]
        for file in lost:
            if not await self._rename(file.torrent, file.folder, file.index, file.name,
                                      await self._nobodys(file, put_in), gone=True):
                raise DownloaderRefused(f"qBittorrent did not take the name {file.name} from a file that is gone")
        if lost:
            await asyncio.sleep(RENAME_LANDS)
        return bool(lost)

    async def _nobodys(self, file: _Lost, put_in: PutIn) -> str:
        """A name for a file that is gone, in its own folder and with its own
        extension, so that it is the same version once the owner puts it back
        there. Nobody has it: the next delete of the torrent takes what has."""
        stem, extension = f"{file.torrent}-{file.index}.old", posixpath.splitext(file.name)[1]
        number = 1
        while True:
            again = f"-{number}" if number > 1 else ""
            name = posixpath.join(posixpath.dirname(file.name), f"{stem}{again}{extension}")
            taken = await self._names({f"{file.folder}/{name}"}, put_in)
            if not taken.owners and not taken.lost:
                return name
            number += 1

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
            await _past(_last_rename, RENAME_LANDS)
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
        torrents: Any = await (
            _ask(self._client.torrents_info, torrent_hashes=hashes) if hashes else self._torrents())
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
        reports the full size of its file, which is ``COMING`` then. A file of
        no torrent that a delete is still taking is not one of them."""
        folder = await self._whole(folder)
        looked = await self._look(folder=folder)
        names = await self._names_in(folder)
        if set(names or ()).difference(file.name for _, files in looked for file in files) and await _deletes_landed():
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
        season, library = await self._whole(target.folder), await self._whole(settings.downloader.path)
        if not folder_holds(library, season) or same_folder(library, season):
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

        async def sure() -> None:
            if not await self._is_there(instead):
                raise DownloaderRefused(f"{instead.name} is not seen on the disk, so {target.name} stays")

        deleted = await self._delete(
            {torrent_hash: [f"{folder}/{file.name}" for file in release]}, {torrent_hash: [season]}, sure)
        if deleted.held or deleted.there:
            raise DownloaderRefused(f"qBittorrent still has {target.name} after deleting it")
        return RetireOutcome.RETIRED, torrent_hash

    async def _is_there(self, file: FileIdentity) -> bool:
        """Whole on the disk, which is the last look, and no other torrent's
        too."""
        folder = await self._whole(file.folder)
        path = f"{folder}/{file.name}"
        if _others_wrote(await self._claims({path}), [path], (file.file_id or "").lower()):
            return False
        return any(
            held.name == file.name and held.presence is Presence.THERE
            for _, files in await self._look([file.file_id] if file.file_id else None, folder)
            for held in files
        )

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
