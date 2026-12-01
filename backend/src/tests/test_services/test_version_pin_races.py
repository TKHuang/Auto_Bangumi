"""A pin committed in another SQLite session while the rename tick decides
or runs an automatic upgrade (Wave 3B review P0).

The tick reads the slot, the user pins v1 through ``version_center.switch``
on a second connection (it answers 200: pinning the active release starts no
swap), then the tick goes on. Whatever it read before, v1 stays pinned,
active and on disk, in the recycle-bin mode and the delete-for-good mode.
"""

import pytest

from module.conf import settings
from module.domain.models.episode_version import SwapStep, SwapTrigger
from module.repositories.episode_version import EpisodeVersionRepository
from module.services import version_center
from module.services.version_swap import VersionSwapService
from tests.test_services import test_renamer_versions

stack = test_renamer_versions.stack

pytestmark = pytest.mark.parametrize("action", ["trash", "delete"])


async def v1_placed_v2_downloaded(stack, monkeypatch, action):
    monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", action)
    monkeypatch.setattr(version_center, "_wake", lambda: None)
    [bangumi], season = await stack.series("Show")
    v1 = await stack.release(bangumi, season, "[Group] Show - 06 [1080p]")
    await stack.tick()
    v1_file = stack.cloud.live(season)["Show S01E06.mp4"].file_id
    await stack.release(bangumi, season, "[Group] Show - 06v2 [1080p]", minutes=60)
    return v1, season, v1_file


async def members(stack, slot_id):
    async with stack.maker() as s:
        return await EpisodeVersionRepository(s).members_of(slot_id)


async def pin_through_switch(stack, slot_id, member_id):
    async with stack.maker() as other:
        version = (await EpisodeVersionRepository(other).get_slot(slot_id, fresh=True)).version
        answer = await version_center.switch(other, slot_id, member_id, version)
    assert answer.status_code == 200


async def pin_directly(stack, slot_id, member_id):
    """The pin a ``switch`` that passed its in-flight check just before the
    swap was requested would write."""
    async with stack.maker() as other:
        repo = EpisodeVersionRepository(other)
        fresh = await repo.get_slot(slot_id, fresh=True)
        assert await repo.set_pinned(slot_id, member_id, fresh.version)
        await other.commit()


async def assert_v1_kept(stack, v1, season, v1_file):
    slot, member = await stack.slot_of(v1), await stack.member_of(v1)
    assert slot.pinned_member_id == member.id
    assert slot.active_member_id == member.id
    assert stack.cloud.files[v1_file].state == "live"
    assert stack.cloud.live(season)["Show S01E06.mp4"].file_id == v1_file
    assert stack.cloud.retired == []
    assert not [s for s in await stack.swaps() if s.step == SwapStep.DONE]


async def test_a_pin_after_the_planner_read_the_slot_starts_no_upgrade(stack, monkeypatch, action):
    v1, season, v1_file = await v1_placed_v2_downloaded(stack, monkeypatch, action)
    slot, member = await stack.slot_of(v1), await stack.member_of(v1)
    read_members = EpisodeVersionRepository.members_of_slots

    async def pin_after_the_read(self, slot_ids):
        found = await read_members(self, slot_ids)
        if slot.id in slot_ids:
            monkeypatch.setattr(EpisodeVersionRepository, "members_of_slots", read_members)
            await pin_through_switch(stack, slot.id, member.id)
        return found

    monkeypatch.setattr(EpisodeVersionRepository, "members_of_slots", pin_after_the_read)
    await stack.tick()
    await stack.tick()

    assert await stack.swaps() == []
    await assert_v1_kept(stack, v1, season, v1_file)


async def test_a_pin_before_the_retire_is_recorded_cancels_the_upgrade(stack, monkeypatch, action):
    v1, season, v1_file = await v1_placed_v2_downloaded(stack, monkeypatch, action)
    slot, member = await stack.slot_of(v1), await stack.member_of(v1)
    advance = EpisodeVersionRepository.advance_swap

    async def pin_before_the_record(self, swap_id, expected_step, new_step, **values):
        if (expected_step, new_step) == (SwapStep.STAGED, SwapStep.STAGED):
            monkeypatch.setattr(EpisodeVersionRepository, "advance_swap", advance)
            await pin_directly(stack, slot.id, member.id)
        return await advance(self, swap_id, expected_step, new_step, **values)

    monkeypatch.setattr(EpisodeVersionRepository, "advance_swap", pin_before_the_record)
    await stack.tick()
    await stack.tick()

    [swap] = await stack.swaps()
    assert (swap.trigger, swap.step) == (SwapTrigger.AUTO_UPGRADE, SwapStep.CANCELLED)
    assert swap.retired_file_id is None
    await assert_v1_kept(stack, v1, season, v1_file)


async def test_a_swap_requested_before_the_pin_is_cancelled_when_it_runs(stack, monkeypatch, action):
    v1, season, v1_file = await v1_placed_v2_downloaded(stack, monkeypatch, action)
    slot, member = await stack.slot_of(v1), await stack.member_of(v1)
    run_swaps = VersionSwapService.run_pending_swaps
    calls = 0

    async def pin_before_the_swaps_run(self):
        nonlocal calls
        calls += 1
        if calls == 2:
            await pin_directly(stack, slot.id, member.id)
        return await run_swaps(self)

    monkeypatch.setattr(VersionSwapService, "run_pending_swaps", pin_before_the_swaps_run)
    await stack.tick()
    await stack.tick()

    [swap] = await stack.swaps()
    assert (swap.trigger, swap.step) == (SwapTrigger.AUTO_UPGRADE, SwapStep.CANCELLED)
    await assert_v1_kept(stack, v1, season, v1_file)


async def test_switch_refuses_a_pin_when_an_upgrade_landed_after_its_check(stack, monkeypatch, action):
    v1, _season, _v1_file = await v1_placed_v2_downloaded(stack, monkeypatch, action)
    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", False)
    await stack.tick()
    slot, member = await stack.slot_of(v1), await stack.member_of(v1)
    [v2_member] = [m for m in await members(stack, slot.id) if m.id != member.id]
    set_pinned = EpisodeVersionRepository.set_pinned

    async def upgrade_lands_first(self, slot_id, member_id, expected_version):
        monkeypatch.setattr(EpisodeVersionRepository, "set_pinned", set_pinned)
        async with stack.maker() as other:
            created = await EpisodeVersionRepository(other).create_swap(
                slot_id, v2_member.id, SwapTrigger.AUTO_UPGRADE, from_member_id=member.id
            )
            assert created is not None
            await other.commit()
        return await set_pinned(self, slot_id, member_id, expected_version)

    monkeypatch.setattr(EpisodeVersionRepository, "set_pinned", upgrade_lands_first)
    async with stack.maker() as s:
        answer = await version_center.switch(s, slot.id, member.id, slot.version)

    assert answer.status_code == 409
    assert (await stack.slot_of(v1)).pinned_member_id is None


async def test_no_automatic_swap_is_created_for_a_slot_pinned_elsewhere(stack, monkeypatch, action):
    v1, _season, _v1_file = await v1_placed_v2_downloaded(stack, monkeypatch, action)
    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", False)
    await stack.tick()
    slot, member = await stack.slot_of(v1), await stack.member_of(v1)
    [v2_member] = [m for m in await members(stack, slot.id) if m.id != member.id]
    await pin_through_switch(stack, slot.id, member.id)

    async with stack.maker() as s:
        repo = EpisodeVersionRepository(s)
        refused = await repo.create_swap(
            slot.id, v2_member.id, SwapTrigger.AUTO_UPGRADE, from_member_id=member.id, honor_pin=True
        )
        allowed = await repo.create_swap(slot.id, member.id, SwapTrigger.AUTO_UPGRADE, honor_pin=True)
        assert refused is None and allowed is not None
        await s.rollback()
    assert await stack.swaps() == []
