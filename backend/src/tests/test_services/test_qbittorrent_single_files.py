"""qBittorrent removes a replaced release only as one torrent with its files,
never for "trash", and cannot stage a second copy."""

from unittest.mock import MagicMock, patch

import pytest
from qbittorrentapi.exceptions import NotFound404Error

from module.conf import settings
from module.domain.value_objects import TrackedTorrent
from module.services.downloader.interface import (
    DownloaderRefused,
    DownloaderUnsupported,
    FileIdentity,
    Presence,
    RenameOutcome,
    RetireOutcome,
)
from module.services.downloader.qbittorrent import QBittorrentDownloader

BASE = "/downloads/Bangumi"
SEASON = f"{BASE}/Show/Season 1"
HASH = "c" * 40
NAME = "Show S01E06.mkv"
NEW_HASH = "f" * 40
NEW = FileIdentity(f"{BASE}/Instead", "v2.mkv", NEW_HASH, 10)
"""The release that takes the place of the one a test retires."""


@pytest.fixture(autouse=True)
def base_path(monkeypatch):
    monkeypatch.setattr(settings.downloader, "path", BASE)


def qb(torrents: dict[str, tuple[str, list[tuple[str, int]]]], *, sees: bool = True):
    """``torrents``: hash -> (save_path, [(file name, size)]), all of it on
    the disk. ``sees``: qBittorrent can list a folder, as from 5.0 on."""
    client = MagicMock()
    torrents[NEW_HASH] = (NEW.folder, [(NEW.name, 10)])

    def in_folder(folder, mode):
        if folder == BASE:
            return [f"{BASE}/Show"] if mode == "all" else []
        return [f"{folder}/{n}" for where, files in torrents.values() if where == folder for n, _ in files]

    def info(torrent_hashes=None, **_):
        wanted = torrent_hashes or list(torrents)
        return [{"hash": h, "save_path": torrents[h][0], "progress": 1.0, "category": "Bangumi"}
                for h in wanted if h in torrents]

    client.torrents_info = MagicMock(side_effect=info)

    def rename(torrent_hash, old_path, new_path):
        folder, files = torrents[torrent_hash]
        torrents[torrent_hash] = (folder, [(new_path if n == old_path else n, s) for n, s in files])

    def files_of(torrent_hash):
        if torrent_hash not in torrents:
            raise NotFound404Error(torrent_hash)
        return [{"name": n, "size": s} for n, s in torrents[torrent_hash][1]]

    client.app_get_directory_content = MagicMock(side_effect=in_folder if sees else lambda *_, **__: None)
    client.torrents_files = MagicMock(side_effect=files_of)
    client.torrents_delete = MagicMock(
        side_effect=lambda delete_files, torrent_hashes: [torrents.pop(h) for h in torrent_hashes]
    )
    client.torrents_rename_file = MagicMock(side_effect=rename)
    with patch("module.services.downloader.qbittorrent.Client", return_value=client):
        downloader = QBittorrentDownloader("http://qb", "u", "p", False)
    return downloader, client


TORRENT = TrackedTorrent(hash=HASH, save_path=SEASON)


async def test_trash_is_unsupported_and_removes_nothing():
    downloader, client = qb({HASH: (SEASON, [(NAME, 10)])})

    outcome = await downloader.retire_file(TORRENT, FileIdentity(SEASON, NAME, HASH, 10), "trash", NEW)

    assert outcome == (RetireOutcome.UNSUPPORTED, None)
    client.torrents_delete.assert_not_called()


async def test_delete_removes_a_matching_single_file_torrent_with_its_file():
    downloader, client = qb({HASH: (SEASON, [(NAME, 10)])})

    outcome = await downloader.retire_file(TORRENT, FileIdentity(SEASON, NAME, HASH, 10), "delete", NEW)

    assert outcome == (RetireOutcome.RETIRED, HASH)
    client.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=[HASH])


@pytest.mark.parametrize("sees, instead", [(True, "v3.mkv"), (False, NEW.name)])
async def test_a_file_stays_while_the_one_that_takes_its_place_is_not_seen(sees, instead):
    downloader, client = qb({HASH: (SEASON, [(NAME, 10)])}, sees=sees)

    with pytest.raises(DownloaderRefused):
        await downloader.retire_file(
            TORRENT, FileIdentity(SEASON, NAME, HASH, 10), "delete", FileIdentity(NEW.folder, instead, NEW_HASH))

    client.torrents_delete.assert_not_called()


@pytest.mark.parametrize("files", [[(NAME, 10), ("Show S01E07.mkv", 10)], [("Show S01E06.ass", 1)]])
async def test_a_torrent_that_is_not_one_video_is_unsupported(files):
    downloader, client = qb({HASH: (SEASON, files)})

    outcome = await downloader.retire_file(TORRENT, FileIdentity(SEASON, NAME), "delete", NEW)

    assert outcome == (RetireOutcome.UNSUPPORTED, None)
    client.torrents_delete.assert_not_called()


@pytest.mark.parametrize(
    "target",
    [
        FileIdentity(SEASON, "other.mkv"),
        FileIdentity(SEASON, NAME, size=11),
        FileIdentity(SEASON, NAME, file_id="d" * 40),
        FileIdentity(f"{BASE}/Other/Season 1", NAME),
        FileIdentity(BASE, NAME),
        FileIdentity("/elsewhere/Show/Season 1", NAME),
    ],
)
async def test_a_mismatch_is_refused(target):
    downloader, client = qb({HASH: (SEASON, [(NAME, 10)])})

    outcome = await downloader.retire_file(TORRENT, target, "delete", NEW)

    assert outcome == (RetireOutcome.REFUSED, None)
    client.torrents_delete.assert_not_called()


async def test_a_torrent_qbittorrent_no_longer_holds_is_already_gone():
    downloader, client = qb({})

    outcome = await downloader.retire_file(TORRENT, FileIdentity(SEASON, NAME), "delete", NEW)

    assert outcome == (RetireOutcome.ALREADY_GONE, None)


async def test_list_folder_and_place_rename_inside_the_torrent():
    downloader, client = qb({HASH: (SEASON, [("[G] Show - 06.mkv", 10)])})

    files = await downloader.list_folder(SEASON)
    outcome = await downloader.place_file(files[0], SEASON, NAME)

    assert files == [FileIdentity(SEASON, "[G] Show - 06.mkv", HASH, 10)]
    assert outcome == RenameOutcome.OK
    client.torrents_rename_file.assert_called_once_with(
        torrent_hash=HASH, old_path="[G] Show - 06.mkv", new_path=NAME
    )


async def test_place_onto_a_name_another_torrent_holds_is_a_conflict():
    other = "e" * 40
    downloader, client = qb({HASH: (SEASON, [("[G] Show - 06.mkv", 10)]), other: (SEASON, [(NAME, 9)])})

    outcome = await downloader.place_file(FileIdentity(SEASON, "[G] Show - 06.mkv", HASH), SEASON, NAME)

    assert outcome == RenameOutcome.CONFLICT
    client.torrents_rename_file.assert_not_called()


async def test_place_into_another_folder_is_unsupported():
    downloader, _ = qb({HASH: (f"{BASE}/Elsewhere", [("x.mkv", 10)])})

    with pytest.raises(DownloaderUnsupported):
        await downloader.place_file(FileIdentity(f"{BASE}/Elsewhere", "x.mkv", HASH), SEASON, NAME)


async def test_list_folder_reads_the_files_of_the_torrents_in_that_folder_only():
    downloader, client = qb({
        HASH: (SEASON, [("[G] Show - 06.mkv", 10)]),
        "d" * 40: (f"{BASE}/Other/Season 1", [("other.mkv", 5)]),
        "e" * 40: (f"{BASE}/Third/Season 1", [("third.mkv", 5)]),
    })

    files = await downloader.list_folder(SEASON)

    assert [f.owner_hash for f in files] == [HASH]
    client.torrents_files.assert_called_once_with(torrent_hash=HASH)


@pytest.mark.parametrize(
    "torrent_progress, file_progress, presence",
    [(1.0, 1.0, Presence.THERE), (0.0, 0.0, Presence.COMING), (0.4, 0.4, Presence.COMING),
     (1.0, 0.99, Presence.COMING), (None, None, Presence.COMING)],
)
async def test_list_folder_says_a_file_is_there_only_when_fully_downloaded(
    torrent_progress, file_progress, presence
):
    """Review: a rechecked torrent at 0% still reported the full size of its file."""
    client = MagicMock()
    torrent = {"hash": HASH, "save_path": SEASON}
    file = {"name": NAME, "size": 1000}
    if torrent_progress is not None:
        torrent["progress"], file["progress"] = torrent_progress, file_progress
    client.torrents_info = MagicMock(return_value=[torrent])
    client.torrents_files = MagicMock(return_value=[file])
    client.app_get_directory_content = MagicMock(return_value=[f"{SEASON}/{NAME}"])
    with patch("module.services.downloader.qbittorrent.Client", return_value=client):
        downloader = QBittorrentDownloader("http://qb", "u", "p", False)

    [listed] = await downloader.list_folder(SEASON)

    assert (listed.size, listed.presence) == (1000, presence)
