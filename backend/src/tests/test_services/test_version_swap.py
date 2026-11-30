"""Version swaps: Download-Before-Delete, rerun after a crash anywhere.

I3  nothing is retired before the release switched to is a verified file;
I6  a pinned slot never switches on its own;
I8  a swap killed after any cloud change ends as one that ran through;
I9  a failed swap leaves the file in use and the active member as they were,
    except ``name_taken`` (the old file is in the recycle bin, its id kept).
"""

import posixpath
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from module.conf import settings
from module.conf.models import BangumiManage
from module.domain.episode_versions import (
    EpisodeKey,
    HoldReason,
    ReleaseFacts,
    VersionPolicy,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent
from module.repositories.episode_version import EpisodeVersionRepository
from module.services.downloader.interface import DownloaderCapabilities, RetireOutcome
from module.services.version_swap import (
    SWAP_FETCH_TIMEOUT,
    SwapError,
    VersionSwapService,
    retire_member_file,
    slot_key_of_file,
    staging_folder,
    version_policy,
)
from tests.fake_cloud import FakeCloud
from tests.test_services.test_pikpak_single_files import Drive, Tasks, pikpak_on

BASE = "Bangumi"
SEASON = "Bangumi/Show/Season 1"
OFFICIAL = "Show S01E06"
V1_NAME = "[Group] Show - 06 [1080p]"
V2_NAME = "[Group] Show - 06v2 [1080p]"
V1_HASH, V2_HASH, V3_HASH = "1" * 40, "2" * 40, "3" * 40
POLICY = VersionPolicy(True, True, "trash")
T0 = datetime(2026, 11, 9, 2, 23)


@pytest.fixture(autouse=True)
def base_path(monkeypatch):
    monkeypatch.setattr(settings.downloader, "path", BASE)


class World:
    def __init__(self, session, cloud, slot, members, torrents):
        self.session = session
        self.cloud = cloud
        self.slot_id = slot.id
        self.members = members
        self.torrents = torrents
        self.repo = EpisodeVersionRepository(session)
        self.clock = T0 + timedelta(hours=1)

    def service(self, policy=POLICY):
        return VersionSwapService(self.session, self.cloud, policy, now=lambda: self.clock)

    async def slot(self) -> EpisodeSlot:
        return await self.repo.get_slot(self.slot_id, fresh=True)

    async def swap(self, swap_id) -> VersionSwap:
        return await self.repo.get_swap(swap_id, fresh=True)

    async def start(self, to: str, trigger=SwapTrigger.AUTO_UPGRADE) -> int:
        slot = await self.slot()
        swap = await self.repo.create_swap(
            self.slot_id, self.members[to], trigger, from_member_id=slot.active_member_id
        )
        await self.session.commit()
        return swap.id


def facts(name: str, version: int, marked: bool, minutes: int) -> ReleaseFacts:
    return ReleaseFacts(
        member_id=0, group_key="mikan:1|Group", title_key=name.replace("v2", ""),
        episode_token="06", shape="single", release_version=version, version_marked=marked,
        first_seen_at=T0 + timedelta(minutes=minutes), file_size=1000,
    )


@pytest_asyncio.fixture
async def world(db_session):
    """v1 holds ``Show S01E06.mp4``; v2 finished downloading beside it."""
    s = db_session
    series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi/Show")
    s.add(series)
    await s.flush()
    bangumi = Bangumi(series_id=series.id, group_name="Group")
    s.add(bangumi)
    await s.flush()
    torrents = {
        "v1": Torrent(bangumi_id=bangumi.id, name=V1_NAME, hash=V1_HASH, url=f"magnet:?xt=urn:btih:{V1_HASH}",
                      downloaded=True, rename_status=RenameStatus.DONE, created_at=T0, pikpak_cloud_path=SEASON),
        "v2": Torrent(bangumi_id=bangumi.id, name=V2_NAME, hash=V2_HASH, url=f"magnet:?xt=urn:btih:{V2_HASH}",
                      downloaded=True, created_at=T0 + timedelta(hours=9), pikpak_cloud_path=SEASON),
    }
    s.add_all(torrents.values())
    await s.flush()
    repo = EpisodeVersionRepository(s)
    slot, _ = await repo.get_or_create_slot(EpisodeKey(series.id, 1, "E06"), OFFICIAL)
    v1, _ = await repo.add_member(slot.id, torrents["v1"].id, "", facts(V1_NAME, 1, False, 0), MemberFileState.READY)
    v2, _ = await repo.add_member(slot.id, torrents["v2"].id, "", facts(V2_NAME, 2, True, 540), MemberFileState.READY)
    await repo.place(slot.id, v1.id, slot.version)
    await s.commit()
    cloud = FakeCloud()
    cloud.put(SEASON, f"{OFFICIAL}.mp4", V1_HASH)
    cloud.put(SEASON, f"{OFFICIAL}.chs.ass", V1_HASH, size=10)
    cloud.put(SEASON, f"{V2_NAME}.mp4", V2_HASH)
    cloud.put(SEASON, "Show S01E07.mp4", "7" * 40)
    return World(s, cloud, slot, {"v1": v1.id, "v2": v2.id}, torrents)


async def end_state(world: World, swap_id: int):
    slot = await world.slot()
    swap = await world.swap(swap_id)
    official = world.cloud.live(SEASON).get(f"{OFFICIAL}.mp4")
    return {
        "step": swap.step,
        "active": slot.active_member_id,
        "official_hash": official.torrent_hash if official else None,
        "season": world.cloud.names(SEASON),
        "retired": [name for _, name in world.cloud.retired],
    }


def test_policy_follows_the_settings():
    manage = BangumiManage(auto_upgrade_silent_repost=False, replaced_file_action="delete")
    assert version_policy(manage) == VersionPolicy(True, False, "delete")


def test_old_settings_without_the_fields_load_with_the_defaults():
    manage = BangumiManage.model_validate({"enable": True, "rename_method": "pn"})
    assert (manage.auto_upgrade_release, manage.auto_upgrade_silent_repost) == (True, True)
    assert (manage.replaced_file_action, manage.notify_version_conflict) == ("trash", True)


def test_a_file_name_reads_as_its_slot():
    assert slot_key_of_file(f"{V2_NAME}.mp4", V2_NAME, 1, 0) == "E06"
    assert slot_key_of_file("[Group] Show - 07 [1080p].mp4", None, 1, 0) == "E07"
    assert slot_key_of_file("[Group] Show - 06 [1080p].mp4", None, 1, 1) == "E07"


async def test_an_upgrade_already_in_the_season_folder_runs_through(world):
    swap_id = await world.start("v2")

    await world.service().drive(swap_id)

    state = await end_state(world, swap_id)
    assert state["step"] == SwapStep.DONE
    assert state["active"] == world.members["v2"]
    assert state["official_hash"] == V2_HASH
    assert state["season"] == [f"{OFFICIAL}.mp4", "Show S01E07.mp4"]
    assert state["retired"] == [f"{OFFICIAL}.mp4", f"{OFFICIAL}.chs.ass"]
    swap = await world.swap(swap_id)
    assert swap.retired_file_id is not None and swap.retired_action == "trash"
    v1 = await world.repo.get_member(world.members["v1"], fresh=True)
    assert v1.file_state == MemberFileState.TRASHED


async def test_a_delete_policy_deletes_the_old_file_for_good(world):
    swap_id = await world.start("v2")

    await world.service(VersionPolicy(True, True, "delete")).drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.DONE and swap.retired_action == "delete"
    assert world.cloud.files[swap.retired_file_id].state == "gone"


@pytest.mark.parametrize("nth", range(1, 8))
async def test_a_swap_killed_after_any_cloud_change_ends_the_same(world, nth):
    """I8: run, crash right after the n-th change, run again until it settles."""
    swap_id = await world.start("v2")
    world.cloud.crash_on(nth)

    for _ in range(5):
        await world.service().run_pending_swaps()

    state = await end_state(world, swap_id)
    assert state == {
        "step": SwapStep.DONE,
        "active": world.members["v2"],
        "official_hash": V2_HASH,
        "season": [f"{OFFICIAL}.mp4", "Show S01E07.mp4"],
        "retired": [f"{OFFICIAL}.mp4", f"{OFFICIAL}.chs.ass"],
    }


async def pin_back_to_v1(world: World) -> int:
    """v2 is active and v1's file is in the recycle bin; the user pins v1."""
    swap_id = await world.start("v2")
    await world.service().drive(swap_id)
    slot = await world.slot()
    await world.repo.set_pinned(world.slot_id, world.members["v1"], slot.version)
    await world.session.commit()
    return await world.start("v1", SwapTrigger.MANUAL_SWITCH)


async def test_switching_back_downloads_to_staging_before_anything_is_retired(world):
    swap_id = await pin_back_to_v1(world)
    world.cloud.retired.clear()
    service = world.service()

    await service.drive(swap_id)
    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FETCHING and swap.staging_task_id
    assert world.cloud.retired == [] and world.cloud.staged_urls == [world.torrents["v1"].url]

    world.cloud.finish_staged(swap.staging_task_id, f"{V1_NAME}.mp4")
    await service.drive(swap_id)

    state = await end_state(world, swap_id)
    assert state["step"] == SwapStep.DONE and state["active"] == world.members["v1"]
    assert state["official_hash"] == V1_HASH and state["retired"] == [f"{OFFICIAL}.mp4"]
    assert not world.cloud.staging_has_files(world.slot_id)
    assert (await world.slot()).pinned_member_id == world.members["v1"]


async def test_a_rerun_while_staging_adopts_the_task_instead_of_staging_again(world):
    swap_id = await pin_back_to_v1(world)
    world.cloud.crash_on(1)

    await world.service().drive(swap_id)
    await world.service().drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FETCHING
    assert len(world.cloud.staged_urls) == 1 and swap.staging_task_id in world.cloud.tasks


@pytest.mark.parametrize("nth", range(1, 7))
async def test_a_switch_back_killed_after_any_cloud_change_ends_the_same(world, nth):
    """I8 on the staged path: stage, retire, move, rename, subtitle retire."""
    swap_id = await pin_back_to_v1(world)
    world.cloud.retired.clear()
    world.cloud.crash_on(nth)

    for _ in range(6):
        await world.service().run_pending_swaps()
        swap = await world.swap(swap_id)
        if swap.step == SwapStep.FETCHING and world.cloud.tasks[swap.staging_task_id]["file_id"] is None:
            world.cloud.finish_staged(swap.staging_task_id, f"{V1_NAME}.mp4")

    state = await end_state(world, swap_id)
    assert state["step"] == SwapStep.DONE and state["active"] == world.members["v1"]
    assert state["official_hash"] == V1_HASH
    assert state["season"] == [f"{OFFICIAL}.mp4", "Show S01E07.mp4"]
    assert state["retired"] == [f"{OFFICIAL}.mp4"]
    assert len(world.cloud.staged_urls) == 1
    assert not world.cloud.staging_has_files(world.slot_id)


async def assert_nothing_changed_for_the_user(world: World, swap_id: int, code: str):
    """I3 and I9: failed, the file in use and the active member untouched."""
    swap = await world.swap(swap_id)
    slot = await world.slot()
    assert swap.step == SwapStep.FAILED and swap.error_code == code
    assert slot.active_member_id == world.members["v2"]
    assert world.cloud.live(SEASON)[f"{OFFICIAL}.mp4"].torrent_hash == V2_HASH
    assert world.cloud.retired == []
    assert not world.cloud.staging_has_files(world.slot_id)
    assert swap.retired_file_id is None


async def test_a_dead_source_fails_and_retires_nothing(world):
    swap_id = await pin_back_to_v1(world)
    world.cloud.retired.clear()
    await world.service().drive(swap_id)
    world.cloud.fail_staged((await world.swap(swap_id)).staging_task_id)

    await world.service().drive(swap_id)

    await assert_nothing_changed_for_the_user(world, swap_id, SwapError.SOURCE_DEAD)
    assert world.cloud.tasks == {}


async def test_a_download_past_the_time_limit_fails_and_retires_nothing(world):
    swap_id = await pin_back_to_v1(world)
    world.cloud.retired.clear()
    await world.service().drive(swap_id)
    world.clock += SWAP_FETCH_TIMEOUT + timedelta(minutes=1)
    task_id = (await world.swap(swap_id)).staging_task_id
    world.cloud.finish_staged(task_id, f"{V1_NAME}.mp4")

    await world.service().drive(swap_id)

    await assert_nothing_changed_for_the_user(world, swap_id, SwapError.TIMEOUT)


async def test_a_staged_file_of_another_episode_fails_and_is_cleaned(world):
    swap_id = await pin_back_to_v1(world)
    world.cloud.retired.clear()
    await world.service().drive(swap_id)
    world.cloud.finish_staged((await world.swap(swap_id)).staging_task_id, "[Group] Show - 07 [1080p].mp4")

    await world.service().drive(swap_id)

    await assert_nothing_changed_for_the_user(world, swap_id, SwapError.VERIFY_MISMATCH)


async def test_a_refused_retire_fails_and_keeps_the_file_in_use(world, monkeypatch):
    swap_id = await world.start("v2")
    original = world.cloud.retire_file

    async def refuse(torrent, target, action):
        from module.services.downloader.interface import RetireOutcome

        return RetireOutcome.REFUSED, None

    monkeypatch.setattr(world.cloud, "retire_file", refuse)
    await world.service().drive(swap_id)
    monkeypatch.setattr(world.cloud, "retire_file", original)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FAILED and swap.error_code == SwapError.RETIRE_REFUSED
    assert (await world.slot()).active_member_id == world.members["v1"]
    assert world.cloud.live(SEASON)[f"{OFFICIAL}.mp4"].torrent_hash == V1_HASH
    assert swap.retired_file_id is None


async def test_a_name_taken_after_the_retire_is_the_one_failure_with_a_file_in_the_bin(world, monkeypatch):
    swap_id = await world.start("v2")
    original = world.cloud.retire_file

    async def retire_then_intruder(torrent, target, action):
        result = await original(torrent, target, action)
        if target.name.endswith(".mp4"):
            world.cloud.put(SEASON, f"{OFFICIAL}.mp4", "9" * 40)
        return result

    monkeypatch.setattr(world.cloud, "retire_file", retire_then_intruder)
    await world.service().drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FAILED and swap.error_code == SwapError.NAME_TAKEN
    assert swap.retired_file_id == world.cloud.retired[0][0]
    assert (await world.slot()).active_member_id == world.members["v1"]


async def test_a_cancelled_fetch_is_not_continued_and_its_staging_is_cleaned(world):
    swap_id = await pin_back_to_v1(world)
    await world.service().drive(swap_id)
    swap = await world.swap(swap_id)
    await world.repo.advance_swap(swap_id, SwapStep.FETCHING, SwapStep.CANCELLED)
    await world.session.commit()
    world.cloud.finish_staged(swap.staging_task_id, f"{V1_NAME}.mp4")

    await world.service().run_pending_swaps()

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.CANCELLED and swap.staging_task_id is None
    assert world.cloud.tasks == {} and not world.cloud.staging_has_files(world.slot_id)
    assert (await world.slot()).active_member_id == world.members["v2"]


async def test_a_name_taken_while_the_retire_was_unrecorded_is_still_name_taken(world):
    """Killed right after the retire; another file takes the name before the rerun."""
    swap_id = await world.start("v2")
    world.cloud.crash_on(1)
    await world.service().drive(swap_id)
    world.cloud.put(SEASON, f"{OFFICIAL}.mp4", "9" * 40)

    await world.service().drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FAILED and swap.error_code == SwapError.NAME_TAKEN
    assert swap.retired_file_id == world.cloud.retired[0][0]


async def test_reconcile_starts_an_upgrade_for_a_newer_release_of_the_line(world):
    created = await world.service().reconcile_slots()

    swaps = list((await world.session.execute(select(VersionSwap))).scalars())
    assert [s.id for s in swaps] == created
    assert swaps[0].to_member_id == world.members["v2"] and swaps[0].trigger == SwapTrigger.AUTO_UPGRADE
    assert await world.service().reconcile_slots() == []


async def test_reconcile_never_switches_a_pinned_slot(world):
    slot = await world.slot()
    await world.repo.set_pinned(world.slot_id, world.members["v1"], slot.version)
    await world.session.commit()

    assert await world.service().reconcile_slots() == []


async def test_reconcile_keeps_a_paused_series_and_a_held_release(world):
    v2 = await world.repo.get_member(world.members["v2"], fresh=True)
    await world.repo.hold_member(v2.id, HoldReason.PRE_EXISTING, "等批准", v2.version)
    await world.session.commit()

    assert await world.service().reconcile_slots() == []


async def test_reconcile_does_not_retry_a_failed_swap_on_its_own(world):
    swap_id = await world.start("v2")
    await world.repo.advance_swap(swap_id, SwapStep.REQUESTED, SwapStep.FAILED, error_code="source_dead")
    await world.session.commit()

    assert await world.service().reconcile_slots() == []


async def test_staging_folder_is_a_dot_folder_below_the_base_path():
    assert staging_folder(7) == "Bangumi/.ab-staging/7"


async def test_a_retry_after_name_taken_never_retires_the_file_that_took_the_name(world, monkeypatch):
    """Review: retrying a name_taken swap trashed the file that had taken the name."""
    swap_id = await world.start("v2")
    original = world.cloud.retire_file
    intruder = {}

    async def retire_then_intruder(torrent, target, action):
        result = await original(torrent, target, action)
        if target.name.endswith(".mp4") and not intruder:
            intruder["id"] = world.cloud.put(SEASON, f"{OFFICIAL}.mp4", "9" * 40)
        return result

    monkeypatch.setattr(world.cloud, "retire_file", retire_then_intruder)
    await world.service().drive(swap_id)
    monkeypatch.setattr(world.cloud, "retire_file", original)
    assert (await world.swap(swap_id)).error_code == SwapError.NAME_TAKEN

    retry_id = await world.start("v2")
    await world.service().drive(retry_id)

    retry = await world.swap(retry_id)
    assert retry.step == SwapStep.FAILED and retry.error_code == SwapError.RETIRE_REFUSED
    assert world.cloud.files[intruder["id"]].state == "live"
    assert [name for _, name in world.cloud.retired] == [f"{OFFICIAL}.mp4"]


async def test_a_file_under_the_official_name_that_is_not_the_replaced_release_is_kept(world):
    """Review: the owner kept v1 under another name and their own file took the official name."""
    official = world.cloud.live(SEASON)[f"{OFFICIAL}.mp4"]
    official.name = "owner kept v1.mp4"
    theirs = world.cloud.put(SEASON, f"{OFFICIAL}.mp4", "9" * 40, size=123)
    swap_id = await world.start("v2")

    await world.service().drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FAILED and swap.error_code == SwapError.RETIRE_REFUSED
    assert world.cloud.files[theirs].state == "live" and world.cloud.retired == []
    assert (await world.slot()).active_member_id == world.members["v1"]


async def test_a_release_gone_after_it_was_checked_keeps_the_file_in_use(world):
    """Review: the staged file vanished after staged, and v1 was retired anyway."""
    swap_id = await world.start("v2")
    service = world.service()
    await service.advance_swap_step(swap_id)
    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.STAGED
    world.cloud.files[swap.staging_file_id].state = "gone"

    await service.drive(swap_id)
    await service.drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FAILED and swap.error_code == SwapError.SOURCE_DEAD
    assert world.cloud.live(SEASON)[f"{OFFICIAL}.mp4"].torrent_hash == V1_HASH
    assert world.cloud.retired == []


async def test_a_same_named_file_that_is_not_the_release_download_is_never_switched_to(world):
    """Review: a 17-byte file named like v2 replaced the episode."""
    genuine = world.cloud.live(SEASON)[f"{V2_NAME}.mp4"]
    genuine.folder = "Bangumi/Other"
    imposter = world.cloud.put(SEASON, f"{V2_NAME}.mp4", "9" * 40, size=17)
    swap_id = await world.start("v2")

    await world.service().drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FETCHING and world.cloud.staged_urls == [world.torrents["v2"].url]
    assert world.cloud.retired == [] and world.cloud.files[imposter].name == f"{V2_NAME}.mp4"
    assert world.cloud.live(SEASON)[f"{OFFICIAL}.mp4"].torrent_hash == V1_HASH


async def test_only_the_replaced_episodes_own_subtitles_are_retired(world):
    """Review: upgrading E06 trashed the E06.5 subtitle and a personal commentary."""
    half = world.cloud.put(SEASON, f"{OFFICIAL}.5.chs.ass", "7" * 40, size=10)
    commentary = world.cloud.put(SEASON, f"{OFFICIAL}.commentary.en.srt", "9" * 40, size=10)
    titled = world.cloud.put(SEASON, f"{OFFICIAL}.commentary.srt", "9" * 40, size=10)

    await world.service().drive(await world.start("v2"))

    assert [world.cloud.files[f].state for f in (half, commentary, titled)] == ["live"] * 3
    assert sorted(name for _, name in world.cloud.retired) == [f"{OFFICIAL}.chs.ass", f"{OFFICIAL}.mp4"]


async def test_the_new_release_subtitles_take_the_official_name(world):
    """Review: an approved pre-existing S01E06v2 kept its subtitle under the v2 name."""
    world.cloud.live(SEASON)[f"{V2_NAME}.mp4"].name = f"{OFFICIAL}v2.mp4"
    world.cloud.put(SEASON, f"{OFFICIAL}v2.chs.ass", V2_HASH, size=10)

    swap_id = await world.start("v2", SwapTrigger.CONFLICT_RESOLVE)
    await world.service().drive(swap_id)

    live = world.cloud.live(SEASON)
    assert (await world.swap(swap_id)).step == SwapStep.DONE
    assert live[f"{OFFICIAL}.mp4"].torrent_hash == V2_HASH
    assert live[f"{OFFICIAL}.chs.ass"].torrent_hash == V2_HASH
    assert f"{OFFICIAL}v2.chs.ass" not in live


async def test_a_swap_marks_the_release_switched_to_renamed(world):
    """Review: a release switched to by use_this stayed a rename conflict."""
    v2 = await world.session.get(Torrent, world.torrents["v2"].id)
    v2.rename_status = RenameStatus.CONFLICT
    v2.rename_conflict_target = f"{OFFICIAL}.mp4"
    v2.downloaded = False
    await world.session.commit()

    await world.service().drive(await world.start("v2", SwapTrigger.CONFLICT_RESOLVE))

    v2 = await world.session.get(Torrent, world.torrents["v2"].id, populate_existing=True)
    assert v2.rename_status == RenameStatus.DONE and v2.renamed_at is not None
    assert v2.rename_conflict_target is None and v2.downloaded


async def disable_the_rule(world: World) -> None:
    bangumi = await world.session.get(Bangumi, world.torrents["v1"].bangumi_id)
    bangumi.deleted = True
    await world.session.commit()


async def test_a_swap_of_a_disabled_rule_stops_before_it_removes_anything(world):
    """Review: a disabled rule's episode was downloaded again and switched."""
    swap_id = await pin_back_to_v1(world)
    world.cloud.retired.clear()
    await disable_the_rule(world)

    await world.service().drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FAILED and swap.error_code == SwapError.RULE_DISABLED
    assert world.cloud.staged_urls == [] and world.cloud.retired == []


async def test_reconcile_skips_a_disabled_rule(world):
    await disable_the_rule(world)

    assert await world.service().reconcile_slots() == []


async def test_reconcile_skips_a_downloader_that_cannot_retire_that_way(world, monkeypatch):
    monkeypatch.setattr(
        world.cloud, "capabilities", DownloaderCapabilities(can_stage=False, retire_actions=frozenset({"delete"}))
    )

    assert await world.service().reconcile_slots() == []
    assert await world.service(VersionPolicy(True, True, "delete")).reconcile_slots() != []


async def test_a_cancel_that_lands_while_staging_leaves_no_task(world, monkeypatch):
    """Review: a cancel between stage_torrent and its record left the task and its file."""
    swap_id = await pin_back_to_v1(world)
    original = world.cloud.stage_torrent

    async def stage_then_cancel(url, folder):
        staged = await original(url, folder)
        await world.repo.advance_swap(swap_id, SwapStep.REQUESTED, SwapStep.CANCELLED)
        await world.session.commit()
        return staged

    monkeypatch.setattr(world.cloud, "stage_torrent", stage_then_cancel)
    await world.service().drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.CANCELLED and swap.staging_task_id is None
    assert world.cloud.tasks == {} and not world.cloud.staging_has_files(world.slot_id)


async def test_keep_current_refuses_a_release_it_cannot_find_in_the_season_folder(world):
    """Review: a release inside a subfolder read as already gone and was marked trashed."""
    v2_file = world.cloud.live(SEASON)[f"{V2_NAME}.mp4"]
    v2_file.folder = f"{SEASON}/[Group] Show - 06v2"

    outcome = await retire_member_file(world.session, world.cloud, POLICY, world.members["v2"])

    assert outcome == RetireOutcome.REFUSED.value
    assert v2_file.state == "live" and world.cloud.retired == []


async def test_keep_current_retires_the_release_own_download(world):
    outcome = await retire_member_file(world.session, world.cloud, POLICY, world.members["v2"])

    assert outcome == RetireOutcome.RETIRED.value
    assert world.cloud.retired == [(world.cloud.retired[0][0], f"{V2_NAME}.mp4")]


def pikpak_world(world: World, tree: dict, tasks: list[dict]):
    drive = Drive(tree)
    for task in tasks:
        task["file_id"] = drive.id_of(task.pop("path"))
    return drive, VersionSwapService(world.session, pikpak_on(drive, Tasks(tasks)), POLICY, now=lambda: world.clock)


def pikpak_task(torrent_hash: str, path: str) -> dict:
    name = posixpath.basename(path)
    return dict(
        id=f"task-{torrent_hash[:4]}", file_url=f"magnet:?xt=urn:btih:{torrent_hash}", file_name=name,
        name=name, path=path, file_size=1000, progress=100, phase="PHASE_TYPE_COMPLETE",
    )


async def test_pikpak_keeps_a_file_under_the_official_name_that_is_no_task_of_the_old_release(world):
    """Review (PikPak adapter): v1's task file was saved under another name."""
    drive, service = pikpak_world(
        world,
        {"Bangumi": {"Show": {"Season 1": {
            f"{OFFICIAL}.mp4": 123, "owner saved v1.mp4": 1000, f"{V2_NAME}.mp4": 1000}}}},
        [pikpak_task(V1_HASH, f"{SEASON}/owner saved v1.mp4"), pikpak_task(V2_HASH, f"{SEASON}/{V2_NAME}.mp4")],
    )
    stranger = drive.id_of(f"{SEASON}/{OFFICIAL}.mp4")
    swap_id = await world.start("v2")

    await service.drive(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FAILED and swap.error_code == SwapError.RETIRE_REFUSED
    assert drive.trash_calls == [] and drive.id_of(f"{SEASON}/{OFFICIAL}.mp4") == stranger


async def test_pikpak_never_switches_to_a_same_named_file_of_no_task(world):
    """Review (PikPak adapter): v2's task file is in another folder; a 17-byte file has its name."""
    basename = f"{V2_NAME}.mp4"
    drive, service = pikpak_world(
        world,
        {"Bangumi": {"Show": {"Season 1": {f"{OFFICIAL}.mp4": 1000, basename: 17}, "Other": {basename: 1000}}}},
        [pikpak_task(V1_HASH, f"{SEASON}/{OFFICIAL}.mp4"), pikpak_task(V2_HASH, f"Bangumi/Show/Other/{basename}")],
    )
    imposter = drive.id_of(f"{SEASON}/{basename}")
    official = drive.id_of(f"{SEASON}/{OFFICIAL}.mp4")
    swap_id = await world.start("v2")

    await service.advance_swap_step(swap_id)

    swap = await world.swap(swap_id)
    assert swap.step == SwapStep.FETCHING and drive.trash_calls == []
    assert drive.id_of(f"{SEASON}/{OFFICIAL}.mp4") == official
    assert drive.items[imposter]["name"] == basename
