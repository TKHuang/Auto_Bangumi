"""Offline rehearsal of U4 on the real schema: a SQLite database Alembic
upgraded to the head revision, FakeDrive playing PikPak, and the default
manifest fetcher reading ``.torrent`` files from ``AB_MANIFEST_FIXTURE_DIR``
(no network, no PikPak, no Mikan). Each scenario runs the refresh's submit,
PikPak finishing the task, then rename-job ticks (``ledger_tick``), and
checks the database and the drive's tree."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.concurrency.mutation import checked_entry
from module.conf import settings
from module.domain.ledger_states import AttemptState, MemberBinding, OpState, Placement
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent
from module.scheduler.jobs import rss_refresh
from module.services import ledger_runtime
from module.services.ledger_runtime import ledger_tick
from module.services.torrent_manifest import FIXTURE_DIR_ENV
from tests.fake_drive import FakeDrive
from tests.inbox_helpers import LIBRARY, torrent_bytes

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent
SEASON = f"{LIBRARY}/Show/Season 1"
CONFIG = SimpleNamespace(downloader=SimpleNamespace(type="pikpak", path=LIBRARY, inbox_path=None),
                         notification=SimpleNamespace(enable=False))


def upgrade(db: Path) -> None:
    env = {**os.environ, "AB_ALEMBIC_DB_URL": f"sqlite+aiosqlite:///{db}"}
    done = subprocess.run([sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "upgrade",
                           "head"], cwd=db.parent, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-2000:]
    head = subprocess.run([sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "current"],
                          cwd=db.parent, env=env, capture_output=True, text=True)
    assert "(head)" in head.stdout


class Rehearsal:
    def __init__(self, session: AsyncSession, fixtures: Path):
        self.session = session
        self.fixtures = fixtures
        self.drive = FakeDrive()
        self.series: int | None = None

    async def torrent(self, name: str, files: dict[str, int] | None = None, *, length: int = 0) -> Torrent:
        data, info_hash = torrent_bytes(name, files, length=length)
        (self.fixtures / f"{info_hash}.torrent").write_bytes(data)
        if self.series is None:
            series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi-dev/Show")
            self.session.add(series)
            await self.session.flush()
            self.series = series.id
        rule = Bangumi(series_id=self.series, group_name=f"Sub{name[:12]}")
        self.session.add(rule)
        await self.session.flush()
        row = Torrent(bangumi_id=rule.id, name=name, hash=info_hash,
                      url=f"https://mikan.invalid/Download/{info_hash}.torrent")
        self.session.add(row)
        await self.session.commit()
        return row

    async def refresh(self) -> None:
        with checked_entry("rehearsal:refresh"):
            await rss_refresh._trigger_downloads(self.session, MagicMock())

    async def tick(self) -> None:
        with checked_entry("rehearsal:rename"):
            await ledger_tick(self.session, CONFIG, self.drive)

    async def attempt_of(self, torrent: Torrent) -> DownloadAttempt:
        row = (await self.session.execute(select(DownloadAttempt).where(
            DownloadAttempt.torrent_id == torrent.id).execution_options(populate_existing=True))).scalar_one()
        await self.session.commit()
        return row

    async def rows(self, model, *where) -> list:
        rows = list((await self.session.execute(select(model).where(*where).order_by(model.id)
                                                .execution_options(populate_existing=True))).scalars())
        await self.session.commit()
        return rows

    def names(self, path: str) -> list[str]:
        node = ""
        for part in path.strip("/").split("/"):
            node = self.drive._child_named(node, part, folder=True)
            if node is None:
                return []
        return self.drive.names_in(node)

    def every_name(self) -> list[str]:
        return [n.name for n in self.drive.nodes.values() if not n.gone and not n.trashed]


@pytest.fixture
async def rh(tmp_path, monkeypatch):
    db = tmp_path / "rehearsal.db"
    upgrade(db)
    fixtures = tmp_path / "torrents"
    fixtures.mkdir()
    monkeypatch.setenv(FIXTURE_DIR_ENV, str(fixtures))
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", None)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        rehearsal = Rehearsal(session, fixtures)
        monkeypatch.setattr(ledger_runtime, "ledger_drive", lambda config: rehearsal.drive)
        monkeypatch.setattr(rss_refresh, "inbox_service",
                            lambda session, config: ledger_runtime.inbox_service(session, CONFIG, rehearsal.drive))
        yield rehearsal
    await engine.dispose()


async def run(rh: Rehearsal, torrent: Torrent, files: dict, root_name: str | None = None) -> DownloadAttempt:
    await rh.refresh()
    attempt = await rh.attempt_of(torrent)
    assert attempt.state is AttemptState.DOWNLOADING
    rh.drive.finish_task(attempt.pikpak_task_id, files, root_name=root_name)
    for _ in range(3):
        await rh.tick()
    return await rh.attempt_of(torrent)


async def test_a_single_episode(rh):
    name = "[Sub] Show - 05 [1080p].mkv"
    torrent = await rh.torrent(name, length=700)
    attempt = await run(rh, torrent, {name: (700, "video/x-matroska")})
    assert attempt.state is AttemptState.COMPLETE
    assert rh.names(SEASON) == ["Show S01E05.mkv"]
    (row,) = await rh.rows(CloudFile, CloudFile.attempt_id == attempt.id)
    (slot,) = await rh.rows(EpisodeSlot)
    (member,) = await rh.rows(SlotMember)
    assert (row.placement, row.slot_id, member.file_ref, member.binding) == (
        Placement.OFFICIAL, slot.id, row.id, MemberBinding.VERIFIED)
    assert slot.active_member_id == member.id
    assert [op.state for op in await rh.rows(LedgerOp)] == [OpState.COMMITTED]
    assert (await rh.rows(Torrent))[0].rename_status is RenameStatus.DONE
    assert not any("(1)" in n for n in rh.every_name())


async def test_plan_b_two_editions_and_a_subtitle(rh):
    files = {"[Sub] Show - 06 [TV].mkv": 800, "[Sub] Show - 06 [Uncensored].mkv": 900,
             "[Sub] Show - 06 [Uncensored].tc.ass": 5}
    torrent = await rh.torrent("[Sub] Show - 06", files)
    attempt = await run(rh, torrent, files, root_name="[Sub] Show - 06")
    assert attempt.state is AttemptState.COMPLETE
    assert sorted(rh.names(SEASON)) == [".versions", "Show S01E06.mkv", "Show S01E06.tc.ass"]
    assert rh.names(f"{SEASON}/.versions") == ["Show S01E06 - TV.mkv"]
    rows = {r.source_rel_path.rsplit("/", 1)[-1]: r for r in await rh.rows(CloudFile)}
    assert rows["[Sub] Show - 06 [Uncensored].mkv"].placement is Placement.OFFICIAL
    assert rows["[Sub] Show - 06 [TV].mkv"].placement is Placement.SHELF
    assert len(await rh.rows(SlotMember)) == 2
    assert [op.state for op in await rh.rows(LedgerOp)] == [OpState.COMMITTED]
    assert not any("(1)" in n for n in rh.every_name())


async def test_reiwa_ep11_ep12_with_no_extension(rh):
    eleven = await rh.torrent("[Sub] Show - 11 [1080p].mkv", length=734)
    twelve = await rh.torrent("[Sub] Show - 12 [1080p].mp4", length=600)
    first = await run(rh, eleven, {"[Sub] Show - 11 [1080p]": (734, "video/x-matroska")})
    second = await run(rh, twelve, {"[Sub] Show - 12 [1080p]": (600, "video/mp4")})
    assert first.state is second.state is AttemptState.COMPLETE
    assert sorted(rh.names(SEASON)) == ["Show S01E11.mkv", "Show S01E12.mp4"]
    mimes = {r.mime_type for r in await rh.rows(CloudFile)}
    assert mimes == {"video/x-matroska", "video/mp4"}
    assert all(r.placement is Placement.OFFICIAL for r in await rh.rows(CloudFile))
    assert [op.state for op in await rh.rows(LedgerOp)] == [OpState.COMMITTED, OpState.COMMITTED]
