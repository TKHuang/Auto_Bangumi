"""Regressions of the second U3 review round (2026-12-03): the six P1
groups the three seats proved (verify R2 P1-01/03/04/07/08/09, sol R2-01..06,
grok R2 P1 1-3) and their P2s, against FakeDrive playing PikPak. Every call
runs as a checked entry under AB_STRICT_MUTATIONS. The PikPak adapter's own
answers (a 5xx that names a lost login, an HTML 4xx, a 200 with an error
code, a 403) are in ``test_pikpak_drive_guards.py``."""

import json

import pytest

from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    FileKind,
    ManifestSource,
    Seen,
)
from module.services.attempt_note import InventoryNote
from module.services.attempt_note import moment as _moment
from module.services.downloader.cloud_drive import DriveError, SubmitRefused
from module.services.inbox import LISTING_PATIENCE, ROOT_GONE_GRACE
from tests.inbox_helpers import Inbox, ledger_session

EP11 = "[A] Show - 11 [1080p].mkv"
PACK = "[A] Show 11"
CONTENTS = {"Show - 11.mkv": 1000, "Show - 11.ass": 42}


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "round2.db") as session:
        yield Inbox(session)


async def start(ib, torrent):
    attempt_id = await ib.call("submit", torrent.id)
    assert attempt_id is not None
    return await ib.attempt(attempt_id)


async def completed(ib, torrent, files=None):
    attempt = await start(ib, torrent)
    ib.drive.finish_task(attempt.pikpak_task_id, files or {torrent.name: 700})
    assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
    return await ib.attempt(attempt.id)


def calls(ib, name):
    return [args for op, args in ib.drive.write_calls if op == name]


def note_of(row):
    return InventoryNote.read(row.problem_detail)


def hand_back(ib, task_id):
    """The next submit answers ``task_id``, a task the drive already had."""
    real = ib.drive.submit

    async def submit(url, parent_id):
        ib.drive.submit = real
        return ib.drive.tasks[task_id].state()

    ib.drive.submit = submit


class TestP1_01AtMostTwoPostsPerAttempt:
    @pytest.mark.parametrize("second", ["forgotten_task", "duplicate_again"])
    async def test_a_resend_after_a_duplicate_is_the_last_post(self, ib, second):
        """Verify R2 P1-01: the resend answered with the task just
        forgotten made ``_record_task`` forget and send a third time."""
        torrent = await ib.torrent(EP11, length=700)
        first = await completed(ib, torrent)
        old = ib.drive.tasks[first.pikpak_task_id].state()
        posts = []

        async def submit(url, parent_id):
            posts.append(parent_id)
            if len(posts) == 1 or second == "duplicate_again":
                raise SubmitRefused("duplicate", "the task already exists")
            return old

        ib.drive.submit = submit
        retry = await start(ib, torrent)
        assert posts == [retry.inbox_folder_id] * 2
        assert calls(ib, "forget_task") == [(old.task_id,)]
        assert retry.state is AttemptState.FAILED
        assert retry.problem is (AttemptProblem.UNMATCHED_FILES if second == "forgotten_task"
                                 else AttemptProblem.TASK_ERROR)

    async def test_a_refused_forget_is_never_taken_for_a_gone_task(self, ib):
        """Sol R2 P2: an empty read of the lagging task list is no proof the
        task was forgotten; only the drive's own answer is."""
        torrent = await ib.torrent(EP11, length=700)
        first = await completed(ib, torrent)
        del ib.drive.tasks[first.pikpak_task_id]

        async def refuse(task_id):
            raise DriveError("DELETE tasks: HTTP 500")

        ib.drive.forget_task = refuse
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        retry = await start(ib, torrent)
        assert (retry.state, retry.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        assert [args for args in calls(ib, "submit") if args[1] == retry.inbox_folder_id] == [
            (f"magnet:?xt=urn:btih:{torrent.hash}", retry.inbox_folder_id)]


class TestP1_02OnlyATaskProvenInTheFolderIsKeptOrForgotten:
    async def adopted(self, ib, torrent):
        """An attempt that took a task of My Pack whose root did not exist yet."""
        my_pack = ib.drive.put_folder("", "My Pack")
        owners = await ib.drive.submit(torrent.url, my_pack)
        hand_back(ib, owners.task_id)
        attempt = await start(ib, torrent)
        assert (attempt.state, attempt.pikpak_task_id) == (AttemptState.DOWNLOADING, owners.task_id)
        assert not note_of(attempt).root_verified
        return attempt, owners.task_id

    @pytest.mark.parametrize("ending", ["error", "complete_trashed", "complete_gone"])
    async def test_a_task_never_proven_leaves_the_failed_attempt_and_is_never_forgotten(self, ib, ending):
        torrent = await ib.torrent(EP11, length=700)
        attempt, owners = await self.adopted(ib, torrent)
        if ending == "error":
            ib.drive.fail_task(owners)
        else:
            root = ib.drive.finish_task(owners, {EP11: 700})
            if ending == "complete_trashed":
                await ib.drive.trash(root)
            else:
                ib.drive.vanish(root)
                assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
                ib.clock.tick(seconds=ROOT_GONE_GRACE.total_seconds() + 60)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert (row.pikpak_task_id, row.root_file_id, note_of(row).dropped_task) == (None, None, owners)
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        retry = await start(ib, torrent)
        assert calls(ib, "forget_task") == [] and owners in ib.drive.tasks
        assert (retry.state, retry.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)

    async def test_a_root_read_outside_the_folder_wins_over_the_tasks_error(self, ib):
        """Grok R2 P1 #3: the error was taken first, so the foreign task
        stayed on a ``task_error`` attempt and a retry forgot it."""
        torrent = await ib.torrent(EP11, length=700)
        attempt, owners = await self.adopted(ib, torrent)
        ib.drive.finish_task(owners, {EP11: 700})
        ib.drive.fail_task(owners)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert (row.problem, row.pikpak_task_id) == (AttemptProblem.UNMATCHED_FILES, None)
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        await start(ib, torrent)
        assert calls(ib, "forget_task") == [] and owners in ib.drive.tasks

    async def test_a_task_proven_in_the_folder_stays_after_an_error_and_is_forgotten_on_retry(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        task = ib.drive.tasks[attempt.pikpak_task_id]
        ib.drive._add(attempt.inbox_folder_id, EP11, file_id=task.root_file_id, is_folder=False, size=700,
                      complete=False)
        ib.drive.start_task(task.task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        assert note_of(await ib.attempt(attempt.id)).root_verified
        ib.drive.fail_task(task.task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert (row.pikpak_task_id, note_of(row).root_verified) == (task.task_id, True)
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        retry = await start(ib, torrent)
        assert calls(ib, "forget_task") == [(task.task_id,)]
        assert retry.state is AttemptState.DOWNLOADING


class TestP1_03ATaskThatCannotBeReadNeverEndsTheWait:
    async def running(self, ib):
        torrent = await ib.torrent(PACK, CONTENTS)
        attempt = await start(ib, torrent)
        task = ib.drive.tasks[attempt.pikpak_task_id]
        root = ib.drive._add(attempt.inbox_folder_id, PACK, file_id=task.root_file_id, is_folder=True)
        ib.drive.put_file(root, "Show - 11.mkv", 1000)
        ib.drive.start_task(task.task_id)
        task.file_size = 1042
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.WAITING_LISTING
        return torrent, attempt, task, root

    @staticmethod
    def unreadable(ib, how):
        async def task(task_id):
            if how == "unlisted":
                return None
            raise DriveError("GET tasks: HTTP 503")

        ib.drive.task = task

    @pytest.mark.parametrize("how", ["unreadable", "unlisted"])
    async def test_a_running_folder_never_completes_while_its_task_cannot_be_read(self, ib, how):
        _, attempt, _, root = await self.running(ib)
        self.unreadable(ib, how)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.WAITING_LISTING
        assert note_of(row).missing == [f"{PACK}/Show - 11.ass"]
        subtitle = ib.drive.put_file(root, "Show - 11.ass", 42)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        assert subtitle in {f.file_id for f in await ib.files(attempt.id)}

    async def test_a_task_unreadable_for_half_an_hour_is_said(self, ib):
        _, attempt, _, _ = await self.running(ib)
        self.unreadable(ib, "unreadable")
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(seconds=LISTING_PATIENCE.total_seconds() + 60)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.INCOMPLETE_LISTING

    async def test_a_task_that_failed_while_inventorying_fails_the_attempt(self, ib):
        torrent, attempt, task, _ = await self.running(ib)
        ib.drive.fail_task(task.task_id, "download failed before the subtitle")
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert (row.problem, row.pikpak_task_id) == (AttemptProblem.TASK_ERROR, task.task_id)
        assert (await start(ib, torrent)).id != attempt.id


class TestP1_04EveryRequiredVideoIsKnownBeforeTheAttemptCompletes:
    @pytest.mark.parametrize("first", [None, "application/octet-stream", "Application/Octet-Stream"],
                             ids=["no_mime", "octet_stream", "mixed_case"])
    async def test_a_second_video_of_unknown_type_keeps_the_attempt_waiting(self, ib, first):
        torrent = await ib.torrent(PACK, {"Show - 11.mkv": 1000, "Show - 12.mkv": 2000})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {"Show - 11.mkv": 1000, "Show - 12": (2000, first)},
                                    root_name=PACK)
        twelve = ib.drive._child_named(root, "Show - 12")
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.WAITING_LISTING
        ib.drive.live(twelve).mime_type = "video/x-matroska"
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        row = next(f for f in await ib.files(attempt.id) if f.file_id == twelve)
        assert (row.kind, row.mime_type) == (FileKind.VIDEO, "video/x-matroska")

    async def test_a_video_type_that_never_comes_is_said_after_half_an_hour(self, ib):
        torrent = await ib.torrent(PACK, {"Show - 11.mkv": 1000, "Show - 12.mkv": 2000})
        attempt = await start(ib, torrent)
        ib.drive.finish_task(attempt.pikpak_task_id, {"Show - 11.mkv": 1000, "Show - 12": 2000}, root_name=PACK)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(seconds=LISTING_PATIENCE.total_seconds() + 60)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.NO_EXTENSION


class TestP1_05AnAttemptThatLostItsFilesLeavesTheLiveStates:
    async def inventorying(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.fail_fetch = True
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 700})
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        ib.fail_fetch = False
        return torrent, attempt, root

    async def test_a_trashed_root_fails_it(self, ib):
        torrent, attempt, root = await self.inventorying(ib)
        await ib.drive.trash(root)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.NO_FILES
        assert "completed_task_root_trashed" in note_of(row).message
        assert (await start(ib, torrent)).id != attempt.id

    async def test_a_root_gone_fails_it_only_after_the_grace(self, ib):
        torrent, attempt, root = await self.inventorying(ib)
        ib.drive.vanish(root)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_root_since is not None
        ib.clock.tick(seconds=ROOT_GONE_GRACE.total_seconds() - 60)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(minutes=2)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        assert "completed_task_root_gone" in note_of(await ib.attempt(attempt.id)).message

    async def test_a_root_not_visible_waits(self, ib):
        _, attempt, root = await self.inventorying(ib)
        ib.drive.omit(root)
        ib.drive.blind(root, 5)
        for _ in range(2):
            ib.clock.tick(minutes=30)
            assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING

    @pytest.mark.parametrize("move", ["deleted", "moved"])
    async def test_a_folder_deleted_or_moved_fails_it(self, ib, move):
        torrent, attempt, _ = await self.inventorying(ib)
        if move == "deleted":
            ib.drive.vanish(attempt.inbox_folder_id)
        else:
            ib.drive.nodes[attempt.inbox_folder_id].parent_id = await ib.drive.ensure_folder("/Bangumi-dev/Show")
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.UNMATCHED_FILES and await ib.files(attempt.id) == []
        assert ("inbox_folder_gone" if move == "deleted" else "inbox_folder_relocated") in note_of(row).message
        assert (await start(ib, torrent)).id != attempt.id

    @pytest.mark.parametrize("move", ["deleted", "moved"])
    async def test_a_folder_deleted_or_moved_while_the_root_is_404_fails_the_download(self, ib, move):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        ib.drive.start_task(attempt.pikpak_task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        if move == "deleted":
            await ib.drive.trash(attempt.inbox_folder_id)
        else:
            ib.drive.nodes[attempt.inbox_folder_id].parent_id = await ib.drive.ensure_folder("/Bangumi-dev/Show")
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.UNMATCHED_FILES

    async def test_a_folder_not_visible_while_downloading_waits(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        ib.drive.blind(attempt.inbox_folder_id, 1)
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING


class TestP1_06TheOwnersWordStaysWithItsAttemptAndItsInbox:
    async def offered(self, ib, name="Show - 11.mkv"):
        magnet = await ib.torrent("Show - 11.mkv", length=1000, magnet=True)
        target = await start(ib, magnet)
        ib.drive.finish_task(target.pikpak_task_id, {name: 1000})
        assert await ib.call("advance", target.id) is AttemptState.INVENTORYING
        assert await ib.call("reinventory", target.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(target.id)).confirmable
        return magnet, await ib.attempt(target.id)

    @pytest.mark.parametrize("where", ["library", "gone", "not_visible"])
    async def test_a_folder_out_of_the_inbox_is_never_confirmed(self, ib, where):
        magnet, target = await self.offered(ib)
        detail = target.problem_detail
        if where == "library":
            ib.drive.nodes[target.inbox_folder_id].parent_id = await ib.drive.ensure_folder("/Bangumi-dev/Show")
        elif where == "gone":
            ib.drive.vanish(target.inbox_folder_id)
        else:
            ib.drive.blind(target.inbox_folder_id, 1)
        assert not await ib.confirm(target.id)
        assert await ib.repo.manifest(magnet.hash) is None
        assert (await ib.attempt(target.id)).problem_detail == detail

    async def test_an_empty_folder_moved_out_of_the_inbox_is_never_safe(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        ib.drive.fail_task(attempt.pikpak_task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        first = await ib.call("check_empty_inbox_folder", attempt.id)
        assert (first.safe, first.reason) == (False, "empty_once")
        ib.drive.nodes[attempt.inbox_folder_id].parent_id = await ib.drive.ensure_folder("/Bangumi-dev/Show")
        ib.clock.tick(days=2)
        second = await ib.call("check_empty_inbox_folder", attempt.id, first_empty_at=first.empty_at)
        assert (second.safe, second.reason) == (False, "inbox_folder_relocated")

    async def test_a_confirmation_never_stops_another_attempt_from_reading_its_torrent(self, ib):
        """Sol R2-06: the owner confirmed a renamed file once; the hash's
        real ``.torrent`` was never fetched again and the next download of
        it waited ``unmatched_files`` for good."""
        magnet, target = await self.offered(ib, name="Show - 11 Local.mkv")
        assert await ib.confirm(target.id)
        target = await ib.attempt(target.id)
        assert target.state is AttemptState.COMPLETE
        (kept,) = await ib.files(target.id)
        assert await ib.repo.manifest(magnet.hash) is None
        real = await ib.torrent("Show - 11.mkv", length=1000, group="B")
        assert real.hash == magnet.hash
        other = await start(ib, real)
        assert ib.fetches == [real.url]
        assert (await ib.repo.manifest(real.hash))[0] is ManifestSource.TORRENT_FILE
        ib.drive.finish_task(other.pikpak_task_id, {"Show - 11.mkv": 1000})
        assert await ib.call("advance", other.id) is AttemptState.COMPLETE
        assert [(f.source_rel_path, f.manifest_index) for f in await ib.files(target.id)] == [
            (kept.source_rel_path, kept.manifest_index)]
        assert json.loads(note_of(target).confirmed)["files"][0][1] == "Show - 11 Local.mkv"


class TestP2Hygiene:
    @pytest.mark.parametrize("text", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"])
    def test_a_moment_out_of_range_is_no_moment(self, text):
        assert _moment(text) is None

    async def test_settle_file_kind_takes_a_weak_type_in_any_case(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        ib.drive.finish_task(attempt.pikpak_task_id, {"[A] Show - 11 [1080p]": (700, "Application/Octet-Stream")})
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        (row,) = await ib.files(attempt.id)
        assert await ib.repo.settle_file_kind(row.id, mime_type="video/mp4", kind=FileKind.VIDEO)
        await ib.session.commit()
        (row,) = await ib.files(attempt.id)
        assert (row.kind, row.mime_type, row.seen) == (FileKind.VIDEO, "video/mp4", Seen.LIVE)
