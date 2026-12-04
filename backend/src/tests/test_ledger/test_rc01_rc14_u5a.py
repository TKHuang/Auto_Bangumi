"""The 14 root causes of the interrogate verdict, closed by the ledger's
owner decisions (U5a): REPLACE, SWITCH, REJECT, RESTORE (take back, retry,
rollback) and PURGE, against FakeDrive playing PikPak, every call checked
by ``AB_STRICT_MUTATIONS``.

rc01 a Season folder file taken for the download, a member with no ID
     bound: a legacy official video with no file ID is never replaced.
rc03 done when the target name held some file: only ``stat`` of the step's
     own file verifies it; another video of the official stem stops the
     op before the old video moves.
rc04 a retry of a hash picked the old attempt: the op names its attempt.
rc06 a retry lost IDs: a crash after any call and a rerun move each file
     once.
rc07 a trash set grown by place or name: a PURGE trashes only ledger
     files, and its steps are frozen.
rc08 a cut's identity rebuilt from the main file: each cut keeps its row
     and member across switches.
rc09 the old video trashed first, the new one blocked: the old video waits
     in ``recovery/`` and comes back when the new one cannot go in.
rc10 one official video per episode across extensions.
rc12 ``placed`` is not ``committed``.
rc13 a subtitle failure stops nothing, and is retried later.
rc14 a rejected release is never marked renamed.

rc05 and rc11 (the owner confirms an attempt's files, assigns an episode)
are in ``test_u5a_attention.py``.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import DatabaseError

from module.concurrency.mutation import checked_entry, downloader_lane
from module.domain.ledger_states import (
    FileKind,
    MemberDisposition,
    OpKind,
    OpState,
    Placement,
    Seen,
    TargetState,
)
from module.domain.models.episode_version import MemberFileState, SlotMember
from module.domain.models.ledger import CloudFile
from module.domain.models.torrent import RenameStatus
from module.services.ledger_ops import Action, DecisionItem, Result
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, ledger_session
from tests.ledger_ops_helpers import Owner
from tests.tidy_helpers import SEASON

EP3 = "[A] Show - 03 [1080p].mkv"
B3 = "[B] Show - 03 [1080p].mkv"
VERSIONS = f"{SEASON}/.versions"


@pytest.fixture
async def ow(tmp_path):
    async with ledger_session(tmp_path / "u5a.db") as session:
        yield Owner(session)


async def waiting_release(ow, name=B3, size=800, group="B"):
    """EP3 placed from group A, then ``name`` waiting for the owner."""
    first, _ = await ow.placed()
    later, attempt = await ow.single(name, size, group=group)
    await ow.tidy_attempt(attempt)
    slot = await ow.slot()
    (member,) = await ow.awaiting(slot.id)
    return first, later, attempt, slot, member


async def official_of(ow, slot_id):
    return await ow.rows(CloudFile, CloudFile.slot_id == slot_id, CloudFile.kind == FileKind.VIDEO,
                         CloudFile.placement == Placement.OFFICIAL)


def moves_into(ow, folder_path, file_id):
    folder = ow.folder(folder_path)
    return [args for name, args in ow.drive.write_calls if name == "move" and args == (file_id, folder)]


def no_suffixed(ow, *paths):
    for path in paths:
        assert not [n for n in ow.names(path) if "(1)" in n], ow.names(path)


async def owner_moves(ow, file_id, parent_id):
    with checked_entry("the owner moves a file in PikPak"):
        async with downloader_lane():
            await ow.drive.move(file_id, parent_id)


class TestReplace:
    async def test_the_owner_replaces_and_the_old_video_stays_on_the_shelf(self, ow):
        _, later, attempt, slot, member = await waiting_release(ow)
        (old,) = await official_of(ow, slot.id)
        shown = slot.version
        decision = await ow.op("replace", slot.id, member.id, shown)
        assert (decision.result, decision.op_state) == (Result.DONE, "committed")
        assert ow.names(SEASON) == [".versions", "Show S01E03.mkv"]
        assert ow.names(VERSIONS) == ["Show S01E03 - Previous.mkv"]
        (new,) = await official_of(ow, slot.id)
        assert new.attempt_id == attempt and ow.drive.path_of(new.file_id) == f"{SEASON}/Show S01E03.mkv"
        (old,) = await ow.rows(CloudFile, CloudFile.id == old.id)
        assert (old.placement, old.slot_id) == (Placement.SHELF, slot.id)
        assert ow.drive.path_of(old.file_id) == f"{VERSIONS}/Show S01E03 - Previous.mkv"
        fresh = await ow.slot()
        members = {m.file_ref: m for m in await ow.members()}
        assert fresh.active_member_id == members[new.id].id and fresh.op_id is None
        assert (members[new.id].disposition, members[new.id].cloud_file_id) == (MemberDisposition.KEPT, new.file_id)
        assert (members[old.id].disposition, members[old.id].cloud_file_id) == (MemberDisposition.KEPT, None)
        (target,) = await ow.targets()
        assert (target.slot_id, target.state) == (slot.id, TargetState.CURRENT)
        assert (await ow.torrent_row(later.id)).rename_status is RenameStatus.DONE
        op = (await ow.ops())[-1]
        assert (op.kind, op.state, op.shown_slot_version) == (OpKind.REPLACE, OpState.COMMITTED, shown)
        assert not ow.names(f"{INBOX}/ops/{op.id}/recovery")
        assert not [n for n, a in ow.drive.write_calls if n == "trash"]
        no_suffixed(ow, SEASON, VERSIONS)

    async def test_a_page_that_showed_an_older_slot_changes_nothing(self, ow):
        _, _, _, slot, member = await waiting_release(ow)
        writes, ops = len(ow.drive.write_calls), len(await ow.ops())
        decision = await ow.op("replace", slot.id, member.id, slot.version - 1)
        assert (decision.result, decision.code) == (Result.CONFLICT, "version_conflict")
        assert len(ow.drive.write_calls) == writes and len(await ow.ops()) == ops

    async def test_keep_writes_nothing(self, ow):
        _, _, _, slot, member = await waiting_release(ow)
        writes = len(ow.drive.write_calls)
        decision = await ow.op("keep", slot.id, member.id, slot.version)
        assert decision.result is Result.KEPT and len(ow.drive.write_calls) == writes
        assert [m.id for m in await ow.awaiting(slot.id)] == [member.id]

    async def test_a_batch_answers_each_in_the_order_sent(self, ow):
        _, _, _, slot3, m3 = await waiting_release(ow)
        _, a4 = await ow.single("[A] Show - 04 [1080p].mkv")
        await ow.tidy_attempt(a4)
        _, b4 = await ow.single("[B] Show - 04 [1080p].mkv", 900, group="B")
        await ow.tidy_attempt(b4)
        slot4 = await ow.slot("E04")
        (m4,) = await ow.awaiting(slot4.id)
        answers = await ow.op("decide_many", [
            DecisionItem(slot3.id, m3.id, Action.REPLACE, slot3.version),
            DecisionItem(slot4.id, m4.id, Action.REJECT, slot4.version),
            DecisionItem(slot4.id, m4.id, Action.KEEP, slot4.version - 5),
        ])
        assert [(a.action, a.result) for a in answers] == [
            ("replace", Result.DONE), ("reject", Result.DONE), ("keep", Result.CONFLICT)]


class TestRc01LegacyIsNeverReplaced:
    async def test_an_official_video_with_no_file_id_refuses_a_replace(self, ow):
        _, _, _, slot, member = await waiting_release(ow)
        await ow.session.execute(update(SlotMember).where(SlotMember.id == slot.active_member_id)
                                 .values(file_ref=None, cloud_file_id=None))
        await ow.session.commit()
        writes = len(ow.drive.write_calls)
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        assert (decision.result, decision.code) == (Result.REFUSED, "legacy_without_file_id")
        assert len(ow.drive.write_calls) == writes

    async def test_files_in_the_season_folder_the_ledger_does_not_know_are_never_touched(self, ow):
        _, _, _, slot, member = await waiting_release(ow)
        season = ow.folder(SEASON)
        theirs = ow.drive.put_file(season, "Show S01E04.mkv")
        manual = ow.drive.put_file(season, "Show S01E03.mine.ass", size=5)
        assert (await ow.op("replace", slot.id, member.id, slot.version)).result is Result.DONE
        touched = {args[0] for name, args in ow.drive.write_calls if name in ("move", "rename", "trash")}
        assert not {theirs, manual} & touched


class TestRc03OnlyTheReadBackCounts:
    async def test_another_video_of_the_official_stem_stops_before_the_old_video_moves(self, ow):
        _, _, _, slot, member = await waiting_release(ow)
        (old,) = await official_of(ow, slot.id)
        theirs = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mp4", mime_type="video/mp4")
        before = len(ow.drive.write_calls)
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        assert (decision.result, decision.op_state) == (Result.NEEDS_OWNER, "needs_owner")
        op = (await ow.ops())[-1]
        assert op.error_code == "name_taken" and theirs in op.error_detail
        assert ow.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"
        assert not [a for n, a in ow.drive.write_calls[before:] if n == "move" and a[0] == old.file_id]
        ow.drive.vanish(theirs)
        retried = await ow.op("retry", op.id)
        assert retried.result is Result.DONE
        assert ow.names(SEASON) == [".versions", "Show S01E03.mkv"]

    async def test_a_trash_still_read_live_waits_and_is_verified_later(self, ow):
        _, _, _, slot, member = await waiting_release(ow)
        ow.drive.ghost_after_trash = (5, "live")
        decision = await ow.op("reject", slot.id, member.id, slot.version)
        assert decision.result is Result.WAITING
        assert (await ow.ops())[-1].state is OpState.RUNNING
        ow.drive.ghost_after_trash = None
        await ow.tidy_pass()
        assert (await ow.ops())[-1].state is OpState.COMMITTED
        assert len([n for n, a in ow.drive.write_calls if n == "trash"]) >= 1

    async def test_a_file_the_owner_moved_away_is_never_trashed(self, ow):
        _, _, attempt, slot, member = await waiting_release(ow)
        (row,) = [r for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO]
        await owner_moves(ow, row.file_id, await ow.drive.ensure_folder("/Personal"))
        decision = await ow.op("reject", slot.id, member.id, slot.version)
        assert decision.result is Result.NEEDS_OWNER
        assert not [a for n, a in ow.drive.write_calls if n == "trash"]
        assert (await ow.ops())[-1].error_code == "moved_elsewhere"


class TestRc04TheOpNamesItsAttempt:
    async def test_a_second_download_of_a_torrent_replaces_by_its_own_file(self, ow):
        first, _ = await ow.placed()
        a2 = await ow.call("submit", first.id)
        attempt = await ow.attempt(a2)
        ow.drive.finish_task(attempt.pikpak_task_id, {EP3: (700, "video/x-matroska")})
        await ow.call("advance", a2)
        await ow.tidy_attempt(a2)
        slot = await ow.slot()
        (member,) = await ow.awaiting(slot.id)
        assert member.file_path.endswith(f"#{a2}")
        assert (await ow.op("replace", slot.id, member.id, slot.version)).result is Result.DONE
        assert (await ow.ops())[-1].attempt_id == a2
        (new,) = await official_of(ow, slot.id)
        assert new.attempt_id == a2


class TestRc06CrashAfterAnyCall:
    @staticmethod
    async def run_with_crash(ow, crash_at):
        _, _, _, slot, member = await waiting_release(ow)
        before = len(ow.drive.calls)
        if crash_at:
            ow.drive.crash_after(crash_at)
        try:
            await ow.op("replace", slot.id, member.id, slot.version)
        except Crash:
            await ow.session.rollback()
        await ow.settle()
        if await ow.awaiting(slot.id):
            fresh = await ow.slot()
            await ow.op("replace", slot.id, member.id, fresh.version)
            await ow.settle()
        return slot, len(ow.drive.calls) - before

    async def test_a_clean_replace_takes_this_many_calls(self, ow):
        _, calls = await self.run_with_crash(ow, 0)
        assert 10 < calls < 60

    @pytest.mark.parametrize("crash_at", range(1, 41))
    async def test_a_crash_after_any_call_places_each_file_once(self, tmp_path, crash_at):
        async with ledger_session(tmp_path / f"crash{crash_at}.db") as session:
            ow = Owner(session)
            slot, _ = await self.run_with_crash(ow, crash_at)
            assert ow.names(SEASON) == [".versions", "Show S01E03.mkv"]
            assert ow.names(VERSIONS) == ["Show S01E03 - Previous.mkv"]
            (new,) = await official_of(ow, slot.id)
            assert len(moves_into(ow, SEASON, new.file_id)) == 1
            replaces = [op for op in await ow.ops() if op.kind is OpKind.REPLACE]
            assert [op.state for op in replaces] == [OpState.COMMITTED]
            no_suffixed(ow, SEASON, VERSIONS)


class TestRc07PurgeTrashesOnlyLedgerFiles:
    async def test_a_purge_leaves_the_owners_files(self, ow):
        first, _ = await ow.placed()
        season = ow.folder(SEASON)
        manual = ow.drive.put_file(season, "Show S01E03.mine.ass", size=5)
        theirs = ow.drive.put_file(season, "notes.txt", size=5)
        decision = await ow.op("purge", [first.id])
        assert (decision.result, decision.op_state) == (Result.DONE, "committed")
        assert sorted(ow.names(SEASON)) == ["Show S01E03.mine.ass", "notes.txt"]
        trashed = {a[0] for n, a in ow.drive.write_calls if n == "trash"}
        assert manual not in trashed and theirs not in trashed and len(trashed) == 1
        assert (await ow.slot()).active_member_id is None
        (member,) = await ow.members()
        assert (member.disposition, member.file_state) == (MemberDisposition.RETIRED, MemberFileState.TRASHED)
        again = await ow.op("purge", [first.id])
        assert again.result is Result.DONE and again.op_id is None

    async def test_the_database_refuses_a_step_added_once_the_purge_ran(self, ow):
        first, _ = await ow.placed()
        await ow.op("purge", [first.id])
        op = (await ow.ops())[-1]
        with pytest.raises(DatabaseError):
            await ow.session.execute(text(
                "INSERT INTO ledger_step (op_id, seq, file_ref, action, to_placement, required, state) "
                f"VALUES ({op.id}, 99, 1, 'trash', 'trash', 1, 'pending')"))
        await ow.session.rollback()


class TestRc08SwitchKeepsEachCut:
    async def test_switch_back_and_forth(self, ow):
        stem = "[A] Show - 03"
        files = {f"TV/{stem} [TV].mkv": (800, "video/x-matroska"),
                 f"Uncensored/{stem} [Uncensored].mkv": (900, "video/x-matroska")}
        _, attempt = await ow.single(stem, files=files)
        await ow.tidy_attempt(attempt)
        slot = await ow.slot()
        rows = {r.source_rel_path.rsplit("/", 1)[1]: r for r in await ow.ledger(attempt)}
        tv, unc = rows[f"{stem} [TV].mkv"], rows[f"{stem} [Uncensored].mkv"]
        members = {m.file_ref: m for m in await ow.members()}
        assert ow.drive.path_of(unc.file_id) == f"{SEASON}/Show S01E03.mkv"
        for wanted, other in ((tv, unc), (unc, tv), (tv, unc)):
            fresh = await ow.slot()
            decision = await ow.op("switch", slot.id, members[wanted.id].id, fresh.version)
            assert decision.result is Result.DONE, decision
            assert ow.drive.path_of(wanted.file_id) == f"{SEASON}/Show S01E03.mkv"
            assert ow.drive.path_of(other.file_id).startswith(f"{VERSIONS}/Show S01E03 - ")
            assert (await ow.slot()).active_member_id == members[wanted.id].id
        assert {m.file_ref for m in await ow.members()} == {tv.id, unc.id}
        assert len(ow.names(VERSIONS)) == 1
        assert [n for n in ow.names(SEASON) if n.endswith(".mkv")] == ["Show S01E03.mkv"]


class TestRc09RecoveryInsteadOfTheTrash:
    async def test_the_new_video_lost_after_the_old_one_left_rolls_back(self, ow):
        _, _, attempt, slot, member = await waiting_release(ow)
        (old,) = await official_of(ow, slot.id)
        (new,) = [r for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO]
        seen = []

        def lose_new(name, args):
            if name == "move" and args[0] == old.file_id and not seen:
                seen.append(args)
                ow.drive.nodes[new.file_id].trashed = True

        ow.drive.on_call = lose_new
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        ow.drive.on_call = None
        assert (decision.result, decision.op_state) == (Result.ROLLED_BACK, "rolled_back")
        assert ow.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"
        assert not [a for n, a in ow.drive.write_calls if n == "trash"]
        (still,) = await official_of(ow, slot.id)
        assert still.id == old.id and (await ow.slot()).op_id is None
        assert (await ow.ops())[-1].error_code == "file_lost"

    async def test_a_name_taken_after_the_old_left_keeps_it_in_recovery_until_the_owner_frees_it(self, ow):
        _, _, attempt, slot, member = await waiting_release(ow)
        slot_id, member_id = slot.id, member.id
        (old,) = await official_of(ow, slot.id)
        planted = []

        def take_name(name, args):
            if name == "move" and args[0] == old.file_id and not planted:
                planted.append(ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mkv", size=3))

        ow.drive.on_call = take_name
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        ow.drive.on_call = None
        assert decision.result is Result.NEEDS_OWNER
        op_id = (await ow.ops())[-1].id
        assert ow.drive.path_of(old.file_id) == f"{INBOX}/ops/{op_id}/recovery/Show S01E03.mkv"
        assert ow.drive.live(planted[0]).size == 3
        assert (await ow.op("rollback", op_id)).code == "already_rolling_back"
        ow.drive.vanish(planted[0])
        done = await ow.op("retry", op_id)
        assert done.result is Result.ROLLED_BACK
        assert ow.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"
        (new,) = [r for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO]
        assert new.placement is Placement.INBOX
        assert [m.id for m in await ow.awaiting(slot_id)] == [member_id]

    async def test_the_owner_rolls_back_an_op_that_stopped_before_its_new_video_went_in(self, ow):
        _, _, attempt, slot, member = await waiting_release(ow)
        (old,) = await official_of(ow, slot.id)
        ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mp4", mime_type="video/mp4")
        await ow.op("replace", slot.id, member.id, slot.version)
        op = (await ow.ops())[-1]
        assert op.state is OpState.NEEDS_OWNER
        assert (await ow.op("rollback", op.id)).result is Result.ROLLED_BACK
        assert ow.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"
        (new,) = [r for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO]
        assert new.placement is Placement.INBOX and ow.drive.path_of(new.file_id).startswith(f"{INBOX}/a/")


class TestRc10OneOfficialAcrossExtensions:
    async def test_an_mp4_replaces_an_mkv_under_one_name(self, ow):
        _, _, _, slot, member = await waiting_release(ow, "[B] Show - 03 [1080p].mp4")
        assert (await ow.op("replace", slot.id, member.id, slot.version)).result is Result.DONE
        assert ow.names(SEASON) == [".versions", "Show S01E03.mp4"]
        assert len(await official_of(ow, slot.id)) == 1


class TestRc12PlacedIsNotCommitted:
    async def test_a_shelf_name_taken_after_the_switch_keeps_the_op_open(self, ow):
        _, later, _, slot, member = await waiting_release(ow)
        (old,) = await official_of(ow, slot.id)
        versions = await ow.drive.create_child_folder(ow.folder(SEASON), ".versions")
        planted = []

        def take_shelf(name, args):
            if name == "move" and args[0] != old.file_id and args[1] == ow.folder(SEASON) and not planted:
                planted.append(ow.drive.put_file(versions, "Show S01E03 - Previous.mkv", size=2))

        ow.drive.on_call = take_shelf
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        ow.drive.on_call = None
        assert decision.result is Result.NEEDS_OWNER
        op = (await ow.ops())[-1]
        op_id = op.id
        assert op.state is OpState.NEEDS_OWNER and (await ow.slot()).active_member_id == member.id
        assert (await ow.torrent_row(later.id)).rename_status is not RenameStatus.DONE
        assert (await ow.op("rollback", op_id)).code == "already_placed"


class TestRc13Subtitles:
    async def test_a_failed_subtitle_is_retried(self, ow):
        stem = "[A] Show - 03 [1080p]"
        files = {f"{stem}.mkv": (700, "video/x-matroska"), f"{stem}.tc.ass": (9, "text/x-ass")}
        season = await ow.drive.ensure_folder(SEASON)
        blocker = ow.drive.put_file(season, "Show S01E03.tc.ass", size=1)
        _, attempt = await ow.single(stem, files=files)
        await ow.tidy_attempt(attempt)
        assert (await ow.ops())[-1].state is OpState.COMMITTED
        slot = await ow.slot()
        (sub,) = [r for r in await ow.ledger(attempt) if r.kind is FileKind.SUBTITLE]
        assert sub.placement is Placement.INBOX
        ow.drive.vanish(blocker)
        assert (await ow.op("retry_subtitles", slot.id)).result is Result.DONE
        assert "Show S01E03.tc.ass" in ow.names(SEASON)


class TestRc14RejectedIsNeverDone:
    async def test_a_rejected_release_is_trashed_and_never_renamed(self, ow):
        _, later, attempt, slot, member = await waiting_release(ow)
        assert (await ow.op("reject", slot.id, member.id, slot.version)).result is Result.DONE
        (row,) = await ow.ledger(attempt)
        assert (row.placement, row.seen) == (Placement.TRASH, Seen.TRASHED)
        (m,) = await ow.members(SlotMember.id == member.id)
        assert (m.disposition, m.file_state) == (MemberDisposition.REJECTED, MemberFileState.TRASHED)
        await ow.tidy_pass()
        assert (await ow.torrent_row(later.id)).rename_status is not RenameStatus.DONE
        assert ow.names(SEASON) == ["Show S01E03.mkv"]

    async def test_the_owner_takes_a_rejected_release_back(self, ow):
        _, _, attempt, slot, member = await waiting_release(ow)
        await ow.op("reject", slot.id, member.id, slot.version)
        decision = await ow.op("take_back", slot.id, member.id, (await ow.slot()).version)
        assert decision.result is Result.DONE, decision
        (row,) = await ow.ledger(attempt)
        assert row.placement is Placement.INBOX and ow.drive.path_of(row.file_id).startswith(f"{INBOX}/a/")
        assert [m.id for m in await ow.awaiting(slot.id)] == [member.id]
        assert (await ow.op("replace", slot.id, member.id, (await ow.slot()).version)).result is Result.DONE


class TestAutoUpgrade:
    async def test_a_v2_of_the_same_group_replaces_by_itself(self, ow):
        first, _ = await ow.placed()
        _, attempt = await ow.later(first, "[A] Show - 03v2 [1080p].mkv")
        result = await ow.tidy_attempt(attempt)
        slot = await ow.slot()
        assert result.upgrades and await ow.awaiting(slot.id) == []
        (new,) = await official_of(ow, slot.id)
        assert new.attempt_id == attempt
        assert ow.names(VERSIONS) == ["Show S01E03 - Previous.mkv"]
        op = (await ow.ops())[-1]
        assert (op.kind, op.trigger.value, op.state) == (OpKind.REPLACE, "auto", OpState.COMMITTED)

    async def test_a_release_of_another_group_waits(self, ow):
        _, _, _, slot, member = await waiting_release(ow, "[B] Show - 03v2 [1080p].mkv")
        assert [m.id for m in await ow.awaiting(slot.id)] == [member.id]

    async def test_an_unmarked_repost_waits(self, ow):
        first, _ = await ow.placed()
        _, attempt = await ow.later(first, "[A] Show - 03 [1080p][repost].mkv")
        assert (await ow.tidy_attempt(attempt)).upgrades == []

    async def test_a_multi_version_episode_waits(self, ow):
        stem = "[A] Show - 03"
        files = {f"TV/{stem} [TV].mkv": (800, "video/x-matroska"),
                 f"Uncensored/{stem} [Uncensored].mkv": (900, "video/x-matroska")}
        first, attempt = await ow.single(stem, files=files)
        await ow.tidy_attempt(attempt)
        _, later = await ow.later(first, "[A] Show - 03v2 [Uncensored].mkv")
        result = await ow.tidy_attempt(later)
        assert result.upgrades == [] and len(await ow.awaiting((await ow.slot()).id)) == 1

    async def test_a_legacy_official_with_no_file_id_waits(self, ow):
        first, _ = await ow.placed()
        slot = await ow.slot()
        await ow.session.execute(update(SlotMember).where(SlotMember.id == slot.active_member_id)
                                 .values(file_ref=None))
        await ow.session.commit()
        _, attempt = await ow.later(first, "[A] Show - 03v2 [1080p].mkv")
        assert (await ow.tidy_attempt(attempt)).upgrades == []
