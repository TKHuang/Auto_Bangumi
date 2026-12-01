"""PikPak removes one replaced file by its own id, and stages a release in
its own folder, for version swaps.

``Drive`` answers like PikPak (pikpakapi 0.1.11, probed 2026-11-30): a
trashed file leaves its folder's listing and answers 400
``file_in_recycle_bin`` by id; a deleted one answers 404; ``delete_to_trash``
and ``delete_forever`` answer 200 however often they are called.
``linger`` keeps a file it trashes in that many more listings of its folder,
as PikPak did in production on 2026-12-01, right after the trash.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pikpakapi import PikPakApi

from module.conf import settings
from module.domain.value_objects import TrackedTorrent
from module.services.downloader.interface import (
    FileIdentity,
    RenameOutcome,
    RetireOutcome,
    StagingState,
)
from module.services.downloader.pikpak import PikPakDownloader
from module.services.downloader.pikpak import cloud_fs as cloud_fs_module
from module.services.downloader.pikpak import session as session_module
from module.services.downloader.pikpak.cloud_fs import CloudFs
from module.services.downloader.pikpak.single_files import SingleFiles

BASE = "/Bangumi"
SEASON = f"{BASE}/Show/Season 1"
STAGING = f"{BASE}/.ab-staging/7"
OFFICIAL = "Show S01E06.mp4"
HASH = "a" * 40
URL = f"magnet:?xt=urn:btih:{HASH}"
TORRENT = TrackedTorrent(hash=HASH, save_path=SEASON)


class Response:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class Drive:
    PIKPAK_API_HOST = "api-drive.mypikpak.com"

    def __init__(self, tree: dict):
        self.items: dict[str, dict] = {}
        self._path_id_cache: dict = {}
        self.trash_calls: list[list[str]] = []
        self.forever_calls: list[list[str]] = []
        self.downloads: list[tuple[str, str]] = []
        self.moves: list[tuple[list[str], str]] = []
        self.linger = 0
        self._lingering: dict[str, int] = {}
        self.httpx_client = MagicMock(request=AsyncMock(side_effect=self._http))
        self._add(None, tree)

    def _add(self, parent, tree):
        for name, sub in tree.items():
            item_id = f"id{len(self.items)}"
            kind = "drive#folder" if isinstance(sub, dict) else "drive#file"
            self.items[item_id] = {
                "id": item_id, "name": name, "kind": kind, "parent": parent,
                "size": str(sub) if isinstance(sub, int) else "0", "state": "live",
            }
            if isinstance(sub, dict):
                self._add(item_id, sub)

    def id_of(self, path):
        parent = None
        for name in [p for p in path.split("/") if p]:
            parent = next(
                (i for i, f in self.items.items()
                 if f["parent"] == parent and f["name"] == name and f["state"] == "live"),
                None,
            )
            if parent is None:
                return None
        return parent

    def names_in(self, path):
        folder = self.id_of(path)
        return sorted(
            f["name"] for f in self.items.values() if f["parent"] == folder and f["state"] == "live"
        )

    def get_headers(self):
        return {}

    async def _http(self, method, url, headers=None, **_):
        item = self.items.get(url.rsplit("/", 1)[-1])
        if item is None or item["state"] == "gone":
            return Response(404, {"error": "file_not_found", "error_code": 5})
        if item["state"] == "trashed":
            return Response(400, {"error": "file_in_recycle_bin", "error_code": 9})
        return Response(200, {
            "id": item["id"], "kind": item["kind"], "name": item["name"],
            "parent_id": item["parent"], "trashed": False,
        })

    async def file_list(self, size=100, parent_id=None, next_page_token=None, additional_filters=None):
        return await PikPakApi.file_list(self, size, parent_id, next_page_token, additional_filters)

    async def _request_get(self, url, params=None):
        assert url == f"https://{self.PIKPAK_API_HOST}/drive/v1/files"
        parent = (params or {}).get("parent_id")
        listed = [
            f for f in self.items.values()
            if f["parent"] == parent and (f["state"] == "live" or self._lingering.get(f["id"], 0) > 0)
        ]
        for f in listed:
            if f["id"] in self._lingering:
                self._lingering[f["id"]] -= 1
        return {
            "files": [{k: v for k, v in f.items() if k not in ("parent", "state")} for f in listed],
            "next_page_token": "",
        }

    async def path_to_id(self, path, create=False):
        return await PikPakApi.path_to_id(self, path, create)

    async def create_folder(self, name="新建文件夹", parent_id=None):
        item_id = f"id{len(self.items)}"
        self.items[item_id] = {
            "id": item_id, "name": name, "kind": "drive#folder", "parent": parent_id,
            "size": "0", "state": "live",
        }
        return {"file": {"id": item_id, "name": name}}

    async def delete_to_trash(self, ids):
        self.trash_calls.append(list(ids))
        for item_id in ids:
            if self.items.get(item_id, {}).get("state") == "live":
                self.items[item_id]["state"] = "trashed"
                if self.linger:
                    self._lingering[item_id] = self.linger
        return {"task_id": "t"}

    async def delete_forever(self, ids):
        self.forever_calls.append(list(ids))
        for item_id in ids:
            if item_id in self.items:
                self.items[item_id]["state"] = "gone"
        return {"task_id": "t"}

    async def offline_download(self, file_url, parent_id=None, name=None):
        self.downloads.append((file_url, parent_id))
        return {"task": {"id": f"task{len(self.downloads)}", "file_id": "", "phase": "PHASE_TYPE_RUNNING"}}

    async def file_batch_move(self, ids, to_parent_id=None):
        self.moves.append((list(ids), to_parent_id))
        for item_id in ids:
            self.items[item_id]["parent"] = to_parent_id

    async def file_rename(self, id, new_file_name):
        self.items[id]["name"] = new_file_name


class Tasks:
    def __init__(self, tasks=None):
        self.tasks = list(tasks or [])
        self.deleted: list[tuple[list[str], bool]] = []
        self.invalidate = MagicMock()

    async def get_all(self, fresh=False):
        return list(self.tasks)

    async def delete(self, task_ids, delete_files=False):
        self.deleted.append((list(task_ids), delete_files))
        self.tasks = [t for t in self.tasks if t["id"] not in task_ids]


@pytest.fixture(autouse=True)
def base_path(monkeypatch):
    monkeypatch.setattr(settings.downloader, "path", BASE)
    monkeypatch.setattr(cloud_fs_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(session_module.asyncio, "sleep", AsyncMock())


def pikpak_on(drive: Drive, tasks: Tasks | None = None) -> PikPakDownloader:
    downloader = object.__new__(PikPakDownloader)
    session = MagicMock(ensure_valid_token=AsyncMock(), client=drive)
    downloader._session = session
    downloader._client = drive
    downloader._fs = CloudFs(drive)
    downloader._tasks = tasks or Tasks()
    downloader._single = SingleFiles(session, downloader._fs, downloader._tasks)
    downloader.torrents_delete = AsyncMock(side_effect=AssertionError("torrents_delete"))
    downloader._delete_existing_tasks_for_redownload = AsyncMock(
        side_effect=AssertionError("_delete_existing_tasks_for_redownload")
    )
    return downloader


def season_drive(**files) -> Drive:
    return Drive({"Bangumi": {"Show": {"Season 1": files or {OFFICIAL: 1000, "Show S01E07.mp4": 900}}}})


def target(name=OFFICIAL, file_id=None, size=None, folder=SEASON) -> FileIdentity:
    return FileIdentity(folder=folder, name=name, file_id=file_id, size=size)


async def test_trash_moves_only_the_named_file_to_the_recycle_bin():
    drive = season_drive()
    file_id = drive.id_of(f"{SEASON}/{OFFICIAL}")

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(file_id=file_id, size=1000), "trash")

    assert outcome == (RetireOutcome.RETIRED, file_id)
    assert drive.trash_calls == [[file_id]]
    assert drive.names_in(SEASON) == ["Show S01E07.mp4"]
    assert drive.items[file_id]["state"] == "trashed"
    assert drive.forever_calls == []


async def test_a_name_that_is_a_folder_is_refused():
    drive = season_drive(**{OFFICIAL: {"inner.mp4": 5}})

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(), "trash")

    assert outcome == (RetireOutcome.REFUSED, None)
    assert drive.trash_calls == []


async def test_two_entries_with_the_name_are_refused():
    drive = season_drive()
    season_id = drive.id_of(SEASON)
    drive.items["dup"] = {
        "id": "dup", "name": OFFICIAL, "kind": "drive#file", "parent": season_id,
        "size": "1000", "state": "live",
    }

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(), "trash")

    assert outcome == (RetireOutcome.REFUSED, None)
    assert drive.trash_calls == []


async def test_a_size_that_differs_is_refused():
    drive = season_drive()

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(size=999), "trash")

    assert outcome == (RetireOutcome.REFUSED, None)
    assert drive.trash_calls == []


async def test_a_file_id_that_differs_is_refused():
    drive = season_drive()

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(file_id="other"), "delete")

    assert outcome == (RetireOutcome.REFUSED, None)
    assert drive.trash_calls == [] and drive.forever_calls == []


@pytest.mark.parametrize("folder", ["/Bangumi", "/", "", "/Elsewhere/Show/Season 1", "/Bangumi-other/x"])
async def test_a_folder_not_strictly_below_the_base_path_is_refused(folder):
    drive = Drive({
        "Bangumi": {OFFICIAL: 1000},
        "Elsewhere": {"Show": {"Season 1": {OFFICIAL: 1000}}},
        "Bangumi-other": {"x": {OFFICIAL: 1000}},
        OFFICIAL: 1000,
    })

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(folder=folder), "trash")

    assert outcome == (RetireOutcome.REFUSED, None)
    assert drive.trash_calls == []


async def test_a_missing_file_is_already_gone_and_nothing_is_removed():
    drive = season_drive(**{"Show S01E07.mp4": 900})

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(), "trash")

    assert outcome == (RetireOutcome.ALREADY_GONE, None)
    assert drive.trash_calls == [] and drive.names_in(SEASON) == ["Show S01E07.mp4"]


async def test_a_missing_folder_is_already_gone():
    drive = Drive({"Bangumi": {}})

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(), "trash")

    assert outcome == (RetireOutcome.ALREADY_GONE, None)


async def test_trash_twice_is_already_gone_the_second_time():
    drive = season_drive()
    downloader = pikpak_on(drive)

    first = await downloader.retire_file(TORRENT, target(), "trash")
    second = await downloader.retire_file(TORRENT, target(file_id=first[1]), "trash")

    assert first[0] == RetireOutcome.RETIRED
    assert second == (RetireOutcome.ALREADY_GONE, None)
    assert drive.trash_calls == [[first[1]]]


async def test_delete_trashes_then_deletes_the_same_id_for_good():
    drive = season_drive()
    file_id = drive.id_of(f"{SEASON}/{OFFICIAL}")

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(file_id=file_id), "delete")

    assert outcome == (RetireOutcome.RETIRED, file_id)
    assert drive.trash_calls == [[file_id]] and drive.forever_calls == [[file_id]]
    assert drive.items[file_id]["state"] == "gone"


async def test_a_delete_stopped_after_the_trash_finishes_on_the_recorded_id():
    drive = season_drive()
    file_id = drive.id_of(f"{SEASON}/{OFFICIAL}")
    drive.items[file_id]["state"] = "trashed"

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(file_id=file_id), "delete")

    assert outcome == (RetireOutcome.RETIRED, file_id)
    assert drive.trash_calls == [] and drive.forever_calls == [[file_id]]
    assert drive.items[file_id]["state"] == "gone"


async def test_a_delete_already_finished_is_already_gone():
    drive = season_drive()
    file_id = drive.id_of(f"{SEASON}/{OFFICIAL}")
    drive.items[file_id]["state"] = "gone"

    outcome = await pikpak_on(drive).retire_file(TORRENT, target(file_id=file_id), "delete")

    assert outcome == (RetireOutcome.ALREADY_GONE, None)
    assert drive.forever_calls == []


async def test_a_delete_that_pikpak_did_not_carry_out_raises_for_a_retry(monkeypatch):
    drive = season_drive()
    monkeypatch.setattr(drive, "delete_forever", AsyncMock(return_value={"task_id": "t"}))

    with pytest.raises(RuntimeError, match="still has file"):
        await pikpak_on(drive)._single.retire_file(target(), "delete")


async def test_retire_never_removes_the_season_folder_even_when_it_empties():
    drive = season_drive(**{OFFICIAL: 1000})

    await pikpak_on(drive).retire_file(TORRENT, target(), "trash")

    assert drive.id_of(SEASON) is not None
    assert all(drive.items[i]["kind"] == "drive#file" for ids in drive.trash_calls for i in ids)


async def test_retire_right_after_a_listing_never_trashes_a_folder_moved_out_of_the_base_path():
    drive = season_drive()
    downloader = pikpak_on(drive)
    [official, _] = await downloader.list_folder(SEASON)
    drive._add(None, {"Elsewhere": {}})
    drive.items[drive.id_of(SEASON)]["parent"] = drive.id_of("/Elsewhere")

    outcome = await downloader.retire_file(TORRENT, official, "trash")

    assert outcome[0] != RetireOutcome.RETIRED
    assert drive.trash_calls == []
    assert drive.items[official.file_id]["state"] == "live"


async def test_retire_reads_the_path_again_after_the_folder_was_recreated():
    drive = season_drive()
    downloader = pikpak_on(drive)
    await downloader.list_folder(SEASON)
    old_season = drive.id_of(SEASON)
    drive.items[old_season]["state"] = "trashed"
    drive._add(drive.id_of(f"{BASE}/Show"), {"Season 1": {OFFICIAL: 1000}})
    new_file = drive.id_of(f"{SEASON}/{OFFICIAL}")

    outcome = await downloader.retire_file(TORRENT, target(size=1000), "trash")

    assert new_file is not None and drive.id_of(SEASON) != old_season
    assert outcome == (RetireOutcome.RETIRED, new_file)


async def test_stage_creates_a_new_task_in_its_own_folder_and_deletes_no_task():
    drive = season_drive()
    tasks = Tasks([{"id": "old", "phase": "PHASE_TYPE_ERROR", "file_url": URL}])
    downloader = pikpak_on(drive, tasks)

    staged = await downloader.stage_torrent(URL, STAGING)

    assert staged.task_id == "task1"
    assert drive.downloads == [(URL, drive.id_of(STAGING))]
    assert tasks.deleted == []
    downloader._delete_existing_tasks_for_redownload.assert_not_awaited()


def staging_drive(name="[Group] Show - 06 [1080p].mp4", size=1200):
    drive = Drive({"Bangumi": {".ab-staging": {"7": {name: size}}, "Show": {"Season 1": {OFFICIAL: 1000}}}})
    return drive, drive.id_of(f"{STAGING}/{name}")


@pytest.mark.parametrize(
    "phase, state",
    [("PHASE_TYPE_RUNNING", StagingState.DOWNLOADING), ("PHASE_TYPE_ERROR", StagingState.FAILED)],
)
async def test_inspect_reports_a_running_or_failed_task(phase, state):
    drive, file_id = staging_drive()
    tasks = Tasks([{"id": "task1", "phase": phase, "file_url": URL, "file_id": file_id}])

    status = await pikpak_on(drive, tasks).inspect_staged(STAGING, HASH, "task1")

    assert status.state == state and status.file is None


async def test_inspect_reports_the_complete_staged_file():
    drive, file_id = staging_drive()
    tasks = Tasks([{"id": "task1", "phase": "PHASE_TYPE_COMPLETE", "file_url": URL, "file_id": file_id}])

    status = await pikpak_on(drive, tasks).inspect_staged(STAGING, HASH, "task1")

    assert status.state == StagingState.READY
    assert status.file == FileIdentity(STAGING, "[Group] Show - 06 [1080p].mp4", file_id, 1200)


async def test_inspect_without_a_task_id_finds_only_the_task_whose_file_is_in_the_staging_folder():
    drive, file_id = staging_drive()
    elsewhere = drive.id_of(f"{SEASON}/{OFFICIAL}")
    tasks = Tasks([
        {"id": "season", "phase": "PHASE_TYPE_COMPLETE", "file_url": URL, "file_id": elsewhere},
        {"id": "staged", "phase": "PHASE_TYPE_COMPLETE", "file_url": URL, "file_id": file_id},
    ])

    status = await pikpak_on(drive, tasks).inspect_staged(STAGING, HASH)

    assert status.task_id == "staged" and status.state == StagingState.READY


async def test_inspect_without_a_staged_task_is_missing():
    drive, _ = staging_drive()
    tasks = Tasks([{"id": "season", "phase": "PHASE_TYPE_COMPLETE", "file_url": URL,
                    "file_id": drive.id_of(f"{SEASON}/{OFFICIAL}")}])

    status = await pikpak_on(drive, tasks).inspect_staged(STAGING, HASH)

    assert status.state == StagingState.MISSING


async def test_inspect_refuses_a_release_that_is_a_folder():
    drive = Drive({"Bangumi": {".ab-staging": {"7": {"[Group] Batch": {"01.mp4": 3}}}}})
    folder_id = drive.id_of(f"{STAGING}/[Group] Batch")
    tasks = Tasks([{"id": "task1", "phase": "PHASE_TYPE_COMPLETE", "file_url": URL, "file_id": folder_id}])

    status = await pikpak_on(drive, tasks).inspect_staged(STAGING, HASH, "task1")

    assert status.state == StagingState.FAILED and "single-file" in status.detail


async def test_place_moves_and_renames_the_staged_file():
    drive, file_id = staging_drive()
    season = drive.id_of(SEASON)
    drive.items[drive.id_of(f"{SEASON}/{OFFICIAL}")]["state"] = "trashed"
    source = FileIdentity(STAGING, "[Group] Show - 06 [1080p].mp4", file_id, 1200)

    outcome = await pikpak_on(drive).place_file(source, SEASON, OFFICIAL)

    assert outcome == RenameOutcome.OK
    assert drive.items[file_id]["parent"] == season and drive.items[file_id]["name"] == OFFICIAL


async def test_place_again_is_ok_without_moving():
    drive, file_id = staging_drive()
    drive.items[drive.id_of(f"{SEASON}/{OFFICIAL}")]["state"] = "trashed"
    source = FileIdentity(STAGING, "[Group] Show - 06 [1080p].mp4", file_id, 1200)
    downloader = pikpak_on(drive)
    await downloader.place_file(source, SEASON, OFFICIAL)
    drive.moves.clear()

    assert await downloader.place_file(source, SEASON, OFFICIAL) == RenameOutcome.OK
    assert drive.moves == []


async def test_place_onto_a_taken_name_is_a_conflict_and_moves_nothing():
    drive, file_id = staging_drive()
    source = FileIdentity(STAGING, "[Group] Show - 06 [1080p].mp4", file_id, 1200)

    assert await pikpak_on(drive).place_file(source, SEASON, OFFICIAL) == RenameOutcome.CONFLICT
    assert drive.moves == [] and drive.items[file_id]["parent"] == drive.id_of(STAGING)


async def test_a_just_trashed_file_still_listed_is_read_again_on_each_listing():
    """Production 2026-12-01: the trashed file stayed in the Season folder's listing for a moment."""
    drive, file_id = staging_drive()
    drive.linger = 2
    old = drive.id_of(f"{SEASON}/{OFFICIAL}")
    downloader = pikpak_on(drive)
    source = FileIdentity(STAGING, "[Group] Show - 06 [1080p].mp4", file_id, 1200)

    assert await downloader.retire_file(TORRENT, target(file_id=old), "trash") == (RetireOutcome.RETIRED, old)
    assert [f.file_id for f in await downloader.list_folder(SEASON)] == [old]
    assert await downloader.place_file(source, SEASON, OFFICIAL) == RenameOutcome.CONFLICT
    assert await downloader.list_folder(SEASON) == []
    assert await downloader.place_file(source, SEASON, OFFICIAL) == RenameOutcome.OK
    assert drive.items[file_id]["parent"] == drive.id_of(SEASON) and drive.items[file_id]["name"] == OFFICIAL


async def test_cleanup_trashes_only_the_staged_file_deletes_the_task_without_files_and_empty_folders():
    drive, file_id = staging_drive()
    tasks = Tasks([{"id": "task1", "phase": "PHASE_TYPE_COMPLETE", "file_url": URL, "file_id": file_id}])

    await pikpak_on(drive, tasks).cleanup_staging(STAGING, "task1", None)

    assert tasks.deleted == [(["task1"], False)]
    assert drive.items[file_id]["state"] == "trashed"
    assert drive.id_of(f"{BASE}/.ab-staging") is None
    assert drive.id_of(BASE) is not None and drive.names_in(SEASON) == [OFFICIAL]


async def test_cleanup_after_placement_keeps_the_placed_file():
    drive, file_id = staging_drive()
    drive.items[drive.id_of(f"{SEASON}/{OFFICIAL}")]["state"] = "trashed"
    downloader = pikpak_on(drive)
    await downloader.place_file(FileIdentity(STAGING, "x", file_id, None), SEASON, OFFICIAL)

    await downloader.cleanup_staging(STAGING, None, file_id)

    assert drive.items[file_id]["state"] == "live"
    assert drive.id_of(f"{BASE}/.ab-staging") is None


async def test_list_folder_reads_ids_and_sizes_of_files_only():
    drive = season_drive(**{OFFICIAL: 1000, "sub": {"x.ass": 1}})

    files = await pikpak_on(drive).list_folder(SEASON)

    assert files == [FileIdentity(SEASON, OFFICIAL, drive.id_of(f"{SEASON}/{OFFICIAL}"), 1000)]


async def test_list_folder_names_the_task_each_file_is_the_download_of():
    drive = season_drive()
    official = drive.id_of(f"{SEASON}/{OFFICIAL}")
    tasks = Tasks([{"id": "t1", "file_url": f"magnet:?xt=urn:btih:{'a' * 40}", "file_id": official}])
    downloader = pikpak_on(drive, tasks)

    files = {f.name: f.owner_hash for f in await downloader.list_folder(SEASON)}

    assert files == {OFFICIAL: "a" * 40, "Show S01E07.mp4": None}


async def test_list_folder_says_a_file_still_downloading_is_not_complete():
    drive = season_drive()
    official = drive.id_of(f"{SEASON}/{OFFICIAL}")
    drive.items[official]["phase"] = "PHASE_TYPE_RUNNING"

    files = {f.name: f.complete for f in await pikpak_on(drive).list_folder(SEASON)}

    assert files == {OFFICIAL: False, "Show S01E07.mp4": True}
