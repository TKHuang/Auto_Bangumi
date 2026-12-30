"""The card exists to show PikPak errors at a glance, so a scan must be
there without anyone opening the page: ``cloud_status`` is scheduled with
the rename interval, runs as soon as it is added (the startup warmup), and
a shutdown cancels it without publishing half a scan."""

import asyncio
from datetime import datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from module.api.v1 import program
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.scheduler.engine import AsyncScheduler
from module.scheduler.jobs import cloud_status
from module.services import card_status


async def _until(condition, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture
async def database(db_session, monkeypatch):
    """The job's sessions open on the test database: one card, E01 renamed
    (done), E02 not downloaded yet."""
    db_session.add(Series(id=1, canonical_title="Show", normalized_title="show", season=1, root_path="/dl/Show"))
    db_session.add(Bangumi(id=1, series_id=1, filter=""))
    await db_session.flush()
    db_session.add_all([
        Torrent(id=1, bangumi_id=1, hash="a" * 40, name="01", url="u1", downloaded=True,
                renamed_at=datetime(2026, 12, 1), pikpak_cloud_path="/Bangumi/Show/Season 1"),
        Torrent(id=2, bangumi_id=1, hash="b" * 40, name="02", url="u2"),
    ])
    await db_session.commit()
    monkeypatch.setattr(cloud_status, "AsyncSessionLocal",
                        async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False))
    return db_session


class _Downloader:
    def __init__(self, scan=None):
        self.asked = []
        self._scan = scan

    async def get_hash_status_map(self, tracked):
        self.asked.append([t.hash for t in tracked])
        if self._scan:
            return await self._scan()
        return {t.key: "error" for t in tracked}


async def test_add_all_schedules_runs_the_scan_at_once_with_the_rename_interval(monkeypatch):
    runs = []

    async def job():
        runs.append("cloud_status")

    async def other():
        pass

    for name in ("rename_job", "rss_refresh_job", "enrichment_retry_job", "mikan_commands_job"):
        monkeypatch.setattr(program, name, other)
    monkeypatch.setattr(program, "cloud_status_job", job)
    scheduler = AsyncScheduler()
    await scheduler.start()
    program.set_scheduler(scheduler)
    try:
        await program._add_all_schedules()
        schedule = await scheduler.get_schedule("cloud_status")

        assert schedule is not None and schedule.seconds == settings.program.rename_time
        await _until(lambda: runs == ["cloud_status"])
        assert "cloud_status" in program._SCHEDULE_IDS
    finally:
        await scheduler.stop()


async def test_the_job_scans_only_the_done_episodes_and_publishes(database, monkeypatch):
    downloader = _Downloader()
    monkeypatch.setattr(cloud_status, "create_downloader", lambda _settings: downloader)

    await cloud_status.cloud_status_job()

    assert downloader.asked == [["a" * 40]]
    assert {h: seen.state for h, seen in card_status.CLOUD_STATUS.snapshot.items()} == {"a" * 40: "error"}


async def test_with_nothing_done_the_job_keeps_what_it_knew_without_the_downloader(
    database, monkeypatch
):
    """The only card disabled with its files: its known error stays for the
    moment it is enabled again."""
    monkeypatch.setattr(cloud_status, "create_downloader", lambda _settings: _Downloader())
    await cloud_status.cloud_status_job()
    known = card_status.CLOUD_STATUS.snapshot
    (await database.get(Bangumi, 1)).deleted = True
    await database.commit()

    def no_downloader(_settings):
        raise AssertionError("nothing is done: the downloader must not be asked")

    monkeypatch.setattr(cloud_status, "create_downloader", no_downloader)

    await cloud_status.cloud_status_job()

    assert card_status.CLOUD_STATUS.snapshot == known
    assert known["a" * 40].state == "error"


async def test_stopping_the_scheduler_mid_scan_ends_it_and_publishes_nothing(database, monkeypatch):
    reading = asyncio.Event()

    async def hang():
        reading.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(cloud_status, "create_downloader", lambda _settings: _Downloader(hang))
    scheduler = AsyncScheduler()
    await scheduler.start()
    await scheduler.add_schedule(cloud_status.cloud_status_job, id="cloud_status", seconds=600)
    await asyncio.wait_for(reading.wait(), 2)

    await asyncio.wait_for(scheduler.stop(), 2)

    assert card_status.CLOUD_STATUS.snapshot == {}
    assert await card_status.CLOUD_STATUS.refresh([], _empty), "the next scan runs after a cancel"


async def _empty():
    return {}
