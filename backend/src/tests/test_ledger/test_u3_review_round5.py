"""Regressions of the fifth U3 review round (2026-12-03): the four groups
the three seats proved (verify R5 #1-#2, sol R5 P1-1..3 and P2, grok R5
P2), against FakeDrive playing PikPak. Every inbox call runs as a checked
entry under AB_STRICT_MUTATIONS. No test reaches the network."""

from dataclasses import replace

import pytest

from module.domain.ledger_states import AttemptProblem, AttemptState, Placement, Seen
from module.services.downloader.cloud_drive import (
    CONFIRMED_GONE,
    NOT_VISIBLE,
    DriveError,
    FileStat,
)
from module.services.inbox import InboxService, InventoryNote
from tests.fake_drive import Crash, FakeDrive
from tests.inbox_helpers import LIBRARY, Inbox, ledger_session
from tests.test_ledger.test_u3_review_round4 import (
    EP,
    duplicate_while,
    forgets,
    hand_back,
    note_of,
    own_early_failure,
    start,
    waiting_pack,
)


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "round5.db") as session:
        yield Inbox(session)


def partial_walks(ib, monkeypatch):
    """Walks that say they are not full while ``state['partial']``."""
    real = ib.drive.walk
    state = {"partial": True}

    async def walk(folder_id):
        listing = await real(folder_id)
        return replace(listing, exhaustive=False) if state["partial"] else listing

    monkeypatch.setattr(ib.drive, "walk", walk)
    return state


def script_reads(ib, monkeypatch, file_id, reads):
    """The next reads of ``file_id`` answer ``reads`` (``gone``, ``live``,
    ``not_visible``) in turn, then the drive answers; what each read gave
    is kept in the returned list."""
    real = ib.drive.stat
    queue = list(reads)
    seen = []

    async def stat(target):
        found = await real(target)
        if target == file_id and queue:
            kind = queue.pop(0)
            if kind == "gone":
                found = CONFIRMED_GONE
            elif kind == "not_visible":
                found = NOT_VISIBLE
        if target == file_id:
            seen.append(found.seen)
        return found

    monkeypatch.setattr(ib.drive, "stat", stat)
    return seen


async def row_of(ib, attempt_id, file_id):
    return next(f for f in await ib.files(attempt_id) if f.file_id == file_id)


class TestOnlyAFullWalkStartsTheGrace:
    """Verify R5 #1, sol R5 P2: a walk that was not full started a file's
    ten minutes, so the first full walk ten minutes later failed the
    attempt on its first 404."""

    async def test_a_partial_walk_and_a_404_start_no_clock(self, ib, monkeypatch):
        attempt, _, first, _, _ = await waiting_pack(ib)
        walks = partial_walks(ib, monkeypatch)
        ib.drive.omit(first)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {}
        ib.clock.tick(minutes=10)
        walks["partial"] = False
        ib.drive._gone_reads[first] = 3
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {first: ib.clock().isoformat()}
        assert ib.drive.live(first)
        ib.clock.tick(minutes=10)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED

    async def test_a_broken_root_listing_and_a_404_start_no_clock(self, ib):
        attempt, root, first, _, _ = await waiting_pack(ib)
        ib.drive.break_listing(root)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {}
        ib.clock.tick(minutes=11)
        ib.drive.mend_listing(root)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {first: ib.clock().isoformat()}

    async def test_a_partial_walk_keeps_the_clock_a_full_one_started(self, ib, monkeypatch):
        attempt, _, first, _, _ = await waiting_pack(ib)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        started = ib.clock().isoformat()
        walks = partial_walks(ib, monkeypatch)
        ib.clock.tick(minutes=11)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {first: started}
        walks["partial"] = False
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED

    async def test_a_partial_walk_that_sees_the_file_clears_its_clock(self, ib, monkeypatch):
        attempt, _, first, _, _ = await waiting_pack(ib)
        ib.drive.omit(first)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert first in note_of(await ib.attempt(attempt.id)).missing_files_since
        partial_walks(ib, monkeypatch)
        ib.clock.tick(minutes=5)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {}


class TestTheLastReadDecidesTheGoneFailure:
    """Verify R5 #2, sol R5 P1-1, grok R5 P2: the failure's own read of the
    files (``_sightings``) found the trigger file live under the root and
    the attempt still failed, writing the file ``inbox/live``; a
    withdrawal left the file's row ``confirmed_gone``."""

    async def gone_once(self, ib):
        attempt, _, first, second, third = await waiting_pack(ib)
        ib.drive.omit(first)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(minutes=11)
        ib.drive.live(third).mime_type = "video/x-matroska"
        return attempt, first, second

    async def test_live_in_the_failure_read_withdraws_it(self, ib, monkeypatch):
        attempt, first, _ = await self.gone_once(ib)
        reads = script_reads(ib, monkeypatch, first, ["gone", "gone"])
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert reads == [Seen.CONFIRMED_GONE, Seen.CONFIRMED_GONE, Seen.LIVE]
        row = await row_of(ib, attempt.id, first)
        assert (row.placement, row.seen) == (Placement.INBOX, Seen.LIVE)
        note = note_of(await ib.attempt(attempt.id))
        assert note.missing_files_since == {} and "withdrawn" in note.message
        ib.drive.unomit(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE

    async def test_live_in_the_first_read_again_writes_live(self, ib, monkeypatch):
        attempt, first, _ = await self.gone_once(ib)
        reads = script_reads(ib, monkeypatch, first, ["gone"])
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert reads == [Seen.CONFIRMED_GONE, Seen.LIVE]
        row = await row_of(ib, attempt.id, first)
        assert (row.placement, row.seen) == (Placement.INBOX, Seen.LIVE)
        assert row.seen_parent_id == ib.drive.live(first).parent_id

    async def test_not_visible_in_the_failure_read_withdraws_it(self, ib, monkeypatch):
        attempt, first, _ = await self.gone_once(ib)
        script_reads(ib, monkeypatch, first, ["gone", "gone", "not_visible"])
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        row = await row_of(ib, attempt.id, first)
        assert (row.placement, row.seen) == (Placement.INBOX, Seen.NOT_VISIBLE)
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {}

    async def test_gone_in_every_read_still_fails(self, ib, monkeypatch):
        attempt, first, _ = await self.gone_once(ib)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        row = await row_of(ib, attempt.id, first)
        assert (row.placement, row.seen) == (Placement.GONE, Seen.CONFIRMED_GONE)
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.NO_FILES

    async def test_one_trigger_back_keeps_the_others_clock(self, ib, monkeypatch):
        attempt, _, first, second, third = await waiting_pack(ib)
        ib.drive.vanish(second)
        ib.drive.omit(first)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        started = ib.clock().isoformat()
        ib.clock.tick(minutes=11)
        script_reads(ib, monkeypatch, first, ["gone", "gone"])
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {second: started}
        rows = {f.file_id: (f.placement, f.seen) for f in await ib.files(attempt.id)}
        assert rows[first] == (Placement.INBOX, Seen.LIVE)
        assert rows[second] == (Placement.INBOX, Seen.CONFIRMED_GONE)

    @pytest.mark.parametrize("gone_reads", [1, 2, 3])
    async def test_a_failure_never_writes_its_trigger_live(self, ib, gone_reads):
        attempt, first, _ = await self.gone_once(ib)
        ib.drive._gone_reads[first] = gone_reads
        state = await ib.call("reinventory", attempt.id)
        row = await row_of(ib, attempt.id, first)
        if state is AttemptState.FAILED:
            assert (row.placement, row.seen) == (Placement.GONE, Seen.CONFIRMED_GONE)
        else:
            assert (row.placement, row.seen) == (Placement.INBOX, Seen.LIVE)
        assert (state is AttemptState.FAILED) is (gone_reads == 3)


async def foreign_in_my_pack(ib):
    """A task of My Pack whose root is live there, failed."""
    torrent = await ib.torrent(EP, length=700)
    my_pack = ib.drive.put_folder("", "My Pack")
    foreign = await ib.drive.submit(torrent.url, my_pack)
    root = ib.drive._add(my_pack, EP, is_folder=False, size=700, file_id=foreign.root_file_id)
    ib.drive.fail_task(foreign.task_id)
    return torrent, foreign.task_id, root


async def drop_unproven(ib, torrent, task_id, root):
    """An attempt the drive hands ``task_id`` while its root reads 404."""
    ib.drive._gone_reads[root] = 2
    hand_back(ib, task_id)
    attempt = await start(ib, torrent)
    assert await ib.call("advance", attempt.id) is AttemptState.FAILED
    failed = await ib.attempt(attempt.id)
    assert note_of(failed).dropped_task == task_id and not note_of(failed).proven_foreign
    return failed


class TestAForeignProofHoldsForTheAccount:
    """Sol R5 P1-2: attempt A proved task T someone else's, but attempt B
    that let go of the same T still offered it and forgot it; and the first
    answer whose root reads outside the folder kept no proof at all."""

    async def test_another_attempt_never_forgets_a_proven_task(self, ib, monkeypatch):
        torrent, task_id, root = await foreign_in_my_pack(ib)
        a = await drop_unproven(ib, torrent, task_id, root)
        b = await drop_unproven(ib, torrent, task_id, root)
        assert not await ib.call("forget_unverified_task", a.id)
        assert note_of(await ib.attempt(a.id)).proven_foreign
        ib.drive.vanish(root)
        duplicate_while(ib, monkeypatch, task_id)
        retry = await start(ib, torrent)
        assert "unverified_dropped_task" not in note_of(retry).message
        reads = len(ib.drive.calls)
        assert not await ib.call("forget_unverified_task", b.id)
        assert len(ib.drive.calls) == reads
        assert note_of(await ib.attempt(b.id)).proven_foreign
        assert forgets(ib) == [] and task_id in ib.drive.tasks

    async def test_the_first_answer_outside_the_folder_keeps_the_proof(self, ib):
        torrent, task_id, root = await foreign_in_my_pack(ib)
        hand_back(ib, task_id)
        first = await start(ib, torrent)
        assert first.state is AttemptState.FAILED
        note = note_of(first)
        assert (note.dropped_task, note.dropped_root, note.proven_foreign) == (task_id, root, True)
        later = await drop_unproven(ib, torrent, task_id, root)
        ib.drive.vanish(root)
        reads = len(ib.drive.calls)
        assert not await ib.call("forget_unverified_task", later.id)
        assert len(ib.drive.calls) == reads
        assert await ib.call("list_forgettable_error_tasks") == []
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [] and task_id in ib.drive.tasks

    async def test_a_task_two_attempts_let_go_of_is_offered_once(self, ib, monkeypatch):
        torrent, task_id, root = await foreign_in_my_pack(ib)
        a = await drop_unproven(ib, torrent, task_id, root)
        await drop_unproven(ib, torrent, task_id, root)
        duplicate_while(ib, monkeypatch, task_id)
        retry = await start(ib, torrent)
        message = note_of(retry).message
        assert message.count("unverified_dropped_task") == 1 and f"forget_unverified_task({a.id})" in message


async def lost_reply(ib, monkeypatch):
    """A send PikPak took while its answer was lost; the task failed before
    it named a root, so no attempt finds it, and every later send of the
    hash is refused as a duplicate."""
    torrent = await ib.torrent(EP, length=700)
    real = ib.drive.submit

    async def reply_lost(url, folder_id):
        ib.drive.submit = real
        await real(url, folder_id)
        raise DriveError("PikPak POST files: the reply timed out")

    ib.drive.submit = reply_lost
    first = await start(ib, torrent)
    assert first.state is AttemptState.SUBMITTING and note_of(first).submit == "uncertain"
    (task_id,) = ib.drive.tasks
    ib.drive.tasks[task_id].root_file_id = None
    ib.drive.fail_task(task_id, "torrent has no seeds")
    ib.clock.tick(minutes=31)
    await ib.call("run_once")
    first = await ib.attempt(first.id)
    assert first.state is AttemptState.FAILED and note_of(first).message.startswith("submit_outcome_unknown")
    duplicate_while(ib, monkeypatch, task_id)
    return torrent, first, task_id


class TestTheOwnerForgetsAFailedTaskNoAttemptKnows:
    """Sol R5 P1-3: a send PikPak took and whose answer was lost, its task
    failing before it named a root, left every later send refused as a
    duplicate, and no attempt named the task for the owner to forget."""

    async def test_the_owner_lists_forgets_and_sends_again(self, ib, monkeypatch):
        torrent, first, task_id = await lost_reply(ib, monkeypatch)
        retry = await start(ib, torrent)
        assert (retry.state, retry.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        message = note_of(retry).message
        assert f"submit_outcome_unknown of attempt {first.id}" in message
        assert "list_forgettable_error_tasks()" in message and "forget_error_task_by_id(task_id)" in message
        listed = await ib.call("list_forgettable_error_tasks")
        assert [t.task_id for t in listed] == [task_id]
        assert await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [task_id]
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [task_id]

    async def test_a_crash_after_the_drive_forgot_it(self, ib, monkeypatch):
        torrent, _, task_id = await lost_reply(ib, monkeypatch)
        ib.drive.crash_after(2)
        with pytest.raises(Crash):
            await ib.call("forget_error_task_by_id", task_id)
        assert task_id not in ib.drive.tasks
        ib.service = InboxService(ib.session, ib.drive, library_path=LIBRARY, fetcher=ib.fetch, now_fn=ib.clock)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert await ib.call("list_forgettable_error_tasks") == []
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING
        assert forgets(ib) == [task_id]

    @pytest.mark.parametrize("case", ["running", "complete", "missing", "unreadable", "blank"])
    async def test_a_task_not_in_error_is_refused(self, ib, monkeypatch, case):
        _, _, task_id = await lost_reply(ib, monkeypatch)
        target = task_id
        if case == "running":
            ib.drive.start_task(task_id)
        elif case == "complete":
            ib.drive.tasks[task_id].phase = "complete"
        elif case == "missing":
            del ib.drive.tasks[task_id]
        elif case == "blank":
            target = "  "
        else:
            async def unreadable(_task_id):
                raise DriveError("task list timed out")

            monkeypatch.setattr(ib.drive, "task", unreadable)
        assert not await ib.call("forget_error_task_by_id", target)
        assert forgets(ib) == []

    @pytest.mark.parametrize("where", ["live_in_inbox", "live_outside", "not_visible", "trashed_outside"])
    async def test_a_root_that_is_not_gone_is_refused(self, ib, monkeypatch, where):
        _, first, task_id = await lost_reply(ib, monkeypatch)
        root = ib.drive.new_id("F")
        ib.drive.tasks[task_id].root_file_id = root
        if where == "live_in_inbox":
            ib.drive._add(first.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
        elif where == "not_visible":
            ib.drive._add(first.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
            ib.drive.blind(root)
        else:
            my_pack = ib.drive.put_folder("", "My Pack")
            ib.drive._add(my_pack, EP, file_id=root, is_folder=False, size=700)
            if where == "trashed_outside":
                await ib.drive.trash(root)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [] and task_id in ib.drive.tasks

    @pytest.mark.parametrize("where", ["gone", "trashed_in_inbox", "trashed_no_parent"])
    async def test_a_root_gone_or_trashed_from_the_inbox_is_forgotten(self, ib, monkeypatch, where):
        _, first, task_id = await lost_reply(ib, monkeypatch)
        root = ib.drive.new_id("F")
        ib.drive.tasks[task_id].root_file_id = root
        if where != "gone":
            ib.drive._add(first.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
            await ib.drive.trash(root)
        if where == "trashed_no_parent":
            real = ib.drive.stat

            async def no_parent(file_id):
                found = await real(file_id)
                return FileStat(Seen.TRASHED) if file_id == root else found

            monkeypatch.setattr(ib.drive, "stat", no_parent)
        assert await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [task_id]

    async def test_a_held_task_is_refused_and_never_listed(self, ib, monkeypatch):
        torrent, task_id = await own_held_error(ib)
        assert await ib.call("list_forgettable_error_tasks") == []
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == []

    async def test_a_root_live_outside_marks_the_attempt_that_let_go(self, ib):
        _, failed, task_id = await own_early_failure(ib)
        my_pack = ib.drive.put_folder("", "My Pack")
        ib.drive._add(my_pack, EP, file_id=note_of(failed).dropped_root, is_folder=False, size=700)
        assert [t.task_id for t in await ib.call("list_forgettable_error_tasks")] == [task_id]
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert note_of(await ib.attempt(failed.id)).proven_foreign
        assert await ib.call("list_forgettable_error_tasks") == []
        assert forgets(ib) == []

    async def test_forgetting_clears_the_attempt_that_let_go(self, ib):
        _, failed, task_id = await own_early_failure(ib)
        assert await ib.call("forget_error_task_by_id", task_id)
        note = note_of(await ib.attempt(failed.id))
        assert (note.dropped_task, note.forgotten_task) == (None, task_id)
        assert not await ib.call("forget_unverified_task", failed.id)
        assert forgets(ib) == [task_id]

    async def test_a_list_that_cannot_be_read_raises(self, ib, monkeypatch):
        async def unreadable():
            raise DriveError("PikPak could not list tasks: HTTP 503")

        monkeypatch.setattr(ib.drive, "list_tasks", unreadable)
        with pytest.raises(DriveError):
            await ib.call("list_forgettable_error_tasks")


async def own_held_error(ib):
    """A downloading attempt whose task reads ``error`` and is still held."""
    torrent = await ib.torrent(EP, length=700)
    attempt = await start(ib, torrent)
    ib.drive.tasks[attempt.pikpak_task_id].phase = "error"
    return torrent, attempt.pikpak_task_id
