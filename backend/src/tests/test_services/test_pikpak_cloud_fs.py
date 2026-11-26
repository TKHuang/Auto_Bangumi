"""CloudFs reads folders the way pikpakapi names them, and reads every page.

``FakeDrive`` answers ``path_to_id`` and ``file_list`` as pikpakapi and PikPak
do: each part of a path is stripped, a missing folder resolves to its nearest
existing parent, and a listing comes in pages.
"""

import pytest
from pikpakapi import PikPakApi

from module.services.downloader.pikpak.cloud_fs import CloudFs

PAGE = 2


class FakeDrive:
    PIKPAK_API_HOST = "api-drive.mypikpak.com"

    def __init__(self, tree: dict):
        self.items: dict[str, dict] = {}
        self.trashed: list[list[str]] = []
        self.created: list[str] = []
        self.listed: list[str | None] = []
        self._path_id_cache: dict = {}
        self._add(None, tree)

    def _add(self, parent, tree):
        for name, sub in tree.items():
            item_id = f"id{len(self.items)}"
            kind = "drive#folder" if isinstance(sub, dict) else "drive#file"
            self.items[item_id] = {"id": item_id, "name": name, "kind": kind, "parent": parent}
            if isinstance(sub, dict):
                self._add(item_id, sub)

    def id_of(self, *names):
        parent = None
        for name in names:
            parent = next(
                i for i, f in self.items.items() if f["parent"] == parent and f["name"] == name
            )
        return parent

    async def file_list(self, size=100, parent_id=None, next_page_token=None, **_):
        return self._list(parent_id, next_page_token)

    async def _request_get(self, url, params=None):
        assert url == f"https://{self.PIKPAK_API_HOST}/drive/v1/files"
        return self._list(params.get("parent_id"), params.get("page_token"))

    def _list(self, parent_id, next_page_token):
        self.listed.append(parent_id)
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
        if any(
            f["parent"] == parent_id and f["name"] == name for f in self.items.values()
        ):
            raise Exception("File name cannot be repeated")
        item_id = f"id{len(self.items)}"
        self.items[item_id] = {
            "id": item_id, "name": name, "kind": "drive#folder", "parent": parent_id,
        }
        self.created.append(name)
        return {"file": {"id": item_id, "name": name}}

    async def delete_to_trash(self, ids):
        self.trashed.append(ids)
        for item_id in ids:
            self._drop(item_id)

    def _drop(self, item_id):
        for child in [i for i, f in self.items.items() if f["parent"] == item_id]:
            self._drop(child)
        self.items.pop(item_id, None)


def season(*names):
    return {n: None for n in names}


@pytest.mark.asyncio
async def test_lists_every_page_of_a_folder_named_with_a_leading_space():
    drive = FakeDrive({"downloads": {"Frieren": {"Season 1": {
        **season("e1.mkv", "e2.mkv", "e3.mkv"),
        "SP": season("sp1.mkv", "sp2.mkv", "sp3.mkv"),
    }}}})

    files = await CloudFs(drive).list_files_in_folder("/downloads/ Frieren/Season 1")

    assert sorted(f.path for f in files) == [
        "SP/sp1.mkv", "SP/sp2.mkv", "SP/sp3.mkv", "e1.mkv", "e2.mkv", "e3.mkv",
    ]


@pytest.mark.asyncio
async def test_lists_a_subfolder_whose_name_ends_with_a_space():
    drive = FakeDrive({"downloads": {"Show": {"Season 1": {
        "[Group] Batch ": season("b1.mkv"),
    }}}})

    files = await CloudFs(drive).list_files_in_folder("/downloads/Show/Season 1")

    assert [f.path for f in files] == ["[Group] Batch /b1.mkv"]


@pytest.mark.asyncio
async def test_lists_every_page_of_direct_files():
    drive = FakeDrive({"downloads": {"Show": {"Season 1": season(
        "e1.mkv", "e2.mkv", "e3.mkv", "e4.mkv", "e5.mkv",
    )}}})

    files = await CloudFs(drive).list_direct_files_in_folder("/downloads/Show/Season 1")

    assert len(files) == 5


@pytest.mark.asyncio
async def test_collects_every_file_id_across_pages():
    drive = FakeDrive({"downloads": {"Show": {"Season 1": {
        **season("e1.mkv", "e2.mkv", "e3.mkv"),
        "SP": season("sp1.mkv", "sp2.mkv", "sp3.mkv"),
    }}}})

    ids = await CloudFs(drive).list_all_file_ids_in_folder("/downloads/ Show/Season 1")

    assert len(ids) == 6


@pytest.mark.asyncio
async def test_a_missing_folder_never_reads_as_its_parent():
    drive = FakeDrive({"downloads": {"Show": {
        "Season 1": season("e1.mkv"),
        "poster.jpg": None,
    }}})
    fs = CloudFs(drive)
    missing = "/downloads/Show/Season 2"

    assert await fs.list_files_in_folder(missing) == []
    assert await fs.list_direct_files_in_folder(missing) == []
    assert await fs.list_all_file_ids_in_folder(missing) == []
    assert await fs.find_file_or_folder_id_by_name(missing, "Season 1") == (None, "")
    assert await fs.find_file_or_folder_id_by_name(missing, "poster.jpg") == (None, "")


@pytest.mark.asyncio
async def test_deleting_a_missing_empty_folder_keeps_its_empty_parent():
    drive = FakeDrive({"downloads": {"Show": {}}})

    await CloudFs(drive).remove_empty_folders("/downloads/Show/Season 1", "/downloads")
    assert drive.trashed == []


@pytest.mark.asyncio
async def test_resolves_a_file_on_a_later_page_of_a_folder_named_with_a_leading_space():
    drive = FakeDrive({"downloads": {"Frieren": {"Season 1": season(
        "e1.mkv", "e2.mkv", "e3.mkv", "e4.mkv", "e5.mkv",
    )}}})

    file_id = await CloudFs(drive).resolve_file_id("/downloads/ Frieren/Season 1/e5.mkv")

    assert file_id == drive.id_of("downloads", "Frieren", "Season 1", "e5.mkv")


@pytest.mark.asyncio
async def test_resolves_the_file_named_exactly_not_its_stripped_twin():
    drive = FakeDrive({"downloads": {"Show": {"Season 1": season("e1.mkv", " e1.mkv")}}})

    file_id = await CloudFs(drive).resolve_file_id("/downloads/Show/Season 1/ e1.mkv")

    assert file_id == drive.id_of("downloads", "Show", "Season 1", " e1.mkv")


def crowded(**last):
    """A folder whose wanted entries come after a full page of others."""
    return {"A": {}, "B": {}, **last}


@pytest.mark.asyncio
async def test_finds_a_folder_under_a_parent_on_a_later_page():
    drive = FakeDrive({"downloads": crowded(Show={"Season 1": season("e1.mkv")})})
    fs = CloudFs(drive)

    assert await fs.folder_id("/downloads/Show/Season 1") == drive.id_of(
        "downloads", "Show", "Season 1"
    )
    assert [f.path for f in await fs.list_files_in_folder("/downloads/Show/Season 1")] == [
        "e1.mkv"
    ]


@pytest.mark.asyncio
async def test_creates_nothing_for_a_folder_under_a_parent_on_a_later_page():
    drive = FakeDrive({"downloads": crowded(Show={"Season 1": {}})})

    folder_id = await CloudFs(drive).get_or_create_folder("/downloads/Show/Season 1")

    assert folder_id == drive.id_of("downloads", "Show", "Season 1")
    assert drive.created == []


@pytest.mark.asyncio
async def test_creates_only_the_missing_folders():
    drive = FakeDrive({"downloads": crowded(Show={})})

    folder_id = await CloudFs(drive).get_or_create_folder("/downloads/ Show/Season 2")

    assert drive.created == ["Season 2"]
    assert folder_id == drive.id_of("downloads", "Show", "Season 2")


@pytest.mark.asyncio
async def test_resolves_a_file_in_a_subfolder_whose_name_ends_with_a_space():
    drive = FakeDrive({"downloads": {"Show": {"Season 1": {
        "Batch": {"[Group] SP ": season("sp01.mkv"), "ep01.mkv": None},
    }}}})
    fs = CloudFs(drive)

    file_id = await fs.resolve_file_id("/downloads/Show/Season 1/Batch/[Group] SP /sp01.mkv")

    assert file_id == drive.id_of("downloads", "Show", "Season 1", "Batch", "[Group] SP ", "sp01.mkv")


@pytest.mark.asyncio
async def test_a_failed_listing_is_not_an_empty_folder():
    drive = FakeDrive({"downloads": {"Show": {"Season 1": {
        "e1.mkv": None, "SP": season("sp1.mkv"),
    }}}})
    sp = drive.id_of("downloads", "Show", "Season 1", "SP")
    real = drive.file_list

    async def file_list(size=100, parent_id=None, next_page_token=None, **kw):
        if parent_id == sp:
            raise Exception("Aborted - Your operation is too frequent")
        return await real(size, parent_id, next_page_token, **kw)

    drive.file_list = file_list

    assert await CloudFs(drive).list_all_file_ids_in_folder("/downloads/Show/Season 1") is None


@pytest.mark.asyncio
async def test_a_folder_named_with_a_trailing_space_is_not_its_stripped_sibling():
    drive = FakeDrive({"downloads": {"Show": {"Season 1": {
        "Batch": season("ep01.mkv"),
        "Batch ": season("sp01.mkv"),
    }}}})
    fs = CloudFs(drive)
    spaced = drive.id_of("downloads", "Show", "Season 1", "Batch ")

    assert await fs.folder_id("/downloads/Show/Season 1/Batch ") == spaced
    assert await fs.resolve_file_id("/downloads/Show/Season 1/Batch /sp01.mkv") == (
        drive.id_of("downloads", "Show", "Season 1", "Batch ", "sp01.mkv")
    )


@pytest.mark.asyncio
async def test_a_folder_is_never_resolved_as_a_file():
    drive = FakeDrive({"downloads": {"Show": {"Season 1": {"ep01.mkv": season("x.mkv")}}}})

    assert await CloudFs(drive).resolve_file_id("/downloads/Show/Season 1/ep01.mkv") is None


@pytest.mark.asyncio
async def test_creating_folders_lists_no_folder_it_just_made_and_remembers_them():
    drive = FakeDrive({"downloads": {"Other": {}}})
    fs = CloudFs(drive)

    first = await fs.get_or_create_folder("/downloads/NewShow/Season 1")
    new_show = drive.id_of("downloads", "NewShow")
    listed_by_first = list(drive.listed)
    drive.listed.clear()
    again = await fs.get_or_create_folder("/downloads/NewShow/Season 1")

    assert new_show not in listed_by_first
    assert again == first == drive.id_of("downloads", "NewShow", "Season 1")
    assert drive.listed == []
    assert drive.created == ["NewShow", "Season 1"]


@pytest.mark.asyncio
async def test_a_folder_found_past_a_later_page_is_remembered():
    drive = FakeDrive({"downloads": crowded(Show={"Season 1": season("e1.mkv")})})
    fs = CloudFs(drive)

    await fs.folder_id("/downloads/Show/Season 1")
    drive.listed.clear()

    assert await fs.folder_id("/downloads/Show/Season 1") == drive.id_of(
        "downloads", "Show", "Season 1"
    )
    assert drive.listed == []


@pytest.mark.asyncio
async def test_a_trashed_empty_folder_is_not_found_again():
    drive = FakeDrive({"downloads": {"Show": {"Batch": {}}}})
    fs = CloudFs(drive)
    assert await fs.folder_id("/downloads/Show/Batch")

    await fs.remove_empty_folders("/downloads/Show/Batch", "/downloads/Show")

    assert await fs.folder_id("/downloads/Show/Batch") is None
