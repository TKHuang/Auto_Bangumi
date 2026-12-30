"""A download whose PikPak task is gone never holds its torrent for good
(prod attempt 1041, 2026-12-13: the owner removed the offline task, the
root never landed, and the attempt stayed ``downloading`` with no log, no
Needs you item and no way to abandon it, so the episode could never be
downloaded again).

``_check_download`` starts a clock (``task_unseen_since``) when the task
list leaves out the task while its root is not live in the folder, or is
live there but not ready for inventory (a partial file, a folder short of
its files); a listed task or a root ready in the folder stops it.
``TASK_GONE_PATIENCE`` later, with the root not live and a full walk of
the folder holding no file, the
attempt fails ``task_gone`` and its torrent's one live slot
(``uq_attempt_live``) is free. With a file in the folder, or a walk that
is not full, or a partial root, it stays ``downloading`` with the problem
``task_gone`` and
Needs you offers Abandon, which a ``downloading`` attempt now takes. A task
never proven the attempt's own is dropped into the note and never
forgotten, and the cleanup never trashes such a folder."""

from datetime import timedelta

import pytest

from module.concurrency.mutation import checked_entry
from module.domain.ledger_states import AttemptProblem, AttemptState
from module.services import ledger_center
from module.services.attempt_note import InventoryNote
from module.services.attempt_note import moment as _moment
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import TASK_GONE_PATIENCE
from module.services.ledger_center import AnswerItem, AttemptActions, answer_many
from module.services.ledger_ops import Result
from tests.inbox_helpers import Inbox, ledger_session

EP49 = "[A] Show - 49 [1080p].mkv"
FOLDER = "[A] Show - 49 [1080p]"
PATIENCE = TASK_GONE_PATIENCE.total_seconds()


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "deadend.db") as session:
        yield Inbox(session)


async def downloading(ib, name=EP49, files=None):
    torrent = await ib.torrent(name, files, length=None if files else 700)
    attempt_id = await ib.call("submit", torrent.id)
    attempt = await ib.attempt(attempt_id)
    assert attempt.state is AttemptState.DOWNLOADING
    assert not note_of(attempt).root_verified
    return torrent, attempt


def note_of(row):
    return InventoryNote.read(row.problem_detail)


def calls(ib, name):
    return [args for op, args in ib.drive.write_calls if op == name]


async def advance(ib, attempt_id):
    return await ib.call("advance", attempt_id)


async def abandon(ib, attempt_id):
    actions = AttemptActions(ib.session, ib.service, tidy=None)
    with checked_entry("needs-you: abandon"):
        return await actions.abandon(attempt_id)


async def attention(ib):
    result = await ledger_center.attention(ib.session)
    await ib.session.commit()
    return result


def land_root(ib, attempt, *, complete=False, size=300):
    """The task's root file appears in the attempt's folder (still downloading by default)."""
    ib.drive._add(attempt.inbox_folder_id, EP49, file_id=attempt.root_file_id, is_folder=False, size=size,
                  complete=complete)


async def partly_landed(ib, kind):
    """A download whose root lands in the attempt's folder not ready for
    inventory: a partial file (``partial_file``), or the folder of a
    folder torrent holding its one video still partial (``folder_short``).
    Returns the torrent, the attempt and the IDs of what landed."""
    if kind == "partial_file":
        torrent, attempt = await downloading(ib)
        land_root(ib, attempt, size=700)
        return torrent, attempt, {attempt.root_file_id}
    torrent, attempt = await downloading(ib, FOLDER, {EP49: 300})
    folder = ib.drive._add(attempt.inbox_folder_id, FOLDER, file_id=attempt.root_file_id, is_folder=True)
    return torrent, attempt, {folder, ib.drive.put_file(folder, EP49, size=300, complete=False)}


def complete_all(ib, file_ids):
    for file_id in file_ids:
        ib.drive.nodes[file_id].complete = True


async def task_gone_long(ib, attempt):
    """The owner removed the task; the clock starts, then its patience runs out."""
    del ib.drive.tasks[attempt.pikpak_task_id]
    assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
    ib.clock.tick(seconds=PATIENCE + 1)


class TestAGoneTaskEndsTheDownload:
    @pytest.mark.parametrize("root", ["confirmed_gone", "not_visible", "trashed_in_folder"])
    async def test_the_attempt_fails_task_gone_after_its_patience_with_an_empty_folder(self, ib, root):
        torrent, attempt = await downloading(ib)
        task_id, root_id = attempt.pikpak_task_id, attempt.root_file_id
        if root == "trashed_in_folder":
            land_root(ib, attempt)
            await ib.drive.trash(root_id)
        del ib.drive.tasks[task_id]
        if root == "not_visible":
            ib.drive.blind(root_id, times=10)

        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        first = await ib.attempt(attempt.id)
        assert _moment(note_of(first).task_unseen_since) == ib.clock()
        assert first.problem is None
        ib.clock.tick(seconds=PATIENCE - 60)
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        assert (await ib.attempt(attempt.id)).problem is None
        ib.clock.tick(seconds=120)

        assert await advance(ib, attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.TASK_GONE
        assert (row.pikpak_task_id, row.root_file_id) == (None, None)
        note = note_of(row)
        assert (note.dropped_task, note.dropped_root) == (task_id, root_id)
        assert note.message.startswith("task_gone")
        assert calls(ib, "forget_task") == []
        assert await ib.repo.live_attempt(torrent.id) is None

    async def test_the_torrent_can_be_downloaded_again_in_a_new_attempt(self, ib):
        torrent, attempt = await downloading(ib)
        await task_gone_long(ib, attempt)
        assert await advance(ib, attempt.id) is AttemptState.FAILED

        again = await ib.call("submit", torrent.id)

        assert again is not None and again != attempt.id
        assert (await ib.attempt(again)).state is AttemptState.DOWNLOADING

    async def test_a_failed_task_gone_attempt_shows_under_needs_you_with_abandon(self, ib):
        _, attempt = await downloading(ib)
        await task_gone_long(ib, attempt)
        await advance(ib, attempt.id)

        (item,) = (await attention(ib))["attempts"]

        assert (item["state"], item["problem"], item["actions"]) == ("failed", "task_gone", ["abandon"])

    async def test_a_proven_task_whose_root_and_task_are_removed_keeps_its_task(self, ib):
        """The root was read in the folder (``root_verified``), then the
        owner removed the task and its file: the attempt ends the same way,
        and the task stays the attempt's (a retry may forget it)."""
        _, attempt = await downloading(ib)
        land_root(ib, attempt)
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        assert note_of(await ib.attempt(attempt.id)).root_verified
        ib.drive.vanish(attempt.root_file_id)
        await task_gone_long(ib, attempt)

        assert await advance(ib, attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert (row.problem, row.pikpak_task_id, note_of(row).dropped_task) == (
            AttemptProblem.TASK_GONE, attempt.pikpak_task_id, None)


class TestTheClockStopsWhenTheTaskIsThere:
    async def test_a_task_listed_again_stops_the_clock(self, ib):
        _, attempt = await downloading(ib)
        task = ib.drive.tasks.pop(attempt.pikpak_task_id)
        await advance(ib, attempt.id)
        assert note_of(await ib.attempt(attempt.id)).task_unseen_since is not None
        ib.clock.tick(seconds=PATIENCE - 60)
        ib.drive.tasks[task.task_id] = task

        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        assert note_of(await ib.attempt(attempt.id)).task_unseen_since is None
        ib.clock.tick(seconds=120)
        del ib.drive.tasks[task.task_id]
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        row = await ib.attempt(attempt.id)
        assert (row.problem, _moment(note_of(row).task_unseen_since)) == (None, ib.clock())

    async def test_a_complete_root_in_the_folder_still_goes_to_inventory(self, ib):
        _, attempt = await downloading(ib)
        del ib.drive.tasks[attempt.pikpak_task_id]
        await advance(ib, attempt.id)
        ib.clock.tick(seconds=PATIENCE + 1)
        land_root(ib, attempt, complete=True)

        assert await advance(ib, attempt.id) in (AttemptState.INVENTORYING, AttemptState.COMPLETE)

    @pytest.mark.parametrize("kind", ["partial_file", "folder_short"])
    async def test_a_partial_root_that_completes_clears_task_gone_and_goes_to_inventory(self, ib, kind):
        _, attempt, files = await partly_landed(ib, kind)
        await task_gone_long(ib, attempt)
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.TASK_GONE
        complete_all(ib, files)

        assert await advance(ib, attempt.id) is AttemptState.COMPLETE
        assert (await ib.attempt(attempt.id)).problem is None
        assert (await attention(ib))["attempts"] == []

    @pytest.mark.parametrize("kind", ["partial_file", "folder_short"])
    async def test_a_task_listed_again_clears_task_gone_over_a_partial_root(self, ib, kind):
        _, attempt, _ = await partly_landed(ib, kind)
        task = ib.drive.tasks[attempt.pikpak_task_id]
        await task_gone_long(ib, attempt)
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.TASK_GONE
        ib.drive.tasks[task.task_id] = task

        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        row = await ib.attempt(attempt.id)
        assert (row.problem, note_of(row).task_unseen_since, note_of(row).message) == (None, None, "")
        assert (await attention(ib))["attempts"] == []

    async def test_a_listed_task_clears_an_earlier_task_gone_stop(self, ib):
        _, attempt = await downloading(ib)
        task = ib.drive.tasks[attempt.pikpak_task_id]
        ib.drive.put_file(attempt.inbox_folder_id, "owner.txt", size=3)
        await task_gone_long(ib, attempt)
        await advance(ib, attempt.id)
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.TASK_GONE
        ib.drive.tasks[task.task_id] = task

        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        row = await ib.attempt(attempt.id)
        assert (row.problem, note_of(row).task_unseen_since, note_of(row).message) == (None, None, "")
        assert (await attention(ib))["attempts"] == []

    async def test_a_task_list_that_cannot_be_read_never_starts_the_clock(self, ib, monkeypatch):
        _, attempt = await downloading(ib)
        del ib.drive.tasks[attempt.pikpak_task_id]

        async def unreadable(task_id):
            raise DriveError("GET tasks: HTTP 503")

        monkeypatch.setattr(ib.drive, "task", unreadable)
        for _ in range(3):
            await ib.call("run_once")
            ib.clock.tick(seconds=PATIENCE)

        row = await ib.attempt(attempt.id)
        assert (row.state, row.problem, note_of(row).task_unseen_since) == (AttemptState.DOWNLOADING, None, None)


class TestAFolderNotProvenEmptyAsksTheOwner:
    @pytest.mark.parametrize("kind", ["partial_file", "folder_short"])
    async def test_a_partial_root_left_in_the_folder_asks_the_owner_after_the_patience(self, ib, kind):
        """R1 (2026-12-13): the owner removed the task in PikPak and kept its
        partial root in the attempt's folder. The live root stopped the
        clock on every check while the root was never ready for inventory,
        so the attempt stayed ``downloading`` for good, with no Needs you
        item and every Download refused 409."""
        torrent, attempt, files = await partly_landed(ib, kind)
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        assert note_of(await ib.attempt(attempt.id)).root_verified
        del ib.drive.tasks[attempt.pikpak_task_id]

        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        first = await ib.attempt(attempt.id)
        assert (first.problem, _moment(note_of(first).task_unseen_since)) == (None, ib.clock())
        ib.clock.tick(seconds=PATIENCE - 60)
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        assert (await ib.attempt(attempt.id)).problem is None
        assert (await attention(ib))["attempts"] == []
        ib.clock.tick(seconds=120)

        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.TASK_GONE
        assert "until the owner abandons it" in note_of(row).message
        (item,) = (await attention(ib))["attempts"]
        assert (item["state"], item["problem"], item["actions"]) == ("downloading", "task_gone", ["abandon"])
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING

        assert (await abandon(ib, attempt.id)).result is Result.DONE
        assert (await ib.attempt(attempt.id)).state is AttemptState.ABANDONED
        assert await ib.repo.live_attempt(torrent.id) is None
        assert not calls(ib, "trash") and not calls(ib, "forget_task") and not calls(ib, "move")
        assert all(ib.drive.live(f) for f in files)
        again = await ib.call("submit", torrent.id)
        assert again is not None and again != attempt.id

    @pytest.mark.parametrize("why", ["a_file", "a_listing_not_full"])
    async def test_it_stays_downloading_under_needs_you_with_abandon(self, ib, why):
        torrent, attempt = await downloading(ib)
        if why == "a_file":
            ib.drive.put_file(attempt.inbox_folder_id, "partial.mkv.tmp", size=3)
        else:
            ib.drive.break_listing(attempt.inbox_folder_id)
        await task_gone_long(ib, attempt)

        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.TASK_GONE
        assert "until the owner abandons it" in note_of(row).message
        (item,) = (await attention(ib))["attempts"]
        assert (item["state"], item["problem"], item["actions"]) == ("downloading", "task_gone", ["abandon"])
        assert not calls(ib, "trash") and not calls(ib, "forget_task")

        assert (await abandon(ib, attempt.id)).result is Result.DONE
        assert (await ib.attempt(attempt.id)).state is AttemptState.ABANDONED
        assert await ib.repo.live_attempt(torrent.id) is None
        assert (await attention(ib))["attempts"] == []

    async def test_a_full_listing_later_ends_it(self, ib):
        _, attempt = await downloading(ib)
        ib.drive.break_listing(attempt.inbox_folder_id)
        await task_gone_long(ib, attempt)
        assert await advance(ib, attempt.id) is AttemptState.DOWNLOADING
        ib.drive.mend_listing(attempt.inbox_folder_id)

        assert await advance(ib, attempt.id) is AttemptState.FAILED
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.TASK_GONE


class TestTheOwnerMayAbandonADownload:
    @pytest.mark.parametrize("verified", [False, True])
    async def test_abandon_takes_a_downloading_attempt_and_frees_the_torrent(self, ib, verified):
        torrent, attempt = await downloading(ib)
        task_id, root_id = attempt.pikpak_task_id, attempt.root_file_id
        if verified:
            land_root(ib, attempt)
            await advance(ib, attempt.id)

        assert (await abandon(ib, attempt.id)).result is Result.DONE

        row = await ib.attempt(attempt.id)
        assert row.state is AttemptState.ABANDONED
        note = note_of(row)
        if verified:
            assert (row.pikpak_task_id, row.root_file_id, note.dropped_task) == (task_id, root_id, None)
        else:
            assert (row.pikpak_task_id, row.root_file_id) == (None, None)
            assert (note.dropped_task, note.dropped_root) == (task_id, root_id)
        assert await ib.repo.live_attempt(torrent.id) is None
        assert not calls(ib, "forget_task") and not calls(ib, "trash")
        assert await advance(ib, attempt.id) is AttemptState.ABANDONED

    async def test_the_batch_answers_a_downloading_attempt_as_its_own_button_does(self, ib):
        _, one = await downloading(ib)
        _, other = await downloading(ib, "[A] Show - 50 [1080p].mkv")
        actions = AttemptActions(ib.session, ib.service, tidy=None)

        with checked_entry("needs-you: batch"):
            answers = await answer_many(None, actions, [AnswerItem("attempt", one.id, "abandon"),
                                                        AnswerItem("attempt", other.id, "abandon")])

        assert [a.result for a in answers] == [Result.DONE, Result.DONE]
        assert {(await ib.attempt(a.id)).state for a in (one, other)} == {AttemptState.ABANDONED}

    async def test_a_submitting_attempt_is_still_not_abandoned(self, ib):
        torrent = await ib.torrent(EP49, length=700)
        ib.drive._write_failures[:] = [None, None, "throttled"]
        attempt_id = await ib.call("submit", torrent.id)
        assert (await ib.attempt(attempt_id)).state is AttemptState.SUBMITTING

        decision = await abandon(ib, attempt_id)

        assert (decision.result, decision.code) == (Result.REFUSED, "cannot_abandon")


class TestTheCleanupOfItsFolder:
    async def test_a_task_gone_folder_goes_once_it_was_empty_for_a_day(self, ib):
        """What ended the attempt (its task missing for the whole patience)
        also proves to the cleanup that nothing writes there any more."""
        _, attempt = await downloading(ib)
        await task_gone_long(ib, attempt)
        assert await advance(ib, attempt.id) is AttemptState.FAILED

        assert (await ib.call("clean_inbox_folders")).get(attempt.id) == "empty_once"
        assert not calls(ib, "trash")
        ib.clock.tick(seconds=timedelta(days=1).total_seconds())
        assert (await ib.call("clean_inbox_folders")).get(attempt.id) == "trashed"
        assert len(calls(ib, "trash")) == 1

    async def test_a_file_that_came_after_all_keeps_it(self, ib):
        _, attempt = await downloading(ib)
        await task_gone_long(ib, attempt)
        assert await advance(ib, attempt.id) is AttemptState.FAILED
        assert (await ib.call("clean_inbox_folders")).get(attempt.id) == "empty_once"
        folder = (await ib.attempt(attempt.id)).inbox_folder_id
        ib.drive.put_file(folder, "late.mkv", size=700)
        ib.clock.tick(seconds=timedelta(days=1).total_seconds())
        assert (await ib.call("clean_inbox_folders")).get(attempt.id) == "not_empty"
        assert not calls(ib, "trash")
