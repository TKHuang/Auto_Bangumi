"""A crash after any await of a submit or an inventory: the next pass
converges to one task per attempt and one ledger row per file.

``FakeDrive.crash_after(n)`` kills the process right after the n-th drive
call took effect; a submit makes four (``ensure_folder``,
``create_child_folder``, ``children``, ``submit``). The "restart" is a new
``InboxService`` on the same database."""

import pytest

from module.domain.ledger_states import AttemptProblem, AttemptState
from module.services.attempt_note import InventoryNote
from module.services.inbox import RESUBMIT_COOLDOWN, InboxService
from tests.fake_drive import Crash
from tests.inbox_helpers import LIBRARY, Inbox, ledger_session

EP11 = "[A] Show - 11 [1080p].mkv"


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "recovery.db") as session:
        yield Inbox(session)


def restart(ib: Inbox) -> None:
    ib.service = InboxService(ib.session, ib.drive, library_path=LIBRARY, fetcher=ib.fetch, now_fn=ib.clock)


async def crashed_submit(ib: Inbox, calls: int):
    torrent = await ib.torrent(EP11, length=700)
    ib.drive.crash_after(calls)
    with pytest.raises(Crash):
        await ib.call("submit", torrent.id)
    await ib.session.rollback()
    restart(ib)
    (attempt,) = await ib.attempts()
    return torrent, attempt


def folders_named(ib: Inbox, name: str) -> list[str]:
    return [n.file_id for n in ib.drive.nodes.values() if n.is_folder and n.name == name]


async def finish_and_complete(ib: Inbox, attempt_id: int) -> None:
    attempt = await ib.attempt(attempt_id)
    ib.drive.finish_task(attempt.pikpak_task_id, {EP11: (700, "video/x-matroska")})
    assert await ib.call("advance", attempt_id) is AttemptState.COMPLETE
    assert len(await ib.files(attempt_id)) == 1


class TestSubmitCrashes:
    @pytest.mark.parametrize("calls", [1, 2, 3], ids=["after_ensure_folder", "after_create_folder",
                                                      "after_listing_folder"])
    async def test_a_crash_before_the_submit_sends_once_on_recovery(self, ib, calls):
        _, attempt = await crashed_submit(ib, calls)
        assert attempt.state is AttemptState.SUBMITTING and attempt.pikpak_task_id is None
        assert ib.drive.tasks == {}
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert attempt.state is AttemptState.DOWNLOADING
        assert len(ib.drive.tasks) == 1 and attempt.pikpak_task_id in ib.drive.tasks
        assert folders_named(ib, str(attempt.id)) == [attempt.inbox_folder_id]
        await ib.call("recover_submitting")
        assert len(ib.drive.tasks) == 1
        await finish_and_complete(ib, attempt.id)

    async def test_a_crash_after_the_submit_finds_the_task_again_and_never_sends_twice(self, ib):
        _, attempt = await crashed_submit(ib, 4)
        assert attempt.state is AttemptState.SUBMITTING and attempt.inbox_folder_id is not None
        (task_id,) = ib.drive.tasks
        await ib.call("recover_submitting")
        assert (await ib.attempt(attempt.id)).state is AttemptState.SUBMITTING
        ib.clock.tick(minutes=5)
        ib.drive.finish_task(task_id, {EP11: (700, "video/x-matroska")})
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert (attempt.state, attempt.pikpak_task_id) == (AttemptState.DOWNLOADING, task_id)
        assert list(ib.drive.tasks) == [task_id]
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE

    async def test_a_submit_the_drive_refused_for_now_is_sent_again_only_after_the_cooldown(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive._write_failures[:] = [None, None, "throttled"]
        attempt_id = await ib.call("submit", torrent.id)
        attempt = await ib.attempt(attempt_id)
        assert (attempt.state, InventoryNote.read(attempt.problem_detail).submit) == (AttemptState.SUBMITTING,
                                                                                       "not_sent")
        assert ib.drive.tasks == {}
        await ib.call("recover_submitting")
        assert ib.drive.tasks == {}
        ib.clock.tick(seconds=RESUBMIT_COOLDOWN.total_seconds() + 1)
        await ib.call("recover_submitting")
        assert len(ib.drive.tasks) == 1
        assert (await ib.attempt(attempt_id)).state is AttemptState.DOWNLOADING

    async def test_a_submit_of_unknown_outcome_is_never_sent_again_and_fails_after_the_patience(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive._write_failures[:] = [None, None, "noop"]
        attempt_id = await ib.call("submit", torrent.id)
        attempt = await ib.attempt(attempt_id)
        assert (attempt.state, InventoryNote.read(attempt.problem_detail).submit) == (AttemptState.SUBMITTING,
                                                                                       "uncertain")
        for minutes in (11, 10, 8):
            ib.clock.tick(minutes=minutes)
            await ib.call("recover_submitting")
            assert (await ib.attempt(attempt_id)).state is AttemptState.SUBMITTING
        ib.clock.tick(minutes=2)
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt_id)
        assert (attempt.state, attempt.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        assert "submit_outcome_unknown" in InventoryNote.read(attempt.problem_detail).message
        assert [name for name, _ in ib.drive.write_calls].count("submit") == 1
        assert await ib.call("submit", torrent.id) not in (None, attempt_id)

    async def test_two_tasks_in_one_folder_fail_the_attempt_for_the_owner(self, ib):
        torrent, attempt = await crashed_submit(ib, 4)
        (first,) = ib.drive.tasks
        second = await ib.drive.submit(torrent.url, attempt.inbox_folder_id)
        ib.drive.finish_task(first, {EP11: 700})
        ib.drive.finish_task(second.task_id, {"[A] Show - 11 [1080p] (2).mkv": 700})
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert (attempt.state, attempt.problem, attempt.pikpak_task_id) == (
            AttemptState.FAILED, AttemptProblem.UNMATCHED_FILES, None)
        assert len(ib.drive.tasks) == 2

    async def test_files_and_no_task_in_the_folder_are_never_sent_over(self, ib):
        _, attempt = await crashed_submit(ib, 3)
        ib.drive.put_file(attempt.inbox_folder_id, "owner.mkv")
        ib.clock.tick(hours=1)
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert (attempt.state, attempt.problem) == (AttemptState.SUBMITTING, AttemptProblem.UNMATCHED_FILES)
        assert InventoryNote.read(attempt.problem_detail).foreign == ["owner.mkv"]
        assert ib.drive.tasks == {}

    async def test_a_folder_listed_in_part_is_never_sent_into(self, ib):
        _, attempt = await crashed_submit(ib, 3)
        ib.drive.break_listing(attempt.inbox_folder_id)
        await ib.call("recover_submitting")
        assert ib.drive.tasks == {}

    async def test_a_task_in_the_folder_before_any_send_is_never_taken(self, ib):
        """TLC's first ``OneAttemptOneTask`` trace (LedgerInventory): a crash
        after the folder was listed, then someone else's download in it.
        ``next_check_at`` is set before every send, so with none it is not
        this attempt's task."""
        torrent, attempt = await crashed_submit(ib, 3)
        assert attempt.next_check_at is None
        other = await ib.drive.submit(torrent.url, attempt.inbox_folder_id)
        ib.drive.finish_task(other.task_id, {EP11: 700})
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert (attempt.state, attempt.problem, attempt.pikpak_task_id) == (
            AttemptState.SUBMITTING, AttemptProblem.UNMATCHED_FILES, None)
        assert "before any submit" in InventoryNote.read(attempt.problem_detail).message

    async def test_a_folder_made_before_the_crash_that_now_holds_a_file_is_never_sent_into(self, ib):
        _, attempt = await crashed_submit(ib, 2)
        (folder,) = folders_named(ib, str(attempt.id))
        ib.drive.put_file(folder, "owner.mkv")
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert attempt.inbox_folder_id == folder and ib.drive.tasks == {}


def crash_on(ib: Inbox, method: str, nth: int = 1) -> None:
    """Kill the process just before the ``nth`` call of ``method``."""
    seen = {"n": 0}

    def hook(name, _args):
        if name == method:
            seen["n"] += 1
            if seen["n"] == nth:
                ib.drive.on_call = None
                raise Crash(f"crashed at {method}")

    ib.drive.on_call = hook


class TestInventoryCrashes:
    FILES = {"Show - 11.mkv": 700, "Show - 11.ass": 5, "Show - 11 NCOP.mkv": 300}

    async def finished(self, ib):
        torrent = await ib.torrent("[A] Show 11", self.FILES)
        attempt_id = await ib.call("submit", torrent.id)
        attempt = await ib.attempt(attempt_id)
        ib.drive.finish_task(attempt.pikpak_task_id, self.FILES, root_name="[A] Show 11")
        return attempt

    @pytest.mark.parametrize("method,nth", [("task", 1), ("stat", 1), ("walk", 1)])
    async def test_a_crash_at_any_read_converges_on_the_next_pass(self, ib, method, nth):
        attempt = await self.finished(ib)
        crash_on(ib, method, nth)
        with pytest.raises(Crash):
            await ib.call("advance", attempt.id)
        await ib.session.rollback()
        restart(ib)
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        assert len(await ib.files(attempt.id)) == 3

    async def test_a_crash_while_recording_leaves_nothing_and_the_rerun_records_each_file_once(self, ib):
        attempt_id = (await self.finished(ib)).id
        real = ib.service.repo.record_file
        calls = {"n": 0}

        async def dies_on_the_second(**kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise Crash("crashed while recording")
            return await real(**kw)

        ib.service.repo.record_file = dies_on_the_second
        with pytest.raises(Crash):
            await ib.call("advance", attempt_id)
        restart(ib)
        assert await ib.files(attempt_id) == []
        assert (await ib.attempt(attempt_id)).state is AttemptState.INVENTORYING
        assert await ib.call("advance", attempt_id) is AttemptState.COMPLETE
        assert await ib.call("reinventory", attempt_id) is AttemptState.COMPLETE
        files = await ib.files(attempt_id)
        assert sorted(f.manifest_index for f in files) == [0, 1, 2]
        assert len({f.file_id for f in files}) == 3

    async def test_a_waiting_inventory_run_again_never_records_a_file_twice(self, ib):
        attempt = await self.finished(ib)
        root = (await ib.attempt(attempt.id)).root_file_id
        hidden = ib.drive._child_named(root, "Show - 11 NCOP.mkv")
        ib.drive.omit(hidden)
        for _ in range(3):
            assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert len(await ib.files(attempt.id)) == 2
        ib.drive.unomit(hidden)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        assert len(await ib.files(attempt.id)) == 3
