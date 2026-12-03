"""Regressions of the first U3 review round (2026-12-03): each P1 the
three seats proved (sol review P1-01..09, grok review P1 1-5, the
independent verify's four failures) and its P2s, against FakeDrive
playing PikPak's failures. Every call runs as a checked entry under
AB_STRICT_MUTATIONS."""

import json
from dataclasses import replace

import pytest

from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    FileKind,
    ManifestSource,
    Seen,
)
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.services.downloader.cloud_drive import DriveError, Walk
from module.services.inbox import (
    RESUBMIT_COOLDOWN,
    ROOT_GONE_GRACE,
    SUBMIT_PATIENCE,
    InboxService,
    InventoryNote,
    _forgettable,
)
from tests.fake_drive import Crash, FakeDrive
from tests.inbox_helpers import LIBRARY, Inbox, ledger_session

EP11 = "[A] Show - 11 [1080p].mkv"


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "round1.db") as session:
        yield Inbox(session)


async def start(ib, torrent):
    attempt_id = await ib.call("submit", torrent.id)
    assert attempt_id is not None
    return await ib.attempt(attempt_id)


async def completed(ib, torrent, files=None, root_name=None):
    attempt = await start(ib, torrent)
    ib.drive.finish_task(attempt.pikpak_task_id, files or {torrent.name: 700}, root_name=root_name)
    assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
    return await ib.attempt(attempt.id)


def calls(ib, name):
    return [args for op, args in ib.drive.write_calls if op == name]


def restart(ib):
    ib.service = InboxService(ib.session, ib.drive, library_path=LIBRARY, fetcher=ib.fetch, now_fn=ib.clock)


class TestP1_01AnUnknownSubmitIsNeverTakenForARefusal:
    async def test_a_timed_out_submit_forgets_nothing_and_never_sends_again(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        first = await completed(ib, torrent)
        ib.drive._write_failures[:] = [None, None, "phantom"]
        second = await start(ib, torrent)
        assert (second.state, second.pikpak_task_id) == (AttemptState.SUBMITTING, None)
        assert InventoryNote.read(second.problem_detail).submit == "uncertain"
        assert calls(ib, "forget_task") == [] and first.pikpak_task_id in ib.drive.tasks
        assert [t.task_id for t in ib.drive.tasks.values() if t.parent_id == second.inbox_folder_id] != []
        assert [p for _, p in calls(ib, "submit")].count(second.inbox_folder_id) == 1

    async def test_a_phantom_task_is_found_again_and_taken_as_the_only_one(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive._write_failures[:] = [None, None, "phantom"]
        attempt = await start(ib, torrent)
        (task,) = ib.drive.tasks.values()
        ib.drive.finish_task(task.task_id, {EP11: (700, "video/x-matroska")})
        ib.clock.tick(minutes=11)
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert (attempt.state, attempt.pikpak_task_id) == (AttemptState.DOWNLOADING, task.task_id)
        assert len(calls(ib, "submit")) == 1
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE

    async def test_a_rejected_submit_fails_the_attempt_so_the_owner_can_retry(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive._write_failures[:] = [None, None, "rejected"]
        attempt = await start(ib, torrent)
        assert (attempt.state, attempt.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        assert "rejected" in InventoryNote.read(attempt.problem_detail).message
        retry = await start(ib, torrent)
        assert retry.id != attempt.id and retry.state is AttemptState.DOWNLOADING

    async def test_a_duplicate_with_no_finished_task_to_forget_fails_the_attempt(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        attempt = await start(ib, torrent)
        assert (attempt.state, attempt.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        assert len(calls(ib, "submit")) == 1

    async def test_a_duplicate_whose_old_task_cannot_be_forgotten_is_never_sent_again(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        first = await completed(ib, torrent)
        ib.drive._write_failures[:] = [None, None, "duplicate", "refuse"]
        second = await start(ib, torrent)
        assert calls(ib, "forget_task") == [(first.pikpak_task_id,)]
        assert first.pikpak_task_id in ib.drive.tasks
        assert [p for _, p in calls(ib, "submit")].count(second.inbox_folder_id) == 1
        assert (second.state, second.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)

    async def test_a_duplicate_forgets_the_finished_task_and_sends_once_more(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        first = await completed(ib, torrent)
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        second = await start(ib, torrent)
        assert calls(ib, "forget_task") == [(first.pikpak_task_id,)]
        assert second.state is AttemptState.DOWNLOADING
        assert [p for _, p in calls(ib, "submit")].count(second.inbox_folder_id) == 2
        assert ib.drive.live(first.root_file_id)


class TestP1_02ASendOfUnknownOutcomeIsNeverRepeatedInItsFolder:
    async def crashed_after_submit(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive.crash_after(4)
        with pytest.raises(Crash):
            await ib.call("submit", torrent.id)
        await ib.session.rollback()
        restart(ib)
        (attempt,) = await ib.attempts()
        return torrent, attempt

    @pytest.mark.parametrize("root", ["not_born", "omitted"])
    async def test_a_task_whose_root_the_folder_does_not_show_is_never_sent_twice(self, ib, root):
        torrent, attempt = await self.crashed_after_submit(ib)
        (task_id,) = ib.drive.tasks
        ib.drive.start_task(task_id)
        if root == "omitted":
            ib.drive.omit(ib.drive.finish_task(task_id, {EP11: 700}))
        for minutes in (11, 10, 8):
            ib.clock.tick(minutes=minutes)
            await ib.call("run_once")
            assert (await ib.attempt(attempt.id)).state is AttemptState.SUBMITTING
        ib.clock.tick(minutes=2)
        await ib.call("run_once")
        attempt = await ib.attempt(attempt.id)
        assert (attempt.state, attempt.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        assert "submit_outcome_unknown" in InventoryNote.read(attempt.problem_detail).message
        assert list(ib.drive.tasks) == [task_id] and len(calls(ib, "submit")) == 1
        retry = await start(ib, torrent)
        assert retry.inbox_folder_id != attempt.inbox_folder_id
        assert ib.drive.tasks[retry.pikpak_task_id].parent_id == retry.inbox_folder_id

    async def test_files_and_no_task_after_the_patience_fail_unmatched(self, ib):
        _, attempt = await self.crashed_after_submit(ib)
        (task_id,) = ib.drive.tasks
        ib.drive.tasks.pop(task_id)
        ib.drive.put_file(attempt.inbox_folder_id, "owner.mkv")
        ib.clock.tick(minutes=11)
        await ib.call("recover_submitting")
        assert (await ib.attempt(attempt.id)).state is AttemptState.SUBMITTING
        ib.clock.tick(seconds=SUBMIT_PATIENCE.total_seconds())
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert (attempt.state, attempt.problem) == (AttemptState.FAILED, AttemptProblem.UNMATCHED_FILES)
        assert len(calls(ib, "submit")) == 1

    async def test_a_crash_between_the_sentinel_and_the_submit_is_never_sent_into(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive.on_call = lambda name, _args: (_ for _ in ()).throw(Crash("dies")) if name == "submit" else None
        with pytest.raises(Crash):
            await ib.call("submit", torrent.id)
        ib.drive.on_call = None
        await ib.session.rollback()
        restart(ib)
        (attempt,) = await ib.attempts()
        assert attempt.next_check_at is not None
        ib.clock.tick(seconds=RESUBMIT_COOLDOWN.total_seconds() + 1)
        await ib.call("recover_submitting")
        assert ib.drive.tasks == {}
        ib.clock.tick(seconds=SUBMIT_PATIENCE.total_seconds())
        await ib.call("recover_submitting")
        assert (await ib.attempt(attempt.id)).state is AttemptState.FAILED
        assert ib.drive.tasks == {}


class TestP1_03ATaskNotProvenTheAttemptsIsNeverKeptOrForgotten:
    def hand_back(self, ib, task_id, *, once=True):
        real = ib.drive.submit

        async def submit(url, parent_id):
            if once:
                ib.drive.submit = real
            return ib.drive.tasks[task_id].state()

        ib.drive.submit = submit

    async def test_a_returned_task_rooted_outside_the_folder_is_never_recorded_or_forgotten(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        my_pack = ib.drive.put_folder("", "My Pack")
        owners = await ib.drive.submit(torrent.url, my_pack)
        ib.drive.finish_task(owners.task_id, {EP11: 700})
        self.hand_back(ib, owners.task_id)
        attempt = await start(ib, torrent)
        assert (attempt.state, attempt.problem, attempt.pikpak_task_id) == (
            AttemptState.FAILED, AttemptProblem.UNMATCHED_FILES, None)
        assert owners.task_id in InventoryNote.read(attempt.problem_detail).message
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        retry = await start(ib, torrent)
        assert calls(ib, "forget_task") == [] and owners.task_id in ib.drive.tasks
        assert retry.state is AttemptState.FAILED

    async def test_a_task_found_outside_later_leaves_the_attempt_and_is_never_forgotten(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        my_pack = ib.drive.put_folder("", "My Pack")
        owners = await ib.drive.submit(torrent.url, my_pack)
        self.hand_back(ib, owners.task_id)
        attempt = await start(ib, torrent)
        assert attempt.pikpak_task_id == owners.task_id
        ib.drive.finish_task(owners.task_id, {EP11: 700})
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        attempt = await ib.attempt(attempt.id)
        assert (attempt.problem, attempt.pikpak_task_id, attempt.root_file_id) == (
            AttemptProblem.UNMATCHED_FILES, None, None)
        assert owners.task_id in InventoryNote.read(attempt.problem_detail).message
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        await start(ib, torrent)
        assert calls(ib, "forget_task") == [] and owners.task_id in ib.drive.tasks

    @pytest.mark.parametrize(("proof", "forgettable"), [(None, False), ("root_verified", True),
                                                       ("task_born_here", False)])
    async def test_a_finished_attempts_task_is_forgotten_only_with_proof_whatever_its_problem(
            self, ib, proof, forgettable):
        """Round 3 (sol R3 P1-3): the problem never decides; only a proof
        that the task is the attempt's does (``_forgettable``). Round 4: a
        task list that lacked the task before the send (the old
        ``task_born_here``) is no proof."""
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        note = None if proof is None else json.dumps({proof: True})
        await ib.repo.advance_attempt(attempt.id, AttemptState.DOWNLOADING, AttemptState.FAILED,
                                      problem=AttemptProblem.UNMATCHED_FILES, problem_detail=note)
        await ib.session.commit()
        (row,) = await ib.repo.finished_attempts_of_hash(ib.drive.account_key, attempt.info_hash, besides=0)
        assert _forgettable(row, attempt.info_hash) is forgettable


class TestP1_04OnlyTheDrivesAccountAndOnlyItsInbox:
    async def test_an_attempt_of_another_account_is_never_touched(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        theirs = await start(ib, torrent)
        other = FakeDrive("fake:1111111111111111")
        ib.drive = other
        restart(ib)
        await ib.call("recover_submitting")
        await ib.call("run_once")
        assert await ib.call("advance", theirs.id) is None
        assert await ib.call("reinventory", theirs.id) is None
        assert not await ib.call("confirm_seen_files", theirs.id)
        assert (await ib.call("check_empty_inbox_folder", theirs.id)).reason == "other_account"
        assert other.calls == []

    async def test_a_submitting_attempt_of_another_account_never_gets_a_folder_here(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive._write_failures[:] = ["refuse"]
        attempt = await start(ib, torrent)
        assert attempt.inbox_folder_id is None
        other = FakeDrive("fake:1111111111111111")
        ib.drive = other
        restart(ib)
        await ib.call("recover_submitting")
        assert other.write_calls == [] and (await ib.attempt(attempt.id)).inbox_folder_id is None

    async def crashed_before_submit(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        ib.drive.crash_after(3)
        with pytest.raises(Crash):
            await ib.call("submit", torrent.id)
        await ib.session.rollback()
        restart(ib)
        (attempt,) = await ib.attempts()
        return attempt

    async def test_a_folder_moved_into_the_library_is_never_sent_into(self, ib):
        attempt = await self.crashed_before_submit(ib)
        season = await ib.drive.ensure_folder(f"{LIBRARY}/Show/Season 1")
        ib.drive.nodes[attempt.inbox_folder_id].parent_id = season
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert (attempt.state, attempt.problem) == (AttemptState.FAILED, AttemptProblem.UNMATCHED_FILES)
        assert "inbox_folder_relocated" in InventoryNote.read(attempt.problem_detail).message
        assert calls(ib, "submit") == []

    async def test_an_inbox_moved_whole_is_never_sent_into(self, ib):
        attempt = await self.crashed_before_submit(ib)
        inbox = ib.drive.nodes[ib.a_folder()].parent_id
        ib.drive.nodes[inbox].parent_id = await ib.drive.ensure_folder(LIBRARY)
        await ib.call("recover_submitting")
        assert (await ib.attempt(attempt.id)).state is AttemptState.FAILED
        assert calls(ib, "submit") == []

    async def test_a_trashed_folder_fails_and_an_unreadable_one_waits(self, ib):
        attempt = await self.crashed_before_submit(ib)
        ib.drive.blind(attempt.inbox_folder_id, 1)
        await ib.call("recover_submitting")
        assert (await ib.attempt(attempt.id)).state is AttemptState.SUBMITTING
        await ib.drive.trash(attempt.inbox_folder_id)
        await ib.call("recover_submitting")
        attempt = await ib.attempt(attempt.id)
        assert attempt.state is AttemptState.FAILED
        assert "inbox_folder_gone" in InventoryNote.read(attempt.problem_detail).message
        assert calls(ib, "submit") == []

    async def test_an_inventory_of_a_folder_moved_out_records_nothing(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 700})
        elsewhere = ib.drive.put_folder("", "elsewhere")
        ib.drive.nodes[attempt.inbox_folder_id].parent_id = elsewhere
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.UNMATCHED_FILES and await ib.files(attempt.id) == []
        assert "inbox_folder_relocated" in InventoryNote.read(row.problem_detail).message


class TestP1_05ARecordedFileCountsOnlyWithEvidenceOfThisRun:
    FILES = {"Show - 11.mkv": 700, "Show - 12.mkv": 710}
    ROOT = "[A] Show 11-12"

    async def half_recorded(self, ib):
        torrent = await ib.torrent(self.ROOT, self.FILES)
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, self.FILES, root_name=self.ROOT)
        twelve = ib.drive._child_named(root, "Show - 12.mkv")
        ib.drive.omit(twelve)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        (eleven,) = await ib.files(attempt.id)
        ib.drive.unomit(twelve)
        return attempt, root, eleven.file_id

    async def test_a_recorded_video_deleted_since_never_completes(self, ib):
        attempt, _, eleven = await self.half_recorded(ib)
        ib.drive.vanish(eleven)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.INCOMPLETE_LISTING
        assert any(eleven in lost for lost in InventoryNote.read(row.problem_detail).lost)
        seen = {f.file_id: f.seen for f in await ib.files(attempt.id)}
        assert seen[eleven] is Seen.CONFIRMED_GONE

    @pytest.mark.parametrize("how", ["trashed", "moved"])
    async def test_a_recorded_video_trashed_or_moved_out_never_completes(self, ib, how):
        """Round 3 (sol R3 P1-4): of a complete task, it ends the attempt
        so the torrent may be sent again; it still never completes."""
        attempt, _, eleven = await self.half_recorded(ib)
        if how == "trashed":
            await ib.drive.trash(eleven)
        else:
            ib.drive.nodes[eleven].parent_id = ib.drive.put_folder("", "elsewhere")
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert row.problem is (AttemptProblem.NO_FILES if how == "trashed" else AttemptProblem.UNMATCHED_FILES)
        assert row.pikpak_task_id is not None

    async def test_a_recorded_video_not_visible_waits(self, ib):
        attempt, _, eleven = await self.half_recorded(ib)
        ib.drive.omit(eleven)
        ib.drive.blind(eleven, 1)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.WAITING_LISTING
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE

    async def test_a_recorded_video_only_left_out_of_the_listing_is_read_by_its_id(self, ib):
        attempt, _, eleven = await self.half_recorded(ib)
        ib.drive.omit(eleven)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE


class TestP1_06AWeakMimeTypeIsSettledOnce:
    @pytest.mark.parametrize("first", [None, "application/octet-stream"], ids=["no_mime", "octet_stream"])
    async def test_a_later_video_type_settles_an_extensionless_file(self, ib, first):
        torrent = await ib.torrent("[Sub] Reiwa - 11.mkv", length=700)
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {"[Sub] Reiwa - 11": (700, first)})
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.WAITING_LISTING
        ib.drive.nodes[root].mime_type = "video/x-matroska"
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        (row,) = await ib.files(attempt.id)
        assert (row.kind, row.mime_type) == (FileKind.VIDEO, "video/x-matroska")

    async def test_a_weak_listing_is_read_again_by_stat_before_the_first_record(self, ib):
        torrent = await ib.torrent("[Sub] Reiwa - 11.mkv", length=700)
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {"[Sub] Reiwa - 11": (700, "video/x-matroska")})
        real = ib.drive.walk

        async def weak_walk(folder_id):
            listing = await real(folder_id)
            return Walk(listing.root_id, tuple(
                (path, replace(e, mime_type=None) if e.file_id == root else e) for path, e in listing.entries),
                listing.exhaustive)

        ib.drive.walk = weak_walk
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        (row,) = await ib.files(attempt.id)
        assert (row.kind, row.mime_type) == (FileKind.VIDEO, "video/x-matroska")

    async def test_a_settled_kind_is_never_washed_out(self, ib):
        torrent = await ib.torrent("[Sub] Reiwa - 11.mkv", length=700)
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {"[Sub] Reiwa - 11": (700, "video/x-matroska")})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        (row,) = await ib.files(attempt.id)
        assert not await ib.repo.settle_file_kind(row.id, mime_type="video/mp4", kind=FileKind.VIDEO)
        ib.drive.nodes[root].mime_type = "application/octet-stream"
        assert await ib.repo.settle_file_kind(row.id, mime_type="text/plain", kind=FileKind.OTHER) is False
        await ib.session.commit()
        (row,) = await ib.files(attempt.id)
        assert (row.kind, row.mime_type) == (FileKind.VIDEO, "video/x-matroska")


class TestP1_07OnlyTheTasksRootAndNeverAheadOfARunningFolder:
    async def test_a_running_folder_waits_for_its_subtitle_and_size(self, ib):
        contents = {"Show - 11.mkv": 1000, "Show - 11.ass": 42}
        torrent = await ib.torrent("Pack", contents)
        attempt = await start(ib, torrent)
        task = ib.drive.tasks[attempt.pikpak_task_id]
        root = ib.drive._add(attempt.inbox_folder_id, "Pack", file_id=task.root_file_id, is_folder=True)
        ib.drive.put_file(root, "Show - 11.mkv", 1000)
        ib.drive.start_task(task.task_id)
        task.file_size = 1042
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.WAITING_LISTING
        assert InventoryNote.read(row.problem_detail).missing == ["Pack/Show - 11.ass"]
        subtitle = ib.drive.put_file(root, "Show - 11.ass", 42)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        assert subtitle in {f.file_id for f in await ib.files(attempt.id)}

    async def test_a_running_folder_completes_once_the_task_does_without_an_optional_file(self, ib):
        contents = {"Show - 11.mkv": 1000, "Show - 11.ass": 42}
        torrent = await ib.torrent("Pack", contents)
        attempt = await start(ib, torrent)
        task = ib.drive.tasks[attempt.pikpak_task_id]
        root = ib.drive._add(attempt.inbox_folder_id, "Pack", file_id=task.root_file_id, is_folder=True)
        ib.drive.put_file(root, "Show - 11.mkv", 1000)
        ib.drive.start_task(task.task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        task.phase = "complete"
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE

    async def test_a_matching_file_in_a_sibling_folder_is_never_claimed(self, ib):
        torrent = await ib.torrent("Pack", {"Show - 11.mkv": 1000})
        attempt = await start(ib, torrent)
        task = ib.drive.tasks[attempt.pikpak_task_id]
        active = ib.drive._add(attempt.inbox_folder_id, "Pack(1)", file_id=task.root_file_id, is_folder=True)
        owner_root = ib.drive.put_folder(attempt.inbox_folder_id, "Pack")
        owner_file = ib.drive.put_file(owner_root, "Show - 11.mkv", 1000)
        ib.drive.start_task(task.task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        task.phase = "complete"
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert await ib.files(attempt.id) == []
        assert "Pack/Show - 11.mkv" in InventoryNote.read((await ib.attempt(attempt.id)).problem_detail).foreign
        assert ib.drive.live(owner_file) and ib.drive.live(active)

    async def test_a_single_file_task_claims_only_its_root_file(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        loose = ib.drive.put_file(attempt.inbox_folder_id, "copy.mkv", 700)
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 700})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        assert [f.file_id for f in await ib.files(attempt.id)] == [attempt.root_file_id]
        assert await ib.repo.file_by_cloud_id(ib.drive.account_key, loose) is None


class TestP1_08TheOwnersConfirmationIsOnlyOfThisAttempt:
    async def offered(self, ib, *, size=1000):
        magnet = await ib.torrent("Show - 11.mkv", magnet=True)
        target = await start(ib, magnet)
        ib.drive.finish_task(target.pikpak_task_id, {magnet.name: size})
        assert await ib.call("advance", target.id) is AttemptState.INVENTORYING
        assert await ib.call("reinventory", target.id) is AttemptState.INVENTORYING
        assert InventoryNote.read((await ib.attempt(target.id)).problem_detail).confirmable
        return magnet, await ib.attempt(target.id)

    async def test_another_attempts_file_in_the_folder_is_never_offered(self, ib):
        owner_torrent = await ib.torrent("Owner.mkv", length=1000)
        owner_attempt = await completed(ib, owner_torrent, {"Owner.mkv": 1000})
        (owner_file,) = await ib.files(owner_attempt.id)
        magnet = await ib.torrent("Show - 11.mkv", magnet=True)
        target = await start(ib, magnet)
        root = ib.drive.finish_task(target.pikpak_task_id, {magnet.name: 1000})
        ib.drive.omit(root)
        ib.drive.nodes[owner_file.file_id].parent_id = target.inbox_folder_id
        for _ in range(2):
            assert await ib.call("reinventory", target.id) is AttemptState.INVENTORYING
        assert not InventoryNote.read((await ib.attempt(target.id)).problem_detail).confirmable
        assert not await ib.call("confirm_seen_files", target.id)
        assert await ib.repo.manifest(magnet.hash) is None

    async def test_a_manifest_that_arrived_meanwhile_is_never_overwritten(self, ib):
        magnet, target = await self.offered(ib)
        real = Manifest(magnet.hash, "", (ManifestFile(0, "Show - 11.mkv", 1000, FileKind.VIDEO),))
        await ib.repo.save_manifest(real)
        await ib.session.commit()
        assert not await ib.call("confirm_seen_files", target.id)
        assert (await ib.repo.manifest(magnet.hash))[0] is ManifestSource.TORRENT_FILE

    async def test_a_task_size_changed_since_the_offer_is_never_confirmed(self, ib):
        magnet, target = await self.offered(ib)
        ib.drive.tasks[target.pikpak_task_id].file_size = 4096
        assert not await ib.call("confirm_seen_files", target.id)
        assert await ib.repo.manifest(magnet.hash) is None

    async def test_a_file_another_attempt_took_after_the_offer_is_never_confirmed(self, ib):
        magnet, target = await self.offered(ib)
        other = await ib.torrent("Other.mkv", length=5)
        other_attempt = await start(ib, other)
        await ib.repo.record_file(account_key=ib.drive.account_key, file_id=target.root_file_id,
                                  origin="attempt", kind=FileKind.VIDEO, attempt_id=other_attempt.id,
                                  source_rel_path="x.mkv")
        await ib.session.commit()
        assert not await ib.call("confirm_seen_files", target.id)
        assert await ib.repo.manifest(magnet.hash) is None


class TestP1_09AFinishedTaskWhoseRootIsGoneFails:
    async def finished(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 700})
        return torrent, attempt, root

    async def test_a_root_deleted_for_good_fails_after_the_grace(self, ib):
        torrent, attempt, root = await self.finished(ib)
        ib.drive.vanish(root)
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        note = InventoryNote.read((await ib.attempt(attempt.id)).problem_detail)
        assert note.missing_root_since == ib.clock.at.isoformat()
        ib.clock.tick(minutes=5)
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        ib.clock.tick(seconds=ROOT_GONE_GRACE.total_seconds())
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.NO_FILES
        assert "completed_task_root_gone" in InventoryNote.read(row.problem_detail).message
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING

    async def test_a_root_in_the_recycle_bin_fails_at_once(self, ib):
        _, attempt, root = await self.finished(ib)
        await ib.drive.trash(root)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.NO_FILES
        assert "completed_task_root_trashed" in InventoryNote.read(row.problem_detail).message

    async def test_a_root_that_reads_404_a_moment_after_the_finish_is_never_failed(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        ib.drive.gone_after_finish = 2
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: (700, "video/x-matroska")})
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        ib.clock.tick(hours=1)
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE

    async def test_a_running_tasks_root_404_for_a_day_still_waits(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        ib.drive.start_task(attempt.pikpak_task_id)
        for _ in range(3):
            ib.clock.tick(hours=8)
            assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        assert (await ib.attempt(attempt.id)).problem is None

    async def test_a_rootless_task_with_files_in_the_folder_says_so(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        real = ib.drive.submit

        async def rootless(url, parent_id):
            task = await real(url, parent_id)
            ib.drive.tasks[task.task_id].root_file_id = None
            return replace(task, root_file_id=None)

        ib.drive.submit = rootless
        attempt = await start(ib, torrent)
        ib.drive.put_file(attempt.inbox_folder_id, EP11, 700)
        assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
        assert "names no root file yet" in InventoryNote.read((await ib.attempt(attempt.id)).problem_detail).message


class TestP2:
    @pytest.mark.parametrize("text", [
        '{"since": 3, "tries": "once"}',
        '{"since": [], "tries": true, "missing": [1], "foreign": "x", "confirmable": 1, "submit": null}',
        '{"tries": -2, "missing_root_since": 5, "lost": {"a": 1}}',
    ])
    async def test_a_note_of_wrong_types_keeps_its_defaults_and_never_stops_a_pass(self, ib, text):
        note = InventoryNote.read(text)
        assert (note.since, note.tries, note.missing, note.foreign, note.confirmable, note.submit) == (
            None, 0, [], [], False, "")
        assert note.since_at() is None and note.missing_root_since is None
        torrent = await ib.torrent(EP11, length=700)
        attempt = await start(ib, torrent)
        ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 700})
        await ib.repo.set_attempt_problem(attempt.id, AttemptProblem.WAITING_LISTING, text)
        await ib.session.commit()
        await ib.call("run_once")
        assert (await ib.attempt(attempt.id)).state is AttemptState.COMPLETE

    async def test_forgetting_that_failed_for_every_old_task_sends_nothing_again(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        await completed(ib, torrent)
        await completed(ib, torrent)

        async def cannot_forget(task_id):
            raise DriveError("temporary forget failure")

        ib.drive.forget_task = cannot_forget
        ib.drive._write_failures[:] = [None, None, "duplicate"]
        latest = await start(ib, torrent)
        assert (latest.state, latest.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        assert len([1 for op, args in ib.drive.calls if op == "submit"]) == 3
