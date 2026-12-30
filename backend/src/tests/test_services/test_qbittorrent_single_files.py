"""qBittorrent removes a replaced file only as one single-file torrent with
its file, never for "trash", and cannot stage a second copy."""

from unittest.mock import MagicMock, patch

import pytest
from qbittorrentapi.exceptions import NotFound404Error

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
        return [{"hash": h, "save_path": torrents[h][0], "progress": 1.0} for h in wanted if h in torrents]

    client.torrents_info = MagicMock(side_effect=info)

    def rename(torrent_hash, old_path, new_path):
        folder, files = torrents[torrent_hash]
        torrents[torrent_hash] = (folder, [(new_path if n == old_path else n, s) for n, s in files])

    def files_of(torrent_hash):
        if torrent_hash not in torrents:
            raise NotFound404Error(torrent_hash)
        return [{"name": n, "size": s} for n, s in torrents[torrent_hash][1]]

    client.app_get_directory_content = MagicMock(return_value=None)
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


def stateful_qb(state: dict[str, dict]):
    """A qBittorrent whose torrents ``state`` holds: rename and delete change it."""
    from qbittorrentapi.exceptions import Conflict409Error

    client = MagicMock()

    def info(torrent_hashes=None, status_filter=None, **_):
        wanted = torrent_hashes if isinstance(torrent_hashes, list) else [torrent_hashes] if torrent_hashes else None
        return [dict(t) for h, t in state.items() if wanted is None or h in wanted]

    def rename(torrent_hash, old_path, new_path):
        files = state[torrent_hash]["files"]
        if any(f["name"] == new_path for t in state.values() for f in t["files"]):
            raise Conflict409Error("taken")
        next(f for f in files if f["name"] == old_path)["name"] = new_path

    client.torrents_info = MagicMock(side_effect=info)

    def files_of(torrent_hash):
        if torrent_hash not in state:
            raise NotFound404Error(torrent_hash)
        return [dict(f) for f in state[torrent_hash]["files"]]

    client.app_get_directory_content = MagicMock(return_value=None)
    client.torrents_files = MagicMock(side_effect=files_of)
    client.torrents_delete = MagicMock(
        side_effect=lambda delete_files, torrent_hashes: [state.pop(h) for h in torrent_hashes]
    )
    client.torrents_rename_file = MagicMock(side_effect=rename)
    with patch("module.services.downloader.qbittorrent.Client", return_value=client):
        return QBittorrentDownloader("http://qb", "u", "p", False)


async def test_an_upgrade_on_qbittorrent_leaves_the_new_release_renamed(db_session):
    """Review: after the swap the renamer renamed the stale path and marked v2 a conflict."""
    from datetime import datetime

    from module.domain.episode_versions import EpisodeKey, VersionPolicy
    from module.domain.models.bangumi import Bangumi
    from module.domain.models.episode_version import MemberFileState, SwapStep
    from module.domain.models.series import Series
    from module.domain.models.torrent import RenameStatus, Torrent
    from module.repositories.episode_version import EpisodeVersionRepository
    from module.services.episode_slots import release_facts_of
    from module.services.renamer import RenamerService
    from module.services.version_swap import VersionSwapService

    v1_hash, v2_hash = "a" * 40, "b" * 40
    v1_name, v2_name = "[Sub] Show - 06 [1080p]", "[Sub] Show - 06v2 [1080p]"
    state = {
        v1_hash: {"hash": v1_hash, "name": v1_name, "state": "uploading", "progress": 1.0,
                  "save_path": SEASON, "size": 500, "files": [{"name": "Show S01E06.mp4", "size": 500}]},
        v2_hash: {"hash": v2_hash, "name": v2_name, "state": "uploading", "progress": 1.0,
                  "save_path": SEASON, "size": 500, "files": [{"name": f"{v2_name}.mp4", "size": 500}]},
    }
    downloader = stateful_qb(state)
    s = db_session
    series = Series(canonical_title="Show", normalized_title="show", season=1, root_path=f"{BASE}/Show")
    s.add(series)
    await s.flush()
    bangumi = Bangumi(series_id=series.id, group_name="Sub")
    s.add(bangumi)
    await s.flush()
    v1 = Torrent(bangumi_id=bangumi.id, name=v1_name, hash=v1_hash, url=f"magnet:?xt=urn:btih:{v1_hash}",
                 downloaded=True, rename_status=RenameStatus.DONE, renamed_at=datetime(2026, 1, 1),
                 created_at=datetime(2026, 1, 1))
    v2 = Torrent(bangumi_id=bangumi.id, name=v2_name, hash=v2_hash, url=f"magnet:?xt=urn:btih:{v2_hash}",
                 downloaded=True, pikpak_cloud_path=SEASON, created_at=datetime(2026, 1, 2))
    s.add_all([v1, v2])
    await s.flush()
    repo = EpisodeVersionRepository(s)
    slot, _ = await repo.get_or_create_slot(EpisodeKey(series.id, 1, "E06"), "Show S01E06")
    member, _ = await repo.add_member(
        slot.id, v1.id, "", release_facts_of(v1, bangumi, "Show S01E06.mp4", 500), MemberFileState.READY
    )
    await repo.place(slot.id, member.id, slot.version)
    await s.commit()
    policy = VersionPolicy(True, True, "delete")

    first = await RenamerService(s, rename_method="advance", policy=policy).rename_all(downloader)
    await VersionSwapService(s, downloader, policy).run_pending_swaps()
    again = await RenamerService(s, rename_method="advance", policy=policy).rename_all(downloader)

    assert first == [] and again == []
    [swap] = await repo.find_swaps(5)
    assert swap.step == SwapStep.DONE
    assert list(state) == [v2_hash] and state[v2_hash]["files"] == [{"name": "Show S01E06.mp4", "size": 500}]
    v2 = await s.get(Torrent, v2.id, populate_existing=True)
    assert v2.rename_status == RenameStatus.DONE and v2.rename_conflict_target is None


@pytest.mark.parametrize(
    "torrent_progress, file_progress, complete",
    [(1.0, 1.0, True), (0.0, 0.0, False), (0.4, 0.4, False), (1.0, 0.99, False), (None, None, False)],
)
async def test_list_folder_says_a_file_is_complete_only_when_fully_downloaded(
    torrent_progress, file_progress, complete
):
    """Review: a rechecked torrent at 0% still reported the full size of its file."""
    client = MagicMock()
    torrent = {"hash": HASH, "save_path": SEASON}
    file = {"name": NAME, "size": 1000}
    if torrent_progress is not None:
        torrent["progress"], file["progress"] = torrent_progress, file_progress
    client.torrents_info = MagicMock(return_value=[torrent])
    client.torrents_files = MagicMock(return_value=[file])
    with patch("module.services.downloader.qbittorrent.Client", return_value=client):
        downloader = QBittorrentDownloader("http://qb", "u", "p", False)

    [listed] = await downloader.list_folder(SEASON)

    assert (listed.size, listed.complete) == (1000, complete)
