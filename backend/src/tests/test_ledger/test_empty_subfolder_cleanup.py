"""The inbox folders of multi-file torrents (令和的斑小姐 attempts 979, 980,
982, 983, 988, 989 and 990, 2026-12): PikPak writes such a torrent under a
folder of its own in ``<inbox>/a/<id>/``, so once the tidy placed both videos
that folder stays behind, empty. The cleanup reads the attempt's folder with
an exhaustive ``walk`` and takes it as empty when the whole tree holds no
file, however many empty subfolders it has; any file at any depth keeps it,
and a walk that is not exhaustive only waits."""

from __future__ import annotations

import pytest

from module.domain.ledger_states import AttemptState, Placement, Seen
from module.domain.models.ledger import DownloadAttempt
from module.services.attempt_note import InventoryNote
from module.services.inbox import CLEANUP_RETRY, EMPTY_FOLDER_GAP
from tests.fake_drive import FakeDrive
from tests.test_ledger.test_hash_named_root_and_cleanup import td
from tests.tidy_helpers import SEASON, Tidier

__all__ = ["td"]

RELEASE = "[TV版&无修版] Show - EP05 [简／繁] (1080p H.264 AAC SRTx2)"
TV = "【7月】Show 05【TV Ver.】.mp4"
UNCUT = "【7月】Show 05【在令和时代这样没问题吗！？Ver.】.mp4"


async def two_editions(td) -> DownloadAttempt:
    """A two-video torrent under its own folder, both videos placed: the
    attempt's folder holds only the torrent's folder, empty."""
    manifest = {TV: 752_730_106, UNCUT: 1_446_775_045}
    torrent = await td.torrent(RELEASE, manifest)
    attempt_id = await td.complete(torrent, {n: (s, "video/mp4") for n, s in manifest.items()}, root_name=RELEASE)
    await td.tidy_attempt(attempt_id)
    attempt = await td.attempt(attempt_id)
    rows = await td.ledger(attempt_id)
    assert sorted(Placement(r.placement) for r in rows) == sorted([Placement.OFFICIAL, Placement.SHELF])
    assert td.drive.names_in(attempt.inbox_folder_id) == [RELEASE]
    assert td.drive.names_in(attempt.root_file_id) == []
    return attempt


async def clean(td) -> dict[int, str]:
    return await td.call("clean_inbox_folders")


def trashes(td) -> list[tuple]:
    return [args for name, args in td.drive.write_calls if name == "trash"]


def note_of(row) -> InventoryNote:
    return InventoryNote.read(row.problem_detail)


async def placed_with(td, *folders: str) -> DownloadAttempt:
    """A placed single-file attempt whose folder also holds ``folders``
    (paths below it), all empty."""
    torrent = await td.torrent("[A] Show - 06 [1080p].mkv", length=700, salt="sub")
    attempt_id = await td.complete(torrent, {"[A] Show - 06 [1080p].mkv": (700, "video/x-matroska")})
    await td.tidy_attempt(attempt_id)
    attempt = await td.attempt(attempt_id)
    assert td.drive.names_in(attempt.inbox_folder_id) == []
    for path in folders:
        parent = attempt.inbox_folder_id
        for part in path.split("/"):
            parent = td.drive._child_named(parent, part, folder=True) or td.drive.put_folder(parent, part)
    return attempt


class TestAFolderOfOnlyEmptySubfoldersIsTrashed:
    async def test_a_two_edition_torrents_folder_is_trashed_a_day_after_it_first_read_empty(self, td):
        attempt = await two_editions(td)
        assert td.names(SEASON) == [".versions", "Show S01E05.mp4"]
        assert await clean(td) == {attempt.id: "empty_once"}
        assert note_of(await td.attempt(attempt.id)).folder_empty_at is not None
        assert trashes(td) == []
        td.clock.tick(hours=23)
        assert await clean(td) == {}
        td.clock.tick(hours=1)
        assert await clean(td) == {attempt.id: "trashed"}
        assert trashes(td) == [(attempt.inbox_folder_id,)]
        assert td.drive._stat(attempt.inbox_folder_id).seen is Seen.TRASHED
        row = await td.attempt(attempt.id)
        assert note_of(row).folder_cleanup == "trashed" and row.state is AttemptState.COMPLETE
        assert td.drive._stat(td.a_folder()).seen is Seen.LIVE

    async def test_the_cleanup_walks_the_folder_rather_than_listing_one_level(self, td):
        attempt = await two_editions(td)
        before = len(td.drive.calls)
        assert await clean(td) == {attempt.id: "empty_once"}
        read = [name for name, _ in td.drive.calls[before:]]
        assert "walk" in read and "children" not in read

    async def test_nested_empty_subfolders_are_trashed_with_the_folder(self, td):
        attempt = await placed_with(td, f"{RELEASE}/Extras/Scans", "Fonts")
        assert await clean(td) == {attempt.id: "empty_once"}
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "trashed"}
        assert trashes(td) == [(attempt.inbox_folder_id,)]


class TestAnyFileAtAnyDepthKeepsTheFolder:
    @pytest.mark.parametrize("name,complete,mime", [
        ("[TV版&无修版] Show - EP05.torrent", True, "application/x-bittorrent"),
        ("Show 05.ass", True, "text/plain"),
        ("owner.mkv", True, "video/x-matroska"),
        ("【7月】Show 05【TV Ver.】.mp4", False, "video/mp4"),
    ])
    async def test_a_file_in_a_subfolder_is_never_taken_as_empty(self, td, name, complete, mime):
        attempt = await two_editions(td)
        td.drive.put_file(attempt.root_file_id, name, size=5, mime_type=mime, complete=complete)
        assert await clean(td) == {attempt.id: "not_empty"}
        assert note_of(await td.attempt(attempt.id)).folder_empty_at is None
        td.clock.tick(days=2)
        assert await clean(td) == {attempt.id: "not_empty"}
        assert trashes(td) == []

    async def test_a_file_deep_in_nested_subfolders_keeps_the_folder(self, td):
        attempt = await placed_with(td, f"{RELEASE}/Extras/Scans")
        scans = td.folder(td.drive.path_of(attempt.inbox_folder_id) + f"/{RELEASE}/Extras/Scans")
        td.drive.put_file(scans, "cover.jpg", size=5, mime_type="image/jpeg")
        assert await clean(td) == {attempt.id: "not_empty"}
        td.clock.tick(days=2)
        assert await clean(td) == {attempt.id: "not_empty"}
        assert trashes(td) == []

    async def test_a_file_that_lands_in_a_subfolder_after_the_first_empty_read_starts_the_day_over(self, td):
        attempt = await two_editions(td)
        assert await clean(td) == {attempt.id: "empty_once"}
        td.clock.tick(hours=12)
        td.drive.put_file(attempt.root_file_id, "late.mkv", size=5, mime_type="video/x-matroska")
        td.clock.tick(hours=12)
        assert await clean(td) == {attempt.id: "not_empty"}
        row = await td.attempt(attempt.id)
        assert note_of(row).folder_empty_at is None
        assert note_of(row).folder_check_at == (td.clock.at + EMPTY_FOLDER_GAP).isoformat()
        assert trashes(td) == []

    async def test_a_set_aside_video_still_in_its_subfolder_keeps_the_folder(self, td):
        """A video still ``inbox`` (not placed yet, or set aside: the owner
        kept the official one over it) in the torrent's folder."""
        manifest = {TV: 752_730_106, UNCUT: 1_446_775_045}
        torrent = await td.torrent(RELEASE, manifest)
        attempt_id = await td.complete(torrent, {n: (s, "video/mp4") for n, s in manifest.items()},
                                       root_name=RELEASE)
        assert {Placement(r.placement) for r in await td.ledger(attempt_id)} == {Placement.INBOX}
        assert await clean(td) == {attempt_id: "file_in_inbox"}
        td.clock.tick(days=2)
        assert await clean(td) == {attempt_id: "file_in_inbox"}
        assert trashes(td) == []

    async def test_a_placed_video_read_back_in_its_subfolder_keeps_the_folder(self, td):
        attempt = await two_editions(td)
        (row, *_) = await td.ledger(attempt.id)
        td.drive.nodes[row.file_id].parent_id = attempt.root_file_id
        assert await clean(td) == {attempt.id: "file_still_in_folder"}
        td.clock.tick(days=2)
        assert await clean(td) == {attempt.id: "file_still_in_folder"}
        assert trashes(td) == []


class TestAWalkThatIsNotExhaustiveOnlyWaits:
    async def test_a_subfolder_whose_listing_breaks_keeps_the_folder_and_reads_it_again(self, td):
        attempt = await two_editions(td)
        td.drive.break_listing(attempt.root_file_id)
        assert await clean(td) == {attempt.id: "listing_incomplete"}
        row = await td.attempt(attempt.id)
        assert note_of(row).folder_empty_at is None
        assert note_of(row).folder_check_at == (td.clock.at + CLEANUP_RETRY).isoformat()
        td.clock.tick(days=2)
        assert await clean(td) == {attempt.id: "listing_incomplete"}
        assert trashes(td) == []
        td.drive.mend_listing(attempt.root_file_id)
        td.clock.tick(hours=1)
        assert await clean(td) == {attempt.id: "empty_once"}

    async def test_a_break_after_the_first_empty_read_never_trashes(self, td):
        attempt = await two_editions(td)
        assert await clean(td) == {attempt.id: "empty_once"}
        td.drive.break_listing(attempt.root_file_id)
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "listing_incomplete"}
        assert trashes(td) == []

    async def test_subfolders_deeper_than_the_depth_limit_never_trash(self, tmp_path):
        from tests.inbox_helpers import ledger_session
        async with ledger_session(tmp_path / "deep.db") as session:
            deep = Tidier(session, drive=FakeDrive(max_depth=4))
            attempt = await placed_with(deep, f"{RELEASE}/Extras/Scans/Old/Older")
            assert await clean(deep) == {attempt.id: "listing_incomplete"}
            deep.clock.tick(days=2)
            assert await clean(deep) == {attempt.id: "listing_incomplete"}
            assert trashes(deep) == []
