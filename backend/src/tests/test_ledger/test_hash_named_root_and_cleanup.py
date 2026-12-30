"""A single-file torrent PikPak saved under its info-hash (attempts 1014 and
1015, 2026-12), the ``unmatched_files`` checks that never ended, and the
empty inbox folders nothing trashed (43 of them).

PikPak names the one output file of a torrent it has no cached copy of by
the 40-character info-hash with no extension. The inventory pairs that
file, the task's own root, with the manifest's one file, a video entry, only
by its hash name, size and ``video/*`` type; anything else stays foreign. An
``unmatched_files`` attempt whose task completed stops checking by itself
``UNMATCHED_PATIENCE`` after its first check with the task complete; the
owner's "check again" counts the hour again. The ledger tick trashes a finished
attempt's folder once two full listings a day apart found it empty, at most
``CLEANUP_PER_TICK`` folders a pass, and never one that holds anything, left
``<inbox>/a`` or may still be written to.
"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry
from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    FileKind,
    Placement,
    Seen,
)
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.services import ledger_center
from module.services.attempt_note import InventoryNote
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import (
    CLEANUP_PER_TICK,
    CLEANUP_RETRY,
    EMPTY_FOLDER_GAP,
    UNMATCHED_PATIENCE,
)
from module.services.ledger_center import AttemptActions, attention
from module.services.ledger_runtime import ledger_tick
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.tidy_helpers import SEASON, Tidier

CONFIG = SimpleNamespace(downloader=SimpleNamespace(type="pikpak", path=LIBRARY, inbox_path=None),
                         notification=SimpleNamespace(enable=False))
EP5 = "[Sub] Show - 05 [1080p].mp4"
EP6 = "[Sub] Show - 06 [1080p].mkv"
SIZE_1014 = 139425227
SIZE_1015 = 618329368


@pytest.fixture
async def td(tmp_path):
    async with ledger_session(tmp_path / "hash.db") as session:
        yield Tidier(session)


async def hash_named(td, name: str, size: int, mime: str = "video/mp4", *, saved_as: str | None = None,
                     saved_size: int | None = None):
    """A submitted torrent whose task PikPak finished as one file named by
    its info-hash (or ``saved_as``)."""
    torrent = await td.torrent(name, length=size)
    attempt = await td.attempt(await td.call("submit", torrent.id))
    td.drive.finish_task(attempt.pikpak_task_id, {saved_as or torrent.hash: (saved_size or size, mime)})
    return torrent, attempt


async def stuck(td, attempt, *, stopped: bool = False, in_root: dict[str, int] | None = None) -> None:
    """The state production left 1014 and 1015 in before the upgrade:
    inventorying, ``unmatched_files`` and the hash file foreign, checked
    about 160 times. ``in_root``: as this build notes it."""
    root = td.drive.nodes[attempt.root_file_id]
    note = InventoryNote(since=(td.clock.at - timedelta(days=2)).isoformat(), tries=160, foreign=[root.name],
                         in_root=in_root)
    await td.session.execute(update(DownloadAttempt).where(DownloadAttempt.id == attempt.id).values(
        state=AttemptState.INVENTORYING, problem=AttemptProblem.UNMATCHED_FILES, problem_detail=note.text(),
        next_check_at=None if stopped else td.clock.at - timedelta(minutes=1)))
    await td.session.commit()


async def tick(td) -> None:
    with checked_entry("rename"):
        await ledger_tick(td.session, CONFIG, td.drive)


class TestTheStuckAttemptsRecover:
    async def test_attempt_1014_an_mp4_saved_under_its_hash_completes_and_is_placed_on_the_next_tick(self, td):
        torrent, attempt = await hash_named(td, EP5, SIZE_1014, "video/mp4")
        assert len(td.drive.nodes[attempt.root_file_id].name) == 40
        await stuck(td, attempt)
        await tick(td)
        assert (await td.attempt(attempt.id)).state is AttemptState.COMPLETE
        (row,) = await td.files(attempt.id)
        assert (row.file_id, row.kind, row.source_rel_path, row.seen_name, row.size) == (
            attempt.root_file_id, FileKind.VIDEO, EP5, "Show S01E05.mp4", SIZE_1014)
        assert row.placement is Placement.OFFICIAL
        assert td.names(SEASON) == ["Show S01E05.mp4"]

    async def test_attempt_1015_whose_checks_an_older_build_stopped_is_checked_once_more_by_itself(self, td):
        _, attempt = await hash_named(td, EP6, SIZE_1015, "video/x-matroska")
        await stuck(td, attempt, stopped=True)
        await tick(td)
        assert (await td.attempt(attempt.id)).state is AttemptState.COMPLETE

    async def test_an_mkv_whose_checks_stopped_completes_when_the_owner_checks_again(self, td):
        _, attempt = await hash_named(td, EP6, SIZE_1015, "video/x-matroska")
        await stuck(td, attempt, stopped=True, in_root={})
        await tick(td)
        assert (await td.attempt(attempt.id)).state is AttemptState.INVENTORYING
        actions = AttemptActions(td.session, td.service, td.tidy)
        with checked_entry("ledger-api"):
            decision = await actions.recheck(attempt.id)
        assert (await td.attempt(attempt.id)).state is AttemptState.COMPLETE, decision
        await td.tidy_pass()
        (row,) = await td.files(attempt.id)
        assert (row.source_rel_path, row.mime_type) == (EP6, "video/x-matroska")
        assert row.placement is Placement.OFFICIAL
        assert td.names(SEASON) == ["Show S01E06.mkv"]

    async def test_a_fresh_download_saved_under_its_hash_completes_at_once(self, td):
        torrent, attempt = await hash_named(td, EP5, 700, "video/mp4")
        assert await td.call("advance", attempt.id) is AttemptState.COMPLETE
        (row,) = await td.files(attempt.id)
        assert (row.source_rel_path, row.seen_name, row.placement) == (EP5, torrent.hash, Placement.INBOX)

    async def test_a_weak_listed_type_is_read_again_by_stat(self, td):
        _, attempt = await hash_named(td, EP5, 700, "application/octet-stream")
        assert await td.call("advance", attempt.id) is not AttemptState.COMPLETE
        td.drive.nodes[attempt.root_file_id].mime_type = "video/mp4"
        assert await td.call("reinventory", attempt.id) is AttemptState.COMPLETE


class TestOnlyTheVerifiedRootOfTheRightSizeAndTypePairs:
    async def refused(self, td, attempt) -> None:
        assert await td.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = await td.attempt(attempt.id)
        assert row.problem is AttemptProblem.UNMATCHED_FILES
        assert await td.files(attempt.id) == []

    async def test_a_torrent_file_of_the_same_size_and_a_video_type_never_pairs(self, td):
        _, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_as="[Sub] Show - 05 [1080p].torrent")
        await self.refused(td, attempt)

    async def test_one_byte_off_never_pairs(self, td):
        _, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_size=699)
        await self.refused(td, attempt)

    async def test_a_type_that_is_not_video_never_pairs(self, td):
        _, attempt = await hash_named(td, EP5, 700, "text/plain")
        await self.refused(td, attempt)

    async def test_an_empty_entry_never_pairs(self, td):
        torrent = await td.torrent(EP5, length=700)
        attempt = await td.attempt(await td.call("submit", torrent.id))
        manifest = [f for f in (await td.repo.manifest(torrent.hash))[1].files]
        assert manifest[0].size == 700
        td.drive.finish_task(attempt.pikpak_task_id, {torrent.hash: (0, "video/mp4")})
        await self.refused(td, attempt)

    async def test_a_torrent_of_two_files_never_pairs_its_lone_root(self, td):
        torrent = await td.torrent("[Sub] Show", {"Show - 05.mkv": 700, "Show - 06.mkv": 700})
        attempt = await td.attempt(await td.call("submit", torrent.id))
        td.drive.finish_task(attempt.pikpak_task_id, {torrent.hash: (700, "video/x-matroska")})
        await self.refused(td, attempt)

    async def test_a_root_folder_of_two_files_never_pairs(self, td):
        torrent = await td.torrent(EP5, length=700)
        attempt = await td.attempt(await td.call("submit", torrent.id))
        td.drive.finish_task(attempt.pikpak_task_id, {torrent.hash: (700, "video/mp4"), "x.nfo": (5, "text/plain")},
                             root_name=torrent.hash)
        await self.refused(td, attempt)

    async def test_an_owner_file_beside_a_wrong_root_is_never_paired(self, td):
        _, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_size=650)
        td.drive.put_file(attempt.inbox_folder_id, "mine", size=700, mime_type="video/mp4")
        await self.refused(td, attempt)
        note = InventoryNote.read((await td.attempt(attempt.id)).problem_detail)
        assert sorted(note.foreign) == sorted([td.drive.nodes[attempt.root_file_id].name, "mine"])


class TestUnmatchedChecksStop:
    async def test_checks_stop_after_the_patience_once_the_task_completed_and_check_again_still_works(self, td):
        _, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_size=650)
        assert await td.call("advance", attempt.id) is AttemptState.INVENTORYING
        started = td.clock.at
        while (row := await td.attempt(attempt.id)).next_check_at is not None:
            assert td.clock.at - started <= UNMATCHED_PATIENCE
            td.clock.at = row.next_check_at.replace(tzinfo=started.tzinfo)
            await td.call("advance", attempt.id)
        assert td.clock.at - started >= UNMATCHED_PATIENCE
        assert row.problem is AttemptProblem.UNMATCHED_FILES
        assert "no automatic check" in InventoryNote.read(row.problem_detail).message
        td.clock.tick(days=3)
        before = len(td.drive.calls)
        await td.call("run_once")
        assert [name for name, _ in td.drive.calls[before:] if name != "list_tasks"] == []
        td.drive.nodes[attempt.root_file_id].size = 700
        assert await td.call("reinventory", attempt.id) is AttemptState.COMPLETE

    async def test_while_the_task_runs_the_checks_go_on(self, td):
        torrent = await td.torrent("[Sub] Show", {"Show - 05.mkv": 700, "Show - 06.mkv": 700})
        attempt = await td.attempt(await td.call("submit", torrent.id))
        root = td.drive.finish_task(attempt.pikpak_task_id, {"odd name": (700, "video/x-matroska"),
                                                             "Show - 06.mkv": (700, "video/x-matroska")},
                                    root_name="[Sub] Show")
        assert root and await td.call("advance", attempt.id) is AttemptState.INVENTORYING
        td.drive.start_task(attempt.pikpak_task_id)
        for _ in range(12):
            td.clock.tick(minutes=15)
            await td.call("advance", attempt.id)
        row = await td.attempt(attempt.id)
        assert row.problem is AttemptProblem.UNMATCHED_FILES and row.next_check_at is not None


class TestNeedsYouShowsWhatDiffers:
    async def test_an_unmatched_attempt_lists_the_expected_and_the_seen_files_with_sizes(self, td):
        _, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_size=650)
        await td.call("advance", attempt.id)
        root = td.drive.nodes[attempt.root_file_id].name
        td.session.expire_all()
        (item,) = (await attention(td.session))["attempts"]
        assert item["problem"] == "unmatched_files" and item["actions"] == ["recheck", "abandon"]
        assert item["expected_files"] == [{"path": EP5, "size": 700, "kind": "video"}]
        assert item["seen_files"] == [{"path": root, "size": 650}]
        assert item["checks_stopped"] is False
        await td.session.commit()

    async def test_every_attempt_answer_of_a_card_is_also_a_batch_answer(self):
        assert set(ledger_center._ANY_PROBLEM) <= ledger_center.ATTEMPT_ANSWERS


async def placed(td, name: str = "[A] Show - 05 [1080p].mkv", length: int = 700) -> DownloadAttempt:
    """A complete attempt the tidy placed: its folder is empty."""
    torrent = await td.torrent(name, length=length, salt=name)
    attempt_id = await td.complete(torrent, {name: (length, "video/x-matroska")})
    await td.tidy_attempt(attempt_id)
    attempt = await td.attempt(attempt_id)
    assert td.drive.names_in(attempt.inbox_folder_id) == []
    return attempt


async def clean(td) -> dict[int, str]:
    return await td.call("clean_inbox_folders")


def seen(td, file_id: str) -> Seen:
    return td.drive._stat(file_id).seen


def note_of(row) -> InventoryNote:
    return InventoryNote.read(row.problem_detail)


class TestEmptyInboxFoldersAreTrashed:
    async def test_a_placed_attempts_folder_is_trashed_a_day_after_it_first_read_empty(self, td):
        attempt = await placed(td)
        assert await clean(td) == {attempt.id: "empty_once"}
        assert not [name for name, _ in td.drive.write_calls if name == "trash"]
        td.clock.tick(hours=23)
        assert await clean(td) == {}
        td.clock.tick(hours=1)
        assert await clean(td) == {attempt.id: "trashed"}
        assert seen(td, attempt.inbox_folder_id) is Seen.TRASHED
        row = await td.attempt(attempt.id)
        assert note_of(row).folder_cleanup == "trashed" and row.state is AttemptState.COMPLETE
        before = len(td.drive.calls)
        td.clock.tick(days=30)
        assert await clean(td) == {}
        assert td.drive.calls[before:] == []

    async def test_the_tick_runs_the_cleanup(self, td):
        attempt = await placed(td)
        await tick(td)
        assert note_of(await td.attempt(attempt.id)).folder_empty_at is not None

    async def test_a_set_aside_video_still_in_the_inbox_keeps_the_folder(self, td):
        attempt = await placed(td)
        await td.session.execute(update(CloudFile).where(CloudFile.attempt_id == attempt.id)
                                 .values(placement=Placement.INBOX))
        await td.session.commit()
        assert await clean(td) == {attempt.id: "file_in_inbox"}
        row = await td.attempt(attempt.id)
        assert note_of(row).folder_empty_at is None
        assert note_of(row).folder_check_at == (td.clock.at + EMPTY_FOLDER_GAP).isoformat()
        assert not [name for name, _ in td.drive.write_calls if name == "trash"]

    async def test_a_file_left_in_the_folder_keeps_it_and_starts_the_day_over(self, td):
        attempt = await placed(td)
        assert await clean(td) == {attempt.id: "empty_once"}
        td.clock.tick(hours=12)
        td.drive.put_file(attempt.inbox_folder_id, "owner.mkv", size=5, mime_type="video/x-matroska")
        td.clock.tick(hours=12)
        assert await clean(td) == {attempt.id: "not_empty"}
        assert note_of(await td.attempt(attempt.id)).folder_empty_at is None
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "not_empty"}
        assert not [name for name, _ in td.drive.write_calls if name == "trash"]

    async def test_a_folder_moved_out_of_the_inbox_is_never_trashed_and_never_looked_at_again(self, td):
        attempt = await placed(td)
        assert await clean(td) == {attempt.id: "empty_once"}
        elsewhere = td.drive.put_folder("", "Elsewhere")
        td.drive.nodes[attempt.inbox_folder_id].parent_id = elsewhere
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "inbox_folder_relocated"}
        td.clock.tick(days=2)
        assert await clean(td) == {}
        assert not [name for name, _ in td.drive.write_calls if name == "trash"]

    @pytest.mark.parametrize("how", ["trashed", "gone"])
    async def test_a_folder_the_owner_already_removed_ends_the_cleanup(self, td, how):
        attempt = await placed(td)
        setattr(td.drive.nodes[attempt.inbox_folder_id], how, True)
        assert await clean(td) == {attempt.id: "inbox_folder_gone"}
        td.clock.tick(days=2)
        assert await clean(td) == {}
        assert not [name for name, _ in td.drive.write_calls if name == "trash"]

    async def test_one_pass_looks_at_no_more_than_the_limit(self, td):
        attempts = [await placed(td, f"[A] Show - {n:02d} [1080p].mkv") for n in range(1, CLEANUP_PER_TICK + 3)]
        first = await clean(td)
        assert list(first) == [a.id for a in attempts[:CLEANUP_PER_TICK]]
        assert list(await clean(td)) == [a.id for a in attempts[CLEANUP_PER_TICK:]]
        assert await clean(td) == {}
        td.clock.tick(days=1)
        assert list(await clean(td)) == [a.id for a in attempts[:CLEANUP_PER_TICK]]
        assert sum(1 for name, _ in td.drive.write_calls if name == "trash") == CLEANUP_PER_TICK

    async def test_a_failed_attempt_whose_task_still_runs_keeps_its_folder(self, td):
        torrent = await td.torrent("[A] Show - 07 [1080p].mkv", length=700)
        attempt = await td.attempt(await td.call("submit", torrent.id))
        await td.session.execute(update(DownloadAttempt).where(DownloadAttempt.id == attempt.id).values(
            state=AttemptState.FAILED, problem=AttemptProblem.TASK_ERROR))
        await td.session.commit()
        assert await clean(td) == {attempt.id: "empty_once"}
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "task_running"}
        td.drive.fail_task(attempt.pikpak_task_id)
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "empty_once"}
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "trashed"}

    async def test_a_failed_attempt_whose_send_may_have_made_a_task_is_kept_without_a_cloud_read(self, td):
        torrent = await td.torrent("[A] Show - 08 [1080p].mkv", length=700)
        attempt = await td.attempt(await td.call("submit", torrent.id))
        detail = json.dumps({"submit": "uncertain", "message": "submit_outcome_unknown: no task"})
        await td.session.execute(update(DownloadAttempt).where(DownloadAttempt.id == attempt.id).values(
            state=AttemptState.FAILED, problem=AttemptProblem.TASK_ERROR, problem_detail=detail,
            pikpak_task_id=None, root_file_id=None))
        await td.session.commit()
        before = len(td.drive.calls)
        assert await clean(td) == {attempt.id: "send_outcome_unknown"}
        assert td.drive.calls[before:] == []
        td.clock.tick(days=3)
        assert await clean(td) == {}

    async def test_an_attempt_still_inventorying_is_never_looked_at(self, td):
        _, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_size=650)
        await td.call("advance", attempt.id)
        assert await clean(td) == {}

    async def test_a_trash_that_still_reads_live_is_read_again_then_checked_in_full_before_another(self, td):
        attempt = await placed(td)
        await clean(td)
        td.clock.tick(days=1)
        td.drive.fail_next_write("noop")
        assert await clean(td) == {attempt.id: "trash_unconfirmed"}
        assert note_of(await td.attempt(attempt.id)).folder_trashed_at is not None
        td.clock.tick(hours=1)
        before = len(td.drive.write_calls)
        assert await clean(td) == {attempt.id: "trash_not_taken"}
        assert td.drive.write_calls[before:] == []
        assert note_of(await td.attempt(attempt.id)).folder_trashed_at is None
        td.clock.tick(hours=1)
        assert await clean(td) == {attempt.id: "trashed"}
        assert sum(1 for name, _ in td.drive.write_calls if name == "trash") == 2

    async def test_the_inbox_root_and_its_a_folder_stay(self, td):
        attempt = await placed(td)
        await clean(td)
        td.clock.tick(days=1)
        await clean(td)
        assert seen(td, td.a_folder()) is Seen.LIVE
        assert td.drive.path_of(td.a_folder()) == f"{INBOX}/a"
        assert seen(td, attempt.inbox_folder_id) is Seen.TRASHED


class TestOnlyAHashNamedRootOfAOneFileManifestPairs:
    """R1: the root must be named the attempt's info-hash, the manifest must
    hold one file alone, and the type must read ``video/*`` itself."""

    refused = TestOnlyTheVerifiedRootOfTheRightSizeAndTypePairs.refused

    @pytest.mark.parametrize("mime", ["video/mp4", "application/x-bittorrent"])
    async def test_an_unrelated_mp4_of_the_same_size_never_pairs(self, td, mime):
        _, attempt = await hash_named(td, EP5, 700, mime, saved_as="unrelated.mp4")
        await self.refused(td, attempt)

    async def test_a_hash_named_root_of_a_torrent_type_never_pairs(self, td):
        _, attempt = await hash_named(td, EP5, 700, "application/x-bittorrent")
        await self.refused(td, attempt)

    async def test_a_name_of_another_hash_never_pairs(self, td):
        torrent, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_as="0" * 40)
        assert torrent.hash != "0" * 40
        await self.refused(td, attempt)

    async def test_the_hash_name_pairs_in_any_case(self, td):
        torrent = await td.torrent(EP5, length=700)
        attempt = await td.attempt(await td.call("submit", torrent.id))
        td.drive.finish_task(attempt.pikpak_task_id, {torrent.hash.upper(): (700, "video/mp4")})
        assert await td.call("advance", attempt.id) is AttemptState.COMPLETE

    async def test_one_video_beside_a_subtitle_in_the_manifest_never_pairs_a_lone_root(self, td):
        torrent = await td.torrent("[Sub] Show", {"Show - 05.mkv": 700, "Show - 05.ass": 30})
        attempt = await td.attempt(await td.call("submit", torrent.id))
        td.drive.finish_task(attempt.pikpak_task_id, {torrent.hash: (700, "video/x-matroska")})
        assert await td.call("advance", attempt.id) is AttemptState.INVENTORYING
        assert await td.files(attempt.id) == []

    async def test_one_video_beside_another_file_in_the_manifest_never_pairs_a_lone_root(self, td):
        torrent = await td.torrent("[Sub] Show", {"Show - 05.mkv": 700, "readme.txt": 30})
        attempt = await td.attempt(await td.call("submit", torrent.id))
        td.drive.finish_task(attempt.pikpak_task_id, {torrent.hash: (700, "video/x-matroska")})
        assert await td.call("advance", attempt.id) is AttemptState.INVENTORYING
        assert await td.files(attempt.id) == []


class TestUnmatchedChecksCountFromTheCompleteTask:
    async def test_a_problem_two_hours_old_whose_task_just_completed_checks_an_hour_more(self, td):
        _, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_size=650)
        await stuck(td, attempt)
        first = td.clock.at
        assert await td.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = await td.attempt(attempt.id)
        assert row.next_check_at is not None
        assert note_of(row).unmatched_complete_since == first.isoformat()
        assert "no automatic check" not in note_of(row).message
        while (row := await td.attempt(attempt.id)).next_check_at is not None:
            assert td.clock.at - first < UNMATCHED_PATIENCE + timedelta(minutes=15)
            td.clock.at = row.next_check_at.replace(tzinfo=first.tzinfo)
            await td.call("advance", attempt.id)
        assert td.clock.at - first >= UNMATCHED_PATIENCE
        assert note_of(row).unmatched_complete_since == first.isoformat()

    async def test_check_again_counts_the_hour_again(self, td):
        _, attempt = await hash_named(td, EP5, 700, "video/mp4", saved_size=650)
        await td.call("advance", attempt.id)
        td.clock.tick(hours=2)
        await td.call("advance", attempt.id)
        row = await td.attempt(attempt.id)
        assert row.next_check_at is None and "no automatic check" in note_of(row).message
        td.clock.tick(days=1)
        actions = AttemptActions(td.session, td.service, td.tidy)
        with checked_entry("ledger-api"):
            await actions.recheck(attempt.id)
        row = await td.attempt(attempt.id)
        assert row.state is AttemptState.INVENTORYING and row.problem is AttemptProblem.UNMATCHED_FILES
        assert row.next_check_at is not None
        assert note_of(row).unmatched_complete_since == td.clock.at.isoformat()
        assert "no automatic check" not in note_of(row).message
        td.clock.tick(hours=1)
        await td.call("advance", attempt.id)
        assert (await td.attempt(attempt.id)).next_check_at is None


async def failed_unsent(td, detail: dict, name: str = "[A] Show - 09 [1080p].mkv") -> DownloadAttempt:
    """A failed attempt whose folder is empty and that holds no task."""
    torrent = await td.torrent(name, length=700, salt=name)
    attempt = await td.attempt(await td.call("submit", torrent.id))
    await td.session.execute(update(DownloadAttempt).where(DownloadAttempt.id == attempt.id).values(
        state=AttemptState.FAILED, problem=AttemptProblem.TASK_ERROR, problem_detail=json.dumps(detail),
        pikpak_task_id=None, root_file_id=None))
    await td.session.commit()
    return await td.attempt(attempt.id)


class TestAFailureWithNoTaskIsCleanedOnlyWhenNeverSent:
    @pytest.mark.parametrize("detail", [
        {"submit": "", "message": "tasks T1, T2 in one folder"},
        {"submit": "", "message": "files in the folder and no task 30 minutes after the send"},
        {"message": "the task failed"},
        {"submit": "not_sent", "message": "submit_outcome_unknown: no task in the folder"},
    ])
    async def test_an_older_failure_that_may_have_sent_is_never_cleaned(self, td, detail):
        attempt = await failed_unsent(td, detail)
        before = len(td.drive.calls)
        assert await clean(td) == {attempt.id: "send_outcome_unknown"}
        assert td.drive.calls[before:] == []
        td.clock.tick(days=3)
        assert await clean(td) == {}
        assert not [name for name, _ in td.drive.write_calls if name == "trash"]

    @pytest.mark.parametrize("detail", [
        {"submit": "not_sent", "message": "submit refused (rejected): no"},
        {"message": "withdrawn_before_send: the torrent no longer waited for download"},
        {"submit": "", "message": "submit refused (duplicate): already there"},
        {"submit": "not_sent", "message": "throttled_after_retry: the resend was refused"},
    ])
    async def test_a_failure_before_any_send_is_cleaned(self, td, detail):
        attempt = await failed_unsent(td, detail)
        assert await clean(td) == {attempt.id: "empty_once"}
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "trashed"}


class TestATaskTheListDoesNotShowWaits:
    @pytest.mark.parametrize("state", [AttemptState.FAILED, AttemptState.ABANDONED])
    async def test_the_folder_is_kept_and_read_again_later(self, td, state):
        torrent = await td.torrent("[A] Show - 10 [1080p].mkv", length=700)
        attempt = await td.attempt(await td.call("submit", torrent.id))
        await td.session.execute(update(DownloadAttempt).where(DownloadAttempt.id == attempt.id).values(
            state=state, problem=AttemptProblem.TASK_ERROR))
        await td.session.commit()
        task = td.drive.tasks.pop(attempt.pikpak_task_id)
        assert await clean(td) == {attempt.id: "empty_once"}
        first = note_of(await td.attempt(attempt.id)).folder_empty_at
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "task_not_visible"}
        row = await td.attempt(attempt.id)
        assert note_of(row).folder_empty_at == first
        assert note_of(row).folder_check_at == (td.clock.at + CLEANUP_RETRY).isoformat()
        assert not [name for name, _ in td.drive.write_calls if name == "trash"]
        td.clock.tick(minutes=59)
        assert await clean(td) == {}
        td.drive.tasks[attempt.pikpak_task_id] = task
        task.phase = "running"
        td.clock.tick(minutes=1)
        assert await clean(td) == {attempt.id: "task_running"}
        td.drive.tasks.pop(attempt.pikpak_task_id)
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "empty_once"}
        td.clock.tick(days=1)
        assert await clean(td) == {attempt.id: "task_not_visible"}
        assert not [name for name, _ in td.drive.write_calls if name == "trash"]
        td.clock.tick(hours=1)
        assert await clean(td) == {attempt.id: "trashed"}


class TestATrashIsReadBackNeverSentAgainBlindly:
    async def test_a_folder_not_visible_after_the_trash_is_read_again_without_a_second_trash(self, td):
        attempt = await placed(td)
        await clean(td)
        td.clock.tick(days=1)
        td.drive.on_call = lambda name, args: td.drive.blind(args[0]) if name == "trash" else None
        assert await clean(td) == {attempt.id: "trash_unconfirmed"}
        td.drive.on_call = None
        row = await td.attempt(attempt.id)
        assert note_of(row).folder_trashed_at == td.clock.at.isoformat() and note_of(row).folder_cleanup == ""
        td.clock.tick(hours=1)
        assert await clean(td) == {attempt.id: "trashed"}
        assert sum(1 for name, _ in td.drive.write_calls if name == "trash") == 1
        assert note_of(await td.attempt(attempt.id)).folder_trashed_at is None

    async def test_a_trash_whose_answer_was_lost_is_read_back_not_sent_again(self, td):
        attempt = await placed(td)
        await clean(td)
        td.clock.tick(days=1)
        td.drive.fail_next_write("phantom")
        assert await clean(td) == {attempt.id: "drive_error"}
        assert note_of(await td.attempt(attempt.id)).folder_trashed_at is not None
        td.clock.tick(hours=1)
        assert await clean(td) == {attempt.id: "trashed"}
        assert sum(1 for name, _ in td.drive.write_calls if name == "trash") == 1

    async def test_a_read_that_fails_after_the_trash_keeps_the_mark(self, td):
        attempt = await placed(td)
        await clean(td)
        td.clock.tick(days=1)
        real_stat = td.drive.stat
        trashed = []

        async def stat(file_id):
            if trashed:
                raise DriveError("stat timed out")
            return await real_stat(file_id)

        td.drive.on_call = lambda name, args: trashed.append(1) if name == "trash" else None
        td.drive.stat = stat
        assert await clean(td) == {attempt.id: "drive_error"}
        td.drive.stat, td.drive.on_call = real_stat, None
        assert note_of(await td.attempt(attempt.id)).folder_trashed_at is not None
        td.clock.tick(hours=1)
        assert await clean(td) == {attempt.id: "trashed"}
        assert sum(1 for name, _ in td.drive.write_calls if name == "trash") == 1
