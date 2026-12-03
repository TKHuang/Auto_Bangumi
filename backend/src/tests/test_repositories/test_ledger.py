"""LedgerRepository on a schema made by ``create_all`` with SQLite foreign
keys on: conditional moves and claims, the placement written only by a
verified step, and the database's own guards (CHECK, partial unique indexes,
the frozen-set triggers, the official-name key)."""

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.domain.ledger_plan import (
    LedgerFile,
    SlotTarget,
    plan_reject,
    plan_replace,
)
from module.domain.ledger_states import (
    AttemptState,
    AuditState,
    CloudOrigin,
    FileKind,
    IllegalTransition,
    ManifestSource,
    OpState,
    OpTrigger,
    Placement,
    Seen,
    StepAction,
    StepState,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, LedgerOp, LedgerStep
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.repositories.ledger import LedgerRepository

ACCOUNT = "acct"


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
        assert (await s.execute(text("PRAGMA foreign_keys"))).scalar() == 1
        yield s
    await engine.dispose()


@pytest_asyncio.fixture
async def world(session):
    series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi/Show")
    session.add(series)
    await session.flush()
    rule, other_rule = Bangumi(series_id=series.id, group_name="A"), Bangumi(series_id=series.id, group_name="B")
    session.add_all([rule, other_rule])
    await session.flush()
    torrent = Torrent(bangumi_id=rule.id, name="[A] Show - 10", hash="a" * 40)
    slots = [EpisodeSlot(series_id=series.id, season=1, episode_key=f"E{n:02d}", official_name=f"Show S01E{n:02d}")
             for n in (10, 11)]
    session.add_all([torrent, *slots])
    await session.commit()
    return torrent, slots


@pytest.fixture
def repo(session):
    return LedgerRepository(session)


async def record(repo, file_id, *, kind=FileKind.VIDEO, placement=Placement.INBOX, attempt_id=None, slot_id=None,
                 rel_path=None, index=None):
    row = await repo.record_file(
        account_key=ACCOUNT, file_id=file_id, origin=CloudOrigin.ATTEMPT, kind=kind, placement=placement,
        attempt_id=attempt_id, source_rel_path=rel_path or file_id, manifest_index=index, slot_id=slot_id,
        parent_id="inbox", name=f"{file_id}.mkv",
    )
    assert row is not None
    return row


def as_ledger(row: CloudFile) -> LedgerFile:
    return LedgerFile(row.id, FileKind(row.kind), Placement(row.placement), row.seen_name or "", slot_id=row.slot_id,
                      attempt_id=row.attempt_id)


def target(slot) -> SlotTarget:
    return SlotTarget(slot.id, slot.official_name, "season", "versions")


@pytest.mark.integration
class TestManifestsAndAttempts:
    async def test_a_manifest_is_saved_once_and_read_back(self, repo):
        manifest = Manifest("b" * 40, "Root", (ManifestFile(0, "Root/a.mp4", 5, FileKind.VIDEO),
                                                ManifestFile(2, "Root/a", 7, FileKind.UNKNOWN)))
        assert await repo.save_manifest(manifest) is True
        assert await repo.save_manifest(manifest, ManifestSource.OWNER_CONFIRMED) is False
        assert await repo.manifest("b" * 40) == (ManifestSource.TORRENT_FILE, manifest)
        assert await repo.manifest("c" * 40) is None

    async def test_a_torrent_has_one_live_attempt_and_moves_only_along_the_table(self, repo, world):
        torrent, _ = world
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        assert await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT) is None
        assert (await repo.live_attempt(torrent.id)).id == attempt.id
        assert await repo.advance_attempt(attempt.id, AttemptState.SUBMITTING, AttemptState.DOWNLOADING,
                                          pikpak_task_id="task-1", inbox_folder_id="folder-1")
        assert not await repo.advance_attempt(attempt.id, AttemptState.SUBMITTING, AttemptState.DOWNLOADING)
        with pytest.raises(IllegalTransition):
            await repo.advance_attempt(attempt.id, AttemptState.DOWNLOADING, AttemptState.COMPLETE)
        assert (await repo.attempt_by_task(ACCOUNT, "task-1")).id == attempt.id
        assert await repo.advance_attempt(attempt.id, AttemptState.DOWNLOADING, AttemptState.ABANDONED)
        again = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        assert again is not None and again.id > attempt.id

    async def test_two_attempts_never_share_a_task_or_an_inbox_folder(self, repo, world, session):
        torrent, _ = world
        first = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        await repo.advance_attempt(first.id, AttemptState.SUBMITTING, AttemptState.FAILED,
                                   pikpak_task_id="task-1", inbox_folder_id="folder-1")
        second = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        for column in ("pikpak_task_id", "inbox_folder_id"):
            value = "task-1" if column == "pikpak_task_id" else "folder-1"
            with pytest.raises(IntegrityError):
                async with session.begin_nested():
                    await session.execute(text(f"UPDATE download_attempt SET {column} = :v WHERE id = :id"),
                                          {"v": value, "id": second.id})


@pytest.mark.integration
class TestCloudFiles:
    async def test_a_file_id_is_recorded_once_and_a_sighting_never_moves_its_placement(self, repo, world, session):
        torrent, _ = world
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        row = await record(repo, "f1", attempt_id=attempt.id, index=0)
        assert await repo.record_file(account_key=ACCOUNT, file_id="f1", origin=CloudOrigin.ATTEMPT,
                                      kind=FileKind.VIDEO) is None
        assert await repo.record_file(account_key=ACCOUNT, file_id="f2", origin=CloudOrigin.ATTEMPT,
                                      kind=FileKind.VIDEO, attempt_id=attempt.id, source_rel_path="f1") is None
        assert await repo.record_file(account_key=ACCOUNT, file_id="f3", origin=CloudOrigin.ATTEMPT,
                                      kind=FileKind.VIDEO, attempt_id=attempt.id, manifest_index=0,
                                      source_rel_path="other") is None
        await repo.record_seen(row.id, Seen.NOT_VISIBLE)
        fresh = (await session.execute(select(CloudFile).where(CloudFile.id == row.id)
                                       .execution_options(populate_existing=True))).scalar_one()
        assert (fresh.placement, fresh.seen, fresh.seen_parent_id) == (Placement.INBOX, Seen.NOT_VISIBLE, None)
        assert [f.file_id for f in await repo.files_of_attempt(attempt.id)] == ["f1"]
        assert (await repo.file_by_cloud_id(ACCOUNT, "f1")).id == row.id

    async def test_an_official_video_needs_a_slot(self, repo):
        assert await repo.record_file(account_key=ACCOUNT, file_id="x", origin=CloudOrigin.ATTEMPT,
                                      kind=FileKind.VIDEO, placement=Placement.OFFICIAL) is None
        assert await repo.record_file(account_key=ACCOUNT, file_id="sub", origin=CloudOrigin.ATTEMPT,
                                      kind=FileKind.SUBTITLE, placement=Placement.OFFICIAL) is not None

    async def test_a_slot_has_one_official_video_whatever_its_extension(self, repo, world):
        _, (slot, _) = world
        await record(repo, "a.mkv", placement=Placement.OFFICIAL, slot_id=slot.id)
        assert await repo.record_file(account_key=ACCOUNT, file_id="a.mp4", origin=CloudOrigin.ATTEMPT,
                                      kind=FileKind.VIDEO, placement=Placement.OFFICIAL, slot_id=slot.id) is None
        await record(repo, "b.mp4", placement=Placement.SHELF, slot_id=slot.id)

    async def test_a_ledger_file_belongs_to_one_member(self, world, session, repo):
        torrent, (slot, _) = world
        row = await record(repo, "f1", slot_id=slot.id)
        from datetime import datetime

        def member(path):
            return SlotMember(slot_id=slot.id, torrent_id=torrent.id, file_path=path, title_key="t", group_key="g",
                              shape="single", first_seen_at=datetime(2026, 12, 3), file_ref=row.id)
        session.add(member("a"))
        await session.flush()
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                session.add(member("b"))
                await session.flush()


@pytest.mark.integration
class TestOfficialTargets:
    async def test_two_rules_never_hold_one_official_name_in_one_folder(self, repo, world):
        _, (slot, other) = world
        assert await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10", slot.id)
        assert await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10", slot.id)
        assert not await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10", other.id)
        assert not await repo.reserve_official_target(ACCOUNT, "season", "Show S01E11", slot.id)
        assert await repo.reserve_official_target(ACCOUNT, "other-season", "Show S01E10", other.id)
        assert not await repo.reserve_official_target(ACCOUNT, "third-season", "Show S01E10", other.id)
        await repo.release_official_target(ACCOUNT, "other-season", "Show S01E10", other.id)
        assert await repo.settle_official_target(ACCOUNT, "season", "Show S01E10", slot.id)
        assert await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10 (alt)", slot.id)
        assert await repo.settle_official_target(ACCOUNT, "season", "Show S01E10 (alt)", slot.id)
        assert await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10", other.id)
        await repo.release_official_target(ACCOUNT, "season", "Show S01E10", other.id)
        assert await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10", slot.id)


async def replace_op(repo, world):
    torrent, (slot, _) = world
    attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
    incoming = await record(repo, "new", attempt_id=attempt.id, slot_id=slot.id)
    outgoing = await record(repo, "old", placement=Placement.OFFICIAL, slot_id=slot.id)
    plan = plan_replace(target(slot), as_ledger(incoming), as_ledger(outgoing), trigger=OpTrigger.OWNER,
                        multi_version=False)
    positions = {incoming.id: ("inbox", "new.mkv"), outgoing.id: ("season", "Show S01E10.mkv")}
    op = await repo.open_op(plan, account_key=ACCOUNT, positions=positions)
    assert op is not None
    return op, plan, incoming, outgoing, slot


@pytest.mark.integration
class TestOperations:
    async def test_an_op_is_written_whole_with_each_steps_origin_and_claims(self, repo, world, session):
        op, plan, incoming, outgoing, slot = await replace_op(repo, world)
        steps = await repo.steps(op.id)
        assert [(s.seq, s.file_ref, s.from_parent_id, s.from_name, s.to_parent_id, s.to_placement) for s in steps] == [
            (1, incoming.id, "inbox", "new.mkv", None, Placement.PREPARED),
            (2, outgoing.id, "season", "Show S01E10.mkv", None, Placement.RECOVERY),
            (3, incoming.id, None, "Show S01E10.mkv", "season", Placement.OFFICIAL),
            (4, outgoing.id, None, "old.mkv", "versions", Placement.SHELF),
        ]
        claimed = await session.scalar(select(EpisodeSlot.op_id).where(EpisodeSlot.id == slot.id))
        assert claimed == op.id
        assert set((await session.execute(select(CloudFile.op_id))).scalars()) == {op.id}
        assert await repo.open_op(plan, account_key=ACCOUNT, positions={}) is None
        assert await session.scalar(select(text("count(*)")).select_from(LedgerOp)) == 1

    async def test_the_set_is_frozen_once_running_and_a_compensation_names_only_its_files(self, repo, world, session):
        op, _, incoming, outgoing, slot = await replace_op(repo, world)
        stranger = await record(repo, "manual-subtitle", kind=FileKind.SUBTITLE)
        assert await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING)
        with pytest.raises(IntegrityError, match="frozen once an op leaves planned"):
            async with session.begin_nested():
                session.add(LedgerStep(op_id=op.id, seq=9, file_ref=stranger.id, action=StepAction.TRASH,
                                       to_placement=Placement.TRASH))
                await session.flush()
        steps = await repo.steps(op.id)
        with pytest.raises(IntegrityError, match="already-authorized"):
            async with session.begin_nested():
                session.add(LedgerStep(op_id=op.id, seq=9, file_ref=stranger.id, action=StepAction.MOVE,
                                       to_placement=Placement.OFFICIAL, compensates=steps[1].id))
                await session.flush()
        back = await repo.add_compensation(steps[1], to_placement=Placement.OFFICIAL)
        assert (back.seq, back.file_ref, back.to_parent_id, back.to_name, back.compensates) == (
            5, outgoing.id, "season", "Show S01E10.mkv", steps[1].id)

    async def test_only_a_verified_step_moves_a_placement_and_a_finished_op_frees_its_claims(
        self, repo, world, session
    ):
        op, _, incoming, outgoing, slot = await replace_op(repo, world)
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING)
        steps = await repo.steps(op.id)
        assert await repo.advance_step(steps[0].id, StepState.PENDING, StepState.SENT)
        assert not await repo.advance_step(steps[0].id, StepState.PENDING, StepState.SENT)
        assert await repo.verify_step(steps[0], StepState.SENT, parent_id="prepared", name="Show S01E10.mkv")
        placement = await session.scalar(select(CloudFile.placement).where(CloudFile.id == incoming.id))
        assert placement is Placement.PREPARED
        with pytest.raises(IllegalTransition):
            await repo.advance(op.id, OpState.RUNNING, OpState.PLANNED)
        assert await repo.advance(op.id, OpState.RUNNING, OpState.COMMITTED)
        assert await session.scalar(select(EpisodeSlot.op_id).where(EpisodeSlot.id == slot.id)) is None
        assert set((await session.execute(select(CloudFile.op_id))).scalars()) == {None}
        assert [o.id for o in await repo.unfinished_ops()] == []

    async def test_a_reject_of_trashed_files_is_never_planned(self, repo, world):
        torrent, _ = world
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        trashed = await record(repo, "gone", attempt_id=attempt.id, placement=Placement.TRASH)
        assert plan_reject([as_ledger(trashed)]).reason == "not_in_inbox"


@pytest.mark.integration
async def test_a_legacy_candidate_is_one_row_per_member_and_grants_nothing(repo, world, session):
    torrent, (slot, _) = world
    from datetime import datetime

    member = SlotMember(slot_id=slot.id, torrent_id=torrent.id, file_path="", title_key="t", group_key="g",
                        shape="single", first_seen_at=datetime(2026, 12, 3))
    session.add(member)
    await session.flush()
    await repo.save_candidate(member.id, AuditState.CANDIDATE, file_id="f9", name="Show S01E10.mkv", size=5)
    await repo.save_candidate(member.id, AuditState.AMBIGUOUS, evidence_note="two files")
    [candidate] = await repo.candidates([member.id])
    assert (candidate.audit_state, candidate.candidate_file_id, candidate.evidence_note) == (
        AuditState.AMBIGUOUS, None, "two files")
    await session.refresh(member)
    assert member.file_ref is None and member.binding.value == "unverified"
