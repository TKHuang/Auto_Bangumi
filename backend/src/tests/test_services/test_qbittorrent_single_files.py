"""qBittorrent removes a replaced file only as one single-file torrent with
its file, never for "trash", and cannot stage a second copy."""

from unittest.mock import MagicMock, patch

import pytest

from module.conf import settings
from module.domain.value_objects import TrackedTorrent
from module.services.downloader.interface import (
    DownloaderUnsupported,
    FileIdentity,
    RenameOutcome,
    RetireOutcome,
)
from module.services.downloader.qbittorrent import QBittorrentDownloader

BASE = "/downloads/Bangumi"
SEASON = f"{BASE}/Show/Season 1"
HASH = "c" * 40
NAME = "Show S01E06.mkv"


@pytest.fixture(autouse=True)
def base_path(monkeypatch):
    monkeypatch.setattr(settings.downloader, "path", BASE)


def qb(torrents: dict[str, tuple[str, list[tuple[str, int]]]]):
    """``torrents``: hash -> (save_path, [(file name, size)])."""
    client = MagicMock()

    def info(torrent_hashes=None, **_):
        wanted = torrent_hashes or list(torrents)
        return [{"hash": h, "save_path": torrents[h][0]} for h in wanted if h in torrents]

    client.torrents_info = MagicMock(side_effect=info)
    client.torrents_files = MagicMock(
        side_effect=lambda torrent_hash: [{"name": n, "size": s} for n, s in torrents[torrent_hash][1]]
    )
    client.torrents_delete = MagicMock()
    client.torrents_rename_file = MagicMock()
    with patch("module.services.downloader.qbittorrent.Client", return_value=client):
        downloader = QBittorrentDownloader("http://qb", "u", "p", False)
    return downloader, client


TORRENT = TrackedTorrent(hash=HASH, save_path=SEASON)


async def test_trash_is_unsupported_and_removes_nothing():
    downloader, client = qb({HASH: (SEASON, [(NAME, 10)])})

    outcome = await downloader.retire_file(TORRENT, FileIdentity(SEASON, NAME, HASH, 10), "trash")

    assert outcome == (RetireOutcome.UNSUPPORTED, None)
    client.torrents_delete.assert_not_called()


async def test_delete_removes_a_matching_single_file_torrent_with_its_file():
    downloader, client = qb({HASH: (SEASON, [(NAME, 10)])})

    outcome = await downloader.retire_file(TORRENT, FileIdentity(SEASON, NAME, HASH, 10), "delete")

    assert outcome == (RetireOutcome.RETIRED, HASH)
    client.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=[HASH])


async def test_a_multi_file_torrent_is_unsupported():
    downloader, client = qb({HASH: (SEASON, [(NAME, 10), ("Show S01E06.ass", 1)])})

    outcome = await downloader.retire_file(TORRENT, FileIdentity(SEASON, NAME), "delete")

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

    outcome = await downloader.retire_file(TORRENT, target, "delete")

    assert outcome == (RetireOutcome.REFUSED, None)
    client.torrents_delete.assert_not_called()


async def test_a_torrent_qbittorrent_no_longer_holds_is_already_gone():
    downloader, client = qb({})

    outcome = await downloader.retire_file(TORRENT, FileIdentity(SEASON, NAME), "delete")

    assert outcome == (RetireOutcome.ALREADY_GONE, None)


async def test_staging_is_unsupported():
    downloader, client = qb({})

    with pytest.raises(DownloaderUnsupported):
        await downloader.stage_torrent(f"magnet:?xt=urn:btih:{HASH}", f"{BASE}/.ab-staging/1")
    with pytest.raises(DownloaderUnsupported):
        await downloader.inspect_staged(f"{BASE}/.ab-staging/1", HASH)
    client.torrents_add.assert_not_called()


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
    downloader, _ = qb({HASH: (f"{BASE}/.ab-staging/1", [("x.mkv", 10)])})

    with pytest.raises(DownloaderUnsupported):
        await downloader.place_file(FileIdentity(f"{BASE}/.ab-staging/1", "x.mkv", HASH), SEASON, NAME)
