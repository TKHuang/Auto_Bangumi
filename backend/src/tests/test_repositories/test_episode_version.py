"""EpisodeVersionRepository: slots, members, conditional updates and swaps."""

from datetime import datetime

import pytest
import pytest_asyncio

from module.domain.episode_versions import EpisodeKey, HoldReason, ReleaseFacts
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import SwapStep, SwapTrigger
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.repositories.episode_version import EpisodeVersionRepository

T0 = datetime(2026, 11, 8, 18, 23)


def facts(**overrides) -> ReleaseFacts:
    values = dict(
        member_id=0,
        group_key="mikan:1258|今晚月色真美",
        title_key="[女友的朋友][06]",
        episode_token="06",
        shape="single",
        release_version=1,
        version_marked=False,
        first_seen_at=T0,
        file_size=None,
    )
    values.update(overrides)
    return ReleaseFacts(**values)


@pytest_asyncio.fixture
async def world(db_session):
    series = Series(canonical_title="女友的朋友", normalized_title="女友的朋友", season=1, root_path="Bangumi/女友的朋友")
    db_session.add(series)
    await db_session.flush()
    bangumi = Bangumi(series_id=series.id, group_name="今晚月色真美")
    other = Bangumi(series_id=series.id, group_name="Other")
    db_session.add_all([bangumi, other])
    await db_session.flush()
    torrents = [Torrent(bangumi_id=bangumi.id, name=f"t{i}", hash=f"h{i}") for i in range(3)]
    torrents.append(Torrent(bangumi_id=other.id, name="o", hash="ho"))
    db_session.add_all(torrents)
    await db_session.commit()
    return series, bangumi, other, torrents


@pytest_asyncio.fixture
async def repo(db_session):
    return EpisodeVersionRepository(db_session)


async def _slot_with_members(repo, series, torrents, count=2):
    slot, _ = await repo.get_or_create_slot(EpisodeKey(series.id, 1, "E06"), "女友的朋友 S01E06")
    members = []
    for torrent in torrents[:count]:
        member, _ = await repo.add_member(slot.id, torrent.id, "", facts())
        members.append(member)
    return slot, members


@pytest.mark.integration
class TestSlotsAndMembers:
    async def test_get_or_create_slot_is_idempotent(self, repo, world):
        series, *_ = world
        key = EpisodeKey(series.id, 1, "E06")
        first, created = await repo.get_or_create_slot(key, "女友的朋友 S01E06")
        again, created_again = await repo.get_or_create_slot(key, "ignored")
        assert (created, created_again) == (True, False)
        assert again.id == first.id and again.official_name == "女友的朋友 S01E06"
        assert await repo.get_slot_by_key(key) is again
        assert [s.id for s in await repo.list_slots(series.id)] == [first.id]

    async def test_add_member_is_idempotent(self, repo, world):
        series, _, _, torrents = world
        slot, (member, _) = await _slot_with_members(repo, series, torrents)
        again, created = await repo.add_member(slot.id, torrents[0].id, "", facts(release_version=9))
        assert not created and again.id == member.id and again.release_version == 1
        assert [m.torrent_id for m in await repo.members_of_torrent(torrents[0].id)] == [torrents[0].id]

    async def test_place_sets_lineage_once(self, repo, db_session, world):
        series, _, _, torrents = world
        slot, (first, second) = await _slot_with_members(repo, series, torrents)
        assert await repo.place(slot.id, first.id, slot.version)
        slot = await repo.get_slot(slot.id, fresh=True)
        assert (slot.active_member_id, slot.lineage_member_id, slot.version) == (first.id, first.id, 2)
        assert await repo.place(slot.id, second.id, slot.version, official_name="renamed")
        slot = await repo.get_slot(slot.id, fresh=True)
        assert (slot.active_member_id, slot.lineage_member_id, slot.official_name) == (second.id, first.id, "renamed")

    async def test_stale_slot_version_writes_nothing(self, repo, world):
        series, _, _, torrents = world
        slot, (first, second) = await _slot_with_members(repo, series, torrents)
        read_version = slot.version
        assert await repo.set_pinned(slot.id, second.id, read_version)
        assert not await repo.place(slot.id, first.id, read_version)
        assert not await repo.set_pinned(slot.id, None, read_version)
        slot = await repo.get_slot(slot.id, fresh=True)
        assert (slot.pinned_member_id, slot.active_member_id) == (second.id, None)

    async def test_hold_and_clear(self, repo, world):
        series, bangumi, other, torrents = world
        slot, (first, _) = await _slot_with_members(repo, series, torrents)
        stray, _ = await repo.add_member(slot.id, torrents[3].id, "", facts(group_key="mikan:|Other"))
        assert await repo.hold_member(stray.id, HoldReason.OTHER_GROUP, "字幕組不同", stray.version)
        assert not await repo.hold_member(stray.id, HoldReason.TITLE_MISMATCH, "x", stray.version)
        assert [(s.id, m.id) for s, m in await repo.held_members()] == [(slot.id, stray.id)]
        assert await repo.held_members(bangumi_id=bangumi.id) == []
        assert [m.id for _, m in await repo.held_members(bangumi_id=other.id)] == [stray.id]
        assert not await repo.series_has_multi_candidates(series.id)
        stray = await repo.get_member(stray.id, fresh=True)
        assert await repo.clear_hold(stray.id, stray.version)
        assert await repo.held_members() == []

    async def test_multi_candidates_pause_the_series(self, repo, world):
        series, _, _, torrents = world
        slot, (first, _) = await _slot_with_members(repo, series, torrents)
        await repo.hold_member(first.id, HoldReason.MULTI_CANDIDATES, "2 個", first.version)
        assert await repo.series_has_multi_candidates(series.id)
        assert (await repo.slot_view(slot)).auto_paused

    async def test_slot_view(self, repo, world):
        series, _, _, torrents = world
        slot, (first, second) = await _slot_with_members(repo, series, torrents)
        await repo.place(slot.id, first.id, slot.version)
        slot = await repo.get_slot(slot.id, fresh=True)
        await repo.create_swap(slot.id, second.id, SwapTrigger.AUTO_UPGRADE, from_member_id=first.id)
        view = await repo.slot_view(slot)
        assert view.active.member_id == view.lineage.member_id == first.id
        assert view.swap_in_flight and view.pinned_member_id is None and not view.auto_paused


@pytest.mark.integration
class TestSwaps:
    async def test_one_swap_in_flight_per_slot(self, repo, db_session, world):
        series, _, _, torrents = world
        slot, (first, second) = await _slot_with_members(repo, series, torrents)
        swap = await repo.create_swap(slot.id, second.id, SwapTrigger.MANUAL_SWITCH, from_member_id=first.id)
        assert swap is not None and swap.step is SwapStep.REQUESTED
        assert await repo.create_swap(slot.id, first.id, SwapTrigger.MANUAL_SWITCH) is None
        assert (await repo.inflight_swap(slot.id)).id == swap.id
        await db_session.commit()

        assert not await repo.advance_swap(swap.id, SwapStep.STAGED, SwapStep.OLD_RETIRED)
        assert await repo.advance_swap(swap.id, SwapStep.REQUESTED, SwapStep.FETCHING, staging_task_id="task-1")
        assert await repo.advance_swap(swap.id, SwapStep.FETCHING, SwapStep.FAILED, error_code="timeout")
        await db_session.refresh(swap)
        assert (swap.step, swap.staging_task_id, swap.error_code) == (SwapStep.FAILED, "task-1", "timeout")
        assert swap.finished_at is not None
        assert await repo.inflight_swap(slot.id) is None

        retry = await repo.create_swap(slot.id, second.id, SwapTrigger.MANUAL_SWITCH, from_member_id=first.id)
        assert retry is not None
        assert [s.id for s in await repo.inflight_swaps()] == [retry.id]
        assert [s.id for s in await repo.swaps_of_slot(slot.id)] == [retry.id, swap.id]

    async def test_recent_swaps_by_trigger(self, repo, db_session, world):
        series, _, _, torrents = world
        slot, (first, second) = await _slot_with_members(repo, series, torrents)
        auto = await repo.create_swap(slot.id, second.id, SwapTrigger.AUTO_UPGRADE)
        await repo.advance_swap(auto.id, SwapStep.REQUESTED, SwapStep.DONE)
        manual = await repo.create_swap(slot.id, first.id, SwapTrigger.MANUAL_SWITCH)
        assert [s.id for s in await repo.recent_swaps()] == [manual.id, auto.id]
        assert [s.id for s in await repo.recent_swaps(triggers=[SwapTrigger.AUTO_UPGRADE])] == [auto.id]
