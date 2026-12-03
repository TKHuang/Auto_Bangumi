"""Regressions of the third U3 review round (2026-12-03): the seven groups
the three seats proved (sol R3 P1-1..4 and P2-1..4, grok R3 P1 1-2 and
P2, verify R3 #1-#4), against FakeDrive playing PikPak. Every call runs as
a checked entry under AB_STRICT_MUTATIONS. The PikPak adapter's own
answers to a task delete are in ``test_pikpak_drive_guards.py``, the
manifest fetch's redirects in ``test_torrent_manifest_fetch.py``."""

import json

import pytest

from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    CloudOrigin,
    FileKind,
    Placement,
    Seen,
)
from module.services.downloader.cloud_drive import SubmitRefused
from module.services.inbox import LISTING_PATIENCE, ROOT_GONE_GRACE, InventoryNote
from tests.inbox_helpers import LIBRARY, Inbox, ledger_session

EP = "[A] Show - 11 [1080p].mkv"
EP11 = "Show - 11.mkv"
EP12 = "Show - 12.mkv"
BARE_EP12 = "Show - 12"
PACK = "Show batch"


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "round3.db") as session:
        yield Inbox(session)


async def start(ib, torrent):
    attempt_id = await ib.call("submit", torrent.id)
    assert attempt_id is not None
    return await ib.attempt(attempt_id)


def note_of(row):
    return InventoryNote.read(row.problem_detail)


def forgets(ib):
    return [args[0] for op, args in ib.drive.write_calls if op == "forget_task"]


def posts(ib, folder_id):
    return [args for op, args in ib.drive.calls if op == "submit" and args[1] == folder_id]


async def confirm(ib, attempt):
    assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
    assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
    assert note_of(await ib.attempt(attempt.id)).confirmable
    assert await ib.call("confirm_seen_files", attempt.id)
    return await ib.attempt(attempt.id)


def duplicate_until_forgotten(ib, monkeypatch, old_task, reply="duplicate"):
    """PikPak refusing a second task of the hash while ``old_task`` is
    still listed: by a duplicate error, or by handing back the old task."""
    real = ib.drive.submit

    async def submit(url, folder_id):
        if old_task not in ib.drive.tasks:
            return await real(url, folder_id)
        ib.drive.calls.append(("submit", (url, folder_id)))
        if reply == "duplicate":
            raise SubmitRefused("duplicate", "task_already_exists")
        return ib.drive.tasks[old_task].state()

    monkeypatch.setattr(ib.drive, "submit", submit)


class TestConfirmedWeakTypes:
    """Sol R3 P1-1: the owner's confirmation froze an extensionless file
    with only a weak MIME type as ``other``, so the pack completed on EP11
    alone and EP12's later ``video/x-matroska`` was never taken."""

    @pytest.mark.parametrize("weak", ["application/octet-stream", "Application/Octet-Stream", ""])
    async def test_a_weak_typed_file_stays_required_until_its_type_is_known(self, ib, weak):
        torrent = await ib.torrent(PACK, {EP12: 2000, EP11: 1000}, magnet=True)
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, BARE_EP12: (2000, weak)})
        second = ib.drive._child_named(root, BARE_EP12)
        row = await confirm(ib, attempt)
        kinds = {path: kind for _, path, _, kind in json.loads(note_of(row).confirmed)["files"]}
        assert kinds[f"download/{BARE_EP12}"] == FileKind.UNKNOWN.value
        assert row.state is AttemptState.INVENTORYING
        assert row.problem is AttemptProblem.WAITING_LISTING
        ib.drive.live(second).mime_type = "video/x-matroska"
        ib.clock.tick(minutes=5)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        videos = sorted(f.file_id for f in await ib.files(attempt.id) if f.kind == FileKind.VIDEO)
        assert second in videos and len(videos) == 2

    async def test_a_weak_typed_file_that_turns_out_text_settles_as_an_attachment(self, ib):
        torrent = await ib.torrent(PACK, {EP11: 1000, "README": 40}, magnet=True)
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, "README": (40, "application/octet-stream")})
        readme = ib.drive._child_named(root, "README")
        assert (await confirm(ib, attempt)).state is AttemptState.INVENTORYING
        ib.drive.live(readme).mime_type = "text/plain"
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        row = next(f for f in await ib.files(attempt.id) if f.file_id == readme)
        assert (row.kind, row.mime_type) == (FileKind.OTHER, "text/plain")


class TestLateKnownTypes:
    """Sol R3 P1-2: an extensionless README recorded with no or a weak
    MIME type never took a later ``text/plain``, so a lawful pack waited
    for ever (``no_extension``) and held the torrent's live slot."""

    async def _readme_pack(self, ib, initial):
        torrent = await ib.torrent(PACK, {EP11: 1000, "README": 40, "credits.txt": 50})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {
            EP11: 1000, "README": (40, initial), "credits.txt": (50, "application/octet-stream"),
        }, root_name=PACK)
        return attempt, ib.drive._child_named(root, "README")

    @pytest.mark.parametrize("initial", [None, "application/octet-stream", "APPLICATION/OCTET-STREAM"])
    async def test_a_late_text_type_ends_where_a_first_one_does(self, ib, tmp_path, initial):
        attempt, readme = await self._readme_pack(ib, initial)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        ib.drive.live(readme).mime_type = "text/plain"
        ib.clock.tick(minutes=5)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        late = await ib.attempt(attempt.id)
        late_row = next(f for f in await ib.files(attempt.id) if f.file_id == readme)

        async with ledger_session(tmp_path / "first.db") as session:
            first = Inbox(session)
            other, other_readme = await self._readme_pack(first, "text/plain")
            assert await first.call("advance", other.id) is AttemptState.COMPLETE
            done = await first.attempt(other.id)
            first_row = next(f for f in await first.files(other.id) if f.file_id == other_readme)
        assert (late.state, late.problem) == (done.state, done.problem) == (AttemptState.COMPLETE, None)
        assert (late_row.kind, late_row.mime_type) == (first_row.kind, first_row.mime_type) == (
            FileKind.OTHER, "text/plain")

    async def test_a_video_entry_is_never_settled_as_something_else(self, ib):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        bare = EP.removesuffix(".mkv")
        ib.drive.finish_task(attempt.pikpak_task_id, {bare: (700, "application/octet-stream")})
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = (await ib.files(attempt.id))[0]
        ib.drive.live(row.file_id).mime_type = "text/plain"
        ib.clock.tick(minutes=5)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        row = (await ib.files(attempt.id))[0]
        assert (row.kind, row.mime_type) == (FileKind.UNKNOWN, "application/octet-stream")

    async def test_a_pack_of_attachments_only_still_never_completes(self, ib):
        torrent = await ib.torrent(PACK, {"README": 40, "NOTES": 30})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {"README": (40, None), "NOTES": (30, None)},
                                    root_name=PACK)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        for name in ("README", "NOTES"):
            ib.drive.live(ib.drive._child_named(root, name)).mime_type = "text/plain"
        ib.clock.tick(minutes=5)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.NO_EXTENSION
        assert {(f.kind, f.mime_type) for f in await ib.files(attempt.id)} == {(FileKind.OTHER, "text/plain")}

    async def test_a_known_kind_is_never_settled_again(self, ib):
        async def recorded(file_id, kind, mime):
            return await ib.repo.record_file(account_key="fake:0", file_id=file_id, origin=CloudOrigin.ATTEMPT,
                                             kind=kind, mime_type=mime)

        text = await recorded("F1", FileKind.OTHER, "text/plain")
        video = await recorded("F2", FileKind.VIDEO, None)
        weak = await recorded("F3", FileKind.UNKNOWN, None)
        assert not await ib.repo.settle_file_kind(text.id, mime_type="video/mp4", kind=FileKind.VIDEO)
        assert not await ib.repo.settle_file_kind(video.id, mime_type="text/plain", kind=FileKind.OTHER)
        assert not await ib.repo.settle_file_kind(weak.id, mime_type="Application/Octet-Stream", kind=FileKind.OTHER)
        assert not await ib.repo.settle_file_kind(weak.id, mime_type="text/plain", kind=FileKind.UNKNOWN)
        assert await ib.repo.settle_file_kind(weak.id, mime_type="text/plain", kind=FileKind.OTHER)
        assert not await ib.repo.settle_file_kind(weak.id, mime_type="video/mp4", kind=FileKind.VIDEO)


class TestProvenTasksAreForgotten:
    """Sol R3 P1-3, grok R3 P1 2: a root moved out of the folder after it
    was proven the attempt's (``completed_task_root_relocated``) failed it
    ``unmatched_files``, and that problem kept its task off the list a
    retry may forget; its recorded files still read ``live`` in the inbox."""

    @pytest.mark.parametrize("reply", ["duplicate", "existing_task"])
    async def test_a_relocated_root_task_is_forgotten_on_retry_and_its_files_stay(self, ib, monkeypatch, reply):
        torrent = await ib.torrent(PACK, {EP11: 1000, "Show - 11.ass": 40})
        attempt = await start(ib, torrent)
        old = attempt.pikpak_task_id
        root = ib.drive.finish_task(old, {EP11: 1000, "Show - 11.ass": 40}, root_name=PACK)
        ib.drive.vanish(ib.drive._child_named(root, "Show - 11.ass"))
        ib.drive.tasks[old].phase = "running"
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        assert [f.source_rel_path for f in await ib.files(attempt.id)] == [f"{PACK}/{EP11}"]
        library = await ib.drive.ensure_folder(f"{LIBRARY}/Show")
        await ib.drive.move(root, library)
        ib.drive.tasks[old].phase = "complete"
        ib.clock.tick(minutes=2)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.problem is AttemptProblem.UNMATCHED_FILES and failed.pikpak_task_id == old
        assert note_of(failed).message.startswith("completed_task_root_relocated")
        (row,) = await ib.files(attempt.id)
        assert (row.placement, row.seen) == (Placement.GONE, Seen.LIVE)
        assert ib.drive.path_of(row.file_id).startswith(f"{LIBRARY}/Show/")

        duplicate_until_forgotten(ib, monkeypatch, old, reply)
        retry = await start(ib, torrent)
        assert forgets(ib) == [old]
        assert retry.state is AttemptState.DOWNLOADING and retry.pikpak_task_id not in (None, old)
        assert ib.drive._is_live(root) and ib.drive._is_live(row.file_id)

    @pytest.mark.parametrize("reply", ["duplicate", "existing_task"])
    async def test_a_relocated_single_file_root_is_forgotten_on_retry(self, ib, monkeypatch, reply):
        torrent = await ib.torrent(EP, length=700)
        ib.fail_fetch = True
        attempt = await start(ib, torrent)
        old = attempt.pikpak_task_id
        root = ib.drive.finish_task(old, {EP: 700})
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        library = await ib.drive.ensure_folder(f"{LIBRARY}/Show")
        await ib.drive.move(root, library)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        assert (await ib.attempt(attempt.id)).pikpak_task_id == old
        duplicate_until_forgotten(ib, monkeypatch, old, reply)
        for _ in range(2):
            ib.clock.tick(days=1)
            await ib.call("run_once")
        retry = await start(ib, torrent)
        assert forgets(ib) == [old] and retry.state is AttemptState.DOWNLOADING
        assert ib.drive.nodes[root].parent_id == library and ib.drive._is_live(root)

    async def test_a_folder_moved_out_takes_its_files_out_of_the_inbox(self, ib):
        torrent = await ib.torrent(PACK, {EP11: 1000, EP12: 1000})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, EP12: 1000}, root_name=PACK)
        ib.drive.omit(ib.drive._child_named(root, EP12))
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        library = await ib.drive.ensure_folder(f"{LIBRARY}/Show")
        await ib.drive.move(attempt.inbox_folder_id, library)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        (row,) = await ib.files(attempt.id)
        assert (row.placement, row.seen) == (Placement.GONE, Seen.LIVE)

    async def test_files_still_in_the_folder_stay_in_the_inbox_and_trashed_ones_read_trashed(self, ib):
        torrent = await ib.torrent(PACK, {EP11: 1000, EP12: 1000, "Show - 13.mkv": 1000})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, EP12: 1000, "Show - 13.mkv": 1000},
                                    root_name=PACK)
        ib.drive.omit(ib.drive._child_named(root, "Show - 13.mkv"))
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        await ib.drive.trash(ib.drive._child_named(root, EP12))
        ib.drive.fail_task(attempt.pikpak_task_id)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        rows = {f.source_rel_path: f for f in await ib.files(attempt.id)}
        assert (rows[f"{PACK}/{EP11}"].placement, rows[f"{PACK}/{EP11}"].seen) == (Placement.INBOX, Seen.LIVE)
        assert (rows[f"{PACK}/{EP12}"].placement, rows[f"{PACK}/{EP12}"].seen) == (Placement.GONE, Seen.TRASHED)

    async def test_an_unproven_task_is_still_never_forgotten(self, ib, monkeypatch):
        torrent = await ib.torrent(EP, length=700)
        my_pack = ib.drive.put_folder("", "My Pack")
        foreign = await ib.drive.submit(torrent.url, my_pack)
        real = ib.drive.submit

        async def hand_back(_url, _parent):
            ib.drive.submit = real
            return ib.drive.tasks[foreign.task_id].state()

        ib.drive.submit = hand_back
        attempt = await start(ib, torrent)
        assert attempt.pikpak_task_id == foreign.task_id
        ib.drive.fail_task(foreign.task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.pikpak_task_id is None and note_of(failed).dropped_task == foreign.task_id
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write("duplicate")
        retry = await start(ib, torrent)
        assert forgets(ib) == [] and foreign.task_id in ib.drive.tasks
        assert (retry.state, retry.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)


class TestOwnTasksThatFailEarly:
    """Grok R3 P1 1: our own new task failing before its root file was
    read in the folder (the PikPak 404 second, a seedless torrent), or on
    a poll whose ``stat`` was ``not_visible``, let go of its task ID, so a
    duplicate retry could never forget it. Round 4: nothing proves such a
    task ours (the task list lags and names no folder), so a retry never
    forgets it by itself; the owner does (``forget_unverified_task``)."""

    async def test_a_task_that_fails_before_its_root_is_dropped_and_the_owner_forgets_it(self, ib):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        task_id = attempt.pikpak_task_id
        assert not note_of(attempt).root_verified
        ib.drive.fail_task(task_id, "torrent has no seeds")
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.pikpak_task_id is None and note_of(failed).dropped_task == task_id
        assert not note_of(failed).proven_foreign
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write("duplicate")
        retry = await start(ib, torrent)
        assert forgets(ib) == [] and retry.state is AttemptState.FAILED
        assert f"unverified_dropped_task: task {task_id} of attempt {attempt.id}" in note_of(retry).message
        assert await ib.call("forget_unverified_task", attempt.id)
        assert forgets(ib) == [task_id] and task_id not in ib.drive.tasks
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING

    async def test_a_not_visible_root_on_the_error_poll_waits_for_a_clear_read(self, ib):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        task_id, root = attempt.pikpak_task_id, attempt.root_file_id
        ib.drive._add(attempt.inbox_folder_id, EP, file_id=root, is_folder=False, size=700, complete=False)
        ib.drive.blind(root, 2)
        ib.drive.fail_task(task_id)
        for _ in range(2):
            assert await ib.call("advance", attempt.id) is AttemptState.DOWNLOADING
            assert (await ib.attempt(attempt.id)).pikpak_task_id == task_id
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.pikpak_task_id == task_id and note_of(failed).root_verified
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write("duplicate")
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING
        assert forgets(ib) == [task_id]

    async def test_a_reused_task_whose_root_is_outside_is_proven_foreign(self, ib):
        torrent = await ib.torrent(EP, length=700)
        my_pack = ib.drive.put_folder("", "My Pack")
        foreign = await ib.drive.submit(torrent.url, my_pack)
        real = ib.drive.submit

        async def hand_back(_url, _parent):
            ib.drive.submit = real
            return ib.drive.tasks[foreign.task_id].state()

        ib.drive.submit = hand_back
        attempt = await start(ib, torrent)
        ib.drive._add(my_pack, "show.mkv", file_id=foreign.root_file_id, is_folder=False, size=700)
        ib.drive.fail_task(foreign.task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.pikpak_task_id is None and note_of(failed).proven_foreign
        assert not await ib.call("forget_unverified_task", attempt.id)
        assert forgets(ib) == []

    async def test_a_task_whose_root_shows_up_outside_is_foreign(self, ib):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        elsewhere = ib.drive.put_folder("", "My Pack")
        ib.drive._add(elsewhere, EP, file_id=attempt.root_file_id, is_folder=False, size=700)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.pikpak_task_id is None and note_of(failed).proven_foreign
        assert failed.problem is AttemptProblem.UNMATCHED_FILES

    async def test_a_send_never_reads_the_task_list(self, ib):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        assert [op for op, _ in ib.drive.calls if op == "list_tasks"] == []
        ib.drive.fail_task(attempt.pikpak_task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        assert (await ib.attempt(attempt.id)).pikpak_task_id is None


class TestLostRequiredFiles:
    """Sol R3 P1-4: a recorded required file of a complete task whose root
    is live, lost for good while another entry still waited, held the
    attempt in ``incomplete_listing`` (and the torrent's live slot) for ever."""

    async def _waiting_pack(self, ib):
        torrent = await ib.torrent(PACK, {EP11: 1000, EP12: 2000})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, BARE_EP12: (2000, None)}, root_name=PACK)
        old, second = ib.drive._child_named(root, EP11), ib.drive._child_named(root, BARE_EP12)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        ib.drive.live(second).mime_type = "video/x-matroska"
        return torrent, attempt, root, old

    async def test_a_permanently_gone_file_fails_after_the_grace(self, ib):
        torrent, attempt, root, old = await self._waiting_pack(ib)
        ib.drive.vanish(old)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(seconds=ROOT_GONE_GRACE.total_seconds() - 1)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(seconds=2)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.problem is AttemptProblem.NO_FILES and failed.pikpak_task_id is not None
        assert note_of(failed).message.startswith("completed_task_required_file_gone")
        assert await ib.call("submit", torrent.id) is not None

    async def test_a_trashed_file_fails_at_once(self, ib):
        torrent, attempt, _, old = await self._waiting_pack(ib)
        await ib.drive.trash(old)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.problem is AttemptProblem.NO_FILES
        assert note_of(failed).message.startswith("completed_task_required_file_trashed")

    async def test_a_file_moved_out_of_the_root_fails_at_once(self, ib):
        torrent, attempt, _, old = await self._waiting_pack(ib)
        library = await ib.drive.ensure_folder(f"{LIBRARY}/Show")
        await ib.drive.move(old, library)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.problem is AttemptProblem.UNMATCHED_FILES
        assert note_of(failed).message.startswith("completed_task_required_file_relocated")

    async def test_a_not_visible_or_unlisted_file_never_fails(self, ib):
        torrent, attempt, _, old = await self._waiting_pack(ib)
        ib.drive.omit(old)
        ib.drive.blind(old, 3)
        for _ in range(3):
            ib.clock.tick(minutes=20)
            assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE

    async def test_a_running_task_never_takes_this_exit(self, ib):
        torrent, attempt, _, old = await self._waiting_pack(ib)
        ib.drive.tasks[attempt.pikpak_task_id].phase = "running"
        await ib.drive.trash(old)
        ib.clock.tick(hours=1)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING

    async def test_a_lost_optional_file_still_completes(self, ib):
        torrent = await ib.torrent(PACK, {EP11: 1000, "Show - 11.ass": 40, EP12: 2000})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, "Show - 11.ass": 40,
                                                             BARE_EP12: (2000, None)}, root_name=PACK)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        await ib.drive.trash(ib.drive._child_named(root, "Show - 11.ass"))
        ib.drive.live(ib.drive._child_named(root, BARE_EP12)).mime_type = "video/mp4"
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE


class TestConfirmedManifestSurvives:
    """Verify R3 #1, sol R3 P2-3, grok R3 P2: a failure wrote a new note
    without the owner's ``confirmed`` manifest, so the attempt's recorded
    ``manifest_index`` values lost the list they index; and U4 had only
    the hash's manifest (another index space) to read."""

    async def _confirmed_partial(self, ib):
        magnet = await ib.torrent(PACK, {EP12: 2000, EP11: 1000}, magnet=True)
        attempt = await start(ib, magnet)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, BARE_EP12: (2000, None)},
                                    root_name=PACK)
        confirmed = await confirm(ib, attempt)
        assert confirmed.state is AttemptState.INVENTORYING
        return magnet, confirmed, root

    async def test_a_failure_keeps_the_confirmed_manifest(self, ib):
        magnet, attempt, root = await self._confirmed_partial(ib)
        kept = note_of(attempt).confirmed
        await ib.drive.trash(root)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        assert note_of(await ib.attempt(attempt.id)).confirmed == kept
        manifest = await ib.call("manifest_for_attempt", attempt.id)
        by_index = {f.index: f.rel_path for f in manifest.files}
        assert {f.manifest_index: f.source_rel_path for f in await ib.files(attempt.id)}.items() <= by_index.items()

    async def test_the_attempt_manifest_comes_before_the_hashs(self, ib):
        magnet, attempt, root = await self._confirmed_partial(ib)
        canonical = await ib.torrent(PACK, {EP12: 2000, EP11: 1000}, group="HTTP")
        other = await start(ib, canonical)
        ib.drive.finish_task(other.pikpak_task_id, {EP12: 2000, EP11: 1000}, root_name=PACK)
        assert await ib.call("advance", other.id) is AttemptState.COMPLETE
        mine = await ib.call("manifest_for_attempt", attempt.id)
        theirs = await ib.call("manifest_for_attempt", other.id)
        _, hashs = await ib.repo.manifest(magnet.hash)
        assert theirs == hashs and mine != hashs
        indexed = {f.manifest_index: f.source_rel_path for f in await ib.files(attempt.id)}
        assert indexed.items() <= {f.index: f.rel_path for f in mine.files}.items()

    @pytest.mark.parametrize("files", [
        [[0, "a/x.mkv", 1, "video"], [0, "a/y.mkv", 1, "video"]],
        [[-1, "a/x.mkv", 1, "video"]],
        [[0, "a/x.mkv", -5, "video"]],
        [[0, "a/x.mkv", 1, "video"], [1, "a/x.mkv", 1, "video"]],
        [[0, "a/x.mkv", 1, "film"]],
    ], ids=["same_index", "negative_index", "negative_size", "same_path", "bad_kind"])
    async def test_a_malformed_confirmed_manifest_is_none_never_the_hashs(self, ib, files):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        note = InventoryNote(confirmed=json.dumps({"root": "a", "files": files}))
        await ib.repo.set_attempt_problem(attempt.id, None, note.text())
        await ib.session.commit()
        assert await ib.repo.manifest(torrent.hash) is not None
        assert await ib.call("manifest_for_attempt", attempt.id) is None


class TestSmallerGaps:
    """Verify R3 #2 (a throttled resend posted a third time) and sol R3
    P2-2 (the first unreadable task read took a healthy wait's time)."""

    async def test_a_resend_refused_as_throttled_fails_and_never_posts_again(self, ib, monkeypatch):
        torrent = await ib.torrent(EP, length=700)
        first = await start(ib, torrent)
        ib.drive.finish_task(first.pikpak_task_id, {EP: 700})
        assert await ib.call("advance", first.id) is AttemptState.COMPLETE
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write("duplicate")
        ib.drive.fail_next_write(None)
        ib.drive.fail_next_write("throttled")
        retry = await start(ib, torrent)
        assert (retry.state, retry.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        assert "throttled_after_retry" in note_of(retry).message
        ib.clock.tick(hours=1)
        await ib.call("run_once")
        assert len(posts(ib, retry.inbox_folder_id)) == 2

    async def test_the_task_read_has_its_own_patience(self, ib, monkeypatch):
        subtitle = "Show - 11.ass"
        torrent = await ib.torrent(PACK, {EP11: 1000, subtitle: 42})
        attempt = await start(ib, torrent)
        task = ib.drive.tasks[attempt.pikpak_task_id]
        root = ib.drive._add(attempt.inbox_folder_id, PACK, file_id=task.root_file_id, is_folder=True)
        ib.drive.put_file(root, EP11, 1000)
        ib.drive.start_task(task.task_id)
        task.file_size = 1042
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(minutes=40)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING

        async def not_listed(_task_id):
            return None

        monkeypatch.setattr(ib.drive, "task", not_listed)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.WAITING_LISTING
        ib.clock.tick(seconds=LISTING_PATIENCE.total_seconds() - 1)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.WAITING_LISTING
        ib.clock.tick(seconds=1)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.INCOMPLETE_LISTING
        ib.drive.put_file(root, subtitle, 42)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
