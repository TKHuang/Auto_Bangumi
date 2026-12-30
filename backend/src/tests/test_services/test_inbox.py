"""InboxService: a submit into its own inbox folder, and the download
checked the way PikPak answered the 2026-12-03 probe: a new task's file is
404 for a moment, and the task list lags the file by 1–2 minutes. Every
call runs as a checked entry under AB_STRICT_MUTATIONS."""

import pytest

from module.domain.inbox_paths import InboxPathError
from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    FileKind,
    ManifestSource,
    Placement,
)
from module.services.attempt_note import InventoryNote
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import InboxService
from tests.fake_drive import FakeDrive
from tests.inbox_helpers import INBOX, LIBRARY, Inbox, ledger_session

EP11 = "[A] Show - 11 [1080p].mkv"


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "inbox.db") as session:
        yield Inbox(session)


async def submitted(ib, name=EP11, files=None, **kw):
    torrent = await ib.torrent(name, files, **kw)
    attempt_id = await ib.call("submit", torrent.id)
    return torrent, await ib.attempt(attempt_id)


def test_the_inbox_is_never_in_the_library():
    with pytest.raises(InboxPathError):
        InboxService(None, FakeDrive(), library_path=LIBRARY, inbox=f"{LIBRARY}/inbox")
    assert InboxService(None, FakeDrive(), library_path=LIBRARY).inbox == INBOX


class TestSubmit:
    async def test_a_submit_makes_the_attempts_own_folder_and_records_its_task(self, ib):
        torrent, attempt = await submitted(ib, length=700)
        assert attempt.state is AttemptState.DOWNLOADING
        assert ib.drive.path_of(attempt.inbox_folder_id) == f"{INBOX}/a/{attempt.id}"
        task = ib.drive.tasks[attempt.pikpak_task_id]
        assert (task.parent_id, task.url) == (attempt.inbox_folder_id, f"magnet:?xt=urn:btih:{torrent.hash}")
        assert attempt.root_file_id == task.root_file_id
        assert [name for name, _ in ib.drive.write_calls] == ["ensure_folder", "create_child_folder", "submit"]
        assert (await ib.repo.manifest(attempt.info_hash))[0] is ManifestSource.TORRENT_FILE

    async def test_no_second_live_attempt_and_no_attempt_without_a_hash(self, ib):
        torrent, _ = await submitted(ib)
        assert await ib.call("submit", torrent.id) is None
        torrent.hash = None
        await ib.session.commit()
        assert await ib.call("submit", torrent.id) is None
        assert await ib.call("submit", 999) is None
        assert len(ib.drive.tasks) == 1

    async def test_a_failed_manifest_fetch_never_stops_the_submit_and_is_fetched_at_inventory(self, ib):
        ib.fail_fetch = True
        _, attempt = await submitted(ib, length=700)
        assert attempt.state is AttemptState.DOWNLOADING
        assert await ib.repo.manifest(attempt.info_hash) is None
        ib.fail_fetch = False
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: (700, "video/x-matroska")})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        assert len(ib.fetches) == 2

    async def test_a_refused_submit_leaves_the_attempt_submitting(self, ib):
        ib.drive.fail_next_write("refuse")
        torrent = await ib.torrent(EP11)
        attempt_id = await ib.call("submit", torrent.id)
        assert (await ib.attempt(attempt_id)).state is AttemptState.SUBMITTING
        assert ib.drive.tasks == {}


class TestDownloadAsPikPakAnswers:
    async def test_a_new_tasks_root_404_twice_is_still_downloading_then_it_is_inventoried(self, ib):
        _, attempt = await submitted(ib, length=700)
        ib.drive.start_task(attempt.pikpak_task_id)
        for _ in range(2):
            assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
            row = await ib.attempt(attempt.id)
            assert (row.state, row.problem) == (AttemptState.DOWNLOADING, None)
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: (700, "video/x-matroska")})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        files = await ib.files(attempt.id)
        assert [(f.file_id, f.kind, f.placement) for f in files] == [
            (attempt.root_file_id, FileKind.VIDEO, Placement.INBOX)]

    async def test_a_finished_root_that_still_reads_404_waits_and_is_never_failed(self, ib):
        _, attempt = await submitted(ib, length=700)
        ib.drive.gone_after_finish = 2
        ib.drive.stale_task_reads = 2
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 700})
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        assert (await ib.attempt(attempt.id)).problem is None
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE

    async def test_a_task_list_three_reads_behind_never_holds_up_a_finished_file(self, ib):
        _, attempt = await submitted(ib, length=700)
        ib.drive.start_task(attempt.pikpak_task_id)
        ib.drive.stale_task_reads = 3
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: (700, "video/x-matroska")})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        assert ib.drive._stale[attempt.pikpak_task_id][0] == 1

    async def test_a_folder_download_the_task_list_still_runs_is_done_by_its_full_listing(self, ib):
        files = {"Show - 11.mkv": 700, "Show - 11.ass": 5}
        _, attempt = await submitted(ib, "[A] Show 11", files)
        ib.drive.start_task(attempt.pikpak_task_id)
        ib.drive.stale_task_reads = 5
        ib.drive.finish_task(attempt.pikpak_task_id, files, root_name="[A] Show 11")
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        assert sorted(f.source_rel_path for f in await ib.files(attempt.id)) == [
            "[A] Show 11/Show - 11.ass", "[A] Show 11/Show - 11.mkv"]

    async def test_a_folder_with_a_file_still_downloading_waits(self, ib):
        files = {"Show - 11.mkv": 700}
        _, attempt = await submitted(ib, "[A] Show 11", files)
        ib.drive.stale_task_reads = 5
        root = ib.drive.finish_task(attempt.pikpak_task_id, files, root_name="[A] Show 11")
        video = ib.drive._child_named(root, "Show - 11.mkv")
        ib.drive.nodes[video].complete = False
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING

    async def test_a_task_in_error_fails_the_attempt(self, ib):
        _, attempt = await submitted(ib)
        task_id = attempt.pikpak_task_id
        ib.drive.fail_task(task_id, "torrent has no seeds")
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.TASK_ERROR
        note = InventoryNote.read(row.problem_detail)
        assert note.message.startswith("torrent has no seeds")
        assert (row.pikpak_task_id, note.dropped_task) == (None, task_id)

    async def test_a_root_file_outside_the_folder_fails_the_attempt_and_is_never_recorded(self, ib):
        _, attempt = await submitted(ib, length=700)
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 700})
        elsewhere = ib.drive.put_folder("", "My Pack")
        ib.drive.nodes[attempt.root_file_id].parent_id = elsewhere
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.UNMATCHED_FILES
        assert await ib.files(attempt.id) == []

    async def test_a_drive_error_leaves_the_attempt_for_the_next_pass(self, ib):
        _, attempt = await submitted(ib)

        async def broken(_task_id):
            raise DriveError("tasks unreadable")

        ib.drive.task = broken
        await ib.call("run_once")
        assert (await ib.attempt(attempt.id)).state is AttemptState.DOWNLOADING


class TestTheGuard:
    async def test_a_drive_change_outside_the_lane_fails_the_checked_entry(self, ib):
        from module.concurrency.mutation import MutationOutsideLock, checked_entry

        with checked_entry("bare"), pytest.raises(MutationOutsideLock):
            await ib.drive.ensure_folder(f"{INBOX}/a")

    async def test_every_service_call_keeps_the_queue_and_lane_rules(self, ib):
        _, attempt = await submitted(ib, length=700)
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 700})
        await ib.call("run_once")
        assert (await ib.attempt(attempt.id)).state is AttemptState.COMPLETE
