"""A folder AutoBangumi empties in PikPak is trashed, and so is each parent
left empty, up to but never including the downloader base path.

``Drive`` answers like PikPak: ``path_to_id`` through pikpakapi, listings in
pages, a trashed folder takes its contents along, and a batch move may land
only after a few listings.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pikpakapi import PikPakApi

from module.conf import settings
from module.domain.value_objects import OwnedTorrents, TrackedTorrent
from module.services.downloader.interface import TorrentInfo
from module.services.downloader.pikpak import PikPakDownloader
from module.services.downloader.pikpak import cloud_fs as cloud_fs_module
from module.services.downloader.pikpak.cloud_fs import CloudFs

PAGE = 2
BASE = "/Bangumi-dev"
HASH = "a" * 40
EPISODE = "[Sub] Show - 01.mkv"


class Drive:
    PIKPAK_API_HOST = "api-drive.mypikpak.com"

    def __init__(self, tree: dict):
        self.items: dict[str, dict] = {}
        self.trashed: list[str] = []
        self._path_id_cache: dict = {}
        self.move_lands_after = 0
        self._pending_move: tuple[list[str], str] | None = None
        self.after_trash = None
        self.fail_listing: dict[str, Exception] = {}
        self.fail_listing_after_move: dict[str, Exception] = {}
        self._add(None, tree)

    def _add(self, parent, tree):
        for name, sub in tree.items():
            item_id = f"id{len(self.items)}"
            kind = "drive#folder" if isinstance(sub, dict) else "drive#file"
            self.items[item_id] = {"id": item_id, "name": name, "kind": kind, "parent": parent}
            if isinstance(sub, dict):
                self._add(item_id, sub)

    def id_of(self, path: str) -> str | None:
        parent = None
        for name in [p for p in path.split("/") if p]:
            parent = next(
                (i for i, f in self.items.items() if f["parent"] == parent and f["name"] == name),
                None,
            )
            if parent is None:
                return None
        return parent

    def exists(self, path: str) -> bool:
        return self.id_of(path) is not None

    async def file_list(self, size=100, parent_id=None, next_page_token=None, **_):
        if parent_id in self.fail_listing:
            raise self.fail_listing[parent_id]
        if self._pending_move:
            if self.move_lands_after <= 0:
                ids, to_parent = self._pending_move
                for item_id in ids:
                    self.items[item_id]["parent"] = to_parent
                self._pending_move = None
            self.move_lands_after -= 1
        children = [
            {k: v for k, v in f.items() if k != "parent"}
            for f in self.items.values()
            if f["parent"] == parent_id
        ]
        start = int(next_page_token or 0)
        end = start + PAGE
        return {
            "files": children[start:end],
            "next_page_token": str(end) if end < len(children) else "",
        }

    async def path_to_id(self, path, create=False):
        return await PikPakApi.path_to_id(self, path, create)

    async def create_folder(self, name="新建文件夹", parent_id=None):
        if any(f["parent"] == parent_id and f["name"] == name for f in self.items.values()):
            raise Exception("File name cannot be repeated")
        item_id = f"id{len(self.items)}"
        self.items[item_id] = {"id": item_id, "name": name, "kind": "drive#folder", "parent": parent_id}
        return {"file": {"id": item_id, "name": name}}

    async def _request_get(self, url, params=None):
        item = self.items.get(url.rsplit("/", 1)[-1])
        if item is None:
            raise Exception("file not found")
        return {"kind": item["kind"], "parent_id": item["parent"], "trashed": False}

    async def delete_to_trash(self, ids):
        for item_id in ids:
            if item_id in self.items:
                self.trashed.append(item_id)
                self._drop(item_id)
        if self.after_trash:
            self.after_trash(ids)

    def _drop(self, item_id):
        for child in [i for i, f in self.items.items() if f["parent"] == item_id]:
            self._drop(child)
        self.items.pop(item_id, None)

    async def file_batch_move(self, ids, to_parent_id):
        self.fail_listing.update(self.fail_listing_after_move)
        if self.move_lands_after > 0:
            self._pending_move = (list(ids), to_parent_id)
        else:
            for item_id in ids:
                self.items[item_id]["parent"] = to_parent_id

    async def file_rename(self, id, new_file_name):
        self.items[id]["name"] = new_file_name


@pytest.fixture(autouse=True)
def base_path(monkeypatch):
    monkeypatch.setattr(settings.downloader, "path", BASE)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(cloud_fs_module.asyncio, "sleep", AsyncMock())


def owned(save_path: str, owns_folder: bool = True) -> OwnedTorrents:
    async def check(_torrent):
        return owns_folder

    return OwnedTorrents(
        torrents=[TrackedTorrent(hash=HASH, save_path=save_path)], owns_folder=check
    )


def pikpak_on(drive: Drive, save_path: str) -> PikPakDownloader:
    """A PikPak adapter on ``drive`` whose one offline task is the episode
    in ``save_path``. Deleting the task leaves its file, as PikPak may."""
    downloader = object.__new__(PikPakDownloader)
    downloader._session = MagicMock(ensure_valid_token=AsyncMock())
    downloader._client = drive
    downloader._fs = CloudFs(drive)
    file_id = drive.id_of(f"{save_path}/{EPISODE}")
    downloader._tasks = MagicMock(
        get_all=AsyncMock(return_value=[{
            "id": "task_a", "name": EPISODE, "file_id": file_id,
            "phase": "PHASE_TYPE_COMPLETE",
            "file_url": f"magnet:?xt=urn:btih:{HASH}",
        }]),
        delete=AsyncMock(),
        invalidate=MagicMock(),
    )
    downloader.torrents_info = AsyncMock(return_value=[TorrentInfo(
        hash=HASH, name=EPISODE, state="completed", progress=1.0,
        save_path=save_path, size=1, files=[],
    )])
    return downloader


async def delete_with_files(drive: Drive, save_path: str, owns_folder: bool = True):
    downloader = pikpak_on(drive, save_path)
    return await downloader.torrents_delete([HASH], owned(save_path, owns_folder), True)


# ---- delete with files ----


async def test_delete_leaves_no_empty_season_or_series_folder():
    drive = Drive({"Bangumi-dev": {"名侦探验证": {"Season 1": {EPISODE: None}}}})

    assert await delete_with_files(drive, "Bangumi-dev/名侦探验证/Season 1")

    assert not drive.exists("Bangumi-dev/名侦探验证")
    assert drive.exists("Bangumi-dev")


async def test_delete_keeps_a_series_folder_that_holds_another_season():
    drive = Drive({"Bangumi-dev": {"Show": {
        "Season 1": {EPISODE: None},
        "Season 2": {"[Sub] Show S2 - 01.mkv": None},
    }}})

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert not drive.exists("Bangumi-dev/Show/Season 1")
    assert drive.exists("Bangumi-dev/Show/Season 2/[Sub] Show S2 - 01.mkv")


async def test_delete_keeps_a_season_folder_that_holds_a_user_file():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None, "notes.txt": None}}}})

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert not drive.exists(f"Bangumi-dev/Show/Season 1/{EPISODE}")
    assert drive.exists("Bangumi-dev/Show/Season 1/notes.txt")


async def test_delete_keeps_a_folder_it_does_not_own():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1", owns_folder=False)

    assert not drive.exists(f"Bangumi-dev/Show/Season 1/{EPISODE}")
    assert drive.exists("Bangumi-dev/Show/Season 1")


@pytest.mark.parametrize("base", ["/Bangumi-dev", "Bangumi-dev/", " Bangumi-dev"])
async def test_delete_never_trashes_the_base_path(monkeypatch, base):
    monkeypatch.setattr(settings.downloader, "path", base)
    drive = Drive({"Bangumi-dev": {EPISODE: None}})

    await delete_with_files(drive, "Bangumi-dev")

    assert not drive.exists(f"Bangumi-dev/{EPISODE}")
    assert drive.exists("Bangumi-dev")


async def test_delete_never_trashes_above_or_outside_the_base_path(monkeypatch):
    monkeypatch.setattr(settings.downloader, "path", "/Bangumi-dev/Show")
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}, "Other": {
        "Show": {"Season 1": {}},
    }})

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert not drive.exists("Bangumi-dev/Show/Season 1")
    assert drive.exists("Bangumi-dev/Show")

    drive = Drive({"Other": {"Show": {"Season 1": {EPISODE: None}}}})
    await delete_with_files(drive, "Other/Show/Season 1")

    assert drive.exists("Other/Show/Season 1")


async def test_delete_keeps_a_parent_that_gets_an_entry_after_its_child_is_gone():
    """Emptiness is read right before each trash, not from an earlier listing."""
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})
    show = drive.id_of("Bangumi-dev/Show")
    season = drive.id_of("Bangumi-dev/Show/Season 1")

    def user_adds_a_file(ids):
        if season in ids:
            drive.items["late"] = {"id": "late", "name": "late.mkv", "kind": "drive#file", "parent": show}

    drive.after_trash = user_adds_a_file

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert not drive.exists("Bangumi-dev/Show/Season 1")
    assert drive.exists("Bangumi-dev/Show/late.mkv")


async def test_a_throttled_listing_fails_the_delete_so_it_retries(monkeypatch):
    from module.services.downloader.pikpak import session as session_module

    monkeypatch.setattr(session_module.asyncio, "sleep", AsyncMock())
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})
    drive.fail_listing[drive.id_of("Bangumi-dev/Show/Season 1")] = Exception("429 too frequent")

    with pytest.raises(Exception, match="too frequent"):
        await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert drive.exists("Bangumi-dev/Show/Season 1")


async def test_any_other_listing_error_keeps_the_folder():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})
    drive.fail_listing[drive.id_of("Bangumi-dev/Show/Season 1")] = Exception("server says no")

    assert await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert drive.exists("Bangumi-dev/Show/Season 1")


# ---- move ----


async def move(drive: Drive, source: str, destination: str, lands_after: int = 0):
    drive.move_lands_after = lands_after
    downloader = pikpak_on(drive, source)
    return await downloader.move_torrent([HASH], owned(source), destination)


async def test_move_leaves_no_empty_old_series_folder():
    drive = Drive({"Bangumi-dev": {"名侦探光之美少女！": {"Season 1": {EPISODE: None}}}})

    moved = await move(
        drive, "Bangumi-dev/名侦探光之美少女！/Season 1", "Bangumi-dev/名侦探验证/Season 1"
    )

    assert moved == [HASH]
    assert drive.exists(f"Bangumi-dev/名侦探验证/Season 1/{EPISODE}")
    assert not drive.exists("Bangumi-dev/名侦探光之美少女！")
    assert drive.exists("Bangumi-dev")


async def test_move_waits_for_the_source_to_empty_before_walking_up():
    drive = Drive({"Bangumi-dev": {"Old": {"Season 1": {EPISODE: None}}}})

    moved = await move(drive, "Bangumi-dev/Old/Season 1", "Bangumi-dev/New/Season 1", lands_after=2)

    assert moved == [HASH]
    assert drive.exists(f"Bangumi-dev/New/Season 1/{EPISODE}")
    assert not drive.exists("Bangumi-dev/Old")


async def test_move_keeps_an_old_series_folder_that_holds_another_season():
    drive = Drive({"Bangumi-dev": {"Old": {
        "Season 1": {EPISODE: None},
        "Season 2": {"[Sub] Old S2 - 01.mkv": None},
    }}})

    await move(drive, "Bangumi-dev/Old/Season 1", "Bangumi-dev/New/Season 1")

    assert not drive.exists("Bangumi-dev/Old/Season 1")
    assert drive.exists("Bangumi-dev/Old/Season 2/[Sub] Old S2 - 01.mkv")


async def test_move_into_a_sibling_season_keeps_the_series_folder():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})

    await move(drive, "Bangumi-dev/Show/Season 1", "Bangumi-dev/Show/Season 2")

    assert not drive.exists("Bangumi-dev/Show/Season 1")
    assert drive.exists(f"Bangumi-dev/Show/Season 2/{EPISODE}")


async def test_a_failed_listing_after_a_move_keeps_the_folder_and_reports_the_move():
    drive = Drive({"Bangumi-dev": {"Old": {"Season 1": {EPISODE: None}}}})
    drive.fail_listing_after_move[drive.id_of("Bangumi-dev/Old/Season 1")] = Exception(
        "429 too frequent"
    )

    moved = await move(drive, "Bangumi-dev/Old/Season 1", "Bangumi-dev/New/Season 1")

    assert moved == [HASH]
    assert drive.exists("Bangumi-dev/Old/Season 1")


async def test_moving_a_file_out_of_a_batch_folder_trashes_only_the_batch_folder():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {"Batch": {"ep01.mkv": None}}}}})
    downloader = pikpak_on(drive, "Bangumi-dev/Show/Season 1")
    torrent = TorrentInfo(
        hash=HASH, name="Batch", state="completed", progress=1.0,
        save_path="Bangumi-dev/Show/Season 1", size=1, files=[],
    )

    await downloader.torrents_rename_file(torrent, "Batch/ep01.mkv", "Show S01E01.mkv")

    assert drive.exists("Bangumi-dev/Show/Season 1/Show S01E01.mkv")
    assert not drive.exists("Bangumi-dev/Show/Season 1/Batch")


async def test_moving_a_file_to_another_series_trashes_the_emptied_old_series():
    drive = Drive({"Bangumi-dev": {"Old": {"Season 1": {"ep01.mkv": None}}, "New": {}}})
    downloader = pikpak_on(drive, "Bangumi-dev")
    torrent = TorrentInfo(
        hash=HASH, name="ep01.mkv", state="completed", progress=1.0,
        save_path="Bangumi-dev", size=1, files=[],
    )

    await downloader.torrents_rename_file(torrent, "Old/Season 1/ep01.mkv", "New/Season 1/ep01.mkv")

    assert drive.exists("Bangumi-dev/New/Season 1/ep01.mkv")
    assert not drive.exists("Bangumi-dev/Old")
    assert drive.exists("Bangumi-dev")


# ---- the helper ----


async def test_a_missing_folder_keeps_its_empty_parent():
    drive = Drive({"Bangumi-dev": {"Show": {}}})

    await CloudFs(drive).remove_empty_folders("/Bangumi-dev/Show/Season 1", BASE)

    assert drive.trashed == []


@pytest.mark.parametrize("base", ["", "/"])
async def test_no_base_path_trashes_nothing(base):
    drive = Drive({"Show": {"Season 1": {}}})

    await CloudFs(drive).remove_empty_folders("/Show/Season 1", base)

    assert drive.trashed == []
