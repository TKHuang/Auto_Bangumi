"""rc02 and rc03 at the drive: a step acts on the file it names by ID, and
only a read-back of that same ID verifies it.

rc02: an old folder name that some other folder (or file) also has never
changes which folder an ID-based call acts on, in FakeDrive or in the
requests PikPakDrive sends.
rc03: a write's own answer is never believed. With a write that did
nothing, a drive that renamed the file ``name(1).mkv``, or a foreign file
already holding the target name, ``verify_step`` with ``stat(source
file_id)`` refuses the step; the foreign file is never taken for it.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.domain.file_classify import AttemptFile, classify_attempt
from module.domain.ledger_plan import LedgerFile, SlotTarget, plan_place
from module.domain.ledger_states import (
    CloudOrigin,
    FileKind,
    OpState,
    Placement,
    Seen,
    StepState,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.episode_version import EpisodeSlot
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.repositories.ledger import LedgerRepository
from module.services.downloader.cloud_drive import DriveError
from module.services.downloader.pikpak.drive import PikPakDrive
from tests.fake_drive import FakeDrive
from tests.test_services.test_pikpak_drive import Session, Wire, file_json


class TestRc02FolderNamesNeverChooseTheFolder:
    async def test_fake_drive_moves_into_the_folder_whose_id_it_was_given(self):
        drive = FakeDrive(name_policy="reject")
        season = await drive.ensure_folder("/Bangumi-dev/Show (2026)/Season 1")
        old_twin = await drive.ensure_folder("/Bangumi-dev/Show (2026) old/Season 1")
        inbox_twin = await drive.ensure_folder("/Bangumi-dev-inbox/a/Season 1")
        new = drive.put_file(await drive.ensure_folder("/Bangumi-dev-inbox/a/7"), "Show - 11.mkv")
        decoy = drive.put_file(old_twin, "Show - 11.mkv")
        await drive.move(new, season)
        assert (await drive.stat(new)).position == (season, "Show - 11.mkv")
        assert (await drive.stat(decoy)).position == (old_twin, "Show - 11.mkv")
        assert drive.names_in(inbox_twin) == [] and drive.names_in(old_twin) == ["Show - 11.mkv"]
        assert [call for call in drive.write_calls if call[0] == "move"] == [("move", (new, season))]

    async def test_pikpak_drive_sends_only_ids_whatever_the_folders_are_called(self):
        wire = Wire()
        drive = PikPakDrive(Session(wire), "pikpak:x")
        for route in (("POST", "files:batchMove"), ("PATCH", "files/NEW"), ("POST", "files:batchTrash")):
            wire.on(*route, (200, {}))
        await drive.move("NEW", "SEASON_2026")
        await drive.rename("NEW", "Show S01E11.mkv")
        await drive.trash("OLD")
        for _, path, params, body in wire.requests:
            assert params is None
            assert set(body) <= {"ids", "to", "name"}
            assert "Season 1" not in str(body) and "Show (2026)" not in str(body)
        assert wire.requests[0][3] == {"ids": ["NEW"], "to": {"parent_id": "SEASON_2026"}}

    async def test_is_under_follows_ids_not_a_folder_that_shares_the_inbox_name(self):
        drive = FakeDrive()
        inbox = await drive.ensure_folder("/Bangumi-dev-inbox/a/7")
        twin = await drive.ensure_folder("/Bangumi-dev/a/7")
        file_id = drive.put_file(twin, "x.mkv")
        assert await drive.is_under(file_id, inbox) is False
        assert await drive.is_under(file_id, twin) is True


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


class Setup:
    """One attempt's video in the inbox and a PLACE op that puts it in the
    Season folder as ``Show S01E11.mkv``; ``foreign`` is a file nobody's
    ledger knows, put in the Season folder first under ``foreign_name``."""

    def __init__(self, drive: FakeDrive, repo: LedgerRepository):
        self.drive, self.repo = drive, repo

    async def build(self, session, *, foreign_name: str | None = None):
        drive, repo = self.drive, self.repo
        series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi-dev/Show")
        session.add(series)
        await session.flush()
        rule = Bangumi(series_id=series.id, group_name="A")
        session.add(rule)
        await session.flush()
        torrent = Torrent(bangumi_id=rule.id, name="[A] Show - 11", hash="a" * 40)
        slot = EpisodeSlot(series_id=series.id, season=1, episode_key="E11", official_name="Show S01E11")
        session.add_all([torrent, slot])
        await session.commit()
        self.inbox = await drive.ensure_folder("/Bangumi-dev-inbox/a/1")
        self.season = await drive.ensure_folder("/Bangumi-dev/Show/Season 1")
        self.versions = await drive.ensure_folder("/Bangumi-dev/Show/Season 1/.versions")
        self.foreign = drive.put_file(self.season, foreign_name) if foreign_name else None
        self.source = drive.put_file(self.inbox, "[A] Show - 11.mkv", size=580)
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash,
                                            account_key=drive.account_key)
        row = await repo.record_file(account_key=drive.account_key, file_id=self.source,
                                     origin=CloudOrigin.ATTEMPT, kind=FileKind.VIDEO, attempt_id=attempt.id,
                                     source_rel_path="[A] Show - 11.mkv", size=580, parent_id=self.inbox,
                                     name="[A] Show - 11.mkv")
        classification = classify_attempt([AttemptFile(row.id, "[A] Show - 11.mkv", 580, FileKind.VIDEO)],
                                          torrent.name, {11: slot.id}, season=1)
        plan = plan_place(attempt.id, classification,
                          [LedgerFile(row.id, FileKind.VIDEO, Placement.INBOX, "[A] Show - 11.mkv",
                                      attempt_id=attempt.id, size=580)],
                          {slot.id: SlotTarget(slot.id, "Show S01E11", self.season, self.versions)})
        op = await repo.open_op(plan, account_key=drive.account_key,
                                positions={row.id: (self.inbox, "[A] Show - 11.mkv")})
        self.prepared = await drive.create_child_folder(await drive.ensure_folder("/Bangumi-dev-inbox/ops"),
                                                        str(op.id))
        assert await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id=self.prepared)
        await session.commit()
        self.op_id, self.row_id = op.id, row.id
        return self

    async def run(self, step) -> bool:
        """Do one step the way the executor will: by the file's ID, then
        believe only ``stat`` of that ID."""
        target = step.to_parent_id or self.prepared
        try:
            await self.drive.move(self.source, target)
            await self.drive.rename(self.source, step.to_name)
        except DriveError:
            pass
        found = await self.drive.stat(self.source)
        parent, name = found.position
        return await self.repo.verify_step(step, StepState.PENDING, parent_id=parent, name=name, seen=found.seen)


async def placed(drive, session, *, foreign_name=None, failure=None, policy="reject"):
    drive.name_policy = policy
    setup = await Setup(drive, LedgerRepository(session)).build(session, foreign_name=foreign_name)
    prepare, into_season = await setup.repo.steps(setup.op_id)
    assert await setup.run(prepare)
    if failure:
        for _ in range(2):
            drive.fail_next_write(failure)
    verified = await setup.run(into_season)
    await session.commit()
    session.expire_all()
    return setup, verified


class TestRc03OnlyTheSourcesReadBackVerifies:
    async def test_a_clean_place_is_verified_by_the_source_id(self, session):
        setup, verified = await placed(FakeDrive(), session)
        assert verified
        assert (await setup.drive.stat(setup.source)).position == (setup.season, "Show S01E11.mkv")
        assert (await setup.repo.files([setup.row_id]))[0].placement is Placement.OFFICIAL

    async def test_a_write_that_answered_but_did_nothing_is_not_verified(self, session):
        setup, verified = await placed(FakeDrive(), session, failure="noop")
        assert not verified
        assert (await setup.drive.stat(setup.source)).position == (setup.prepared, "Show S01E11.mkv")
        assert (await setup.repo.files([setup.row_id]))[0].placement is Placement.PREPARED

    async def test_a_write_that_timed_out_but_happened_is_verified_by_the_read_back(self, session):
        setup, verified = await placed(FakeDrive(), session, failure="phantom")
        assert verified

    async def test_a_drive_that_added_a_suffix_is_not_verified(self, session):
        setup, verified = await placed(FakeDrive(), session, foreign_name="Show S01E11.mkv", policy="auto_suffix")
        assert not verified
        assert (await setup.drive.stat(setup.source)).position == (setup.season, "Show S01E11(1).mkv")
        assert (await setup.repo.files([setup.row_id]))[0].placement is Placement.PREPARED

    async def test_a_foreign_file_under_the_target_name_is_never_taken_for_the_step(self, session):
        setup, verified = await placed(FakeDrive(), session, foreign_name="Show S01E11.mkv", policy="reject")
        assert not verified
        foreign = await setup.drive.stat(setup.foreign)
        assert foreign.position == (setup.season, "Show S01E11.mkv")
        assert (await setup.drive.stat(setup.source)).position == (setup.prepared, "Show S01E11.mkv")
        assert (await setup.repo.file_by_cloud_id(setup.drive.account_key, setup.foreign)) is None
        assert (await setup.repo.files([setup.row_id]))[0].placement is Placement.PREPARED

    async def test_a_drive_that_allows_two_files_of_one_name_verifies_only_the_source(self, session):
        setup, verified = await placed(FakeDrive(), session, foreign_name="Show S01E11.mkv",
                                       policy="allow_duplicate")
        assert verified
        assert [n for n in setup.drive.names_in(setup.season) if n != ".versions"] == ["Show S01E11.mkv"] * 2
        assert (await setup.repo.file_by_cloud_id(setup.drive.account_key, setup.foreign)) is None
        rows = await setup.repo.files([setup.row_id])
        assert [(r.file_id, r.placement) for r in rows] == [(setup.source, Placement.OFFICIAL)]

    async def test_pikpaks_own_policies_the_default_move_suffix_is_not_verified(self, session):
        """FakeDrive's defaults are PikPak's (probe 2026-12-03): a move onto
        a taken name gets ``(1)``, a rename onto one is refused. Neither is
        taken for the step, and the foreign file stays out of the ledger."""
        drive = FakeDrive()
        setup = await Setup(drive, LedgerRepository(session)).build(session, foreign_name="Show S01E11.mkv")
        prepare, into_season = await setup.repo.steps(setup.op_id)
        assert await setup.run(prepare)
        assert not await setup.run(into_season)
        await session.commit()
        assert (await drive.stat(setup.source)).position == (setup.season, "Show S01E11(1).mkv")
        assert (await drive.stat(setup.foreign)).position == (setup.season, "Show S01E11.mkv")
        assert (await setup.repo.file_by_cloud_id(drive.account_key, setup.foreign)) is None
        session.expire_all()
        assert (await setup.repo.files([setup.row_id]))[0].placement is Placement.PREPARED

    async def test_a_source_that_is_not_visible_is_not_verified(self, session):
        drive = FakeDrive()
        setup = await Setup(drive, LedgerRepository(session)).build(session)
        prepare, _ = await setup.repo.steps(setup.op_id)
        drive.blind(setup.source, 5)
        assert not await setup.run(prepare)
        assert (await setup.drive.stat(setup.source)).seen is Seen.NOT_VISIBLE
