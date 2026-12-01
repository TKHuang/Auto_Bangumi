"""The version center reads and the startup backfill run a fixed number of
SQL statements however many episodes a season has."""
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select

from module.domain.episode_versions import VersionPolicy
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent
from module.services import version_center
from module.services.episode_backfill import backfill_episode_slots

pytestmark = pytest.mark.asyncio

POLICY = VersionPolicy(True, True, "trash")
T0 = datetime(2026, 7, 1, 12, 0)
NAME = "[ANi] GRAND BLUE 碧蓝之海 3 - {ep}{v} [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
OTHER = "[Other] GRAND BLUE 碧蓝之海 3 - {ep} [1080P][WEB-DL]"


@contextmanager
def count_sql(session):
    statements: list[str] = []
    engine = session.bind.sync_engine

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def _season(session, episodes: int) -> int:
    """One bangumi: each episode has v1 renamed; every third a v2 beside it
    (held for approval) and every fourth another group's release (held)."""
    series = Series(canonical_title="碧蓝之海", normalized_title="碧蓝之海", season=1, root_path="Bangumi/GB")
    session.add(series)
    await session.flush()
    bangumi = Bangumi(series_id=series.id, group_name="ANi")
    session.add(bangumi)
    await session.flush()
    for n in range(1, episodes + 1):
        ep = f"{n:02d}"
        names = [(NAME.format(ep=ep, v=""), 0)]
        if n % 3 == 0:
            names.append((NAME.format(ep=ep, v="v2"), 60))
        if n % 4 == 0:
            names.append((OTHER.format(ep=ep), 30))
        for name, minutes in names:
            created = T0 + timedelta(days=n, minutes=minutes)
            session.add(Torrent(
                bangumi_id=bangumi.id, name=name, hash=f"{n:04d}{minutes:04d}".ljust(40, "a"),
                url="magnet:?", downloaded=True, rename_status=RenameStatus.DONE,
                renamed_at=created + timedelta(minutes=5), created_at=created,
                pikpak_cloud_path="Bangumi/GB/Season 1",
            ))
    await session.flush()
    return bangumi.id


async def _filled(session, episodes: int) -> tuple[int, int]:
    bangumi_id = await _season(session, episodes)
    with count_sql(session) as statements:
        report = await backfill_episode_slots(session, POLICY, rename_method="advance")
    assert report.slots_created == episodes
    for slot_id, member_id in (
        await session.execute(select(EpisodeSlot.id, EpisodeSlot.active_member_id))
    ).all():
        session.add(VersionSwap(
            slot_id=slot_id, to_member_id=member_id, trigger=SwapTrigger.MANUAL_SWITCH,
            step=SwapStep.DONE,
        ))
    await session.commit()
    return bangumi_id, len(statements)


@pytest.mark.parametrize("episodes", [4, 24])
async def test_backfill_statements_do_not_grow_with_episodes(db_session, episodes):
    _, statements = await _filled(db_session, episodes)
    holds = (await db_session.execute(
        select(SlotMember.id).where(SlotMember.hold_reason.is_not(None))
    )).all()
    assert len(holds) >= episodes // 3
    # Reads, inserts and the placing are a fixed handful; each hold is one UPDATE.
    assert statements <= 12 + len(holds)


async def test_version_reads_run_fixed_statements(db_session):
    bangumi_id, _ = await _filled(db_session, 24)

    with count_sql(db_session) as statements:
        episodes = await version_center.list_episodes(db_session, bangumi_id)
    assert len(episodes) == 24 and len(statements) <= 6

    with count_sql(db_session) as statements:
        swaps = (await version_center.list_swaps(db_session, 100, None, None)).data["swaps"]
    assert len(swaps) == 24 and len(statements) <= 6
    assert {s["bangumi_id"] for s in swaps} == {bangumi_id}
    assert all(s["bangumi_title"] == "碧蓝之海" and s["episode_key"] for s in swaps)

    with count_sql(db_session) as statements:
        conflicts = (await version_center.list_conflicts(db_session, None)).data["conflicts"]
    assert len(conflicts) >= 8 and len(statements) <= 6
    assert all(c["bangumi_title"] == "碧蓝之海" and c["active"] for c in conflicts)

    with count_sql(db_session) as statements:
        await version_center.list_conflicts(db_session, bangumi_id)
        await version_center.list_swaps(db_session, 100, None, bangumi_id)
    assert len(statements) <= 14
