"""Root causes #1, #3, #6, #8, #10, #11, #12 and #13 of the interrogate
verdict, closed by the first tidy (U4): ``TidyService`` plans a PLACE from
the ledger and ``LedgerExecutor`` moves each file by ID and believes only
``stat`` of it, against FakeDrive playing PikPak (a move onto a taken name
becomes ``name(1).ext``, a move lands 1–2 s later, a crash after any call).

rc01: the renamer took files in the Season folder for the download. The
tidy's sources are ledger files of the attempt only; an episode that
already holds a file, with or without its ID, is never overwritten.
rc03: a step counted as done when the target name held some file. Only a
read-back of the step's own file at the target verifies it; a taken name or
a ``(1)`` stops the op for the owner.
rc06: a retry lost the file IDs and the MIME type. A crash after any call
and a rerun from the ledger place each file once, with its extension.
rc08: a release's other videos were named from the main file. Each video
keeps its own ledger row and member with its own path.
rc10: one official name per episode across extensions, collections and
rules sharing a Season folder.
rc11: a file whose path and torrent title disagree on the episode was
placed. Any disagreement leaves the attempt for the owner.
rc12: the torrent was done before its other videos moved. ``placed`` (the
episode plays) and ``committed`` (every required video verified) are apart.
rc13: a subtitle failure stopped the video. Subtitles are never required.
"""

from __future__ import annotations

import pytest
from sqlalchemy import update

from module.domain.ledger_states import (
    AttemptProblem,
    FileKind,
    MemberBinding,
    MemberDisposition,
    OpState,
    Placement,
    Seen,
    StepState,
    TargetState,
)
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.torrent import RenameStatus
from module.services.downloader.cloud_drive import Walk
from module.services.ledger_executor import SUBTITLE_FAILED
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, ledger_session
from tests.tidy_helpers import SEASON, Tidier

EP3 = "[A] Show - 03 [1080p].mkv"


@pytest.fixture
async def td(tmp_path):
    async with ledger_session(tmp_path / "u4.db") as session:
        yield Tidier(session)


async def single(td, name=EP3, size=700, mime="video/x-matroska", *, group="A", salt=""):
    torrent = await td.torrent(name if "." in name[-5:] else name + ".mkv", length=size, group=group, salt=salt)
    return torrent, await td.complete(torrent, {name: (size, mime)})


def no_suffixed_names(td, *paths):
    for path in paths:
        assert not [n for n in td.names(path) if "(1)" in n], td.names(path)


class TestSinglePlace:
    async def test_an_episode_into_an_empty_slot(self, td):
        torrent, attempt_id = await single(td)
        result = await td.tidy_attempt(attempt_id)
        assert result.op_id is not None and result.waiting_slots == []
        assert td.names(SEASON) == ["Show S01E03.mkv"]
        (row,) = await td.ledger(attempt_id)
        assert (row.placement, row.seen, row.seen_name) == (Placement.OFFICIAL, Seen.LIVE, "Show S01E03.mkv")
        assert row.seen_parent_id == td.folder(SEASON) and row.op_id is None
        slot = (await td.slots())["E03"]
        assert row.slot_id == slot.id and slot.official_name == "Show S01E03" and slot.op_id is None
        (member,) = await td.members()
        assert slot.active_member_id == member.id == slot.lineage_member_id
        assert (member.file_ref, member.binding, member.disposition, member.cloud_file_id, member.file_state) == (
            row.id, MemberBinding.VERIFIED, MemberDisposition.KEPT, row.file_id, MemberFileState.READY)
        (op,) = await td.ops()
        assert (op.state, op.attempt_id) == (OpState.COMMITTED, attempt_id)
        assert all(s.state is StepState.VERIFIED for s in await td.steps(op.id))
        (target,) = await td.targets()
        assert (target.slot_id, target.state, target.stem_key) == (slot.id, TargetState.CURRENT, "show s01e03")
        assert (await td.torrent_row(torrent.id)).rename_status is RenameStatus.DONE

    async def test_a_second_pass_changes_nothing(self, td):
        _, attempt_id = await single(td)
        await td.tidy_attempt(attempt_id)
        writes = len(td.drive.write_calls)
        await td.tidy_pass()
        assert len(td.drive.write_calls) == writes and len(await td.ops()) == 1


class TestRc01NeverTheSeasonFolderAsSource:
    async def test_files_already_in_the_season_folder_are_never_sources_or_touched(self, td):
        folder = await td.drive.ensure_folder(SEASON)
        theirs = td.drive.put_file(folder, EP3, size=700, mime_type="video/x-matroska")
        other = td.drive.put_file(folder, "Show S01E04.mkv", size=700)
        _, attempt_id = await single(td)
        await td.tidy_attempt(attempt_id)
        assert sorted(td.names(SEASON)) == sorted([EP3, "Show S01E03.mkv", "Show S01E04.mkv"])
        touched = {args[0] for name, args in td.drive.write_calls if name in ("move", "rename", "trash")}
        assert theirs not in touched and other not in touched

    async def test_an_episode_whose_legacy_file_has_no_id_is_never_overwritten(self, td):
        """A slot the renamer filled before the ledger: an active member with
        no ledger file. The new release stays in the inbox for the owner."""
        legacy = await td.torrent("[B] Show - 03 [720p].mkv", length=500, group="B")
        slot = EpisodeSlot(series_id=1, season=1, episode_key="E03", official_name="Show S01E03")
        td.session.add(slot)
        await td.session.flush()
        old = SlotMember(slot_id=slot.id, torrent_id=legacy.id, file_path="", title_key="show", group_key="b",
                         shape="single", first_seen_at=legacy.created_at)
        td.session.add(old)
        await td.session.flush()
        slot.active_member_id = old.id
        await td.session.commit()
        torrent, attempt_id = await single(td)
        result = await td.tidy_attempt(attempt_id)
        assert result.op_id is None and result.waiting_slots == [slot.id]
        (row,) = await td.ledger(attempt_id)
        assert (row.placement, row.slot_id, row.op_id) == (Placement.INBOX, slot.id, None)
        assert td.drive.nodes[row.file_id].parent_id == (await td.attempt(attempt_id)).inbox_folder_id
        waiting = await td.members(SlotMember.file_ref == row.id)
        assert [(m.slot_id, m.disposition, m.binding) for m in waiting] == [
            (slot.id, MemberDisposition.AWAITING_OWNER, MemberBinding.VERIFIED)]
        assert (await td.slots())["E03"].active_member_id == old.id
        assert td.names(SEASON) == [] and await td.ops() == []
        assert (await td.torrent_row(torrent.id)).rename_status is not RenameStatus.DONE

    async def test_a_later_release_of_a_placed_episode_waits_in_the_inbox(self, td):
        first, first_attempt = await single(td)
        await td.tidy_attempt(first_attempt)
        later, later_attempt = await single(td, "[A] Show - 03v2 [1080p].mkv", 710, salt="v2")
        result = await td.tidy_attempt(later_attempt)
        slot = (await td.slots())["E03"]
        assert result.waiting_slots == [slot.id] and result.op_id is None
        (row,) = await td.ledger(later_attempt)
        assert (row.placement, row.slot_id) == (Placement.INBOX, slot.id)
        assert td.names(SEASON) == ["Show S01E03.mkv"]
        assert (await td.torrent_row(later.id)).rename_status is not RenameStatus.DONE
        writes = len(td.drive.write_calls)
        await td.tidy_pass()
        assert len(td.drive.write_calls) == writes


class TestRc03OnlyTheFileReadBackCounts:
    async def test_a_foreign_file_under_the_official_name_stops_the_op(self, td):
        folder = await td.drive.ensure_folder(SEASON)
        theirs = td.drive.put_file(folder, "Show S01E03.mkv", size=1)
        torrent, attempt_id = await single(td)
        result = await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        assert result.op_id == op.id and (op.state, op.error_code) == (OpState.NEEDS_OWNER, "name_taken")
        assert td.names(SEASON) == ["Show S01E03.mkv"] and td.drive.live(theirs).size == 1
        no_suffixed_names(td, SEASON)
        (row,) = await td.ledger(attempt_id)
        assert row.placement is Placement.PREPARED and row.op_id == op.id
        assert td.drive.nodes[row.file_id].parent_id == td.folder(f"{INBOX}/ops/{op.id}/prepared")
        slot = (await td.slots())["E03"]
        assert slot.active_member_id is None and slot.op_id == op.id
        assert (await td.torrent_row(torrent.id)).rename_status is not RenameStatus.DONE
        writes = len(td.drive.write_calls)
        await td.tidy_pass()
        assert len(td.drive.write_calls) == writes

    @pytest.mark.parametrize("theirs", ["Show S01E03.mp4", "show s01e03.MKV"])
    async def test_another_video_of_the_same_stem_holds_the_name(self, td, theirs):
        folder = await td.drive.ensure_folder(SEASON)
        td.drive.put_file(folder, theirs, size=1)
        _, attempt_id = await single(td)
        await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        assert op.error_code == "name_taken" and sorted(td.names(SEASON)) == [theirs]

    async def test_a_name_taken_after_the_check_is_never_verified_as_its_suffixed_copy(self, td):
        """The owner drops a file under the name between the listing and the
        move: PikPak lands ours as ``(1)``; the op stops with the name read."""
        _, attempt_id = await single(td)
        season = await td.drive.ensure_folder(SEASON)

        def drop(name, args):
            if name == "move" and args[1] == season:
                td.drive.on_call = None
                td.drive.put_file(season, "Show S01E03.mkv", size=1)

        td.drive.on_call = drop
        await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, "name_taken")
        (row,) = await td.ledger(attempt_id)
        assert row.placement is Placement.PREPARED
        assert (row.seen_parent_id, row.seen_name) == (season, "Show S01E03(1).mkv")
        assert (await td.slots())["E03"].active_member_id is None

    async def test_a_listing_that_is_not_full_waits_and_moves_nothing_into_the_folder(self, td):
        _, attempt_id = await single(td)
        season = await td.drive.ensure_folder(SEASON)
        td.drive.break_listing(season)
        await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        assert op.state is OpState.RUNNING and td.names(SEASON) == []
        td.drive.mend_listing(season)
        await td.tidy_pass()
        assert (await td.ops())[0].state is OpState.COMMITTED and td.names(SEASON) == ["Show S01E03.mkv"]

    async def test_a_move_that_lands_late_is_waited_for_never_called_lost(self, td):
        _, attempt_id = await single(td)
        td.drive.move_lag = 3
        await td.tidy_attempt(attempt_id)
        assert td.sleeps and (await td.ops())[0].state is OpState.COMMITTED
        assert td.names(SEASON) == ["Show S01E03.mkv"]
        assert sum(1 for name, _ in td.drive.write_calls if name == "move") == 2

    async def test_a_move_later_than_every_delay_is_read_again_next_pass(self, td):
        _, attempt_id = await single(td)
        td.drive.move_lag = 9
        await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        assert op.state in (OpState.RUNNING, OpState.PLACED)
        assert any(s.state is StepState.SENT for s in await td.steps(op.id))
        td.drive.move_lag = 0
        await td.settle()
        assert (await td.ops())[0].state is OpState.COMMITTED
        assert td.names(SEASON) == ["Show S01E03.mkv"]
        no_suffixed_names(td, SEASON)

    async def test_a_file_moved_away_by_someone_else_stops_the_op(self, td):
        _, attempt_id = await single(td)
        elsewhere = td.drive.put_folder("", "elsewhere")
        (row,) = await td.ledger(attempt_id)

        def steal(name, args):
            if name == "rename":
                td.drive.on_call = None
                td.drive.nodes[row.file_id].parent_id = elsewhere

        td.drive.on_call = steal
        await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, "moved_elsewhere")
        (row,) = await td.ledger(attempt_id)
        assert row.seen_parent_id == elsewhere and row.placement is Placement.INBOX


class TestRc06CrashesAndRetries:
    @pytest.mark.parametrize("after", range(1, 16))
    async def test_a_crash_after_any_drive_call_places_the_file_once(self, td, after):
        _, attempt_id = await single(td, "[Sub] Show - 11 [1080p]", 734, "video/x-matroska")
        td.drive.crash_after(after)
        try:
            await td.tidy_attempt(attempt_id)
        except Crash:
            await td.session.rollback()
        await td.settle()
        assert td.names(SEASON) == ["Show S01E11.mkv"]
        (row,) = await td.ledger(attempt_id)
        assert (row.placement, row.mime_type, row.kind) == (Placement.OFFICIAL, "video/x-matroska", FileKind.VIDEO)
        assert [op.state for op in await td.ops()] == [OpState.COMMITTED]
        moves_into_season = [a for n, a in td.drive.write_calls if n == "move" and a[1] == td.folder(SEASON)]
        assert len(moves_into_season) == 1
        (member,) = await td.members()
        assert (await td.slots())["E11"].active_member_id == member.id

    @pytest.mark.parametrize("after", range(1, 40))
    async def test_a_crash_after_any_drive_call_of_plan_b_with_a_subtitle(self, td, after):
        files = {"[A] Show - 03 [TV].mkv": 800, "[A] Show - 03 [Uncensored].mkv": 900,
                 "[A] Show - 03 [Uncensored].sc.ass": 5}
        torrent = await td.torrent("[A] Show - 03", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03")
        td.drive.crash_after(after)
        try:
            await td.tidy_attempt(attempt_id)
        except Crash:
            await td.session.rollback()
        await td.settle()
        assert sorted(td.names(SEASON)) == [".versions", "Show S01E03.mkv", "Show S01E03.sc.ass"]
        assert td.names(f"{SEASON}/.versions") == ["Show S01E03 - TV.mkv"]
        assert [op.state for op in await td.ops()] == [OpState.COMMITTED]
        placements = sorted(r.placement.value for r in await td.ledger(attempt_id))
        assert placements == ["official", "official", "shelf"]
        assert len(await td.members()) == 2
        assert (await td.torrent_row(torrent.id)).rename_status is RenameStatus.DONE

    async def test_reiwa_ep11_ep12_extensionless_files_get_their_extension(self, td):
        torrent = await td.torrent("[Sub] Reiwa", {"Reiwa - 11.mkv": 700, "Reiwa - 12.mp4": 720})
        attempt_id = await td.complete(torrent, {"Reiwa - 11": (700, "video/x-matroska"),
                                                 "Reiwa - 12": (720, "video/mp4")}, root_name="[Sub] Reiwa")
        rows = await td.ledger(attempt_id)
        assert {r.seen_name for r in rows} == {"Reiwa - 11", "Reiwa - 12"}
        await td.tidy_attempt(attempt_id)
        assert sorted(td.names(SEASON)) == ["Show S01E11.mkv", "Show S01E12.mp4"]
        assert {r.mime_type for r in await td.ledger(attempt_id)} == {"video/x-matroska", "video/mp4"}


class TestPlanBAndCollections:
    async def test_plan_b_uncensored_takes_the_name_tv_goes_to_versions(self, td):
        files = {"[A] Show - 03 [TV].mkv": 800, "[A] Show - 03 [Uncensored].mkv": 900}
        torrent = await td.torrent("[A] Show - 03", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03")
        await td.tidy_attempt(attempt_id)
        assert sorted(td.names(SEASON)) == [".versions", "Show S01E03.mkv"]
        assert td.names(f"{SEASON}/.versions") == ["Show S01E03 - TV.mkv"]
        rows = {r.source_rel_path.rsplit("/", 1)[-1]: r for r in await td.ledger(attempt_id)}
        uncensored, tv = rows["[A] Show - 03 [Uncensored].mkv"], rows["[A] Show - 03 [TV].mkv"]
        assert uncensored.placement is Placement.OFFICIAL and tv.placement is Placement.SHELF
        assert td.drive.live(uncensored.file_id).name == "Show S01E03.mkv"
        slot = (await td.slots())["E03"]
        members = {m.file_ref: m for m in await td.members()}
        assert slot.active_member_id == members[uncensored.id].id
        assert members[tv.id].file_path == tv.source_rel_path != members[uncensored.id].file_path
        assert members[tv.id].edition_label == "TV" and members[tv.id].cloud_file_id is None
        assert (await td.torrent_row(torrent.id)).rename_status is RenameStatus.DONE

    async def test_a_collection_places_each_episode_in_its_own_slot(self, td):
        files = {f"[A] Show - 0{n} [1080p].mkv": 700 + n for n in (1, 2, 3)}
        files["[A] Show - 02 [1080p].sc.ass"] = 5
        torrent = await td.torrent("[A] Show [01-03]", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show [01-03]")
        result = await td.tidy_attempt(attempt_id)
        assert result.op_id is not None
        assert sorted(td.names(SEASON)) == ["Show S01E01.mkv", "Show S01E02.mkv", "Show S01E02.sc.ass",
                                            "Show S01E03.mkv"]
        slots = await td.slots()
        assert sorted(slots) == ["E01", "E02", "E03"] and all(s.active_member_id for s in slots.values())
        assert len(await td.targets()) == 3


class TestRc08EachVersionKeepsItsOwnIdentity:
    async def test_two_versions_two_rows_two_members(self, td):
        files = {"TV/[A] Show - 03.mkv": 800, "BD/[A] Show - 03 [Uncensored].mkv": 900}
        torrent = await td.torrent("[A] Show - 03", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03")
        await td.tidy_attempt(attempt_id)
        rows = await td.ledger(attempt_id)
        assert len({r.file_id for r in rows}) == 2 and len({r.source_rel_path for r in rows}) == 2
        members = await td.members()
        assert sorted(m.file_ref for m in members) == sorted(r.id for r in rows)
        assert {m.file_path for m in members} == {r.source_rel_path for r in rows}

    async def test_a_second_download_of_the_same_torrent_never_takes_the_first_ones_member(self, td):
        torrent, first = await single(td)
        await td.tidy_attempt(first)
        (placed,) = await td.ledger(first)
        (member,) = await td.members()
        second = await td.complete(torrent, {EP3: (700, "video/x-matroska")})
        result = await td.tidy_attempt(second)
        assert result.waiting_slots == [member.slot_id]
        (again,) = await td.ledger(second)
        members = {m.file_ref: m for m in await td.members()}
        assert members[placed.id].id == member.id and members[placed.id].disposition is MemberDisposition.KEPT
        assert members[again.id].disposition is MemberDisposition.AWAITING_OWNER
        assert members[again.id].file_path == f"{EP3} #{second}"
        assert (await td.slots())["E03"].active_member_id == member.id


class TestRc10OneOfficialNamePerEpisode:
    async def test_two_rules_sharing_a_season_folder_never_both_take_a_name(self, td):
        first, first_attempt = await single(td)
        await td.tidy_attempt(first_attempt)
        other, other_attempt = await single(td, "[B] Show - 03 [1080p].mp4", 650, "video/mp4", group="B")
        result = await td.tidy_attempt(other_attempt)
        assert result.op_id is None and result.waiting_slots
        assert td.names(SEASON) == ["Show S01E03.mkv"]

    async def test_the_database_refuses_a_second_official_video(self, td):
        _, attempt_id = await single(td)
        await td.tidy_attempt(attempt_id)
        slot = (await td.slots())["E03"]
        _, second = await single(td, "[B] Show - 03.mp4", 650, "video/mp4", group="B")
        (row,) = await td.ledger(second)
        with pytest.raises(Exception):
            await td.session.execute(update(CloudFile).where(CloudFile.id == row.id).values(
                placement=Placement.OFFICIAL, slot_id=slot.id))
            await td.session.flush()
        await td.session.rollback()

    async def test_a_name_another_slot_reserved_waits(self, td):
        """A rule whose path override shares the Season folder with another
        series reserved ``Show S01E03`` there first."""
        _, attempt_id = await single(td)
        season = await td.drive.ensure_folder(SEASON)
        from module.domain.models.series import Series
        other = Series(canonical_title="Other", normalized_title="other", season=1, root_path="x")
        td.session.add(other)
        await td.session.flush()
        slot = EpisodeSlot(series_id=other.id, season=1, episode_key="E03", official_name="Show S01E03")
        td.session.add(slot)
        await td.session.flush()
        from module.domain.models.ledger import OfficialTarget
        td.session.add(OfficialTarget(account_key=td.drive.account_key, season_folder_id=season,
                                      stem_key="show s01e03", slot_id=slot.id, state=TargetState.RESERVED))
        await td.session.commit()
        result = await td.tidy_attempt(attempt_id)
        assert result.op_id is None and len(result.waiting_slots) == 1
        assert td.names(SEASON) == []


class TestRc11ContradictionsWaitForTheOwner:
    async def test_a_path_and_a_title_that_disagree_place_nothing(self, td):
        files = {"[A] Show - 04 [1080p].mkv": 700}
        torrent = await td.torrent("[A] Show - 03 [1080p]", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03 [1080p]")
        result = await td.tidy_attempt(attempt_id)
        assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE and result.op_id is None
        attempt = await td.session.get(DownloadAttempt, attempt_id, populate_existing=True)
        assert attempt.problem is AttemptProblem.AMBIGUOUS_EPISODE and "says 4" in attempt.problem_detail
        await td.session.commit()
        assert td.names(SEASON) == [] and await td.ops() == []
        (row,) = await td.ledger(attempt_id)
        assert (row.placement, row.slot_id) == (Placement.INBOX, None)
        await td.tidy_pass()
        assert await td.ops() == []

    async def test_a_season_other_than_the_rules_places_nothing(self, td):
        _, attempt_id = await single(td, "[A] Show S02E03 [1080p].mkv")
        result = await td.tidy_attempt(attempt_id)
        assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE and td.names(SEASON) == []

    async def test_the_owners_confirmed_manifest_survives_the_problem(self, td):
        files = {"[A] Show - 04 [1080p].mkv": 700}
        torrent = await td.torrent("[A] Show - 03 [1080p]", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03 [1080p]")
        before = await td.call("manifest_for_attempt", attempt_id)
        await td.tidy_attempt(attempt_id)
        assert await td.call("manifest_for_attempt", attempt_id) == before


class TestRc12PlacedIsNotCommitted:
    async def test_the_torrent_waits_until_its_other_version_is_on_the_shelf(self, td):
        files = {"[A] Show - 03 [TV].mkv": 800, "[A] Show - 03 [Uncensored].mkv": 900}
        torrent = await td.torrent("[A] Show - 03", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03")
        versions = await td.drive.ensure_folder(f"{SEASON}/.versions")
        theirs = td.drive.put_file(versions, "Show S01E03 - TV.mkv", size=1)
        real_children = td.drive.children

        async def hide_theirs(folder_id):
            listing = await real_children(folder_id)
            if folder_id != versions:
                return listing
            return Walk(listing.root_id, tuple(e for e in listing.entries if e[1].file_id != theirs), True)

        td.drive.children = hide_theirs
        await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        assert op.state is OpState.NEEDS_OWNER
        slot = (await td.slots())["E03"]
        assert slot.active_member_id is not None
        assert "Show S01E03.mkv" in td.names(SEASON)
        assert (await td.torrent_row(torrent.id)).rename_status is not RenameStatus.DONE
        tv = next(r for r in await td.ledger(attempt_id) if "TV" in r.source_rel_path)
        assert tv.placement is Placement.INBOX and tv.seen_name == "Show S01E03 - TV(1).mkv"

    async def test_placed_comes_before_committed(self, td):
        files = {"[A] Show - 03 [TV].mkv": 800, "[A] Show - 03 [Uncensored].mkv": 900}
        torrent = await td.torrent("[A] Show - 03", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03")
        seen: list[OpState] = []
        real = td.executor._commit

        async def watch(op_id, state):
            seen.append(state)
            return await real(op_id, state)

        td.executor._commit = watch
        await td.tidy_attempt(attempt_id)
        assert seen == [OpState.PLACED] and (await td.ops())[0].state is OpState.COMMITTED


class TestRc13SubtitlesNeverStopTheVideo:
    async def test_a_taken_subtitle_name_fails_only_the_subtitle(self, td):
        files = {"[A] Show - 03.mkv": 700, "[A] Show - 03.sc.ass": 5}
        torrent = await td.torrent("[A] Show - 03", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03")
        season = await td.drive.ensure_folder(SEASON)
        mine = td.drive.put_file(season, "Show S01E03.sc.ass", size=3)
        await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        assert op.state is OpState.COMMITTED
        steps = await td.steps(op.id)
        (sub,) = [s for s in steps if not s.required]
        assert sub.state is StepState.FAILED and sub.detail.startswith(f"{SUBTITLE_FAILED}: name_taken")
        assert (await td.slots())["E03"].active_member_id is not None
        assert (await td.torrent_row(torrent.id)).rename_status is RenameStatus.DONE
        assert td.drive.live(mine).size == 3
        rows = {r.kind: r for r in await td.ledger(attempt_id)}
        assert rows[FileKind.SUBTITLE].placement is Placement.INBOX
        assert rows[FileKind.VIDEO].placement is Placement.OFFICIAL

    async def test_a_subtitle_follows_its_video(self, td):
        files = {"[A] Show - 03.mkv": 700, "[A] Show - 03.sc.ass": 5}
        torrent = await td.torrent("[A] Show - 03", files)
        attempt_id = await td.complete(torrent, files, root_name="[A] Show - 03")
        await td.tidy_attempt(attempt_id)
        assert sorted(td.names(SEASON)) == ["Show S01E03.mkv", "Show S01E03.sc.ass"]
        steps = await td.steps((await td.ops())[0].id)
        assert [s.required for s in steps] == [True, True, False]
