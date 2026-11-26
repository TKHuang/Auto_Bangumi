"""A folder AutoBangumi empties in PikPak is trashed, and so is each parent
left empty, up to but never including the downloader base path.

``Drive`` answers like PikPak: ``path_to_id`` through pikpakapi, listings in
pages that honour the ``filters`` PikPak reads (pikpakapi's ``file_list``
always asks for complete entries only, so a download in progress is left
out of it), a trashed folder takes its contents along, and a batch move may
land only after a few listings.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from pikpakapi import PikPakApi

from module.conf import settings
from module.domain.value_objects import OwnedTorrents, TrackedTorrent, folder_key
from module.services.downloader.interface import TorrentInfo
from module.services.downloader.pikpak import PikPakDownloader
from module.services.downloader.pikpak import cloud_fs as cloud_fs_module
from module.services.downloader.pikpak import session as session_module
from module.services.downloader.pikpak.cloud_fs import CloudFs

PAGE = 2
BASE = "/Bangumi-dev"
HASH = "a" * 40
OTHER_HASH = "b" * 40
EPISODE = "[Sub] Show - 01.mkv"
THROTTLED = "429 too frequent"


class Downloading:
    """A file (``None``) or folder (a dict) an offline task still writes."""

    def __init__(self, contents=None):
        self.contents = contents


class Drive:
    PIKPAK_API_HOST = "api-drive.mypikpak.com"

    def __init__(self, tree: dict):
        self.items: dict[str, dict] = {}
        self.trashed: list[str] = []
        self._path_id_cache: dict = {}
        self.move_lands_after = 0
        self._pending_move: tuple[list[str], str] | None = None
        self.after_trash = None
        self.fail_trash_times: dict[str, list] = {}
        self.fail_listing: dict[str, Exception] = {}
        self.fail_listing_times: dict[str, list] = {}
        self.fail_listing_after_move: dict[str, Exception] = {}
        self._add(None, tree)

    def _add(self, parent, tree):
        for name, sub in tree.items():
            item_id = f"id{len(self.items)}"
            phase = "PHASE_TYPE_COMPLETE"
            if isinstance(sub, Downloading):
                phase, sub = "PHASE_TYPE_RUNNING", sub.contents
            kind = "drive#folder" if isinstance(sub, dict) else "drive#file"
            self.items[item_id] = {
                "id": item_id, "name": name, "kind": kind, "parent": parent, "phase": phase,
            }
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

    async def file_list(self, size=100, parent_id=None, next_page_token=None, additional_filters=None):
        return await PikPakApi.file_list(self, size, parent_id, next_page_token, additional_filters)

    async def _list(self, params):
        parent_id = params.get("parent_id")
        if parent_id in self.fail_listing_times:
            error, times = self.fail_listing_times[parent_id]
            if times <= 1:
                del self.fail_listing_times[parent_id]
            else:
                self.fail_listing_times[parent_id] = [error, times - 1]
            raise error
        if parent_id in self.fail_listing:
            raise self.fail_listing[parent_id]
        if self._pending_move:
            if self.move_lands_after <= 0:
                ids, to_parent = self._pending_move
                for item_id in ids:
                    self.items[item_id]["parent"] = to_parent
                self._pending_move = None
            self.move_lands_after -= 1
        phase = json.loads(params.get("filters") or "{}").get("phase", {}).get("eq")
        children = [
            {k: v for k, v in f.items() if k != "parent"}
            for f in self.items.values()
            if f["parent"] == parent_id and (phase is None or f["phase"] == phase)
        ]
        start = int(params.get("page_token") or 0)
        end = start + min(PAGE, int(params.get("limit") or PAGE))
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
        self.items[item_id]["phase"] = "PHASE_TYPE_COMPLETE"
        return {"file": {"id": item_id, "name": name}}

    async def _request_get(self, url, params=None):
        if url == f"https://{self.PIKPAK_API_HOST}/drive/v1/files":
            return await self._list(params or {})
        item = self.items.get(url.rsplit("/", 1)[-1])
        if item is None:
            raise Exception("file not found")
        return {"kind": item["kind"], "parent_id": item["parent"], "trashed": False}

    async def delete_to_trash(self, ids):
        for item_id in ids:
            if item_id in self.fail_trash_times:
                error, times = self.fail_trash_times[item_id]
                if times <= 1:
                    del self.fail_trash_times[item_id]
                else:
                    self.fail_trash_times[item_id] = [error, times - 1]
                raise error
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
    monkeypatch.setattr(session_module.asyncio, "sleep", AsyncMock())


def owned(save_path: str, owns_folder: bool = True, **others: tuple[str, bool]) -> OwnedTorrents:
    """``HASH`` saved in ``save_path``; each of ``others`` is a hash with its
    saved path and whether it owns that folder."""
    paths = {HASH: (save_path, owns_folder), **others}

    async def check(torrent):
        return paths[torrent.hash][1]

    return OwnedTorrents(
        torrents=[TrackedTorrent(hash=h, save_path=p) for h, (p, _) in paths.items()],
        owns_folder=check,
    )


class Tasks:
    """PikPak's offline task list: a deleted task is gone from the next read."""

    def __init__(self, tasks: list[dict]):
        self.tasks = tasks
        self.delete = AsyncMock(side_effect=self._delete)
        self.invalidate = MagicMock()

    async def get_all(self, fresh=False):
        return list(self.tasks)

    async def _delete(self, task_ids, delete_files=False):
        self.tasks = [t for t in self.tasks if t["id"] not in task_ids]


def pikpak_on(drive: Drive, save_path: str, has_task: bool = True) -> PikPakDownloader:
    """A PikPak adapter on ``drive`` whose one offline task is the episode
    in ``save_path``. Deleting the task leaves its file, as PikPak may.
    Without ``has_task`` the task has expired."""
    downloader = object.__new__(PikPakDownloader)
    downloader._session = MagicMock(ensure_valid_token=AsyncMock())
    downloader._client = drive
    downloader._fs = CloudFs(drive)
    file_id = drive.id_of(f"{save_path}/{EPISODE}")
    downloader._tasks = Tasks([{
        "id": "task_a", "name": EPISODE, "file_id": file_id,
        "phase": "PHASE_TYPE_COMPLETE",
        "file_url": f"magnet:?xt=urn:btih:{HASH}",
    }] if has_task else [])
    downloader.torrents_info = AsyncMock(return_value=[TorrentInfo(
        hash=HASH, name=EPISODE, state="completed", progress=1.0,
        save_path=save_path, size=1, files=[],
    )])
    return downloader


async def delete_with_files(
    drive: Drive, save_path: str, owns_folder: bool = True, has_task: bool = True
):
    downloader = pikpak_on(drive, save_path, has_task)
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


async def test_a_throttled_trash_of_a_lingering_file_is_retried_where_it_failed():
    """In a shared folder nothing trashes the whole folder afterwards, so a
    lingering file a throttled call kept would stay for good."""
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})
    episode_id = drive.id_of(f"Bangumi-dev/Show/Season 1/{EPISODE}")
    drive.fail_trash_times[episode_id] = [Exception(THROTTLED), 2]

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1", owns_folder=False)

    assert not drive.exists(f"Bangumi-dev/Show/Season 1/{EPISODE}")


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


async def test_a_listing_throttled_after_the_task_delete_keeps_the_folder_and_its_files():
    """The task is already deleted, so the delete is not run again: a second
    run would find no task and trash the whole folder with what is left."""
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None, "notes.txt": None}}}})
    drive.fail_listing[drive.id_of("Bangumi-dev/Show/Season 1")] = Exception(THROTTLED)
    downloader = pikpak_on(drive, "Bangumi-dev/Show/Season 1")

    assert await downloader.torrents_delete([HASH], owned("Bangumi-dev/Show/Season 1"), True)

    assert downloader._tasks.delete.await_count == 1
    assert drive.exists("Bangumi-dev/Show/Season 1/notes.txt")


def fail_twice(drive: Drive, path: str, error: Exception) -> None:
    """The next two listings of ``path`` fail: after the task delete, the
    lookup of a lingering file reads the folder before the cleanup does."""
    drive.fail_listing_times[drive.id_of(path)] = [error, 2]


async def test_a_listing_throttled_after_the_task_delete_is_read_again_briefly():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None, "notes.txt": None}}}})
    fail_twice(drive, "Bangumi-dev/Show/Season 1", Exception(THROTTLED))
    downloader = pikpak_on(drive, "Bangumi-dev/Show/Season 1")

    assert await downloader.torrents_delete([HASH], owned("Bangumi-dev/Show/Season 1"), True)

    assert downloader._tasks.delete.await_count == 1
    assert not drive.exists(f"Bangumi-dev/Show/Season 1/{EPISODE}")
    assert drive.exists("Bangumi-dev/Show/Season 1/notes.txt")


async def test_a_parent_throttled_after_its_child_is_trashed_is_still_trashed():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})
    show = drive.id_of("Bangumi-dev/Show")
    season = drive.id_of("Bangumi-dev/Show/Season 1")

    def throttle_show(ids):
        if season in ids:
            drive.fail_listing_times[show] = [Exception(THROTTLED), 1]

    drive.after_trash = throttle_show

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert not drive.exists("Bangumi-dev/Show")
    assert drive.exists("Bangumi-dev")


async def test_a_throttled_cleanup_never_trashes_a_sibling_season():
    drive = Drive({"Bangumi-dev": {"Show": {EPISODE: None, "Season 2": {"s2.mkv": None}}}})
    fail_twice(drive, "Bangumi-dev/Show", Exception(THROTTLED))

    await delete_with_files(drive, "Bangumi-dev/Show")

    assert not drive.exists(f"Bangumi-dev/Show/{EPISODE}")
    assert drive.exists("Bangumi-dev/Show/Season 2/s2.mkv")


async def test_a_revoked_session_after_the_task_delete_logs_in_again_and_finishes():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None, "notes.txt": None}}}})
    fail_twice(drive, "Bangumi-dev/Show/Season 1", Exception("invalid refresh token"))
    downloader = pikpak_on(drive, "Bangumi-dev/Show/Season 1")
    downloader._session.recover_revoked_session = AsyncMock()

    assert await downloader.torrents_delete([HASH], owned("Bangumi-dev/Show/Season 1"), True)

    downloader._session.recover_revoked_session.assert_awaited_once()
    assert downloader._tasks.delete.await_count == 1
    assert not drive.exists(f"Bangumi-dev/Show/Season 1/{EPISODE}")
    assert drive.exists("Bangumi-dev/Show/Season 1/notes.txt")


async def test_a_throttled_read_before_any_task_is_deleted_retries_the_whole_delete():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})
    downloader = pikpak_on(drive, "Bangumi-dev/Show/Season 1")
    downloader._fs.live_parent_id = AsyncMock(
        side_effect=[Exception(THROTTLED), drive.id_of("Bangumi-dev/Show/Season 1")]
    )

    assert await downloader.torrents_delete([HASH], owned("Bangumi-dev/Show/Season 1"), True)

    assert downloader._fs.live_parent_id.await_count == 2
    assert downloader._tasks.delete.await_count == 1
    assert not drive.exists("Bangumi-dev/Show")


async def test_any_other_listing_error_keeps_the_folder():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None}}}})
    drive.fail_listing[drive.id_of("Bangumi-dev/Show/Season 1")] = Exception("server says no")

    assert await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert drive.exists("Bangumi-dev/Show/Season 1")


# ---- downloads in progress ----


async def test_a_folder_holding_only_a_download_in_progress_is_kept():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {"ep02.mkv": Downloading()}}}})

    await CloudFs(drive).remove_empty_folders("/Bangumi-dev/Show/Season 1", BASE)

    assert drive.exists("Bangumi-dev/Show/Season 1/ep02.mkv")


async def test_a_parent_holding_a_batch_still_downloading_is_kept():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {}, "Batch": Downloading({})}}})

    await CloudFs(drive).remove_empty_folders("/Bangumi-dev/Show/Season 1", BASE)

    assert not drive.exists("Bangumi-dev/Show/Season 1")
    assert drive.exists("Bangumi-dev/Show/Batch")


async def test_emptiness_reads_every_page_of_entries_in_any_phase():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {
        "a.mkv": Downloading(), "b.mkv": Downloading(), "c.mkv": Downloading(),
    }}}})

    await CloudFs(drive).remove_empty_folders("/Bangumi-dev/Show/Season 1", BASE)

    assert drive.trashed == []


async def test_delete_keeps_a_season_where_the_next_episode_still_downloads():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {
        EPISODE: None, "[Sub] Show - 02.mkv": Downloading(),
    }}}})

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1")

    assert not drive.exists(f"Bangumi-dev/Show/Season 1/{EPISODE}")
    assert drive.exists("Bangumi-dev/Show/Season 1/[Sub] Show - 02.mkv")


# ---- an expired task's folder ----


async def test_an_expired_task_trashes_its_owned_season_folder_with_its_files():
    """The user asked to delete this bangumi's files, and only its torrents
    can have files in a folder it owns."""
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {EPISODE: None, "extra.ass": None}}}})

    await delete_with_files(drive, "Bangumi-dev/Show/Season 1", has_task=False)

    assert not drive.exists("Bangumi-dev/Show")
    assert drive.exists("Bangumi-dev")


async def test_an_expired_task_saved_in_the_base_path_never_trashes_it():
    drive = Drive({"Bangumi-dev": {"OtherShow": {"Season 1": {"other.mkv": None}}}})

    await delete_with_files(drive, "Bangumi-dev", has_task=False)

    assert drive.exists("Bangumi-dev/OtherShow/Season 1/other.mkv")


@pytest.mark.parametrize("save_path", ["Other/Show/Season 1", "Bangumi-dev"])
async def test_an_expired_task_never_trashes_above_or_outside_the_base_path(
    monkeypatch, save_path
):
    monkeypatch.setattr(settings.downloader, "path", "/Bangumi-dev/Sub")
    drive = Drive({
        "Bangumi-dev": {"Sub": {"Show": {}}, "keep.mkv": None},
        "Other": {"Show": {"Season 1": {"other.mkv": None}}},
    })

    await delete_with_files(drive, save_path, has_task=False)

    assert drive.exists("Bangumi-dev/keep.mkv")
    assert drive.exists("Bangumi-dev/Sub/Show")
    assert drive.exists("Other/Show/Season 1/other.mkv")


# ---- the base path guard ----


@pytest.mark.parametrize("base", [" /Bangumi-dev", "/Bangumi-dev/ ", " Bangumi-dev "])
async def test_a_base_path_with_blank_parts_or_spaces_is_still_kept(base):
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {}}}})

    await CloudFs(drive).remove_empty_folders("/Bangumi-dev/Show/Season 1", base)

    assert not drive.exists("Bangumi-dev/Show")
    assert drive.exists("Bangumi-dev")


@pytest.mark.parametrize(
    "path, key",
    [(" /Bangumi-dev", "Bangumi-dev"), (" / ", ""), ("a/ /b", "a/b"), ("/a/ B /", "a/B")],
)
def test_folder_key_drops_parts_that_are_only_spaces(path, key):
    assert folder_key(path) == key
    assert folder_key(key) == key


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


async def test_move_keeps_the_season_where_the_next_episode_still_downloads():
    drive = Drive({"Bangumi-dev": {"Show": {"Season 1": {
        EPISODE: None, "[Sub] Show - 02.mkv": Downloading(),
    }}}})

    moved = await move(drive, "Bangumi-dev/Show/Season 1", "Bangumi-dev/New/Season 1")

    assert moved == [HASH]
    assert drive.exists("Bangumi-dev/Show/Season 1/[Sub] Show - 02.mkv")


async def test_move_keeps_a_source_folder_it_does_not_own():
    drive = Drive({"Bangumi-dev": {"Old": {"Season 1": {EPISODE: None}}}})
    downloader = pikpak_on(drive, "Bangumi-dev/Old/Season 1")

    moved = await downloader.move_torrent(
        [HASH], owned("Bangumi-dev/Old/Season 1", owns_folder=False), "Bangumi-dev/New/Season 1"
    )

    assert moved == [HASH]
    assert drive.exists("Bangumi-dev/Old/Season 1")


async def test_move_asks_who_owns_the_source_after_the_files_moved():
    """Another subscription may save into the folder while the move runs."""
    drive = Drive({"Bangumi-dev": {"Old": {"Season 1": {EPISODE: None}}}})
    downloader = pikpak_on(drive, "Bangumi-dev/Old/Season 1")
    moves = []
    move_files = drive.file_batch_move

    async def move_and_note(ids, to_parent_id):
        moves.append(ids)
        await move_files(ids, to_parent_id)

    drive.file_batch_move = move_and_note

    async def owns_until_the_move(_torrent):
        return not moves

    tracked = OwnedTorrents(
        torrents=[TrackedTorrent(hash=HASH, save_path="Bangumi-dev/Old/Season 1")],
        owns_folder=owns_until_the_move,
    )

    await downloader.move_torrent([HASH], tracked, "Bangumi-dev/New/Season 1")

    assert drive.exists("Bangumi-dev/Old/Season 1")


async def test_move_never_cleans_a_folder_it_moved_nothing_out_of():
    drive = Drive({"Bangumi-dev": {
        "ShowA": {"Season 1": {EPISODE: None}},
        "ShowB": {"Season 1": {}},
    }})
    downloader = pikpak_on(drive, "Bangumi-dev/ShowA/Season 1")
    tracked = owned(
        "Bangumi-dev/ShowA/Season 1", **{OTHER_HASH: ("Bangumi-dev/ShowB/Season 1", False)}
    )

    moved = await downloader.move_torrent(
        [HASH, OTHER_HASH], tracked, "Bangumi-dev/Dest/Season 1"
    )

    assert moved == [HASH]
    assert not drive.exists("Bangumi-dev/ShowA")
    assert drive.exists("Bangumi-dev/ShowB/Season 1")


async def test_move_asks_every_mover_of_one_folder_however_its_path_is_spelled():
    """Two saved spellings of one PikPak folder are one source folder: if
    either torrent does not own it, it stays."""
    other_episode = "[Sub] Show - 02.mkv"
    drive = Drive({"Bangumi-dev": {"Old": {"Season 1": {EPISODE: None, other_episode: None}}}})
    downloader = pikpak_on(drive, "Bangumi-dev/Old/Season 1")
    downloader.torrents_info = AsyncMock(return_value=[
        TorrentInfo(hash=h, name=name, state="completed", progress=1.0,
                    save_path="Bangumi-dev/Old/Season 1", size=1, files=[])
        for h, name in ((HASH, EPISODE), (OTHER_HASH, other_episode))
    ])
    tracked = owned(
        "Bangumi-dev/Old/Season 1", **{OTHER_HASH: ("Bangumi-dev/Old/Season 1/", False)}
    )

    moved = await downloader.move_torrent(
        [HASH, OTHER_HASH], tracked, "Bangumi-dev/New/Season 1"
    )

    assert moved == [HASH, OTHER_HASH]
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


@pytest.mark.parametrize("base", ["", "/", " / ", "   "])
async def test_no_base_path_trashes_nothing(base):
    drive = Drive({"Show": {"Season 1": {}}})

    await CloudFs(drive).remove_empty_folders("/Show/Season 1", base)

    assert drive.trashed == []
