"""Regressions of the fourth U3 review round (2026-12-03): the six groups
the three seats proved (verify R4 #1-#4, sol R4 P1-1..4 and P2-1..3,
grok R4 P2), against FakeDrive playing PikPak and, for the adapter, the
real ``PikPakDrive`` over ``httpx.MockTransport`` (in
``test_pikpak_drive_guards.py``). Every inbox call runs as
a checked entry under AB_STRICT_MUTATIONS. No test reaches the network."""

import json

import pytest

from module.domain import media_types
from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    CloudOrigin,
    FileKind,
    Placement,
    Seen,
)
from module.domain.media_types import file_kind, weak_mime
from module.services import inbox as inbox_module
from module.services.downloader.cloud_drive import DriveError, SubmitRefused
from module.services.inbox import InboxService, InventoryNote
from tests.fake_drive import FakeDrive
from tests.inbox_helpers import Inbox, ledger_session

EP = "[A] Show - 11 [1080p].mkv"
EP11 = "Show - 11.mkv"
EP12 = "Show - 12.mkv"
EP13 = "Show - 13.mkv"
BARE_EP12 = "Show - 12"
BARE_EP13 = "Show - 13"
PACK = "Show batch"


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "round4.db") as session:
        yield Inbox(session)


async def start(ib, torrent):
    attempt_id = await ib.call("submit", torrent.id)
    assert attempt_id is not None
    return await ib.attempt(attempt_id)


def note_of(row):
    return InventoryNote.read(row.problem_detail)


def forgets(ib):
    return [args[0] for op, args in ib.drive.write_calls if op == "forget_task"]


def duplicate_while(ib, monkeypatch, old_task):
    """PikPak refusing a second task of the hash while ``old_task`` is listed."""
    real = ib.drive.submit

    async def submit(url, folder_id):
        if old_task not in ib.drive.tasks:
            return await real(url, folder_id)
        ib.drive.calls.append(("submit", (url, folder_id)))
        raise SubmitRefused("duplicate", "task_already_exists")

    monkeypatch.setattr(ib.drive, "submit", submit)


def hand_back(ib, task_id):
    """The next submit answers ``task_id`` (PikPak's duplicate answer)."""
    real = ib.drive.submit

    async def submit(_url, _parent):
        ib.drive.submit = real
        return ib.drive.tasks[task_id].state()

    ib.drive.submit = submit


async def own_early_failure(ib):
    """An attempt whose own new task failed before its root appeared."""
    torrent = await ib.torrent(EP, length=700)
    attempt = await start(ib, torrent)
    task_id = attempt.pikpak_task_id
    ib.drive.fail_task(task_id, "torrent has no seeds")
    assert await ib.call("advance", attempt.id) is AttemptState.FAILED
    return torrent, await ib.attempt(attempt.id), task_id


class TestTheTaskListNeverProvesATaskOurs:
    """Verify R4 #1, sol R4 P1-1/P1-2 (the adapter's own task list and
    task delete: ``test_pikpak_drive_guards.py::TestPikPakTaskAnswersAreChecked``): a task the lagging task list left
    out (or a 200 with ``error_code=16`` and no rows) was taken for one the
    send made (``task_born_here``) and forgotten on a retry; a snapshot that
    failed left our own task stuck for good."""

    @pytest.mark.parametrize("listing", ["cached_empty", "unreadable"])
    async def test_a_foreign_task_the_list_left_out_is_never_forgotten(self, ib, monkeypatch, listing):
        torrent = await ib.torrent(EP, length=700)
        my_pack = ib.drive.put_folder("", "My Pack")
        foreign = await ib.drive.submit(torrent.url, my_pack)

        async def lagging():
            if listing == "unreadable":
                raise DriveError("PikPak could not list tasks: HTTP 200 error_code 16")
            return []

        monkeypatch.setattr(ib.drive, "list_tasks", lagging)
        hand_back(ib, foreign.task_id)
        attempt = await start(ib, torrent)
        assert attempt.pikpak_task_id == foreign.task_id
        ib.drive.fail_task(foreign.task_id)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.pikpak_task_id is None and note_of(failed).dropped_task == foreign.task_id
        duplicate_while(ib, monkeypatch, foreign.task_id)
        for _ in range(3):
            retry = await start(ib, torrent)
            assert retry.state is AttemptState.FAILED
        assert forgets(ib) == [] and foreign.task_id in ib.drive.tasks

    async def test_a_submit_never_reads_the_task_list(self, ib):
        torrent = await ib.torrent(EP, length=700)
        await start(ib, torrent)
        assert "list_tasks" not in [op for op, _ in ib.drive.calls]

    async def test_a_duplicate_names_the_failed_attempt_the_owner_may_forget(self, ib, monkeypatch):
        torrent, failed, task_id = await own_early_failure(ib)
        assert not note_of(failed).proven_foreign
        duplicate_while(ib, monkeypatch, task_id)
        retry = await start(ib, torrent)
        assert (retry.state, retry.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        assert f"unverified_dropped_task: task {task_id} of attempt {failed.id}" in note_of(retry).message
        assert forgets(ib) == []


class TestTheOwnerForgetsAnUnverifiedTask:
    """The owner's exit (``forget_unverified_task``) for a task that failed
    before anything proved whose it is: forgotten only after a fresh read
    shows it in ``error`` with its root gone or in the folder."""

    async def test_an_own_early_failure_is_forgotten_and_the_retry_downloads(self, ib, monkeypatch):
        torrent, failed, task_id = await own_early_failure(ib)
        duplicate_while(ib, monkeypatch, task_id)
        assert await ib.call("forget_unverified_task", failed.id)
        assert forgets(ib) == [task_id] and task_id not in ib.drive.tasks
        note = note_of(await ib.attempt(failed.id))
        assert (note.dropped_task, note.forgotten_task) == (None, task_id)
        assert not await ib.call("forget_unverified_task", failed.id)
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING
        assert forgets(ib) == [task_id]

    async def test_a_snapshot_that_failed_no_longer_strands_the_task(self, ib, monkeypatch):
        async def unreadable():
            raise DriveError("PikPak could not list tasks: HTTP 503")

        monkeypatch.setattr(ib.drive, "list_tasks", unreadable)
        torrent, failed, task_id = await own_early_failure(ib)
        assert await ib.call("forget_unverified_task", failed.id)
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING

    @pytest.mark.parametrize("phase", ["running", "complete", "missing", "unreadable"])
    async def test_a_task_not_in_error_is_never_forgotten(self, ib, monkeypatch, phase):
        _, failed, task_id = await own_early_failure(ib)
        if phase == "running":
            ib.drive.start_task(task_id)
        elif phase == "complete":
            ib.drive.tasks[task_id].phase = "complete"
        elif phase == "missing":
            del ib.drive.tasks[task_id]
        else:
            async def unreadable(_task_id):
                raise DriveError("task list timed out")

            monkeypatch.setattr(ib.drive, "task", unreadable)
        assert not await ib.call("forget_unverified_task", failed.id)
        assert forgets(ib) == []
        assert note_of(await ib.attempt(failed.id)).dropped_task == task_id

    async def test_a_root_live_outside_the_folder_proves_it_foreign(self, ib):
        _, failed, task_id = await own_early_failure(ib)
        my_pack = ib.drive.put_folder("", "My Pack")
        ib.drive._add(my_pack, EP, file_id=note_of(failed).dropped_root, is_folder=False, size=700)
        assert not await ib.call("forget_unverified_task", failed.id)
        note = note_of(await ib.attempt(failed.id))
        assert note.proven_foreign and note.dropped_task == task_id
        assert not await ib.call("forget_unverified_task", failed.id)
        assert forgets(ib) == []

    async def test_a_root_trashed_from_outside_proves_it_foreign(self, ib):
        _, failed, _ = await own_early_failure(ib)
        my_pack = ib.drive.put_folder("", "My Pack")
        root = ib.drive._add(my_pack, EP, file_id=note_of(failed).dropped_root, is_folder=False, size=700)
        await ib.drive.trash(root)
        assert not await ib.call("forget_unverified_task", failed.id)
        assert note_of(await ib.attempt(failed.id)).proven_foreign and forgets(ib) == []

    async def test_a_root_not_visible_refuses(self, ib):
        _, failed, _ = await own_early_failure(ib)
        ib.drive.blind(note_of(failed).dropped_root)
        assert not await ib.call("forget_unverified_task", failed.id)
        assert not note_of(await ib.attempt(failed.id)).proven_foreign and forgets(ib) == []

    @pytest.mark.parametrize("where", ["live", "trashed"])
    async def test_a_root_in_the_folder_is_forgotten(self, ib, where):
        _, failed, task_id = await own_early_failure(ib)
        root = ib.drive._add(failed.inbox_folder_id, EP, file_id=note_of(failed).dropped_root, is_folder=False,
                             size=700, complete=False)
        if where == "trashed":
            await ib.drive.trash(root)
        assert await ib.call("forget_unverified_task", failed.id)
        assert forgets(ib) == [task_id]

    async def test_a_proven_foreign_attempt_is_refused_before_any_read(self, ib):
        _, failed, _ = await own_early_failure(ib)
        note = note_of(failed)
        note.proven_foreign = True
        await ib.repo.set_attempt_problem(failed.id, failed.problem, note.text(), None)
        await ib.session.commit()
        reads = len(ib.drive.calls)
        assert not await ib.call("forget_unverified_task", failed.id)
        assert len(ib.drive.calls) == reads

    async def test_a_task_another_attempt_holds_is_never_forgotten(self, ib):
        torrent, failed, task_id = await own_early_failure(ib)
        hand_back(ib, task_id)
        holder = await start(ib, torrent)
        assert holder.pikpak_task_id == task_id
        assert not await ib.call("forget_unverified_task", failed.id)
        assert forgets(ib) == []

    async def test_an_attempt_of_another_account_or_still_live_is_refused(self, ib):
        torrent = await ib.torrent(EP, length=700)
        live = await start(ib, torrent)
        assert not await ib.call("forget_unverified_task", live.id)
        _, failed, _ = await own_early_failure(ib)
        other = Inbox(ib.session, drive=FakeDrive("fake:1111111111111111"))
        other.service = InboxService(ib.session, other.drive, library_path="/Bangumi-dev", now_fn=ib.clock)
        assert not await other.call("forget_unverified_task", failed.id)
        assert other.drive.calls == [] and forgets(ib) == []


async def waiting_pack(ib):
    """A complete pack whose three files are recorded, the third waiting
    for its MIME type: the inventory stays open."""
    torrent = await ib.torrent(PACK, {EP11: 1000, EP12: 2000, EP13: 3000})
    attempt = await start(ib, torrent)
    root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, EP12: 2000, BARE_EP13: (3000, None)},
                                root_name=PACK)
    assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
    assert len(await ib.files(attempt.id)) == 3
    return attempt, root, *(ib.drive._child_named(root, name) for name in (EP11, EP12, BARE_EP13))


class TestTheGoneGraceIsPerFile:
    """Verify R4 #2, sol R4 P1-3: the ten minutes one file read gone were
    counted for another that read gone once, and a file read live again
    just before the failure could not take it back."""

    async def test_another_file_gone_once_starts_its_own_clock(self, ib):
        attempt, root, first, second, third = await waiting_pack(ib)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(minutes=10)
        ib.drive.nodes[first].gone = False
        ib.drive.vanish(second)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        since = note_of(await ib.attempt(attempt.id)).missing_files_since
        assert since == {second: ib.clock().isoformat()}
        ib.drive.nodes[second].gone = False
        ib.drive.live(third).mime_type = "video/x-matroska"
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE

    async def test_the_same_file_gone_ten_minutes_still_ends_it(self, ib):
        attempt, root, first, second, third = await waiting_pack(ib)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(minutes=10)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        failed = await ib.attempt(attempt.id)
        assert failed.problem is AttemptProblem.NO_FILES
        assert f"completed_task_required_file_gone: {PACK}/{EP11} ({first})" in note_of(failed).message
        rows = {f.file_id: (f.placement, f.seen) for f in await ib.files(attempt.id)}
        assert rows[first] == (Placement.GONE, Seen.CONFIRMED_GONE)
        assert rows[second] == (Placement.INBOX, Seen.LIVE)

    async def test_a_file_read_live_just_before_the_failure_takes_it_back(self, ib):
        attempt, root, first, second, third = await waiting_pack(ib)
        ib.drive.omit(second)
        ib.drive._gone_reads[second] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(minutes=10)
        ib.drive._gone_reads[second] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert second not in note_of(row).missing_files_since
        assert {f.placement for f in await ib.files(attempt.id)} == {Placement.INBOX}
        ib.drive.unomit(second)
        ib.drive.live(third).mime_type = "video/x-matroska"
        ib.clock.tick(minutes=15)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE


class TestAFailureKeepsALiveSibling:
    """Sol R4 P1-4: one 404 while the failure read the files again released
    a file still live in the inbox as ``gone``/``confirmed_gone``."""

    async def test_one_404_of_a_sibling_keeps_it_in_the_inbox(self, ib):
        attempt, root, first, second, _ = await waiting_pack(ib)
        await ib.drive.trash(first)
        ib.drive._gone_reads[second] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        assert "completed_task_required_file_trashed" in note_of(await ib.attempt(attempt.id)).message
        rows = {f.file_id: (f.placement, f.seen) for f in await ib.files(attempt.id)}
        assert rows[first] == (Placement.GONE, Seen.TRASHED)
        assert rows[second] == (Placement.INBOX, Seen.NOT_VISIBLE)
        assert ib.drive.live(second)

    async def test_a_task_error_with_one_404_keeps_the_file(self, ib):
        attempt, root, first, _, _ = await waiting_pack(ib)
        ib.drive.fail_task(attempt.pikpak_task_id)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        rows = {f.file_id: (f.placement, f.seen) for f in await ib.files(attempt.id)}
        assert rows[first] == (Placement.INBOX, Seen.NOT_VISIBLE)

    async def test_files_of_a_root_gone_for_good_leave_the_inbox(self, ib):
        attempt, root, first, second, third = await waiting_pack(ib)
        for file_id in (root, first, second, third):
            ib.drive.vanish(file_id)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(minutes=10)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        assert "completed_task_root_gone" in note_of(await ib.attempt(attempt.id)).message
        assert {(f.placement, f.seen) for f in await ib.files(attempt.id)} == {(Placement.GONE, Seen.CONFIRMED_GONE)}


class TestMimeTypesAreNormalized:
    """Sol R4 P2-1: a weak type with parameters, or one that is no MIME
    type at all, was taken as a known one."""

    @pytest.mark.parametrize("mime", [None, "", "  ", "application/octet-stream",
                                      "Application/Octet-Stream; version=1", "definitely not a media type",
                                      "video", "/mp4", "video/", "video/mp4 extra"])
    def test_a_missing_malformed_or_octet_stream_type_is_weak(self, mime):
        assert weak_mime(mime)

    @pytest.mark.parametrize(("mime", "essence", "kind"), [
        ("Video/MP4; codecs=avc1", "video/mp4", FileKind.VIDEO),
        ("video/x-matroska", "video/x-matroska", FileKind.VIDEO),
        ("text/plain; charset=utf-8", "text/plain", FileKind.OTHER),
    ])
    def test_a_known_type_is_read_by_its_essence(self, mime, essence, kind):
        assert (media_types.mime_essence(mime), weak_mime(mime), file_kind("Show - 12", mime)) == (essence, False, kind)

    @pytest.mark.parametrize("weak", ["application/octet-stream; version=1", "definitely not a media type"])
    async def test_a_confirmed_file_of_such_a_type_stays_required(self, ib, weak):
        torrent = await ib.torrent(PACK, {EP12: 2000, EP11: 1000}, magnet=True)
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, BARE_EP12: (2000, weak)})
        second = ib.drive._child_named(root, BARE_EP12)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert await ib.call("confirm_seen_files", attempt.id)
        row = await ib.attempt(attempt.id)
        kinds = {path: kind for _, path, _, kind in json.loads(note_of(row).confirmed)["files"]}
        assert kinds[f"download/{BARE_EP12}"] == FileKind.UNKNOWN.value
        assert row.state is AttemptState.INVENTORYING
        ib.drive.live(second).mime_type = "video/x-matroska"
        ib.clock.tick(minutes=5)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        assert {f.kind for f in await ib.files(attempt.id)} == {FileKind.VIDEO}

    @pytest.mark.parametrize("weak", [None, "definitely not a media type", "application/octet-stream; v=1"])
    async def test_a_readme_settles_from_a_late_text_type_with_parameters(self, ib, weak):
        torrent = await ib.torrent(PACK, {EP11: 1000, "README": 40})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, "README": (40, weak)}, root_name=PACK)
        readme = ib.drive._child_named(root, "README")
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        ib.drive.live(readme).mime_type = "text/plain; charset=utf-8"
        ib.clock.tick(minutes=5)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        row = next(f for f in await ib.files(attempt.id) if f.file_id == readme)
        assert (row.kind, row.mime_type) == (FileKind.OTHER, "text/plain; charset=utf-8")


class TestAManifestVideoWaitsForAVideoType:
    """Verify R4 #3: a ``.torrent`` video the cloud saved with no extension
    and first called ``text/plain`` or ``text/vtt`` was recorded ``other``,
    and the pack completed on its other video, that one never a video."""

    @pytest.mark.parametrize("first", ["text/plain", "text/vtt", "application/octet-stream", None])
    async def test_it_is_recorded_unknown_and_completes_once_a_video(self, ib, first):
        torrent = await ib.torrent(PACK, {EP11: 1000, EP12: 2000})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, {EP11: 1000, BARE_EP12: (2000, first)}, root_name=PACK)
        second = ib.drive._child_named(root, BARE_EP12)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = next(f for f in await ib.files(attempt.id) if f.file_id == second)
        assert (row.kind, row.mime_type) == (FileKind.UNKNOWN, first)
        ib.clock.tick(minutes=31)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.NO_EXTENSION
        ib.drive.live(second).mime_type = "video/mp4"
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        row = next(f for f in await ib.files(attempt.id) if f.file_id == second)
        assert (row.kind, row.mime_type) == (FileKind.VIDEO, "video/mp4")


class TestSettlingAKindIsOneWay:
    async def _row(self, ib, kind, mime):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        row = await ib.repo.record_file(
            account_key=ib.drive.account_key, file_id="F_SETTLE", origin=CloudOrigin.ATTEMPT, kind=kind,
            placement=Placement.INBOX, attempt_id=attempt.id, manifest_index=0, source_rel_path=EP, size=700,
            mime_type=mime, parent_id=attempt.inbox_folder_id, name="x")
        await ib.session.commit()
        return row.id

    @pytest.mark.parametrize(("kind", "mime", "to_mime", "to_kind", "settles"), [
        (FileKind.UNKNOWN, "text/plain", "video/mp4", FileKind.VIDEO, True),
        (FileKind.UNKNOWN, "text/plain", "text/plain", FileKind.OTHER, False),
        (FileKind.UNKNOWN, None, "text/plain", FileKind.OTHER, True),
        (FileKind.OTHER, "definitely not a media type", "video/mp4", FileKind.VIDEO, True),
        (FileKind.OTHER, "application/octet-stream; version=1", "text/plain", FileKind.OTHER, True),
        (FileKind.OTHER, "text/plain", "video/mp4", FileKind.VIDEO, False),
        (FileKind.VIDEO, None, "text/plain", FileKind.OTHER, False),
        (FileKind.SUBTITLE, None, "video/mp4", FileKind.VIDEO, False),
        (FileKind.UNKNOWN, None, "application/octet-stream; v=2", FileKind.OTHER, False),
    ])
    async def test_only_an_open_kind_settles(self, ib, kind, mime, to_mime, to_kind, settles):
        ref = await self._row(ib, kind, mime)
        assert await ib.repo.settle_file_kind(ref, mime_type=to_mime, kind=to_kind) is settles
        await ib.session.commit()
        (row,) = await ib.repo.files([ref])
        assert (FileKind(row.kind), row.mime_type) == ((to_kind, to_mime) if settles else (kind, mime))


VALID = json.dumps({"root": "", "files": [[0, "a.mkv", 1, "video"], [1, "b.mkv", 2, "video"]]})

MALFORMED = {
    "empty_string": "",
    "list": [],
    "object": {},
    "integer": 123,
    "bad_json": "{",
    "json_list": "[]",
    "no_files": json.dumps({"root": "", "files": []}),
    "gap_index": json.dumps({"root": "", "files": [[99, "a.mkv", 3, "video"]]}),
    "index_twice": json.dumps({"root": "", "files": [[0, "a.mkv", 1, "video"], [0, "b.mkv", 1, "video"]]}),
    "path_twice": json.dumps({"root": "", "files": [[0, "a.mkv", 1, "video"], [1, "a.mkv", 1, "video"]]}),
    "bool_index": json.dumps({"root": "", "files": [[True, "a.mkv", 1, "video"]]}),
    "string_size": json.dumps({"root": "", "files": [[0, "a.mkv", "1", "video"]]}),
    "bad_kind": json.dumps({"root": "", "files": [[0, "a.mkv", 1, "movie"]]}),
    "short_row": json.dumps({"root": "", "files": [[0, "a.mkv", 1]]}),
    "string_row": json.dumps({"root": "", "files": ["0abc"]}),
    "no_root": json.dumps({"files": [[0, "a.mkv", 1, "video"]]}),
}


class TestAConfirmedManifestIsReadOneWay:
    """Verify R4 #4, sol R4 P2-2: a ``confirmed`` that was present but not
    a string was read as absent, so the hash's manifest (another index
    space) stood in; a gap in the indexes was let through; and the
    inventory and ``manifest_for_attempt`` read a broken one differently."""

    @pytest.mark.parametrize("value", list(MALFORMED.values()), ids=list(MALFORMED))
    def test_a_malformed_value_is_present_and_gives_no_manifest(self, value):
        note = InventoryNote.read(json.dumps({"confirmed": value}))
        assert inbox_module._owner_manifest(note, "0" * 40) == (True, None)
        assert json.loads(note.text())["confirmed"] == value

    @pytest.mark.parametrize("text", ["{}", json.dumps({"confirmed": None}), ""])
    def test_no_value_is_absent(self, text):
        assert inbox_module._owner_manifest(InventoryNote.read(text), "0" * 40) == (False, None)

    def test_a_well_formed_value_is_the_manifest(self):
        present, manifest = inbox_module._owner_manifest(InventoryNote.read(json.dumps({"confirmed": VALID})), "0" * 40)
        assert present and [(f.index, f.rel_path) for f in manifest.files] == [(0, "a.mkv"), (1, "b.mkv")]

    @pytest.mark.parametrize("value", list(MALFORMED.values()), ids=list(MALFORMED))
    async def test_manifest_for_attempt_never_gives_the_hashs_in_its_place(self, ib, value):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        assert await ib.call("manifest_for_attempt", attempt.id) is not None
        await ib.repo.set_attempt_problem(attempt.id, None, json.dumps({"confirmed": value}), None)
        await ib.session.commit()
        assert await ib.call("manifest_for_attempt", attempt.id) is None

    @pytest.mark.parametrize("value", ["", [], 123, "{"], ids=["empty_string", "list", "integer", "bad_json"])
    async def test_the_inventory_never_completes_on_the_hashs_manifest(self, ib, value):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        bare = EP.removesuffix(".mkv")
        root = ib.drive.finish_task(attempt.pikpak_task_id, {bare: (700, None)})
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        note = note_of(row)
        note.confirmed = value
        await ib.repo.set_attempt_problem(attempt.id, row.problem, note.text(), None)
        await ib.session.commit()
        ib.drive.live(root).mime_type = "video/x-matroska"
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.MANIFEST_MISSING
        assert note_of(row).message.startswith("confirmed_manifest_malformed")
        assert note_of(row).confirmed == value and not note_of(row).confirmable
        assert not await ib.call("confirm_seen_files", attempt.id)
