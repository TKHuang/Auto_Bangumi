"""A stateful qBittorrent behind the ``qbittorrentapi.Client`` calls the adapter
makes, for tests that need the real adapter.

It answers as qBittorrent 4.6.7, 5.1.4 and 5.3.2 did when measured
(2026-12-30). ``test_qbittorrent_contract.py`` runs one set of tests against
this fake and, through ``scripts/qbittorrent/check.sh``, against the real ones,
so the fake cannot drift from them unseen. What tests must know:

* an add by URL is accepted whatever the URL gives (a 404, a torrent it holds);
* renaming onto a file on disk overwrites it before 5.2, and does nothing after;
* moving into a folder that has a file of the same name leaves the torrent's
  own file behind and points the torrent at the other one;
* before 5.2 a delete takes whatever has the files' names ``DELETE_LAG``
  seconds later; a rename lands on disk ``RENAME_LAG`` seconds later, from 5.2
  on after the torrent lists the new name. ``settle`` lands all of it;
* from 5.2 on a delete within ``RENAME_COOLS`` of a rename leaves that file;
* deleting a torrent with its files takes a file another torrent names too;
* two torrents may name one file: both are taken, the one added last reads 0 %,
  and a delete, a rename or a move of the one takes the file from the other;
* a file that goes from the disk (``lose``) changes nothing in what its
  torrent says: it stays listed, and complete;
* a file that is ``deselect``-ed before it came reads 0 % and priority 0, and
  its torrent whole without it, until it is selected again. A torrent with
  nothing else reads 0 %, a ``size`` of 0 and as completed at some time;
* spaces around a whole path are cut off, those around a folder in it stay;
* a folder stays once it was there, also with nothing in it; one that never
  was reads 404;
* a disk that is ``away`` changes nothing in the torrents either: its folder
  reads 404, or empty with a mount point left. A move or a rename is taken and
  changes only the torrent, and what is written there is hidden once the disk
  is ``back``. After a ``restart`` that does not find the files of a torrent
  that was whole it reads ``missingFiles`` and 0 %, until a recheck, a move or
  the next ``restart`` finds them;
* a folder is listed only by its absolute path, an add into a relative one
  goes below ``default_folder``, and on ``windows`` every folder is answered
  with backslashes.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field

from qbittorrentapi.exceptions import (
    Conflict409Error,
    InvalidRequest400Error,
    NotFound404Error,
)

from module.services.downloader.interface import NOWHERE, Deleted, HeldTorrent

PIECE = 16384
VERSIONS = ("4.6.7", "5.1.4", "5.3.2")
MAGNET = "magnet:?xt=urn:btih:"
DELETE_LAG = 0.3
RENAME_LAG = 0.02
RENAME_COOLS = 1.5

Files = list[tuple[str | bytes, bytes]]
"""Path and content of each file; a path of ``bytes`` is no UTF-8."""


def shown(path: str | bytes) -> str:
    """The name qBittorrent gives a file: each character that is no UTF-8 is
    a ``_``, and takes the bytes its first one announced."""
    if isinstance(path, str):
        return path
    name, at = "", 0
    while at < len(path):
        first = path[at]
        size = 2 if 0xC0 <= first < 0xE0 else 3 if 0xE0 <= first < 0xF0 else 4 if 0xF0 <= first < 0xF8 else 1
        try:
            name += path[at:at + size].decode()
        except UnicodeDecodeError:
            name += "_"
        at += size
    return name


def _encode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(map(_encode, value)) + b"e"
    return b"d" + b"".join(_encode(k) + _encode(value[k]) for k in sorted(value)) + b"e"


def make_torrent(files: Files, root: str | None = None) -> tuple[bytes, str]:
    """``(.torrent bytes, info-hash)`` of one file, or of a folder ``root`` of
    files, each but the last padded to a whole piece as qBittorrent makes them."""
    blob, entries = b"", []
    for number, (path, data) in enumerate(files, 1):
        entries.append({"length": len(data), "path": [path] if isinstance(path, bytes) else path.split("/")})
        blob += data
        padding = -len(blob) % PIECE
        if root and padding and number < len(files):
            entries.append({"length": padding, "path": [".pad", str(padding)], "attr": "p"})
            blob += bytes(padding)
    info: dict = {
        "name": root or files[0][0],
        "piece length": PIECE,
        "pieces": b"".join(hashlib.sha1(blob[i:i + PIECE]).digest() for i in range(0, len(blob), PIECE)),
    }
    if root:
        info["files"] = entries
    else:
        info["length"] = len(blob)
    return _encode({"info": info}), hashlib.sha1(_encode(info)).hexdigest()


def _clean(folder: str) -> str:
    return "/" + "/".join(part for part in folder.strip().replace("\\", "/").split("/") if part)


def holds(downloader, hashes: Collection[str] | None = None) -> None:
    """A mocked downloader with these torrents of AutoBangumi's (each it is
    asked about, when not given), with no files, until it deletes them."""
    gone: set[str] = set()

    async def delete(files, put_in=NOWHERE):
        gone.update(files)
        return Deleted()

    downloader.held.side_effect = lambda asked, put_in=NOWHERE: {
        h: HeldTorrent(h, "/downloads", True, False, (), ours=True)
        for h in asked if h not in gone and (hashes is None or h in hashes)
    }
    downloader.torrents_delete.side_effect = delete


def deleted_by(downloader) -> list[list[str]]:
    """The hashes of each delete a mocked downloader was sent."""
    return [sorted(call.args[0]) for call in downloader.torrents_delete.await_args_list]


def holds_what_it_takes(downloader) -> None:
    """A mocked downloader that, once it took an add, holds every hash it is
    asked about: for a test whose torrents all go in one send."""
    downloader.held_hashes.side_effect = (
        lambda hashes: set(hashes) if downloader.add_torrent.await_count else set()
    )


@dataclass
class _Torrent:
    hash: str
    data: bytes | None
    folder: str
    names: list[str]
    sizes: list[int]
    category: str = ""
    progress: float = 1.0
    moving_to: str | None = None
    renamed: dict[str, float] = field(default_factory=dict)
    was_whole: bool = False
    missing: bool = False
    """Its files were not there when qBittorrent started."""
    deselected: set[int] = field(default_factory=set)
    empty: set[int] = field(default_factory=set)
    """The files nothing was downloaded of."""

    @property
    def never(self) -> set[int]:
        """The files that do not come."""
        return self.empty & self.deselected

    @property
    def reads(self) -> float:
        """The progress it tells."""
        if self.missing or self.names and len(self.never) == len(self.names):
            return 0.0
        return min(self.progress, 0.5) if self.empty - self.deselected else self.progress

    @property
    def whole(self) -> bool:
        """It downloads nothing any more."""
        return self.reads >= 1 or bool(self.never) and len(self.never) == len(self.names)


@dataclass
class _Served:
    hash: str
    data: bytes
    root: str | None
    files: list[tuple[str, int]]


@dataclass
class FakeClient:
    version: str = "5.1.4"
    slow_moves: bool = False
    """A move stays ``moving`` until ``finish_moves``."""
    disk: dict[str, str] = field(default_factory=dict)
    """Path on disk -> whose content it is (an info-hash, or a word for a
    file qBittorrent does not know)."""
    torrents: dict[str, _Torrent] = field(default_factory=dict)
    served: dict[str, _Served] = field(default_factory=dict)
    calls: list[tuple] = field(default_factory=list)
    refused_folders: tuple[str, ...] = ("/proc",)
    default_folder: str = "/downloads"
    windows: bool = False
    """The disk is ``D:/...``, kept as ``/D:/...``."""
    stuck: set[str] = field(default_factory=set)
    """Paths no delete takes: a file that is open, or a read-only disk."""
    folders: set[str] = field(default_factory=set)
    """The folders that were made, with or without something in them."""
    _late: list[tuple[float, Callable[[], None]]] = field(default_factory=list)
    _unmounted: tuple[str, dict[str, str], set[str]] | None = None

    @property
    def _new(self) -> bool:
        return tuple(map(int, self.version.split("."))) >= (5, 2)

    @property
    def _lists_folders(self) -> bool:
        return not self.version.startswith("4.")

    def _folder(self, asked: str) -> str:
        """Where a folder asked for is on the disk."""
        absolute = asked.strip().startswith(("/", "\\")) or ":" in asked
        return _clean(asked if absolute else f"{self.default_folder}/{asked}")

    def _told(self, path: str) -> str:
        return path.removeprefix("/").replace("/", "\\") if self.windows else path

    # What a test sets up

    def serve(self, url: str, files: Files, root: str | None = None) -> str:
        """``url`` gives this torrent from now on; its info-hash."""
        data, info_hash = make_torrent(files, root)
        self.served[url] = _Served(info_hash, data, root, [(shown(name), len(content)) for name, content in files])
        return info_hash

    def hold(self, url: str, folder: str, *, progress: float = 1.0, category: str = "Bangumi",
             content_layout: str = "NoSubfolder") -> str:
        """The torrent ``url`` gives is held, its files on disk in ``folder``."""
        self._call()
        served, folder = self.served[url], self._folder(folder)
        prefix = f"{served.root}/" if served.root and content_layout != "NoSubfolder" else ""
        names = [prefix + name for name, _ in served.files]
        self.torrents[served.hash] = _Torrent(
            served.hash, served.data, folder, names, [size for _, size in served.files], category, progress)
        self._make(folder)
        if progress > 0:
            self.disk.update((f"{folder}/{name}", served.hash) for name in names)
        self._note()
        return served.hash

    def lose(self, path: str) -> None:
        """Somebody deletes this file on the disk, and not in qBittorrent."""
        self.settle()
        self._note()
        del self.disk[self._folder(path)]

    def deselect(self, info_hash: str, index: int) -> None:
        """The owner deselected this file before any of it came."""
        self.settle()
        torrent = self.torrents[info_hash]
        torrent.empty.add(index)
        self.disk.pop(f"{torrent.folder}/{torrent.names[index]}", None)
        self.torrents_file_priority(info_hash, [index], 0)

    def comes(self, info_hash: str, index: int) -> None:
        """A file that was selected again is downloaded."""
        torrent = self.torrents[info_hash]
        torrent.empty.discard(index)
        self.disk[f"{torrent.folder}/{torrent.names[index]}"] = info_hash

    def away(self, folder: str, *, mount_point: bool = True) -> None:
        """The disk that is mounted at ``folder`` goes."""
        self.settle()
        self._note()
        self._unmounted = (folder, *self._take(folder))
        if mount_point:
            self._make(folder)

    def back(self) -> None:
        """It is mounted again."""
        self.settle()
        folder, disk, folders = self._unmounted
        self._take(folder)
        self.disk |= disk
        self.folders |= folders
        self._unmounted = None

    def _take(self, folder: str) -> tuple[dict[str, str], set[str]]:
        """All there is at ``folder``, which is gone then."""
        self._note()
        below = f"{folder}/"
        disk = {path: self.disk.pop(path) for path in [*self.disk] if path.startswith(below)}
        folders = {path for path in self.folders if path == folder or path.startswith(below)}
        self.folders -= folders
        return disk, folders

    def restart(self) -> None:
        """qBittorrent starts again and looks for the files of what was whole."""
        self.settle()
        self._note()
        for torrent in self.torrents.values():
            torrent.missing = torrent.progress >= 1 and not self._has_files(torrent)

    def torrents_recheck(self, torrent_hashes: list[str]) -> None:
        self._call()
        for torrent in map(self._held, torrent_hashes):
            torrent.missing = torrent.missing and not self._has_files(torrent)

    def _has_files(self, torrent: _Torrent) -> bool:
        return all(f"{torrent.folder}/{name}" in self.disk
                   for index, name in enumerate(torrent.names) if index not in torrent.never)

    def _note(self) -> None:
        """What was there by now: the folders of each file, and the torrents
        that were whole."""
        for path in self.disk:
            self._make(path.rpartition("/")[0])
        for torrent in self.torrents.values():
            torrent.was_whole |= torrent.reads >= 1

    def _make(self, folder: str) -> None:
        while folder and folder not in self.folders:
            self.folders.add(folder)
            folder = folder.rpartition("/")[0]

    def settle(self) -> None:
        """Every delete and rename answered so far is on disk."""
        late, self._late = self._late, []
        for _, land in late:
            land()

    def _call(self) -> None:
        """A call came in: what is due by now landed before it."""
        now, late = time.monotonic(), self._late
        self._late = [entry for entry in late if entry[0] > now]
        for due, land in late:
            if due <= now:
                land()
        self._note()

    def finish_moves(self) -> None:
        for torrent in self.torrents.values():
            if torrent.moving_to is not None:
                self._land(torrent, torrent.moving_to)
                torrent.moving_to = None

    def _land(self, torrent: _Torrent, folder: str) -> None:
        for name in torrent.names:
            source, target = f"{torrent.folder}/{name}", f"{folder}/{name}"
            if target in self.disk:
                torrent.progress = 0.0 if self._new else 1.0
            elif source in self.disk:
                self.disk[target] = self.disk.pop(source)
        torrent.folder = folder
        self._make(folder)
        torrent.missing = torrent.missing and not self._has_files(torrent)

    # What the adapter calls

    def auth_log_in(self) -> None:
        return None

    def app_version(self) -> str:
        return f"v{self.version}"

    def app_default_save_path(self) -> str:
        return self._told(self.default_folder)

    def app_get_directory_content(self, directory_path: str, mode: str = "all") -> list[str] | None:
        self._call()
        if not self._lists_folders:
            return None
        folder = _clean(directory_path)
        if self._folder(directory_path) != folder:
            raise InvalidRequest400Error("Invalid directory path")
        if folder != "/" and folder not in self.folders:
            raise NotFound404Error("Directory does not exist")
        found = [*self.disk, *(self.folders if mode == "all" else ())]
        return sorted(path.removeprefix("/") if self.windows else path
                      for path in found if path.rpartition("/")[0] == folder.rstrip("/"))

    def torrents_add(self, urls: list[str], save_path: str, category: str = "",
                     content_layout: str = "Original", **_options):
        self._call()
        self.calls.append(("add", tuple(urls), save_path))
        added, pending, refused = [], 0, 0
        for url in urls:
            served = self.served.get(url)
            info_hash = served.hash if served else url.removeprefix(MAGNET).lower()
            held = info_hash in self.torrents
            if url.startswith("http"):
                pending += 1
                if served is None or held:
                    continue
            elif held or not url.startswith(MAGNET):
                refused += 1
                continue
            else:
                added.append(info_hash)
            if served is not None:
                others = {f"{t.folder}/{name}" for t in self.torrents.values() for name in t.names} & self.disk.keys()
                taken = any(f"{self._folder(save_path)}/{name}" in others for name, _ in served.files)
                self.hold(url, save_path, category=category, content_layout=content_layout,
                          progress=0.0 if taken else 1.0)
            else:
                self.torrents[info_hash] = _Torrent(info_hash, None, self._folder(save_path), [], [], category, 0.0)
        if not self._new:
            return "Ok." if added or pending else "Fails."
        if refused and not added and not pending:
            raise Conflict409Error("Conflict")
        return {"added_torrent_ids": added, "success_count": len(added), "pending_count": pending,
                "failure_count": refused}

    def torrents_info(self, status_filter: str | None = None, category: str | None = None,
                      torrent_hashes: list[str] | None = None, **_options) -> list[dict]:
        self._call()
        wanted = None if torrent_hashes is None else {h.lower() for h in torrent_hashes}
        return [
            {"hash": t.hash, "name": t.names[0] if t.names else t.hash, "save_path": self._told(t.folder),
             "content_path": self._told(f"{t.folder}/{t.names[0]}" if len(t.names) == 1 else t.folder),
             "progress": t.reads, "size": sum(size for i, size in enumerate(t.sizes) if i not in t.never),
             "total_size": sum(t.sizes), "category": t.category,
             "downloaded": round(t.progress * sum(size for i, size in enumerate(t.sizes) if i not in t.empty)),
             "completion_on": 1 if t.was_whole or t.whole else -1 if self._lists_folders else 0,
             "state": "moving" if t.moving_to else "missingFiles" if t.missing
             else "stalledUP" if t.whole else "stalledDL"}
            for t in self.torrents.values()
            if (wanted is None or t.hash in wanted)
            and (status_filter != "completed" or t.progress >= 1)
            and (category is None or t.category == category)
        ]

    def _held(self, info_hash: str) -> _Torrent:
        torrent = self.torrents.get(info_hash.lower())
        if torrent is None:
            raise NotFound404Error(f"Torrent hash(es): {info_hash}")
        return torrent

    def torrents_files(self, torrent_hash: str) -> list[dict]:
        self._call()
        torrent = self._held(torrent_hash)
        return [{"index": i, "name": name, "size": size, "priority": int(i not in torrent.deselected),
                 "progress": 0.0 if torrent.missing or i in torrent.empty else torrent.progress}
                for i, (name, size) in enumerate(zip(torrent.names, torrent.sizes))]

    def torrents_file_priority(self, torrent_hash: str, file_ids: list[int], priority: int) -> None:
        self._call()
        torrent = self._held(torrent_hash)
        if priority:
            torrent.deselected.difference_update(file_ids)
        else:
            torrent.deselected.update(file_ids)

    def torrents_create_category(self, name: str) -> None:
        self._call()

    def torrents_set_category(self, category: str, torrent_hashes: str) -> None:
        self._call()
        self._held(torrent_hashes).category = category

    def torrents_export(self, torrent_hash: str) -> bytes:
        data = self._held(torrent_hash).data
        if data is None:
            raise Conflict409Error("Unable to export torrent file. Error: Missing metadata")
        return data

    def torrents_rename_file(self, torrent_hash: str, old_path: str, new_path: str) -> None:
        self._call()
        self.calls.append(("rename", torrent_hash, old_path, new_path))
        torrent = self._held(torrent_hash)
        if old_path not in torrent.names:
            raise Conflict409Error(f"No such file: '{old_path}'.")
        if new_path in torrent.names:
            raise Conflict409Error(f"The file already exists: '{new_path}'.")
        source, target = f"{torrent.folder}/{old_path}", f"{torrent.folder}/{new_path}"
        if target in self.disk and self._new:
            return

        def name() -> None:
            torrent.names[torrent.names.index(old_path)] = new_path

        def land() -> None:
            if source in self.disk:
                self.disk[target] = self.disk.pop(source)
            if not self._new:
                name()

        if self._new:
            name()
            torrent.renamed[new_path] = time.monotonic()
        self._late.append((time.monotonic() + RENAME_LAG, land))

    def torrents_set_location(self, location: str, torrent_hashes: list[str]) -> None:
        self._call()
        self.calls.append(("move", tuple(torrent_hashes), location))
        folder = self._folder(location)
        if folder.startswith(self.refused_folders):
            raise Conflict409Error("Cannot make save path")
        for info_hash in torrent_hashes:
            torrent = self.torrents.get(info_hash.lower())
            if torrent is None or torrent.folder == folder:
                continue
            if self.slow_moves:
                torrent.moving_to = folder
            else:
                self._land(torrent, folder)

    def torrents_delete(self, delete_files: bool, torrent_hashes: list[str]) -> None:
        self._call()
        self.calls.append(("delete", tuple(torrent_hashes), delete_files))
        for info_hash in torrent_hashes:
            torrent = self.torrents.pop(info_hash.lower(), None)
            if torrent is None or not delete_files:
                continue
            warm = time.monotonic() - RENAME_COOLS
            paths = [f"{torrent.folder}/{name}" for name in torrent.names
                     if torrent.renamed.get(name, float("-inf")) < warm]

            def land(paths: list[str] = paths) -> None:
                for path in paths:
                    if path not in self.stuck:
                        self.disk.pop(path, None)

            if self._new:
                land()
            else:
                self._late.append((time.monotonic() + DELETE_LAG, land))
