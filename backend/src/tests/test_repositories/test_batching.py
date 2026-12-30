"""``IN (...)`` reads over many ids run in chunks (Wave 3B review P1 #7):
32767 ids in one ``IN`` raise "too many SQL variables" on this SQLite build.
Results and their order must not depend on the chunk size."""

from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event

from module.domain.episode_versions import EpisodeKey, HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import SwapTrigger
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.repositories import batching
from module.repositories.bangumi import BangumiRepository
from module.repositories.batching import in_chunks
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.torrent import TorrentRepository
from module.services import version_center
from tests.test_repositories.test_episode_version import facts

T0 = datetime(2026, 11, 8, 18, 23)
HUGE = range(1, 40_001)


def test_in_chunks_keeps_order_and_drops_duplicates():
    assert in_chunks([5, 3, 5, 1, 3, 9, 2], 2) == [[5, 3], [1, 9], [2]]
    assert in_chunks([], 2) == []
    assert in_chunks(range(1001)) == [list(range(500)), list(range(500, 1000)), [1000]]


@pytest_asyncio.fixture
async def world(db_session):
    """Two series, three bangumi, eight torrents, four slots of two members
    each, added in an order that differs from the id order."""
    series = [
        Series(canonical_title=t, normalized_title=t, season=1, root_path=f"B/{t}") for t in ("A", "B")
    ]
    db_session.add_all(series)
    await db_session.flush()
    bangumi = [Bangumi(series_id=series[i % 2].id, group_name=f"g{i}") for i in range(3)]
    db_session.add_all(bangumi)
    await db_session.flush()
    torrents = [
        Torrent(bangumi_id=bangumi[i % 3].id, name=f"t{i}", hash=f"h{i}",
                state=TorrentState.EXCLUDED if i == 7 else TorrentState.PENDING)
        for i in range(8)
    ]
    db_session.add_all(torrents)
    await db_session.commit()
    repo = EpisodeVersionRepository(db_session)
    slots = []
    for n, s in enumerate((0, 1, 0, 1)):
        slot, _ = await repo.get_or_create_slot(EpisodeKey(series[s].id, 1, f"E0{n + 1}"), f"S E0{n + 1}")
        slots.append(slot)
    for i, torrent in enumerate(reversed(torrents)):
        await repo.add_member(
            slots[i % 4].id, torrent.id, "", facts(first_seen_at=T0 - timedelta(minutes=i))
        )
    await repo.create_swap(slots[2].id, 1, SwapTrigger.AUTO_UPGRADE)
    for torrent in torrents[:5]:
        torrent.rename_status = RenameStatus.CONFLICT
    [held] = await repo.members_of_torrent(torrents[3].id)
    await repo.hold_member(held.id, HoldReason.OTHER_GROUP, "", held.version)
    await db_session.commit()
    return series, bangumi, torrents, slots


async def reads(session, world):
    series, bangumi, torrents, slots = world
    repo = EpisodeVersionRepository(session)
    slot_ids = [s.id for s in reversed(slots)]
    members = await repo.members_of_slots(slot_ids)
    member_list = [m for ms in members.values() for m in ms]
    keys = [EpisodeKey(s.series_id, s.season, s.episode_key) for s in slots]
    return {
        "get_slots": sorted(await repo.get_slots(slot_ids)),
        "slots_by_keys": {k: v.id for k, v in (await repo.slots_by_keys(keys)).items()},
        "members_of_slots": {k: [m.id for m in v] for k, v in members.items()},
        "inflight": await repo.inflight_slot_ids(slot_ids),
        "visible": {
            k: v.episodes
            for k, v in (await TorrentRepository(session).card_episodes(
                [b.id for b in reversed(bangumi)]
            )).items()
        },
        "bangumi": sorted(await BangumiRepository(session).get_by_ids([b.id for b in bangumi])),
        "torrents": sorted(await version_center._Slots(session).torrents(member_list)),
        "not_renamed": sorted(t.id for t in await version_center.not_renamed(session)),
    }


async def test_chunked_reads_match_single_reads(db_session, world, monkeypatch):
    whole = await reads(db_session, world)
    monkeypatch.setattr(batching, "IN_CHUNK", 2)
    chunked = await reads(db_session, world)
    assert chunked == whole
    assert list(whole["members_of_slots"]) == [s.id for s in reversed(world[3])]
    assert all(len(v) == 2 for v in whole["members_of_slots"].values())
    assert whole["inflight"] == {world[3][2].id}
    assert whole["not_renamed"] == sorted(world[2][i].id for i in (0, 1, 2, 4))
    assert [len(v) for v in whole["visible"].values()] == [2, 2, 3]


async def test_one_query_per_chunk(db_session, world, monkeypatch):
    statements = []
    engine = db_session.bind.sync_engine
    listener = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        repo = EpisodeVersionRepository(db_session)
        await repo.members_of_slots([s.id for s in world[3]])
        assert len(statements) == 1
        monkeypatch.setattr(batching, "IN_CHUNK", 3)
        statements.clear()
        await repo.members_of_slots([s.id for s in world[3]])
        assert len(statements) == 2
    finally:
        event.remove(engine, "before_cursor_execute", listener)


async def test_more_ids_than_sqlite_binds_in_one_statement(db_session, world):
    repo = EpisodeVersionRepository(db_session)
    slot_ids = [s.id for s in world[3]]
    members = await repo.members_of_slots(list(HUGE))
    assert len(members) == len(HUGE)
    assert sum(len(v) for v in members.values()) == 8
    assert set(await repo.get_slots(HUGE)) == set(slot_ids)
    assert await repo.inflight_slot_ids(HUGE) == {world[3][2].id}
    assert len(await TorrentRepository(db_session).card_episodes(HUGE)) == len(HUGE)
    assert len(await BangumiRepository(db_session).get_by_ids(HUGE)) == 3
    await repo.delete_members(HUGE)
    assert all(v == [] for v in (await repo.members_of_slots(slot_ids)).values())


@pytest.mark.parametrize("count", [32_767])
async def test_the_old_single_in_fails_on_this_build(db_session, count):
    """Pins why the chunks exist: one IN over this many ids is refused here."""
    from sqlalchemy import select
    from sqlalchemy.exc import OperationalError

    from module.domain.models.episode_version import SlotMember

    with pytest.raises(OperationalError, match="too many SQL variables"):
        await db_session.execute(select(SlotMember).where(SlotMember.slot_id.in_(list(range(count)))))
