"""FakeDrive keeps the CloudDrive contract, and each failure it can play
does what the tests of U2–U6 rely on."""

import inspect

import pytest

from module.domain.ledger_states import Seen
from module.services.downloader.cloud_drive import CloudDrive, DriveError, FileStat
from module.services.downloader.pikpak.drive import PikPakDrive
from tests.fake_drive import Crash, FakeDrive, suffixed

PROTOCOL_METHODS = sorted(
    name for name, member in vars(CloudDrive).items() if inspect.iscoroutinefunction(member)
)


def test_both_drives_have_every_protocol_method_with_its_signature():
    assert PROTOCOL_METHODS == sorted([
        "children", "create_child_folder", "ensure_folder", "find_folder", "forget_task", "is_under", "list_tasks",
        "move", "rename",
        "stat", "submit", "task", "tasks_in", "trash", "untrash", "walk",
    ])
    for cls in (FakeDrive, PikPakDrive):
        for name in PROTOCOL_METHODS:
            want = inspect.signature(getattr(CloudDrive, name))
            have = inspect.signature(inspect.unwrap(getattr(cls, name)))
            assert list(have.parameters) == list(want.parameters), (cls.__name__, name)
    assert isinstance(FakeDrive(), CloudDrive)


def test_writes_return_none_in_both_drives():
    for cls in (FakeDrive, PikPakDrive):
        for name in ("move", "rename", "trash", "untrash", "forget_task"):
            annotation = inspect.signature(inspect.unwrap(getattr(cls, name))).return_annotation
            assert annotation in (None, "None"), (cls.__name__, name)


@pytest.fixture
def drive():
    return FakeDrive()


async def inbox(drive):
    return await drive.ensure_folder("/Bangumi-dev-inbox/a")


class TestTree:
    async def test_ids_are_never_reused_and_folders_are_made_once(self, drive):
        a = await drive.ensure_folder("/Bangumi-dev-inbox/a")
        assert await drive.ensure_folder("Bangumi-dev-inbox/a/") == a
        child = await drive.create_child_folder(a, "1")
        assert await drive.create_child_folder(a, "1") == child
        file_id = drive.put_file(child, "x.mkv")
        await drive.trash(file_id)
        assert drive.put_file(child, "x.mkv") != file_id
        assert drive.path_of(child) == "/Bangumi-dev-inbox/a/1"

    async def test_a_task_finishes_into_its_folder_and_is_found_there(self, drive):
        folder = await inbox(drive)
        task = await drive.submit("magnet:?xt=urn:btih:" + "a" * 40, folder)
        assert task.phase == "pending" and task.root_file_id is not None
        assert (await drive.stat(task.root_file_id)).seen is Seen.CONFIRMED_GONE
        drive.start_task(task.task_id)
        assert (await drive.task(task.task_id)).phase == "running"
        root = drive.finish_task(task.task_id, {"Show/EP11.mkv": 500, "Show/EP11.ass": 5, "Show/SPs/x.mkv": 9},
                                 root_name="[Group] Show")
        done = await drive.task(task.task_id)
        assert (done.phase, done.root_file_id, done.file_size) == ("complete", task.root_file_id, 514)
        assert root == task.root_file_id
        walk = await drive.walk(folder)
        assert walk.exhaustive
        assert [p for p, _ in walk.files()] == ["[Group] Show/Show/EP11.ass", "[Group] Show/Show/EP11.mkv",
                                                "[Group] Show/Show/SPs/x.mkv"]
        assert [t.task_id for t in await drive.tasks_in(folder)] == [task.task_id]
        assert await drive.is_under(walk.files()[0][1].file_id, folder) is True
        other = await drive.ensure_folder("/Bangumi-dev")
        assert await drive.is_under(walk.files()[0][1].file_id, other) is False

    async def test_forget_task_keeps_the_files(self, drive):
        folder = await inbox(drive)
        task = await drive.submit("u", folder)
        root = drive.finish_task(task.task_id, {"a.mkv": 1})
        await drive.forget_task(task.task_id)
        assert await drive.task(task.task_id) is None
        assert (await drive.stat(root)).seen is Seen.LIVE
        assert drive.write_calls[-1] == ("forget_task", (task.task_id,))

    async def test_a_trashed_folder_trashes_what_is_in_it_and_untrash_brings_it_back(self, drive):
        folder = await inbox(drive)
        sub = drive.put_folder(folder, "sub")
        file_id = drive.put_file(sub, "a.mkv")
        await drive.trash(sub)
        assert (await drive.stat(file_id)).seen is Seen.TRASHED
        assert drive.names_in(folder) == []
        await drive.untrash(sub)
        assert (await drive.stat(file_id)).position == (sub, "a.mkv")

    async def test_moves_into_a_missing_folder_or_into_itself_are_refused(self, drive):
        folder = await inbox(drive)
        sub = drive.put_folder(folder, "sub")
        with pytest.raises(DriveError):
            await drive.move(folder, sub)
        with pytest.raises(DriveError):
            await drive.move(sub, "D999999")


class TestNamePolicies:
    async def setup(self, drive):
        folder = await inbox(drive)
        season = await drive.ensure_folder("/Bangumi-dev/Show/Season 1")
        mine = drive.put_file(folder, "Show S01E11.mkv")
        theirs = drive.put_file(season, "Show S01E11.mkv")
        return folder, season, mine, theirs

    async def test_auto_suffix_renames_the_moved_file(self, drive):
        drive.name_policy = "auto_suffix"
        _, season, mine, theirs = await self.setup(drive)
        await drive.move(mine, season)
        assert (await drive.stat(mine)).position == (season, "Show S01E11(1).mkv")
        assert (await drive.stat(theirs)).position == (season, "Show S01E11.mkv")
        other = drive.put_file(season, "b.mkv")
        await drive.rename(other, "Show S01E11.mkv")
        assert (await drive.stat(other)).entry.name == suffixed("Show S01E11.mkv", 2)

    async def test_reject_moves_nothing(self, drive):
        drive.name_policy = "reject"
        folder, season, mine, _ = await self.setup(drive)
        with pytest.raises(DriveError, match="file_name_duplicated"):
            await drive.move(mine, season)
        assert (await drive.stat(mine)).position == (folder, "Show S01E11.mkv")

    async def test_allow_duplicate_keeps_two_files_of_one_name(self, drive):
        drive.name_policy = "allow_duplicate"
        _, season, mine, theirs = await self.setup(drive)
        await drive.move(mine, season)
        assert drive.names_in(season) == ["Show S01E11.mkv", "Show S01E11.mkv"]
        assert {(await drive.stat(f)).entry.file_id for f in (mine, theirs)} == {mine, theirs}


class TestFailures:
    async def test_an_omitted_file_is_missing_from_an_exhaustive_listing(self, drive):
        folder = await inbox(drive)
        kept, hidden = drive.put_file(folder, "a.mkv"), drive.put_file(folder, "b.mkv")
        drive.omit(hidden)
        walk = await drive.walk(folder)
        assert walk.exhaustive and [e.file_id for _, e in walk.entries] == [kept]
        assert (await drive.stat(hidden)).seen is Seen.LIVE

    async def test_a_broken_listing_is_partial_and_not_exhaustive(self, drive):
        folder = await inbox(drive)
        for name in "abc":
            drive.put_file(folder, f"{name}.mkv")
        drive.break_listing(folder, after=1)
        for walk in (await drive.walk(folder), await drive.children(folder)):
            assert not walk.exhaustive and len(walk.entries) == 1
        with pytest.raises(DriveError):
            await drive.tasks_in(folder)
        drive.mend_listing(folder)
        assert (await drive.children(folder)).exhaustive

    async def test_a_missing_or_trashed_folder_is_never_listed_as_empty(self, drive):
        folder = await inbox(drive)
        await drive.trash(folder)
        assert not (await drive.walk(folder)).exhaustive
        assert not (await drive.children("D424242")).exhaustive

    @pytest.mark.parametrize("ghost", [Seen.LIVE, Seen.NOT_VISIBLE])
    async def test_a_trashed_file_can_still_look_live_or_unseen_for_a_while(self, drive, ghost):
        folder = await inbox(drive)
        file_id = drive.put_file(folder, "a.mkv")
        drive.ghost_after_trash = (2, ghost)
        await drive.trash(file_id)
        assert [(await drive.stat(file_id)).seen for _ in range(3)] == [ghost, ghost, Seen.TRASHED]

    async def test_blind_is_not_visible_and_vanish_is_confirmed_gone(self, drive):
        folder = await inbox(drive)
        file_id = drive.put_file(folder, "a.mkv")
        drive.blind(file_id, 2)
        assert [(await drive.stat(file_id)).seen for _ in range(3)] == [Seen.NOT_VISIBLE] * 2 + [Seen.LIVE]
        drive.blind(folder, 1)
        assert await drive.is_under(file_id, "elsewhere") is None
        drive.vanish(file_id)
        assert await drive.stat(file_id) == FileStat(Seen.CONFIRMED_GONE)
        assert await drive.stat("F999999") == FileStat(Seen.CONFIRMED_GONE)

    async def test_a_phantom_write_happens_and_raises(self, drive):
        folder = await inbox(drive)
        file_id = drive.put_file(folder, "a.mkv")
        drive.fail_next_write("phantom")
        with pytest.raises(DriveError, match="timed out"):
            await drive.rename(file_id, "b.mkv")
        assert (await drive.stat(file_id)).entry.name == "b.mkv"

    async def test_a_noop_write_returns_and_changes_nothing(self, drive):
        folder = await inbox(drive)
        file_id = drive.put_file(folder, "a.mkv")
        drive.fail_next_write("noop")
        assert await drive.rename(file_id, "b.mkv") is None
        assert (await drive.stat(file_id)).entry.name == "a.mkv"

    async def test_a_refused_write_raises_and_changes_nothing(self, drive):
        folder = await inbox(drive)
        file_id = drive.put_file(folder, "a.mkv")
        drive.fail_next_write("refuse")
        with pytest.raises(DriveError):
            await drive.trash(file_id)
        assert (await drive.stat(file_id)).seen is Seen.LIVE

    async def test_a_crash_after_a_call_keeps_its_effect(self, drive):
        folder = await inbox(drive)
        file_id = drive.put_file(folder, "a.mkv")
        drive.crash_after(2)
        await drive.stat(file_id)
        with pytest.raises(Crash):
            await drive.rename(file_id, "b.mkv")
        assert (await drive.stat(file_id)).entry.name == "b.mkv"

    async def test_every_call_is_seen_and_every_write_counted(self, drive):
        seen = []
        drive.on_call = lambda name, args: seen.append(name)
        folder = await inbox(drive)
        file_id = drive.put_file(folder, "a.mkv")
        await drive.walk(folder)
        await drive.stat(file_id)
        await drive.is_under(file_id, folder)
        assert [name for name, _ in drive.write_calls] == ["ensure_folder"]
        await drive.move(file_id, folder)
        assert [name for name, _ in drive.write_calls] == ["ensure_folder", "move"]
        assert seen == ["ensure_folder", "walk", "stat", "is_under", "move"]


# Regressions of the first U2 review round (2026-12-03): ensure_folder takes
# the write failures too, and under ``reject`` a file holds its name against
# a folder.


class TestFolderWritesFailAsOthers:
    @pytest.mark.parametrize("mode", ["refuse", "noop"])
    async def test_a_refused_or_empty_ensure_folder_makes_nothing_and_uses_up_the_failure(self, mode):
        drive = FakeDrive()
        drive.fail_next_write(mode)
        with pytest.raises(DriveError):
            await drive.ensure_folder("/Bangumi-dev-inbox/a")
        assert drive.nodes == {}
        root = await drive.ensure_folder("/Bangumi-dev-inbox")
        assert await drive.create_child_folder(root, "a") == drive._child_named(root, "a", folder=True)

    async def test_a_phantom_ensure_folder_makes_the_folder_and_raises(self):
        drive = FakeDrive()
        drive.fail_next_write("phantom")
        with pytest.raises(DriveError, match="timed out"):
            await drive.ensure_folder("/Bangumi-dev-inbox/a")
        assert drive.path_of(await drive.ensure_folder("/Bangumi-dev-inbox/a")) == "/Bangumi-dev-inbox/a"

    async def test_a_file_of_the_name_refuses_a_folder_under_reject(self):
        drive = FakeDrive(name_policy="reject")
        root = await drive.ensure_folder("/Bangumi-dev-inbox")
        drive.put_file(root, "7")
        with pytest.raises(DriveError):
            await drive.create_child_folder(root, "7")
        with pytest.raises(DriveError):
            await drive.ensure_folder("/Bangumi-dev-inbox/7")
        assert drive.names_in(root) == ["7"]
        allowing = FakeDrive(name_policy="allow_duplicate")
        other = await allowing.ensure_folder("/Bangumi-dev-inbox")
        allowing.put_file(other, "7")
        assert await allowing.create_child_folder(other, "7")

    async def test_ensure_folder_refuses_two_folders_of_a_name(self):
        drive = FakeDrive(name_policy="allow_duplicate")
        root = await drive.ensure_folder("/Bangumi-dev-inbox")
        drive.put_folder(root, "a")
        drive.put_folder(root, "a")
        with pytest.raises(DriveError, match="not one folder"):
            await drive.ensure_folder("/Bangumi-dev-inbox/a")


# U3 Part 0: what the 2026-12-03 live PikPak probe showed, played by FakeDrive
# (/private/tmp/ab-modernize/arena-core/u2-pikpak-contract.md).


class TestAsPikPakProbed:
    async def test_the_default_policies_are_pikpaks_a_move_gets_a_suffix_a_rename_is_refused(self):
        drive = FakeDrive()
        assert (drive.move_name_policy, drive.rename_name_policy, drive.name_policy) == (
            "auto_suffix", "reject", None)
        folder = await inbox(drive)
        season = await drive.ensure_folder("/Bangumi-dev/Show/Season 1")
        theirs = drive.put_file(season, "rfc2606.txt")
        mine = drive.put_file(folder, "rfc2606.txt")
        await drive.move(mine, season)
        assert (await drive.stat(mine)).position == (season, "rfc2606(1).txt")
        assert (await drive.stat(theirs)).position == (season, "rfc2606.txt")
        with pytest.raises(DriveError, match="file_name_duplicated"):
            await drive.rename(mine, "rfc2606.txt")
        assert (await drive.stat(mine)).entry.name == "rfc2606(1).txt"

    @pytest.mark.parametrize("policy", ["auto_suffix", "reject", "allow_duplicate"])
    def test_name_policy_sets_both(self, policy):
        drive = FakeDrive(name_policy=policy)
        assert drive.move_name_policy == drive.rename_name_policy == drive.name_policy == policy
        split = FakeDrive(move_name_policy="reject", rename_name_policy="allow_duplicate")
        assert (split.move_name_policy, split.rename_name_policy) == ("reject", "allow_duplicate")

    async def test_a_submitted_tasks_root_is_named_at_once_and_confirmed_gone_until_written(self, drive):
        folder = await inbox(drive)
        task = await drive.submit("u", folder)
        drive.start_task(task.task_id)
        assert (await drive.task(task.task_id)).root_file_id == task.root_file_id
        assert (await drive.stat(task.root_file_id)).seen is Seen.CONFIRMED_GONE
        assert await drive.tasks_in(folder) == []
        drive.gone_after_finish = 2
        root = drive.finish_task(task.task_id, {"x.mkv": (5, "video/x-matroska")})
        assert root == task.root_file_id
        seen = [(await drive.stat(root)).seen for _ in range(3)]
        assert seen == [Seen.CONFIRMED_GONE, Seen.CONFIRMED_GONE, Seen.LIVE]

    async def test_a_failed_task_never_writes_its_root(self, drive):
        folder = await inbox(drive)
        task = await drive.submit("u", folder)
        drive.fail_task(task.task_id, "bad torrent")
        assert (await drive.task(task.task_id)).phase == "error"
        assert (await drive.stat(task.root_file_id)).seen is Seen.CONFIRMED_GONE

    async def test_the_task_list_can_lag_behind_the_finished_file(self, drive):
        folder = await inbox(drive)
        task = await drive.submit("u", folder)
        drive.start_task(task.task_id)
        drive.stale_task_reads = 3
        root = drive.finish_task(task.task_id, {"x.mkv": 5})
        assert (await drive.stat(root)).entry.complete
        phases = [(await drive.task(task.task_id)).phase for _ in range(2)]
        phases += [t.phase for t in await drive.tasks_in(folder)]
        phases.append((await drive.task(task.task_id)).phase)
        assert phases == ["running", "running", "running", "complete"]

    async def test_stale_tasks_freezes_one_task_for_n_reads(self, drive):
        folder = await inbox(drive)
        task = await drive.submit("u", folder)
        drive.stale_tasks(task.task_id, 1)
        drive.finish_task(task.task_id, {"x.mkv": 5})
        assert (await drive.task(task.task_id)).phase == "pending"
        assert (await drive.task(task.task_id)).phase == "complete"

    async def test_omit_for_some_listings_then_lists_the_file_again(self, drive):
        folder = await inbox(drive)
        kept, hidden = drive.put_file(folder, "a.mkv"), drive.put_file(folder, "b.mkv")
        drive.omit(hidden, listings=2)
        for _ in range(2):
            walk = await drive.walk(folder)
            assert walk.exhaustive and [e.file_id for _, e in walk.entries] == [kept]
        assert [e.file_id for _, e in (await drive.walk(folder)).entries] == [kept, hidden]
        drive.omit(hidden)
        assert len((await drive.children(folder)).entries) == 1
        drive.unomit(hidden)
        assert len((await drive.children(folder)).entries) == 2
