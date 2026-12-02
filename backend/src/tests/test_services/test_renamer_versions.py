"""The rename tick with episode slots, end to end on a fake cloud.

Each test runs the real ``rename_job`` (swaps, renamer, reconcile) against a
test database and ``FakeCloud``: a release is a torrent row plus its file in
the Season folder.
"""

import asyncio
import hashlib
from datetime import datetime, timedelta
from functools import partial
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.concurrency import rename_lock as rename_lock_module
from module.conf import settings
from module.domain.episode_versions import HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.episode_version import (
    EpisodeSlot,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent
from module.repositories.episode_version import EpisodeVersionRepository
from module.scheduler.jobs import rename as rename_module
from module.services import version_center
from module.services.renamer import RenamerService
from tests.fake_cloud import FakeCloud

T0 = datetime(2026, 11, 9, 2, 23)
GRAND_BLUE = "[ANi] Grand Blue Dreaming /  GRAND BLUE 碧蓝之海 3 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
GRAND_BLUE_FILE = "[ANi] GRAND BLUE 碧藍之海 3 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"
KANOJO = "【今晚月色真美】[女友的朋友 / 彼女の友达 / Kanojo no Tomodachi][06][WebRip][1080P][AVC-8bit][AAC][繁日内嵌][无修正]"
KANOJO_FILE = "【今晚月色真美】[Kanojo no Tomodachi][06][WebRip][1080P][AVC-8bit][AAC][繁日内嵌][无修正].mp4"
LASTAME_FREESIA = "[弗里吉亚宫内厅字幕组&LoliHouse] 悲剧元凶的最强外道最终BOSS女王为民竭力 S2 / LasTame S2 - 01 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]"
LASTAME_LOLI = "[LoliHouse] 身为悲剧始作俑者的最强邪恶BOSS女王为民竭心尽力 Season 2 / LasTame Season2 - 01 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]"


class Stack:
    def __init__(self, maker, cloud):
        self.maker = maker
        self.cloud = cloud

    async def tick(self):
        await rename_module.rename_job()

    async def series(self, title, season=1, *groups) -> tuple[list[int], str]:
        async with self.maker() as s:
            series = Series(
                canonical_title=title, normalized_title=title, season=season,
                root_path=f"Bangumi/{title}",
            )
            s.add(series)
            await s.flush()
            ids = []
            for group, subgroup in groups or (("Group", 1),):
                bangumi = Bangumi(series_id=series.id, group_name=group, mikan_subgroup_id=subgroup)
                s.add(bangumi)
                await s.flush()
                ids.append(bangumi.id)
            await s.commit()
            return ids, f"Bangumi/{title}/Season {season}"

    async def release(
        self, bangumi_id, folder, name, *, minutes=0, size=1_000_000, file_name=None, subgroup=1
    ) -> int:
        torrent_hash = hashlib.sha1(f"{name}|{minutes}".encode()).hexdigest()
        async with self.maker() as s:
            torrent = Torrent(
                bangumi_id=bangumi_id, name=name, hash=torrent_hash,
                url=f"magnet:?xt=urn:btih:{torrent_hash}", downloaded=True,
                created_at=T0 + timedelta(minutes=minutes), pikpak_cloud_path=folder,
                mikan_subgroup_id=subgroup,
            )
            s.add(torrent)
            await s.commit()
            torrent_id = torrent.id
        self.cloud.put(folder, file_name or f"{name}.mp4", torrent_hash, size)
        return torrent_id

    async def torrent(self, torrent_id) -> Torrent:
        async with self.maker() as s:
            return await s.get(Torrent, torrent_id)

    async def swaps(self) -> list[VersionSwap]:
        async with self.maker() as s:
            return list((await s.execute(select(VersionSwap).order_by(VersionSwap.id))).scalars())

    async def member_of(self, torrent_id) -> SlotMember:
        async with self.maker() as s:
            return (await EpisodeVersionRepository(s).members_of_torrent(torrent_id))[0]

    async def slot_of(self, torrent_id) -> EpisodeSlot:
        member = await self.member_of(torrent_id)
        async with self.maker() as s:
            return await s.get(EpisodeSlot, member.slot_id)


@pytest_asyncio.fixture
async def stack(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ab.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    cloud = FakeCloud()
    monkeypatch.setattr(settings.downloader, "path", "Bangumi")
    monkeypatch.setattr(settings.bangumi_manage, "rename_method", "advance")
    monkeypatch.setattr(rename_lock_module, "_rename_lock", asyncio.Lock())
    monkeypatch.setattr(rename_module, "_legacy_names_converged", False)
    with patch.object(rename_module, "AsyncSessionLocal", maker), patch.object(
        rename_module, "create_downloader", lambda _settings: cloud
    ):
        yield Stack(maker, cloud)
    await engine.dispose()


async def test_a_v2_replaces_the_renamed_v1_in_one_tick(stack):
    [bangumi], season = await stack.series("Show")
    v1 = await stack.release(bangumi, season, "[Group] Show - 06 [1080p]")
    await stack.tick()
    assert stack.cloud.names(season) == ["Show S01E06.mp4"]

    v2 = await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", minutes=60)
    await stack.tick()

    official = stack.cloud.live(season)["Show S01E06.mp4"]
    assert stack.cloud.names(season) == ["Show S01E06.mp4"]
    assert official.torrent_hash == (await stack.torrent(v2)).hash
    assert stack.cloud.retired == [(stack.cloud.retired[0][0], "Show S01E06.mp4")]
    assert stack.cloud.files[stack.cloud.retired[0][0]].torrent_hash == (await stack.torrent(v1)).hash
    [swap] = await stack.swaps()
    assert (swap.step, swap.trigger) == (SwapStep.DONE, SwapTrigger.AUTO_UPGRADE)
    assert (await stack.torrent(v2)).rename_status == RenameStatus.DONE
    assert (await stack.slot_of(v2)).active_member_id == (await stack.member_of(v2)).id


async def test_a_silent_repost_of_kanojo_no_tomodachi_replaces_the_first_upload(stack):
    [bangumi], season = await stack.series("女友的朋友")
    first = await stack.release(bangumi, season, KANOJO, size=1_204_558_029, file_name=KANOJO_FILE)
    await stack.tick()
    repost = await stack.release(
        bangumi, season, KANOJO, minutes=585, size=1_204_558_029 + 25_914, file_name=KANOJO_FILE
    )
    await stack.tick()

    assert stack.cloud.names(season) == ["女友的朋友 S01E06.mp4"]
    assert stack.cloud.live(season)["女友的朋友 S01E06.mp4"].torrent_hash == (await stack.torrent(repost)).hash
    assert [name for _, name in stack.cloud.retired] == ["女友的朋友 S01E06.mp4"]
    assert (await stack.swaps())[0].step == SwapStep.DONE
    assert (await stack.member_of(first)).file_state.value == "trashed"


async def grand_blue(stack, episodes):
    [bangumi], season = await stack.series("碧蓝之海 第三季", 1, ("ANi", 583))
    ids = {}
    for ep in episodes:
        ids[ep] = await stack.release(
            bangumi, season, GRAND_BLUE.format(ep=ep), minutes=int(ep) * 10080,
            file_name=GRAND_BLUE_FILE.format(ep=ep), subgroup=583,
        )
    return ids, season


async def test_grand_blue_episodes_each_take_their_own_name_and_nothing_is_retired(stack):
    ids, season = await grand_blue(stack, ["01", "02", "03"])
    await stack.tick()
    later, _ = await grand_blue_more(stack, season, ids)
    await stack.tick()

    assert stack.cloud.names(season) == [f"碧蓝之海 第三季 S01E{ep:02d}.mp4" for ep in range(1, 13)]
    assert stack.cloud.retired == [] and await stack.swaps() == []


async def grand_blue_more(stack, season, ids):
    async with stack.maker() as s:
        bangumi_id = (await s.get(Torrent, ids["01"])).bangumi_id
    later = {}
    for ep in [f"{n:02d}" for n in range(4, 13)]:
        later[ep] = await stack.release(
            bangumi_id, season, GRAND_BLUE.format(ep=ep), minutes=int(ep) * 10080,
            file_name=GRAND_BLUE_FILE.format(ep=ep), subgroup=583,
        )
    return later, season


async def test_grand_blue_misread_as_episode_3_is_held_and_nothing_is_retired(stack, monkeypatch):
    ids, season = await grand_blue(stack, ["01", "02", "03"])
    await stack.tick()
    original = RenamerService._parse_episode

    def misread(self, torrent_info, media_path, source_name, bangumi):
        ep = original(self, torrent_info, media_path, source_name, bangumi)
        if ep is not None and ep.episode and ep.episode > 3:
            ep.episode = 3
        return ep

    monkeypatch.setattr(RenamerService, "_parse_episode", misread)
    later, _ = await grand_blue_more(stack, season, ids)
    await stack.tick()
    await stack.tick()

    assert stack.cloud.retired == [] and await stack.swaps() == []
    for torrent_id in later.values():
        member = await stack.member_of(torrent_id)
        assert member.hold_reason == HoldReason.MULTI_CANDIDATES
        assert (await stack.torrent(torrent_id)).rename_status == RenameStatus.CONFLICT
    assert stack.cloud.live(season)["碧蓝之海 第三季 S01E03.mp4"].torrent_hash == (await stack.torrent(ids["03"])).hash
    assert len(stack.cloud.names(season)) == 12


async def test_another_group_under_the_same_name_is_held_and_nothing_is_retired(stack):
    [loli, freesia], season = await stack.series(
        "悲剧BOSS 第二季", 2, ("LoliHouse", 370), ("弗里吉亚宫内厅字幕组&LoliHouse", 1230)
    )
    kept = await stack.release(loli, season, LASTAME_LOLI, subgroup=370)
    await stack.tick()
    other = await stack.release(freesia, season, LASTAME_FREESIA, minutes=30, subgroup=1230)
    await stack.tick()

    assert stack.cloud.retired == [] and await stack.swaps() == []
    assert (await stack.member_of(other)).hold_reason == HoldReason.OTHER_GROUP
    assert (await stack.torrent(other)).rename_status == RenameStatus.CONFLICT
    assert stack.cloud.live(season)["悲剧BOSS 第二季 S02E01.mp4"].torrent_hash == (await stack.torrent(kept)).hash


async def test_names_that_disagree_on_the_episode_are_held(stack):
    [bangumi], season = await stack.series("Show")
    torrent_id = await stack.release(
        bangumi, season, "[Group] Show - 06 [1080p]", file_name="[Group] Show - 07 [1080p].mp4"
    )
    await stack.tick()

    assert (await stack.member_of(torrent_id)).hold_reason == HoldReason.PARSE_DISAGREE
    assert stack.cloud.names(season) == ["[Group] Show - 07 [1080p].mp4"]
    assert stack.cloud.retired == []


async def test_switch_back_pins_v1_a_v3_stands_by_then_follow_latest_takes_v3(stack):
    [bangumi], season = await stack.series("Show")
    v1 = await stack.release(bangumi, season, "[Group] Show - 06 [1080p]")
    await stack.tick()
    await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", minutes=60)
    await stack.tick()

    async with stack.maker() as s:
        repo = EpisodeVersionRepository(s)
        member = (await repo.members_of_torrent(v1))[0]
        slot = await repo.get_slot(member.slot_id)
        await repo.set_pinned(slot.id, member.id, slot.version)
        await s.commit()
    await stack.tick()
    manual = (await stack.swaps())[-1]
    assert (manual.trigger, manual.step) == (SwapTrigger.MANUAL_SWITCH, SwapStep.FETCHING)
    assert [name for _, name in stack.cloud.retired] == ["Show S01E06.mp4"]

    stack.cloud.finish_staged(manual.staging_task_id, "[Group] Show - 06 [1080p].mp4")
    await stack.tick()
    assert (await stack.swaps())[-1].step == SwapStep.DONE
    assert stack.cloud.live(season)["Show S01E06.mp4"].torrent_hash == (await stack.torrent(v1)).hash
    assert stack.cloud.names(season) == ["Show S01E06.mp4"]

    v3 = await stack.release(bangumi, season, "[Group] Show - 06 [1080p][v3]", minutes=120)
    await stack.tick()
    assert len(await stack.swaps()) == 2
    assert "[Group] Show - 06 [1080p][v3].mp4" in stack.cloud.names(season)
    assert (await stack.member_of(v3)).hold_reason is None

    async with stack.maker() as s:
        repo = EpisodeVersionRepository(s)
        slot = await repo.get_slot(slot.id)
        await repo.set_pinned(slot.id, None, slot.version)
        await s.commit()
    await stack.tick()
    await stack.tick()

    latest = (await stack.swaps())[-1]
    assert (latest.trigger, latest.step) == (SwapTrigger.AUTO_UPGRADE, SwapStep.DONE)
    assert stack.cloud.names(season) == ["Show S01E06.mp4"]
    assert stack.cloud.live(season)["Show S01E06.mp4"].torrent_hash == (await stack.torrent(v3)).hash
    assert (await stack.torrent(v3)).rename_status == RenameStatus.DONE


async def test_a_lone_legacy_v2_name_is_renamed_clean_and_nothing_is_removed(stack):
    [bangumi], season = await stack.series("Show")
    v2 = await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", file_name="Show S01E06v2.mp4")
    stack.cloud.put(season, "Show S01E06v2.chs.ass", "x" * 40, 10)
    async with stack.maker() as s:
        torrent = await s.get(Torrent, v2)
        torrent.rename_status, torrent.renamed_at = RenameStatus.DONE, T0
        await s.commit()
    from module.domain.episode_versions import VersionPolicy
    from module.services.episode_backfill import backfill_episode_slots

    async with stack.maker() as s:
        await backfill_episode_slots(s, VersionPolicy(True, True, "trash"), "advance")
        await s.commit()
    await stack.tick()

    assert stack.cloud.names(season) == ["Show S01E06.chs.ass", "Show S01E06.mp4"]
    assert stack.cloud.retired == []


async def test_a_wake_runs_a_new_switch_without_waiting_for_the_next_tick(stack):
    [bangumi], season = await stack.series("Show")
    v1 = await stack.release(bangumi, season, "[Group] Show - 06 [1080p]")
    await stack.tick()
    await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", minutes=60)
    await stack.tick()
    async with stack.maker() as s:
        repo = EpisodeVersionRepository(s)
        member = (await repo.members_of_torrent(v1))[0]
        slot = await repo.get_slot(member.slot_id)
        await repo.set_pinned(slot.id, member.id, slot.version)
        await s.commit()

    rename_module.wake_version_swaps()
    await asyncio.gather(*rename_module._wake_tasks)

    manual = (await stack.swaps())[-1]
    assert (manual.trigger, manual.step) == (SwapTrigger.MANUAL_SWITCH, SwapStep.FETCHING)
    assert not rename_module._wake_pending


async def test_a_legacy_v2_beside_the_clean_name_is_left_for_the_owner(stack):
    [bangumi], season = await stack.series("Show")
    await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", file_name="Show S01E06v2.mp4")
    stack.cloud.put(season, "Show S01E06.mp4", "y" * 40)
    async with stack.maker() as s:
        for torrent in (await s.execute(select(Torrent))).scalars():
            torrent.rename_status, torrent.renamed_at = RenameStatus.DONE, T0
        await s.commit()
    from module.domain.episode_versions import VersionPolicy
    from module.services.episode_backfill import backfill_episode_slots

    async with stack.maker() as s:
        await backfill_episode_slots(s, VersionPolicy(True, True, "trash"), "advance")
        await s.commit()
    await stack.tick()

    assert stack.cloud.names(season) == ["Show S01E06.mp4", "Show S01E06v2.mp4"]
    assert stack.cloud.retired == []


async def slot_and_member(stack, torrent_id):
    return await stack.slot_of(torrent_id), await stack.member_of(torrent_id)


async def test_turning_auto_upgrade_off_keeps_the_upgraded_release(stack, monkeypatch):
    """Review: with auto upgrade off, the next tick switched v2 back to v1 and trashed v2."""
    [bangumi], season = await stack.series("Show")
    await stack.release(bangumi, season, "[Group] Show - 06 [1080p]")
    await stack.tick()
    v2 = await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", minutes=60)
    await stack.tick()
    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", False)

    await stack.tick()
    await stack.tick()

    assert len(await stack.swaps()) == 1 and stack.cloud.staged_urls == []
    assert stack.cloud.live(season)["Show S01E06.mp4"].torrent_hash == (await stack.torrent(v2)).hash
    assert [name for _, name in stack.cloud.retired] == ["Show S01E06.mp4"]


async def test_a_repost_of_another_size_that_arrived_with_silent_reposts_off_is_held(stack, monkeypatch):
    """Review: turning silent reposts on later switched to a repost 3 times the size."""
    [bangumi], season = await stack.series("Show")
    name = "[Group] Show - 06 [1080p]"
    v1 = await stack.release(bangumi, season, name, size=1000)
    await stack.tick()
    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_silent_repost", False)
    repost = await stack.release(bangumi, season, name, minutes=600, size=3000, file_name=f"{name} (repost).mp4")
    await stack.tick()
    assert (await stack.member_of(repost)).hold_reason == HoldReason.SIZE_ANOMALY

    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_silent_repost", True)
    await stack.tick()

    assert await stack.swaps() == [] and stack.cloud.retired == []
    assert stack.cloud.live(season)["Show S01E06.mp4"].torrent_hash == (await stack.torrent(v1)).hash


async def test_a_repost_of_another_size_that_arrived_while_pinned_is_never_followed(stack, monkeypatch):
    """Review: follow latest after a pin switched to a 10-byte repost."""
    [bangumi], season = await stack.series("Show")
    name = "[Group] Show - 06 [1080p]"
    v1 = await stack.release(bangumi, season, name, size=1_000_000)
    await stack.tick()
    monkeypatch.setattr(version_center, "_wake", lambda: None)
    slot = await stack.slot_of(v1)
    async with stack.maker() as s:
        await version_center.switch(s, slot.id, slot.active_member_id, slot.version)
    repost = await stack.release(bangumi, season, name, minutes=60, size=10, file_name=f"{name} (repost).mp4")
    await stack.tick()
    assert (await stack.member_of(repost)).hold_reason == HoldReason.SIZE_ANOMALY

    slot = await stack.slot_of(v1)
    async with stack.maker() as s:
        followed = await version_center.follow_latest(s, slot.id, slot.version)
    await stack.tick()

    assert followed.data["swap_id"] is None
    assert await stack.swaps() == [] and stack.cloud.retired == []
    assert stack.cloud.live(season)["Show S01E06.mp4"].size == 1_000_000


async def test_two_rules_whose_titles_credit_no_group_are_never_one_line(stack):
    """Review: Team A and Team B both read as group "1080p" and switched each other out."""
    [team_a, team_b], season = await stack.series("Show", 1, ("Team A", None), ("Team B", None))
    name = "[1080p] Show - 06 [WEB-DL]"
    first = await stack.release(team_a, season, name, subgroup=None)
    await stack.tick()
    other = await stack.release(team_b, season, name, minutes=60, subgroup=None, file_name=f"{name} B.mp4")

    await stack.tick()

    assert (await stack.member_of(other)).hold_reason == HoldReason.OTHER_GROUP
    assert await stack.swaps() == [] and stack.cloud.retired == []
    assert stack.cloud.live(season)["Show S01E06.mp4"].torrent_hash == (await stack.torrent(first)).hash


@pytest.mark.parametrize("v2_first", [False, True], ids=["v1_row_first", "v2_row_first"])
async def test_v1_and_v2_finishing_in_one_tick_both_join_the_slot(stack, v2_first):
    """Review: the second release of an empty slot fell through to the old renamer."""
    [bangumi], season = await stack.series("Show")
    names = [("[Group] Show - 06 [1080p]", 0), ("[Group] Show - 06v2 [1080p]", 60)]
    ids = {}
    for name, minutes in reversed(names) if v2_first else names:
        ids[minutes] = await stack.release(bangumi, season, name, minutes=minutes)

    await stack.tick()
    assert (await stack.torrent(ids[60])).rename_status == RenameStatus.PENDING
    await stack.tick()

    slot, v2 = await slot_and_member(stack, ids[60])
    assert slot.active_member_id == v2.id and (await stack.member_of(ids[0])).slot_id == slot.id
    assert stack.cloud.names(season) == ["Show S01E06.mp4"]
    assert stack.cloud.live(season)["Show S01E06.mp4"].torrent_hash == (await stack.torrent(ids[60])).hash
    assert [(s.trigger, s.step) for s in await stack.swaps()] == [(SwapTrigger.AUTO_UPGRADE, SwapStep.DONE)]
    assert (await stack.torrent(ids[60])).rename_status == RenameStatus.DONE


async def test_assign_episode_places_a_misread_release_under_the_chosen_episode(stack, monkeypatch):
    """Review: assign_episode always failed verify_mismatch and the release vanished from both lists."""
    [bangumi], season = await stack.series("Show")
    torrent_id = await stack.release(
        bangumi, season, "[Group] Show - 07 [1080p]", file_name="[Group] Show - 06v2 [1080p].mp4"
    )
    await stack.tick()
    slot, member = await slot_and_member(stack, torrent_id)
    assert member.hold_reason == HoldReason.PARSE_DISAGREE
    monkeypatch.setattr(version_center, "_wake", lambda: None)
    async with stack.maker() as s:
        result = await version_center.resolve_conflict(s, slot.id, "assign_episode", member.id, "E07")
    assert result.status_code == 202

    await stack.tick()

    [swap] = await stack.swaps()
    assert (swap.trigger, swap.step, swap.error_code) == (SwapTrigger.MANUAL_ASSIGN, SwapStep.DONE, None)
    assert stack.cloud.live(season)["Show S01E07.mp4"].torrent_hash == (await stack.torrent(torrent_id)).hash
    assert (await stack.slot_of(torrent_id)).episode_key == "E07"
    assert (await stack.torrent(torrent_id)).rename_status == RenameStatus.DONE


async def move_files(stack, hashes, owned, new_folder):
    for file in stack.cloud.files.values():
        if file.torrent_hash in hashes:
            file.folder = new_folder.strip("/")
    return hashes


async def test_renaming_a_series_with_an_upgrade_waiting_does_not_deadlock(stack, monkeypatch):
    """Review: PATCH /series waited for the bangumi lock it held, and the rename job with it."""
    from module.api.v1 import series as series_api

    [bangumi], season = await stack.series("Show")
    await stack.release(bangumi, season, "[Group] Show - 06 [1080p]")
    await stack.tick()
    v2 = await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", minutes=60)
    monkeypatch.setattr(series_api, "create_downloader", lambda _settings: stack.cloud)
    monkeypatch.setattr(stack.cloud, "move_torrent", partial(move_files, stack), raising=False)

    async with stack.maker() as s:
        await asyncio.wait_for(
            series_api.patch_series(1, series_api.SeriesPatch(canonical_title="New"), s), timeout=5
        )
    await stack.tick()

    new_season = "Bangumi/New/Season 1"
    assert [(s.trigger, s.step) for s in await stack.swaps()] == [(SwapTrigger.AUTO_UPGRADE, SwapStep.DONE)]
    assert stack.cloud.live(new_season)["New S01E06.mp4"].torrent_hash == (await stack.torrent(v2)).hash


async def test_the_renamer_never_waits_for_the_change_queue_its_caller_holds(stack):
    """Review: an update of the rule renamed under its own lock and drove the swap inside it.
    The caller holds the downloader lane and the queue, as every rule update that renames does."""
    from module.concurrency.mutation import downloader_lane, mutation

    [bangumi], season = await stack.series("Show")
    await stack.release(bangumi, season, "[Group] Show - 06 [1080p]")
    await stack.tick()
    await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", minutes=60)

    async with downloader_lane(), mutation(), stack.maker() as s:
        renamer = RenamerService(s, rename_method="advance")
        await asyncio.wait_for(renamer.rename_bangumi(stack.cloud, bangumi), timeout=5)

    [swap] = await stack.swaps()
    assert swap.step == SwapStep.REQUESTED and stack.cloud.retired == []


async def test_use_this_never_puts_an_episode_7_file_under_episode_6(stack, monkeypatch):
    """Review: "use this one" on a pre-existing release whose file is episode 7 retired episode 6."""
    from module.domain.episode_versions import VersionPolicy
    from module.services.episode_backfill import backfill_on_first_start

    monkeypatch.setattr(version_center, "_wake", lambda: None)
    monkeypatch.setattr(version_center, "_can_stage", lambda: True)
    [rule], folder = await stack.series("Show")
    first = await stack.release(rule, folder, "[Group] Show - 06 [1080p]", file_name="Show S01E06.mp4")
    wrong_file = "[Group] Show - 07 [1080p].mp4"
    second = await stack.release(rule, folder, "[Group] Show - 06v2 [1080p]", file_name=wrong_file, minutes=60)
    async with stack.maker() as session:
        (await session.get(Torrent, first)).rename_status = RenameStatus.DONE
        (await session.get(Torrent, second)).rename_status = RenameStatus.CONFLICT
        await session.commit()
        report = await backfill_on_first_start(session, VersionPolicy(True, True, "trash"), "advance")
        assert report.pre_existing == [second]
        member = await stack.member_of(second)
        result = await version_center.resolve_conflict(session, member.slot_id, "use_this", member.id)
    episode6 = stack.cloud.live(folder)["Show S01E06.mp4"].torrent_hash

    await stack.tick()

    [swap] = await stack.swaps()
    assert result.status_code == 202
    assert (swap.trigger, swap.step, swap.error_code) == (SwapTrigger.CONFLICT_RESOLVE, SwapStep.FAILED, "verify_mismatch")
    assert stack.cloud.retired == [] and stack.cloud.live(folder)["Show S01E06.mp4"].torrent_hash == episode6


async def test_a_codec_tag_v2_is_no_release_version_and_replaces_nothing(stack):
    """Review: ``[x264v2]`` read as v2, so a file three times the size skipped the 10% repost limit."""
    [rule], folder = await stack.series("Show")
    await stack.release(rule, folder, "[Group] Show - 06 [x264]", size=1000)
    await stack.tick()
    later = await stack.release(rule, folder, "[Group] Show - 06 [x264v2]", minutes=60, size=3000)
    await stack.tick()

    member = await stack.member_of(later)
    assert (member.release_version, member.version_marked) == (1, False)
    assert await stack.swaps() == [] and stack.cloud.retired == []
    assert stack.cloud.live(folder)["Show S01E06.mp4"].size == 1000


async def test_two_rules_with_the_default_unknown_group_never_replace_each_other(stack):
    """Review (Thermo M2): ``group_name="Unknown"`` was read as a group, so two rules were one line."""
    [team_a, team_b], folder = await stack.series("Show", 1, ("Unknown", None), ("Unknown", None))
    name = "[1080p] Show - 06 [WEB-DL]"
    await stack.release(team_a, folder, name, subgroup=None)
    await stack.tick()
    other = await stack.release(team_b, folder, name, minutes=60, subgroup=None, file_name=f"{name} B.mp4")
    await stack.tick()

    assert stack.cloud.retired == [] and await stack.swaps() == []
    assert (await stack.member_of(other)).hold_reason == HoldReason.OTHER_GROUP


async def test_a_placed_release_records_the_id_of_its_file(stack):
    [rule], folder = await stack.series("Show")
    first = await stack.release(rule, folder, "[Group] Show - 06 [1080p]")
    await stack.tick()

    member = await stack.member_of(first)
    assert member.cloud_file_id == stack.cloud.live(folder)["Show S01E06.mp4"].file_id
