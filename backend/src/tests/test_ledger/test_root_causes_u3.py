"""Root causes #4, #5 and #6 of the interrogate verdict, closed by the
inbox (U3), each against FakeDrive playing PikPak's failures. U4 and U5
add the others (``test_rc01``..``test_rc14``).

rc04: a retry of one info-hash picked the old attempt's files. Each
attempt is its own row, folder and task; a submit refused for its hash
forgets only tasks of finished attempts the ledger recorded.
rc05: one listing was taken as complete, and a folder PikPak listed in part
as empty. Only a full listing with every required manifest entry completes
an attempt; a foreign file is never recorded; nothing cleans a folder
without two full empty listings a day apart.
rc06: a retry rescanned and lost the file ids and the MIME type. The ledger
records path, MIME type and kind the first time a file is seen and keeps
them; an extensionless ``video/x-matroska`` file is a video (令和 EP11/12).
"""

import json
from datetime import timedelta

import pytest
from sqlalchemy import update

from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    FileKind,
    Placement,
    Seen,
)
from module.domain.media_types import media_extension
from module.domain.models.ledger import CloudFile
from module.services.attempt_note import InventoryNote
from module.services.downloader.cloud_drive import SubmitRefused
from module.services.downloader.pikpak.tasks import extract_hash
from module.services.inbox import EMPTY_FOLDER_GAP, LISTING_PATIENCE
from tests.inbox_helpers import Inbox, ledger_session

EP11 = "[A] Show - 11 [1080p].mkv"


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "rc.db") as session:
        yield Inbox(session)


async def start(ib, torrent):
    attempt_id = await ib.call("submit", torrent.id)
    return await ib.attempt(attempt_id)


async def downloaded(ib, torrent, files, root_name=None):
    attempt = await start(ib, torrent)
    ib.drive.finish_task(attempt.pikpak_task_id, files, root_name=root_name)
    return attempt


class TestRc04RetriesAreSeparateAttempts:
    async def test_two_attempts_of_one_hash_never_share_a_folder_task_or_file(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        first = await downloaded(ib, torrent, {EP11: (700, "video/x-matroska")})
        assert await ib.call("advance", first.id) is AttemptState.COMPLETE
        second = await downloaded(ib, torrent, {EP11: (700, "video/x-matroska")})
        assert await ib.call("advance", second.id) is AttemptState.COMPLETE
        first, second = await ib.attempt(first.id), await ib.attempt(second.id)
        assert first.info_hash == second.info_hash and first.id != second.id
        assert first.inbox_folder_id != second.inbox_folder_id
        assert first.pikpak_task_id != second.pikpak_task_id
        (old,), (new,) = await ib.files(first.id), await ib.files(second.id)
        assert old.file_id == first.root_file_id and new.file_id == second.root_file_id
        assert ib.drive.nodes[new.file_id].parent_id == second.inbox_folder_id
        assert ("forget_task", (first.pikpak_task_id,)) not in ib.drive.write_calls

    def refuse_a_known_hash(self, ib, *, reuse: bool = False):
        """PikPak refusing (or handing back) a task for a hash it already has."""
        real = ib.drive.submit

        async def submit(url, parent_id):
            same = [t for t in ib.drive.tasks.values() if extract_hash(t.url) == extract_hash(url)]
            if same and reuse:
                return same[0].state()
            if same:
                raise SubmitRefused("duplicate", "task_duplicated: the resource already exists")
            return await real(url, parent_id)

        ib.drive.submit = submit

    async def finished_first(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        first = await downloaded(ib, torrent, {EP11: 700})
        assert await ib.call("advance", first.id) is AttemptState.COMPLETE
        return torrent, await ib.attempt(first.id)

    async def test_a_refused_hash_forgets_only_the_finished_attempts_task_then_sends(self, ib):
        torrent, first = await self.finished_first(ib)
        self.refuse_a_known_hash(ib)
        second = await start(ib, torrent)
        assert second.state is AttemptState.DOWNLOADING
        assert second.pikpak_task_id not in (None, first.pikpak_task_id)
        forgotten = [args for name, args in ib.drive.write_calls if name == "forget_task"]
        assert forgotten == [(first.pikpak_task_id,)]
        assert ib.drive.live(first.root_file_id)
        assert (await ib.files(first.id))[0].file_id == first.root_file_id

    async def test_a_task_the_ledger_does_not_name_or_a_live_attempts_task_is_never_forgotten(self, ib):
        torrent, first = await self.finished_first(ib)
        stranger_folder = ib.drive.put_folder("", "My Pack")
        stranger = await ib.drive.submit(torrent.url, stranger_folder)
        other = await ib.torrent(EP11, length=700, group="B")
        assert other.hash == torrent.hash
        self.refuse_a_known_hash(ib)
        live = await start(ib, other)
        assert (live.state, live.problem) == (AttemptState.FAILED, AttemptProblem.TASK_ERROR)
        forgotten = [args[0] for name, args in ib.drive.write_calls if name == "forget_task"]
        assert stranger.task_id not in forgotten
        assert forgotten == [first.pikpak_task_id]
        assert stranger.task_id in ib.drive.tasks

    async def test_a_handed_back_old_task_is_forgotten_and_a_new_one_taken(self, ib):
        torrent, first = await self.finished_first(ib)
        self.refuse_a_known_hash(ib, reuse=True)
        second = await start(ib, torrent)
        assert second.state is AttemptState.DOWNLOADING
        assert second.pikpak_task_id != first.pikpak_task_id
        assert ib.drive.tasks[second.pikpak_task_id].parent_id == second.inbox_folder_id
        assert (await ib.attempt(first.id)).pikpak_task_id == first.pikpak_task_id

    async def test_a_task_of_another_live_attempt_is_never_taken(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        first = await start(ib, torrent)
        other = await ib.torrent(EP11, length=700, group="B")
        real = ib.drive.submit

        async def hands_back(url, parent_id):
            return ib.drive.tasks[first.pikpak_task_id].state()

        ib.drive.submit = hands_back
        second = await start(ib, other)
        ib.drive.submit = real
        assert (second.state, second.problem) == (AttemptState.FAILED, AttemptProblem.UNMATCHED_FILES)
        assert second.pikpak_task_id is None
        assert not [name for name, _ in ib.drive.write_calls if name == "forget_task"]


class TestRc05ListingsAreNeverTakenAsComplete:
    FILES = {"Show - 11.mkv": 700, "Show - 12.mkv": 710, "Show - 11.ass": 5}
    ROOT = "[A] Show 11-12"

    async def finished(self, ib):
        torrent = await ib.torrent(self.ROOT, self.FILES)
        attempt = await downloaded(ib, torrent, self.FILES, root_name=self.ROOT)
        return attempt, attempt.root_file_id

    async def test_an_omitted_video_never_completes_and_backs_off_then_escalates(self, ib):
        attempt, root = await self.finished(ib)
        hidden = ib.drive._child_named(root, "Show - 12.mkv")
        ib.drive.omit(hidden)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.WAITING_LISTING
        assert InventoryNote.read(row.problem_detail).missing == [f"{self.ROOT}/Show - 12.mkv"]
        waits = []
        for _ in range(3):
            row = await ib.attempt(attempt.id)
            due = row.next_check_at.replace(tzinfo=ib.clock.at.tzinfo)
            waits.append(due - ib.clock.at)
            walks = len([c for c in ib.drive.calls if c[0] == "walk"])
            assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
            assert len([c for c in ib.drive.calls if c[0] == "walk"]) == walks
            ib.clock.at = due
            assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        assert waits == [timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15)]
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.WAITING_LISTING
        ib.clock.tick(minutes=10)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert ib.clock.at - InventoryNote.read(row.problem_detail).since_at() >= LISTING_PATIENCE
        assert row.problem is AttemptProblem.INCOMPLETE_LISTING
        assert len(await ib.files(attempt.id)) == 2
        ib.drive.unomit(hidden)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        row = await ib.attempt(attempt.id)
        assert (row.problem, row.next_check_at) == (None, None)
        assert len(await ib.files(attempt.id)) == 3

    async def test_a_listing_that_is_not_exhaustive_never_completes(self, ib):
        attempt, root = await self.finished(ib)
        ib.drive.break_listing(root, after=3)
        for _ in range(3):
            assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.WAITING_LISTING
        ib.drive.mend_listing(root)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE

    async def test_a_missing_optional_subtitle_never_holds_up_the_attempt(self, ib):
        attempt, root = await self.finished(ib)
        ib.drive.omit(ib.drive._child_named(root, "Show - 11.ass"))
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE

    async def test_a_foreign_file_in_the_attempts_folder_is_never_recorded(self, ib):
        attempt, root = await self.finished(ib)
        foreign = ib.drive.put_file(root, "Show - 12 [other group].mkv", size=999)
        loose = ib.drive.put_file(attempt.inbox_folder_id, "notes.mkv", size=5)
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        assert await ib.repo.file_by_cloud_id(ib.drive.account_key, foreign) is None
        assert await ib.repo.file_by_cloud_id(ib.drive.account_key, loose) is None
        assert InventoryNote.read((await ib.attempt(attempt.id)).problem_detail).foreign == [
            f"{self.ROOT}/Show - 12 [other group].mkv", "notes.mkv"]

    async def test_a_foreign_file_where_a_required_one_should_be_waits_for_the_owner(self, ib):
        torrent = await ib.torrent(self.ROOT, self.FILES)
        attempt = await start(ib, torrent)
        renamed = {"Show - 11.mkv": 700, "Show - 12 renamed.mkv": 710, "Show - 11.ass": 5}
        ib.drive.finish_task(attempt.pikpak_task_id, renamed, root_name=self.ROOT)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.UNMATCHED_FILES
        assert InventoryNote.read(row.problem_detail).foreign == [f"{self.ROOT}/Show - 12 renamed.mkv"]
        assert len(await ib.files(attempt.id)) == 2

    async def test_another_attempts_file_is_never_recorded_again(self, ib):
        attempt, root = await self.finished(ib)
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        torrent2 = await ib.torrent(EP11, length=700)
        second = await downloaded(ib, torrent2, {EP11: 700})
        theirs = ib.drive._child_named(root, "Show - 11.mkv")
        ib.drive.nodes[theirs].parent_id = second.inbox_folder_id
        ib.drive.nodes[theirs].name = "Show - 11.mkv"
        assert await ib.call("advance", second.id) is AttemptState.COMPLETE
        assert (await ib.repo.file_by_cloud_id(ib.drive.account_key, theirs)).attempt_id == attempt.id
        assert [f.file_id for f in await ib.files(second.id)] == [second.root_file_id]

    async def test_with_no_manifest_the_owner_confirms_two_identical_full_listings(self, ib):
        files = {"Show - 11.mkv": (700, "video/x-matroska"), "Show - 11.ass": 5}
        torrent = await ib.torrent(self.ROOT, {"Show - 11.mkv": 700, "Show - 11.ass": 5}, magnet=True)
        attempt = await downloaded(ib, torrent, files, root_name=self.ROOT)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        row = await ib.attempt(attempt.id)
        assert row.problem is AttemptProblem.MANIFEST_MISSING
        assert not InventoryNote.read(row.problem_detail).confirmable
        assert not await ib.confirm(attempt.id)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert InventoryNote.read((await ib.attempt(attempt.id)).problem_detail).confirmable
        assert await ib.files(attempt.id) == []
        assert ib.fetches == []
        assert await ib.confirm(attempt.id)
        assert (await ib.attempt(attempt.id)).state is AttemptState.COMPLETE
        assert await ib.repo.manifest(attempt.info_hash) is None
        confirmed = json.loads(InventoryNote.read((await ib.attempt(attempt.id)).problem_detail).confirmed)
        assert [path for _, path, _, _ in confirmed["files"]] == [f"{self.ROOT}/Show - 11.ass",
                                                                  f"{self.ROOT}/Show - 11.mkv"]
        assert len(await ib.files(attempt.id)) == 2

    async def test_a_listing_that_changed_since_it_was_offered_is_never_confirmed(self, ib):
        files = {"Show - 11.mkv": 700}
        torrent = await ib.torrent(self.ROOT, files, magnet=True)
        attempt = await downloaded(ib, torrent, files, root_name=self.ROOT)
        await ib.call("advance", attempt.id)
        await ib.call("reinventory", attempt.id)
        assert InventoryNote.read((await ib.attempt(attempt.id)).problem_detail).confirmable
        ib.drive.put_file(attempt.root_file_id, "late.mkv")
        assert not await ib.confirm(attempt.id)
        assert await ib.repo.manifest(attempt.info_hash) is None
        assert (await ib.attempt(attempt.id)).state is AttemptState.INVENTORYING

    async def test_a_listing_whose_size_is_not_the_tasks_is_never_offered(self, ib):
        files = {"Show - 11.mkv": 700}
        torrent = await ib.torrent(self.ROOT, files, magnet=True)
        attempt = await downloaded(ib, torrent, files, root_name=self.ROOT)
        ib.drive.tasks[attempt.pikpak_task_id].file_size = 9999
        await ib.call("advance", attempt.id)
        await ib.call("reinventory", attempt.id)
        assert not InventoryNote.read((await ib.attempt(attempt.id)).problem_detail).confirmable

    async def empty_after_moving_out(self, ib):
        torrent = await ib.torrent(EP11, length=700)
        attempt = await downloaded(ib, torrent, {EP11: 700})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        return attempt

    async def test_an_inbox_folder_is_cleanable_only_after_two_empty_full_listings_a_day_apart(self, ib):
        attempt = await self.empty_after_moving_out(ib)
        check = await ib.call("check_empty_inbox_folder", attempt.id)
        assert (check.safe, check.reason) == (False, "file_in_inbox")
        season = await ib.drive.ensure_folder("/Bangumi-dev/Show/Season 1")
        ib.drive.nodes[attempt.root_file_id].parent_id = season
        await ib.session.execute(update(CloudFile).where(CloudFile.attempt_id == attempt.id)
                                 .values(placement=Placement.SHELF))
        await ib.session.commit()
        ib.drive.break_listing(attempt.inbox_folder_id)
        assert (await ib.call("check_empty_inbox_folder", attempt.id)).reason == "listing_incomplete"
        ib.drive.mend_listing(attempt.inbox_folder_id)
        first = await ib.call("check_empty_inbox_folder", attempt.id)
        assert (first.safe, first.reason, first.empty_at) == (False, "empty_once", ib.clock.at)
        ib.clock.tick(hours=23)
        assert not (await ib.call("check_empty_inbox_folder", attempt.id, first_empty_at=first.empty_at)).safe
        ib.clock.at = first.empty_at + EMPTY_FOLDER_GAP
        assert (await ib.call("check_empty_inbox_folder", attempt.id, first_empty_at=first.empty_at)).safe
        assert not [name for name, _ in ib.drive.write_calls if name in ("trash", "move", "rename")]

    async def test_a_file_still_in_the_folder_or_unseen_keeps_it(self, ib):
        attempt = await self.empty_after_moving_out(ib)
        await ib.session.execute(update(CloudFile).where(CloudFile.attempt_id == attempt.id)
                                 .values(placement=Placement.SHELF))
        await ib.session.commit()
        assert (await ib.call("check_empty_inbox_folder", attempt.id)).reason == "file_still_in_folder"
        ib.drive.blind(attempt.root_file_id, 1)
        assert (await ib.call("check_empty_inbox_folder", attempt.id)).reason == "file_not_visible"
        foreign = await ib.torrent("[B] Other.mkv", length=5)
        live = await start(ib, foreign)
        assert (await ib.call("check_empty_inbox_folder", live.id)).reason == "attempt_not_finished"


class TestRc06FirstSightIsKept:
    async def test_reiwa_ep11_an_extensionless_matroska_file_is_a_video_named_mkv(self, ib):
        torrent = await ib.torrent("[Sub] Reiwa no Kaidan - 11 [1080p].mkv", length=734003200)
        attempt = await downloaded(ib, torrent, {"[Sub] Reiwa no Kaidan - 11 [1080p]": (734003200, "video/x-matroska")})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        (row,) = await ib.files(attempt.id)
        assert (row.kind, row.mime_type, row.manifest_index, row.source_rel_path) == (
            FileKind.VIDEO, "video/x-matroska", 0, "[Sub] Reiwa no Kaidan - 11 [1080p]")
        assert media_extension(row.seen_name, row.mime_type) == ".mkv"

    async def test_reiwa_ep12_an_extensionless_mp4_is_a_video_named_mp4(self, ib):
        torrent = await ib.torrent("[Sub] Reiwa no Kaidan - 12 [1080p].mp4", length=600)
        attempt = await downloaded(ib, torrent, {"[Sub] Reiwa no Kaidan - 12 [1080p]": (600, "video/mp4")})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE
        (row,) = await ib.files(attempt.id)
        assert row.kind is FileKind.VIDEO and media_extension(row.seen_name, row.mime_type) == ".mp4"

    async def test_a_later_listing_that_lost_the_mime_or_moved_the_file_changes_nothing_it_recorded(self, ib):
        files = {"Reiwa - 11": (700, "video/x-matroska"), "Reiwa - 12.mkv": 720}
        torrent = await ib.torrent("[Sub] Reiwa", {"Reiwa - 11.mkv": 700, "Reiwa - 12.mkv": 720})
        attempt = await start(ib, torrent)
        root = ib.drive.finish_task(attempt.pikpak_task_id, files, root_name="[Sub] Reiwa")
        twelve = ib.drive._child_named(root, "Reiwa - 12.mkv")
        ib.drive.omit(twelve)
        assert await ib.call("advance", attempt.id) is AttemptState.INVENTORYING
        (eleven,) = await ib.files(attempt.id)
        ib.drive.nodes[eleven.file_id].mime_type = None
        sub = ib.drive.put_folder(root, "moved")
        ib.drive.nodes[eleven.file_id].parent_id = sub
        ib.drive.unomit(twelve)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE
        rows = {f.file_id: f for f in await ib.files(attempt.id)}
        kept = rows[eleven.file_id]
        assert (kept.kind, kept.mime_type, kept.source_rel_path, kept.manifest_index) == (
            FileKind.VIDEO, "video/x-matroska", "[Sub] Reiwa/Reiwa - 11", eleven.manifest_index)
        assert (kept.seen, kept.seen_parent_id) == (Seen.LIVE, sub)
        assert rows[twelve].kind is FileKind.VIDEO and len(rows) == 2

    async def test_no_files_when_the_only_entry_never_arrived(self, ib):
        torrent = await ib.torrent("[Sub] Notes", {"readme.txt": 5})
        attempt = await downloaded(ib, torrent, {"other.txt": 5}, root_name="[Sub] Notes")
        await ib.call("advance", attempt.id)
        row = await ib.attempt(attempt.id)
        assert (row.state, row.problem) == (AttemptState.INVENTORYING, AttemptProblem.NO_FILES)

    @pytest.mark.parametrize("name,mime", [
        ("[Sub] Reiwa - 11", "application/octet-stream"),
        ("[Sub] Reiwa - 11", None),
    ], ids=["octet_stream", "no_mime"])
    async def test_no_extension_when_the_cloud_gives_no_video_type(self, ib, name, mime):
        torrent = await ib.torrent("[Sub] Reiwa - 11.mkv", length=700)
        attempt = await downloaded(ib, torrent, {name: (700, mime)})
        await ib.call("advance", attempt.id)
        row = await ib.attempt(attempt.id)
        assert (row.state, row.problem) == (AttemptState.INVENTORYING, AttemptProblem.WAITING_LISTING)
        ib.clock.tick(minutes=31)
        await ib.call("reinventory", attempt.id)
        row = await ib.attempt(attempt.id)
        assert (row.state, row.problem) == (AttemptState.INVENTORYING, AttemptProblem.NO_EXTENSION)
        (f,) = await ib.files(attempt.id)
        assert f.kind in (FileKind.OTHER, FileKind.UNKNOWN) and media_extension(f.seen_name, f.mime_type) is None

    async def test_an_extensionless_torrent_entry_is_required_and_waits(self, ib):
        torrent = await ib.torrent("[Sub] Reiwa - 11", length=700)
        attempt = await start(ib, torrent)
        assert [m.kind for m in (await ib.repo.manifest(attempt.info_hash))[1].files] == [FileKind.UNKNOWN]
        ib.drive.finish_task(attempt.pikpak_task_id, {"[Sub] Reiwa - 11": (700, "video/x-matroska")})
        assert await ib.call("advance", attempt.id) is AttemptState.COMPLETE

    async def test_no_media_when_only_pictures_and_text_arrived(self, ib):
        files = {"cover.jpg": 50, "notes.txt": 5}
        torrent = await ib.torrent("[Sub] Extras", files)
        attempt = await downloaded(ib, torrent, files, root_name="[Sub] Extras")
        await ib.call("advance", attempt.id)
        row = await ib.attempt(attempt.id)
        assert (row.state, row.problem) == (AttemptState.INVENTORYING, AttemptProblem.NO_MEDIA)
        assert sorted(f.kind for f in await ib.files(attempt.id)) == [FileKind.OTHER, FileKind.OTHER]
