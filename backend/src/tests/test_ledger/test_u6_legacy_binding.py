"""Videos from before the file ledger (U6): audited read-only when a new
release of the episode arrives or the owner asks, bound only when the owner
confirms one file the page showed, after reading it again."""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select, update

from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.domain.ledger_states import (
    AuditState,
    CloudOrigin,
    FileKind,
    MemberBinding,
    MemberDisposition,
    Placement,
    Seen,
    TargetState,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.ledger import CloudFile, OfficialTarget
from module.services.downloader.cloud_drive import DriveError
from module.services.ledger_ops import Result
from module.services.ledger_runtime import ledger_tick
from module.services.legacy_binding import LegacyBinding
from tests.fake_drive import FakeDrive
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV
from tests.legacy_binding_helpers import LIBRARY_SEASON_2, READS, Librarian
from tests.tidy_helpers import SEASON

VERSIONS = f"{SEASON}/.versions"


@pytest.fixture
async def lib(tmp_path):
    async with ledger_session(tmp_path / "u6.db") as session:
        yield Librarian(session)


def writes_since(lib, mark: int) -> list:
    return lib.drive.write_calls[mark:]


async def assert_unbound(lib, old):
    (member,) = await lib.members(SlotMember.id == old.member_id)
    assert (member.file_ref, member.binding) == (None, MemberBinding.UNVERIFIED)
    assert await lib.bound() == []
    assert await lib.targets() == [] or all(t.slot_id != old.slot_id for t in await lib.targets())


class TestOneCandidate:
    async def test_an_arrival_audits_the_season_folder_and_binds_nothing(self, lib):
        old = await lib.old_episode()
        await lib.arrive(old)
        shown = await lib.view(old.slot_id)
        audit = shown["legacy_binding"]["audit"]
        (candidate,) = audit["candidates"]
        assert (audit["reason"], candidate["file_id"], candidate["name"]) == (
            "candidate", old.file_id, "Show S01E03.mkv")
        assert (candidate["size_match"], candidate["id_match"], candidate["blocked"]) == (True, None, None)
        assert shown["legacy_without_file_id"] is True and len(shown["awaiting"]) == 1
        assert lib.listed().count(lib.season_id()) == 1
        await assert_unbound(lib, old)
        (row,) = await lib.candidates()
        assert (row.audit_state, row.candidate_file_id) == (AuditState.CANDIDATE, old.file_id)

    async def test_the_owner_confirms_without_a_cloud_write_or_an_op(self, lib):
        old = await lib.old_episode()
        await lib.arrive(old)
        before = await lib.view(old.slot_id)
        mark, ops = len(lib.drive.write_calls), len(await lib.ops())
        decision = await lib.bind(old.slot_id, old.file_id)
        assert (decision.action, decision.result) == ("legacy_bind", Result.DONE), decision
        assert writes_since(lib, mark) == [] and len(await lib.ops()) == ops
        (row,) = await lib.bound()
        assert (row.file_id, row.account_key, row.placement, row.kind, row.slot_id, row.seen) == (
            old.file_id, lib.drive.account_key, Placement.OFFICIAL, FileKind.VIDEO, old.slot_id, Seen.LIVE)
        assert (row.seen_parent_id, row.seen_name, row.size) == (lib.season_id(), "Show S01E03.mkv", 700)
        (member,) = await lib.members(SlotMember.id == old.member_id)
        assert (member.file_ref, member.binding, member.cloud_file_id, member.disposition) == (
            row.id, MemberBinding.VERIFIED, old.file_id, MemberDisposition.KEPT)
        after = await lib.view(old.slot_id)
        assert after["slot_version"] == before["slot_version"] + 1
        assert after["legacy_binding"] is None and after["legacy_without_file_id"] is False
        assert len(after["awaiting"]) == 1
        (target,) = [t for t in await lib.targets() if t.slot_id == old.slot_id]
        assert (target.season_folder_id, target.state.value) == (lib.season_id(), "current")
        assert (await lib.candidates())[0].audit_state is AuditState.CONFIRMED
        assert (await lib.attention())["legacy_bindings"] == []

        await lib.tidy_pass()
        assert writes_since(lib, mark) == [] and len(await lib.ops()) == ops
        assert lib.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"

    async def test_the_swap_stays_the_owners_own_step(self, lib):
        old = await lib.old_episode()
        await lib.arrive(old)
        await lib.bind(old.slot_id, old.file_id)
        shown = await lib.view(old.slot_id)
        (waiting,) = shown["awaiting"]
        decision = await lib.op("replace", old.slot_id, waiting["member_id"], shown["slot_version"])
        assert decision.result is Result.DONE, decision
        assert lib.drive.path_of(old.file_id) == f"{VERSIONS}/Show S01E03 - Previous.mkv"

    async def test_a_page_from_before_the_confirm_changes_nothing(self, lib):
        old = await lib.old_episode()
        await lib.arrive(old)
        stale = await lib.view(old.slot_id)
        await lib.bind(old.slot_id, old.file_id)
        (waiting,) = stale["awaiting"]
        decision = await lib.op("replace", old.slot_id, waiting["member_id"], stale["slot_version"])
        assert (decision.result, decision.code) == (Result.CONFLICT, "version_conflict")
        again = await lib.bind(old.slot_id, old.file_id, shown=stale)
        assert (again.result, again.code) == (Result.REFUSED, "not_legacy")
        assert len(await lib.bound()) == 1

    async def test_a_later_upgrade_over_a_bound_video_waits_for_the_owner(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        await lib.bind(old.slot_id, old.file_id)
        mark = len(lib.drive.write_calls)
        await lib.arrive(old, version=2)
        shown = await lib.view(old.slot_id)
        assert len(shown["awaiting"]) == 1 and shown["active"]["file"]["file_id"] == old.file_id
        assert [op for op in await lib.ops()] == []
        assert [name for name, _ in writes_since(lib, mark) if name in ("move", "rename", "trash")] == []

    async def test_a_restart_keeps_the_audit(self, tmp_path):
        drive = FakeDrive()
        async with ledger_session(tmp_path / "restart.db") as session:
            first = Librarian(session, drive=drive)
            old = await first.old_episode()
            await first.audit(old.slot_id)
            shown = await first.view(old.slot_id)
        from sqlalchemy.ext.asyncio import (
            AsyncSession,
            async_sessionmaker,
            create_async_engine,
        )

        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'restart.db'}")
        async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
            second = Librarian(session, drive=drive)
            assert (await second.view(old.slot_id))["legacy_binding"] == shown["legacy_binding"]
            decision = await second.bind(old.slot_id, old.file_id, shown=shown)
            assert decision.result is Result.DONE, decision
        await engine.dispose()


class TestNoCandidate:
    async def test_other_names_and_subtitles_are_shown_and_never_bound(self, lib):
        old = await lib.old_episode(file=False)
        season = lib.make(SEASON)
        other = lib.drive.put_file(season, "Show S01E03v2.mkv", size=700, mime_type=MKV)
        suffixed = lib.drive.put_file(season, "Show S01E03(1).mkv", size=700, mime_type=MKV)
        lib.drive.put_file(season, "Show S01E04.mkv", size=700, mime_type=MKV)
        sub = lib.drive.put_file(season, "Show S01E03.zh.ass", size=7)
        decision = await lib.audit(old.slot_id)
        assert (decision.result, decision.code) == (Result.DONE, "no_file")
        audit = (await lib.view(old.slot_id))["legacy_binding"]["audit"]
        assert audit["candidates"] == []
        shown = {r["file_id"]: r["why"] for r in audit["related"]}
        assert shown[other] == "other_name" and shown[sub] == "subtitle"
        assert set(shown) <= {other, suffixed, sub}
        refused = await lib.bind(old.slot_id, other)
        assert (refused.result, refused.code) == (Result.REFUSED, "not_audited")
        await assert_unbound(lib, old)

    async def test_a_video_in_a_subfolder_or_another_season_is_not_looked_for(self, lib):
        old = await lib.old_episode(file=False)
        season = lib.make(SEASON)
        shelf = lib.drive.put_folder(season, ".versions")
        lib.drive.put_file(shelf, "Show S01E03.mkv", size=700, mime_type=MKV)
        lib.drive.put_file(lib.make(LIBRARY_SEASON_2), "Show S01E03.mkv", size=700, mime_type=MKV)
        mark = len(lib.drive.calls)
        decision = await lib.audit(old.slot_id)
        assert decision.code == "no_file"
        calls = lib.drive.calls[mark:]
        assert [args[0] for name, args in calls if name == "children"] == [season]
        assert {name for name, _ in calls} <= READS

    async def test_a_season_folder_that_is_not_there_is_said(self, lib):
        old = await lib.old_episode(file=False)
        decision = await lib.audit(old.slot_id)
        assert (decision.result, decision.code) == (Result.DONE, "season_folder_missing")
        assert lib.drive.write_calls == []

    @pytest.mark.parametrize("failure", ["partial", "error", "blind"])
    async def test_a_source_not_read_in_full_offers_nothing(self, lib, failure):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        offered = await lib.view(old.slot_id)
        season = lib.season_id()
        if failure == "partial":
            lib.drive.break_listing(season, after=1)
        elif failure == "blind":
            lib.drive.blind(season, 1)
        else:
            def fail(name, args):
                if name == "find_folder":
                    raise DriveError("throttled")

            lib.drive.on_call = fail
        confirm = await lib.bind(old.slot_id, old.file_id, shown=offered)
        assert confirm.result is Result.WAITING, confirm
        await assert_unbound(lib, old)
        if failure == "blind":
            lib.drive.blind(season, 1)
        decision = await lib.audit(old.slot_id)
        assert decision.result is Result.WAITING, decision
        assert decision.code in ("listing_incomplete", "read_failed", "season_folder_not_visible")
        shown = (await lib.view(old.slot_id))["legacy_binding"]["audit"]
        assert shown["candidates"] == []
        refused = await lib.bind(old.slot_id, old.file_id)
        assert (refused.result, refused.code) == (Result.REFUSED, "not_audited")
        assert lib.drive.write_calls == []


class TestAmbiguous:
    async def test_two_videos_of_the_name_are_never_picked_for_the_owner(self, lib):
        old = await lib.old_episode()
        twin = lib.drive.put_file(lib.season_id(), "Show S01E03.mp4", size=900, mime_type="video/mp4")
        await lib.arrive(old)
        audit = (await lib.view(old.slot_id))["legacy_binding"]["audit"]
        assert audit["reason"] == "ambiguous"
        assert {c["file_id"]: c["size_match"] for c in audit["candidates"]} == {old.file_id: True, twin: False}
        (row,) = await lib.candidates()
        assert (row.audit_state, row.candidate_file_id) == (AuditState.AMBIGUOUS, None)
        await assert_unbound(lib, old)

    async def test_the_owner_names_one_and_only_that_one_is_the_ledgers(self, lib):
        old = await lib.old_episode()
        twin = lib.drive.put_file(lib.season_id(), "Show S01E03.mp4", size=900, mime_type="video/mp4")
        await lib.arrive(old)
        decision = await lib.bind(old.slot_id, old.file_id)
        assert decision.result is Result.DONE, decision
        assert [r.file_id for r in await lib.bound()] == [old.file_id]
        assert await lib.rows(CloudFile, CloudFile.file_id == twin) == []
        shown = await lib.view(old.slot_id)
        (waiting,) = shown["awaiting"]
        replace = await lib.op("replace", old.slot_id, waiting["member_id"], shown["slot_version"])
        assert (replace.result, replace.code) == (Result.NEEDS_OWNER, "name_taken"), replace
        assert lib.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"
        assert lib.drive.path_of(twin) == f"{SEASON}/Show S01E03.mp4"

    async def test_deleting_the_card_trashes_only_the_confirmed_file(self, lib):
        old = await lib.old_episode()
        twin = lib.drive.put_file(lib.season_id(), "Show S01E03.mp4", size=900, mime_type="video/mp4")
        neighbour = await lib.old_episode(4)
        await lib.audit(old.slot_id)
        await lib.bind(old.slot_id, old.file_id)
        decision = await lib.op("purge", [old.torrent.id, neighbour.torrent.id])
        assert decision.result is Result.DONE, decision
        assert lib.drive.nodes[old.file_id].trashed
        assert not lib.drive.nodes[twin].trashed and not lib.drive.nodes[neighbour.file_id].trashed


class TestRecordedFile:
    async def test_a_carried_over_file_is_confirmed_only_by_its_own_id(self, lib):
        old = await lib.old_episode()
        row_id = await lib.carried_over(old, old.file_id)
        twin = lib.drive.put_file(lib.season_id(), "Show S01E03.mp4", size=700, mime_type="video/mp4")
        shown = await lib.view(old.slot_id)
        assert (shown["legacy_binding"]["kind"], shown["legacy_binding"]["recorded_file_id"]) == (
            "legacy_account", old.file_id)
        await lib.arrive(old)
        audit = (await lib.view(old.slot_id))["legacy_binding"]["audit"]
        assert {c["file_id"]: (c["id_match"], c["blocked"]) for c in audit["candidates"]} == {
            old.file_id: (True, None), twin: (False, "not_recorded_file")}
        refused = await lib.bind(old.slot_id, twin)
        assert (refused.result, refused.code) == (Result.REFUSED, "not_bindable")
        mark = len(lib.drive.write_calls)
        decision = await lib.bind(old.slot_id, old.file_id)
        assert decision.result is Result.DONE, decision
        (row,) = await lib.rows(CloudFile, CloudFile.file_id == old.file_id)
        assert (row.id, row.account_key, row.origin, row.placement, row.seen) == (
            row_id, lib.drive.account_key, CloudOrigin.OWNER_CONFIRMED, Placement.OFFICIAL, Seen.LIVE)
        assert writes_since(lib, mark) == []

    async def test_one_file_two_rules_folders_share_binds_one_episode_only(self, lib):
        first = await lib.old_episode(recorded="F-shared")
        await lib.audit(first.slot_id)
        audit = (await lib.view(first.slot_id))["legacy_binding"]["audit"]
        assert audit["candidates"][0]["id_match"] is False
        other = await lib.same_folder_twin(first)
        await lib.audit(other.slot_id)
        shown = await lib.view(other.slot_id)
        assert (await lib.bind(first.slot_id, first.file_id)).result is Result.DONE
        decision = await lib.bind(other.slot_id, first.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed"), decision
        again = (await lib.view(other.slot_id))["legacy_binding"]["audit"]
        assert [c["blocked"] for c in again["candidates"]] == ["already_in_ledger"]
        assert [r.slot_id for r in await lib.bound()] == [first.slot_id]

    @pytest.mark.parametrize("holder, code", [("name", "official_name_taken"),
                                              ("video", "episode_has_another_official")])
    async def test_what_the_ledger_holds_already_is_never_overruled(self, lib, holder, code):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        other = await lib.old_episode(4)
        if holder == "name":
            lib.session.add(OfficialTarget(account_key=lib.drive.account_key, season_folder_id=lib.season_id(),
                                           stem_key="show s01e03", slot_id=other.slot_id, state=TargetState.CURRENT))
        else:
            lib.session.add(CloudFile(account_key=lib.drive.account_key, file_id="F-placed", slot_id=old.slot_id,
                                      origin=CloudOrigin.ATTEMPT, kind=FileKind.VIDEO, placement=Placement.OFFICIAL))
        await lib.session.commit()
        decision = await lib.bind(old.slot_id, old.file_id)
        assert (decision.result, decision.code) == (Result.REFUSED, code), decision
        (member,) = await lib.members(SlotMember.id == old.member_id)
        assert member.file_ref is None and await lib.bound() == []
        assert (await lib.candidates())[0].audit_state is AuditState.CANDIDATE

    async def test_another_account_confirms_nothing_the_first_one_audited(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)
        lib.drive.account_key = "fake:1111111111111111"
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.REFUSED, "account_changed")
        await assert_unbound(lib, old)


def _move(lib, old):
    lib.drive.nodes[old.file_id].parent_id = lib.make(f"{LIBRARY}/Show/Elsewhere")


def _rename(lib, old):
    lib.drive.nodes[old.file_id].name = "Show S01E03 old.mkv"


def _resize(lib, old):
    lib.drive.nodes[old.file_id].size = 701


def _trash(lib, old):
    lib.drive.nodes[old.file_id].trashed = True


def _vanish(lib, old):
    lib.drive.vanish(old.file_id)


def _second_video(lib, old):
    lib.drive.put_file(lib.season_id(), "Show S01E03.mp4", size=900, mime_type="video/mp4")


def _season_left_the_library(lib, old):
    season = lib.season_id()
    lib.drive.nodes[season].parent_id = lib.make("/Personal")


def _season_replaced(lib, old):
    season = lib.season_id()
    lib.drive.nodes[season].name = "Season 1 (old)"
    lib.make(SEASON)


CHANGES = [_move, _rename, _resize, _trash, _vanish, _second_video, _season_left_the_library, _season_replaced]


class TestChangedBeforeTheConfirm:
    @pytest.mark.parametrize("change", CHANGES, ids=lambda f: f.__name__.strip("_"))
    async def test_what_the_page_showed_must_still_be_there(self, lib, change):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)
        change(lib, old)
        mark = len(lib.drive.write_calls)
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed"), decision
        assert writes_since(lib, mark) == []
        await assert_unbound(lib, old)
        replay = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert replay.result is not Result.DONE
        await assert_unbound(lib, old)

    @pytest.mark.parametrize("change", [_move, _rename, _resize, _trash, _vanish],
                             ids=lambda f: f.__name__.strip("_"))
    async def test_a_change_between_the_listing_and_the_file_read_is_caught(self, lib, change):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)

        def on_call(name, args):
            if name == "stat" and args == (old.file_id,):
                lib.drive.on_call = None
                change(lib, old)

        lib.drive.on_call = on_call
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "file_changed"), decision
        await assert_unbound(lib, old)

    async def test_a_file_that_cannot_be_read_waits(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        lib.drive.blind(old.file_id, 1)
        decision = await lib.bind(old.slot_id, old.file_id)
        assert (decision.result, decision.code) == (Result.WAITING, "file_not_visible")
        await assert_unbound(lib, old)

    async def test_an_episode_changed_during_the_reads_binds_nothing(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)
        original = lib.drive.stat

        async def stat(file_id):
            found = await original(file_id)
            if file_id == old.file_id:
                async with serialized(lib.session):
                    await lib.session.execute(update(EpisodeSlot).where(EpisodeSlot.id == old.slot_id)
                                              .values(version=EpisodeSlot.version + 1))
                    await lib.session.commit()
            return found

        lib.drive.stat = stat
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "changed"), decision
        await assert_unbound(lib, old)

    async def test_a_stale_slot_version_or_audit_is_refused(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)
        stale = dict(shown, slot_version=shown["slot_version"] - 1)
        decision = await lib.bind(old.slot_id, old.file_id, shown=stale)
        assert (decision.result, decision.code) == (Result.CONFLICT, "version_conflict")
        lib.drive.put_file(lib.season_id(), "Show S01E03.mp4", size=900, mime_type="video/mp4")
        await lib.audit(old.slot_id)
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed")
        await assert_unbound(lib, old)

    async def test_a_rule_that_moved_its_folder_binds_nothing(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)
        await lib.session.execute(update(Bangumi).values(path_override=f"{LIBRARY}/Moved/Season 1"))
        await lib.session.commit()
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed"), decision
        await assert_unbound(lib, old)

    async def test_rules_with_two_folders_are_not_guessed_between(self, lib):
        old = await lib.old_episode()
        await lib.torrent("[B] Show - 09 [1080p].mkv", salt="b")
        rule = (await lib.session.execute(select(Bangumi).order_by(Bangumi.id.desc()).limit(1))).scalar_one()
        rule.path_override = f"{LIBRARY}/Other/Season 1"
        await lib.session.commit()
        decision = await lib.audit(old.slot_id)
        assert decision.code == "season_folders_disagree"
        assert lib.listed() == []

    async def test_an_unfinished_swap_from_before_the_ledger_is_settled_first(self, lib):
        old = await lib.old_episode()
        newer = await lib.torrent("[A] Show - 03v2 [1080p].mkv", length=700, salt="v2")
        member = SlotMember(slot_id=old.slot_id, torrent_id=newer.id, file_path="", title_key="show",
                            group_key="a", shape="single", first_seen_at=datetime(2026, 1, 2))
        lib.session.add(member)
        await lib.session.flush()
        lib.session.add(VersionSwap(slot_id=old.slot_id, from_member_id=old.member_id, to_member_id=member.id,
                                    trigger=SwapTrigger.AUTO_UPGRADE, step=SwapStep.FAILED,
                                    error_code="name_taken", retired_file_id="F-retired", retired_action="trash"))
        await lib.session.commit()
        await lib.audit(old.slot_id)
        audit = (await lib.view(old.slot_id))["legacy_binding"]["audit"]
        assert [c["blocked"] for c in audit["candidates"]] == ["old_swap_unfinished"]
        decision = await lib.bind(old.slot_id, old.file_id)
        assert (decision.result, decision.code) == (Result.REFUSED, "not_bindable")
        await assert_unbound(lib, old)

    async def test_a_file_the_ledger_holds_already_cannot_be_bound(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)
        lib.session.add(CloudFile(account_key=lib.drive.account_key, file_id=old.file_id, origin=CloudOrigin.ATTEMPT,
                                  kind=FileKind.VIDEO, placement=Placement.GONE))
        await lib.session.commit()
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed")
        again = (await lib.view(old.slot_id))["legacy_binding"]["audit"]
        assert [c["blocked"] for c in again["candidates"]] == ["already_in_ledger"]
        assert (await lib.bind(old.slot_id, old.file_id)).code == "not_bindable"
        assert await lib.bound() == []


class TestTodo:
    async def test_only_the_episode_a_new_release_waits_for_asks_for_the_owner(self, lib):
        old = await lib.old_episode(3)
        quiet = await lib.old_episode(4)
        asked = await lib.old_episode(5)
        await lib.audit(asked.slot_id)
        assert (await lib.attention())["legacy_bindings"] == []
        await lib.arrive(old)
        found = await lib.attention()
        assert [(i["slot_id"], i["episode"]["legacy_binding"]["audit"]["reason"])
                for i in found["legacy_bindings"]] == [(old.slot_id, "candidate")]
        assert found["count"] == 1
        assert (await lib.view(quiet.slot_id))["legacy_binding"]["audit"] is None
        shown = await lib.view(old.slot_id)
        (waiting,) = shown["awaiting"]
        kept = await lib.op("keep", old.slot_id, waiting["member_id"], shown["slot_version"])
        assert kept.result is Result.KEPT
        assert (await lib.attention())["legacy_bindings"] == []
        await assert_unbound(lib, old)

    async def test_arrivals_of_one_season_read_its_folder_once(self, lib):
        first, second = await lib.old_episode(3), await lib.old_episode(4)
        torrent = await lib.torrent("[A] Show - 03-04 [1080p]",
                                    {"Show - 03 [1080p].mkv": 710, "Show - 04 [1080p].mkv": 720}, salt="batch")
        attempt = await lib.complete(torrent, {"Show - 03 [1080p].mkv": (710, MKV),
                                               "Show - 04 [1080p].mkv": (720, MKV)}, root_name=torrent.name)
        await lib.tidy_attempt(attempt)
        assert lib.listed().count(lib.season_id()) == 1
        assert {r.slot_member_id for r in await lib.candidates()} == {first.member_id, second.member_id}

    async def test_an_audit_that_fails_never_stops_the_tidy(self, lib, monkeypatch):
        old = await lib.old_episode(3)

        async def broken(self, target):
            raise RuntimeError("boom")

        monkeypatch.setattr(LegacyBinding, "_read_season", broken)
        _, attempt = await lib.later(old.torrent, "[A] Show - 03v2 [1080p].mkv")
        result = await lib.tidy_attempt(attempt)
        assert result.waiting_slots == [old.slot_id]
        _, empty = await lib.single("[A] Show - 08 [1080p].mkv", salt="e8")
        await lib.tidy_attempt(empty)
        assert "Show S01E08.mkv" in lib.names(SEASON)
        assert await lib.candidates() == []


class TestManyUnbound:
    async def test_starting_with_a_library_of_unbound_episodes_reads_and_binds_nothing(self, lib, monkeypatch):
        monkeypatch.setattr(settings.downloader, "path", LIBRARY)
        monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
        for number in range(1, 882):
            await lib.old_episode(number, file=False)
        lib.drive.calls.clear()
        for _ in range(3):
            with checked_entry("rename_job"):
                await ledger_tick(lib.session, settings, lib.drive)
        await lib.attention()
        assert lib.drive.calls == []
        assert await lib.candidates() == [] and await lib.bound() == []
        assert await lib.rows(SlotMember, SlotMember.file_ref.is_not(None)) == []

    async def test_an_empty_episode_is_tidied_as_before(self, lib):
        await lib.old_episode(3)
        _, attempt = await lib.single("[A] Show - 08 [1080p].mkv", salt="e8")
        mark = len(lib.drive.calls)
        await lib.tidy_attempt(attempt)
        assert "Show S01E08.mkv" in lib.names(SEASON)
        assert [name for name, _ in lib.drive.calls[mark:] if name == "find_folder"] == []
        assert await lib.candidates() == []
