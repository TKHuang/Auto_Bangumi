"""LedgerRepository on a schema made by ``create_all`` with SQLite foreign
keys on: conditional moves and claims, the placement written only by a
verified step, and the database's own guards (CHECK, partial unique indexes,
the frozen-set triggers, the official-name key)."""

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.domain.editions import EditionKind
from module.domain.ledger_plan import (
    LedgerFile,
    SlotTarget,
    plan_reject,
    plan_replace,
)
from module.domain.ledger_states import (
    AttemptProblem,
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
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp, LedgerStep
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.repositories.ledger import LedgerRepository, LedgerWriteLost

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

    async def test_an_attempts_folder_and_root_are_set_once_and_never_another_attempts(self, repo, world):
        torrent, _ = world
        first = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        assert await repo.set_attempt_folder(first.id, "folder-1")
        assert await repo.set_attempt_folder(first.id, "folder-1")
        assert not await repo.set_attempt_folder(first.id, "folder-2")
        assert await repo.set_attempt_root(first.id, "root-1")
        assert not await repo.set_attempt_root(first.id, "root-2")
        await repo.advance_attempt(first.id, AttemptState.SUBMITTING, AttemptState.FAILED, pikpak_task_id="task-1")
        assert not await repo.set_attempt_folder(first.id, "folder-1")
        second = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        assert not await repo.set_attempt_folder(second.id, "folder-1")
        assert await repo.set_attempt_folder(second.id, "folder-3")
        assert [a.id for a in await repo.attempts_in([AttemptState.SUBMITTING])] == [second.id]

    async def test_only_finished_attempts_of_the_hash_and_account_give_tasks_to_forget(self, repo, world, session):
        torrent, _ = world
        states = [AttemptState.FAILED, AttemptState.ABANDONED, AttemptState.DOWNLOADING]
        ids = []
        for n, state in enumerate(states):
            row = await repo.create_attempt(torrent_id=None, info_hash=torrent.hash, account_key=ACCOUNT)
            await session.execute(text("UPDATE download_attempt SET state = :s, pikpak_task_id = :t WHERE id = :id"),
                                  {"s": state.value, "t": f"task-{n}", "id": row.id})
            ids.append(row.id)
        legacy = await repo.create_attempt(torrent_id=None, info_hash=torrent.hash, account_key=ACCOUNT)
        await session.execute(text("UPDATE download_attempt SET state = 'legacy', pikpak_task_id = 'old' "
                                   "WHERE id = :id"), {"id": legacy.id})
        other = await repo.create_attempt(torrent_id=None, info_hash=torrent.hash, account_key="other")
        await session.execute(text("UPDATE download_attempt SET state = 'failed', pikpak_task_id = 'x' "
                                   "WHERE id = :id"), {"id": other.id})
        async def tasks(info_hash, besides):
            rows = await repo.finished_attempts_of_hash(ACCOUNT, info_hash, besides=besides)
            return [row.pikpak_task_id for row in rows]

        assert await tasks(torrent.hash, -1) == ["task-0", "task-1"]
        assert await tasks(torrent.hash, ids[0]) == ["task-1"]
        assert await tasks("f" * 40, -1) == []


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
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="prepared",
                           recovery_folder_id="recovery")
        steps = await repo.steps(op.id)
        assert await repo.advance_step(steps[0].id, StepState.PENDING, StepState.SENT)
        assert not await repo.advance_step(steps[0].id, StepState.PENDING, StepState.SENT)
        assert await repo.verify_step(steps[0], StepState.SENT, parent_id="prepared", name="Show S01E10.mkv")
        placement = await session.scalar(select(CloudFile.placement).where(CloudFile.id == incoming.id))
        assert placement is Placement.PREPARED
        with pytest.raises(IllegalTransition):
            await repo.advance(op.id, OpState.RUNNING, OpState.PLANNED)
        assert not await repo.advance(op.id, OpState.RUNNING, OpState.COMMITTED)
        for step, parent in zip(steps[1:], ("recovery", "season", "versions")):
            assert await repo.verify_step(step, StepState.PENDING, parent_id=parent, name=step.to_name)
        assert await repo.advance(op.id, OpState.RUNNING, OpState.COMMITTED)
        assert await session.scalar(select(EpisodeSlot.op_id).where(EpisodeSlot.id == slot.id)) is None
        assert set((await session.execute(select(CloudFile.op_id))).scalars()) == {None}
        assert [o.id for o in await repo.unfinished_ops()] == []

    async def test_a_lost_placement_or_claim_raises_and_a_deleted_slot_is_no_loss(self, repo, world, session):
        op, _, incoming, outgoing, slot = await replace_op(repo, world)
        op_id, slot_id, incoming_id, outgoing_id = op.id, slot.id, incoming.id, outgoing.id
        await repo.advance(op_id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="P", recovery_folder_id="R")
        await session.commit()

        async def lose(when):
            await session.execute(text(f"CREATE TRIGGER lost_write BEFORE UPDATE ON cloud_file WHEN {when} "
                                       "BEGIN SELECT RAISE(IGNORE); END"))
            await session.commit()

        async def heal():
            await session.rollback()
            await session.execute(text("DROP TRIGGER lost_write"))
            await session.commit()

        await lose(f"OLD.id = {incoming_id}")
        with pytest.raises(LedgerWriteLost):
            await repo.verify_step((await repo.steps(op_id))[0], StepState.PENDING, parent_id="P",
                                   name="Show S01E10.mkv")
        await heal()
        steps = await repo.steps(op_id)
        assert steps[0].state is StepState.PENDING
        for step, parent in zip(steps, ("P", "R", "season", "versions")):
            assert await repo.verify_step(step, StepState.PENDING, parent_id=parent, name=step.to_name)
        await session.commit()
        await lose(f"OLD.id = {outgoing_id} AND NEW.op_id IS NULL")
        with pytest.raises(LedgerWriteLost, match="freed 1 of the 2 cloud_file"):
            await repo.advance(op_id, OpState.RUNNING, OpState.COMMITTED)
        await heal()
        assert (await repo.get_op(op_id)).state is OpState.RUNNING
        await session.execute(text(f"DELETE FROM episode_slot WHERE id = {slot_id}"))
        assert await repo.advance(op_id, OpState.RUNNING, OpState.COMMITTED)
        assert not await repo.advance(op_id, OpState.RUNNING, OpState.COMMITTED)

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


# Regressions of the U1 reviews (2026-12-03).


@pytest_asyncio.fixture
async def app_sessions(tmp_path):
    """Two sessions on the app's own engine setup: aiosqlite, a file, WAL,
    foreign keys on, no StaticPool, so each session has its own connection."""
    from module.database.engine import set_sqlite_pragma

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'app.db'}")
    event.listen(engine.sync_engine, "connect", set_sqlite_pragma)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as writer, maker() as reader:
        yield writer, reader
    await engine.dispose()


async def counts(reader: AsyncSession) -> tuple[int, ...]:
    """What another connection sees: attempts, files, ops, steps, claimed slots, claimed files."""
    out = []
    for sql in ("SELECT count(*) FROM download_attempt", "SELECT count(*) FROM cloud_file",
                "SELECT count(*) FROM ledger_op", "SELECT count(*) FROM ledger_step",
                "SELECT count(*) FROM episode_slot WHERE op_id IS NOT NULL",
                "SELECT count(*) FROM cloud_file WHERE op_id IS NOT NULL"):
        out.append((await reader.execute(text(sql))).scalar_one())
    await reader.rollback()
    return tuple(out)


@pytest.mark.integration
class TestCallerOwnsTheTransaction:
    async def test_nothing_is_seen_before_commit_and_nothing_stays_after_rollback(self, app_sessions):
        from module.concurrency.mutation import serialized

        writer, reader = app_sessions
        torrent, (slot, _) = await _world(writer)
        torrent_id, slot_target = torrent.id, target(slot)
        repo = LedgerRepository(writer)
        async with serialized(writer):
            attempt = await repo.create_attempt(torrent_id=torrent_id, info_hash="a" * 40, account_key=ACCOUNT)
            assert attempt is not None
            await record(repo, "new", attempt_id=attempt.id)
            assert await counts(reader) == (0, 0, 0, 0, 0, 0)
            await writer.rollback()
        assert await counts(reader) == (0, 0, 0, 0, 0, 0)

        async with serialized(writer):
            attempt = await repo.create_attempt(torrent_id=torrent_id, info_hash="a" * 40, account_key=ACCOUNT)
            incoming = await record(repo, "new", attempt_id=attempt.id)
            outgoing = await record(repo, "old", placement=Placement.OFFICIAL, slot_id=slot_target.slot_id)
            await writer.commit()
        assert await counts(reader) == (1, 2, 0, 0, 0, 0)

        plan = plan_replace(slot_target, as_ledger(incoming), as_ledger(outgoing), trigger=OpTrigger.OWNER,
                            multi_version=False)
        async with serialized(writer):
            assert await repo.open_op(plan, account_key=ACCOUNT, positions={}) is not None
            assert await counts(reader) == (1, 2, 0, 0, 0, 0)
            await writer.rollback()
        assert await counts(reader) == (1, 2, 0, 0, 0, 0)

        async with serialized(reader):
            assert await LedgerRepository(reader).open_op(plan, account_key=ACCOUNT, positions={}) is not None
            await reader.commit()
        async with serialized(writer):
            assert await repo.open_op(plan, account_key=ACCOUNT, positions={}) is None
            await writer.commit()
        assert await counts(reader) == (1, 2, 1, 4, 1, 2)


async def _world(session):
    series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi/Show")
    session.add(series)
    await session.flush()
    rule = Bangumi(series_id=series.id, group_name="A")
    session.add(rule)
    await session.flush()
    torrent = Torrent(bangumi_id=rule.id, name="[A] Show - 10", hash="a" * 40)
    slots = [EpisodeSlot(series_id=series.id, season=1, episode_key=f"E{n:02d}", official_name=f"Show S01E{n:02d}")
             for n in (10, 11)]
    session.add_all([torrent, *slots])
    await session.commit()
    return torrent, slots


async def run_steps(repo, op, at: dict) -> list[bool]:
    """Verify each step where ``at`` says the cloud shows it (by placement)."""
    results = []
    for step in await repo.steps(op.id):
        parent = step.to_parent_id or at[Placement(step.to_placement)]
        results.append(await repo.verify_step(step, StepState.PENDING, parent_id=parent, name=step.to_name))
    return results


@pytest.mark.integration
class TestUnboundInboxVideos:
    async def test_a_replace_by_an_inbox_video_with_no_slot_runs_to_the_end(self, repo, world, session):
        torrent, (slot, _) = world
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        incoming = await record(repo, "new", attempt_id=attempt.id)
        outgoing = await record(repo, "old", placement=Placement.OFFICIAL, slot_id=slot.id)
        assert incoming.slot_id is None
        plan = plan_replace(target(slot), as_ledger(incoming), as_ledger(outgoing), trigger=OpTrigger.OWNER,
                            multi_version=False)
        op = await repo.open_op(plan, account_key=ACCOUNT, positions={})
        assert await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="P",
                                  recovery_folder_id="R")
        assert await run_steps(repo, op, {Placement.PREPARED: "P", Placement.RECOVERY: "R"}) == [True] * 4
        assert await repo.advance(op.id, OpState.RUNNING, OpState.COMMITTED)
        refs, slot_id = [incoming.id, outgoing.id], slot.id
        session.expire_all()
        rows = {r.file_id: (r.placement, r.slot_id) for r in await repo.files(refs)}
        assert rows == {"new": (Placement.OFFICIAL, slot_id), "old": (Placement.SHELF, slot_id)}

    async def test_a_place_of_an_inbox_video_with_no_slot_binds_it(self, repo, world, session):
        from module.domain.file_classify import Classification, EpisodeVerdict
        from module.domain.ledger_plan import plan_place

        torrent, (slot, _) = world
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        video = await record(repo, "new", attempt_id=attempt.id)
        plan = plan_place(attempt.id, Classification((EpisodeVerdict(video.id, FileKind.VIDEO, 10, slot.id),), None),
                          [as_ledger(video)], {slot.id: target(slot)})
        op = await repo.open_op(plan, account_key=ACCOUNT, positions={})
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="P")
        assert await run_steps(repo, op, {Placement.PREPARED: "P"}) == [True, True]
        ref, slot_id = video.id, slot.id
        session.expire_all()
        [row] = await repo.files([ref])
        assert (row.placement, row.slot_id) == (Placement.OFFICIAL, slot_id)

    async def test_a_step_seen_elsewhere_or_refused_by_the_database_writes_nothing(self, repo, world, session):
        op, _, incoming, outgoing, slot = await replace_op(repo, world)
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="P", recovery_folder_id="R")
        steps = await repo.steps(op.id)
        assert not await repo.verify_step(steps[0], StepState.PENDING, parent_id="season", name=steps[0].to_name)
        assert not await repo.verify_step(steps[0], StepState.PENDING, parent_id="P", name="other.mkv")
        assert not await repo.verify_step(steps[2], StepState.PENDING, parent_id="season", name=steps[2].to_name)
        op_id, refs = op.id, [incoming.id, outgoing.id]
        session.expire_all()
        assert {s.state for s in await repo.steps(op_id)} == {StepState.PENDING}
        rows = {r.file_id: r.placement for r in await repo.files(refs)}
        assert rows == {"new": Placement.INBOX, "old": Placement.OFFICIAL}


@pytest.mark.integration
class TestFrozenPlans:
    async def test_a_running_op_keeps_every_steps_plan_and_never_goes_back_to_planned(self, repo, world, session):
        op, _, incoming, outgoing, slot = await replace_op(repo, world)
        stranger = await record(repo, "manual", kind=FileKind.SUBTITLE)
        steps = await repo.steps(op.id)
        await session.execute(text("UPDATE ledger_step SET to_name = 'planned edit' WHERE id = :id"),
                              {"id": steps[3].id})
        assert await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING)
        for column, value in (("file_ref", stranger.id), ("to_placement", "trash"), ("to_parent_id", "x"),
                              ("to_name", "x"), ("action", "trash"), ("op_id", None), ("seq", 99),
                              ("required", 0), ("target_slot_id", 999), ("from_parent_id", "x")):
            with pytest.raises(IntegrityError, match="keeps its plan"):
                async with session.begin_nested():
                    params = {"v": value, "id": steps[1].id}
                    if column == "op_id":
                        other = LedgerOp(account_key=ACCOUNT, kind="reject", trigger="owner", state="planned")
                        session.add(other)
                        await session.flush()
                        params["v"] = other.id
                    await session.execute(text(f"UPDATE ledger_step SET {column} = :v WHERE id = :id"), params)
        await session.execute(text("UPDATE ledger_step SET state = 'sent', detail = 'ok' WHERE id = :id"),
                              {"id": steps[1].id})
        with pytest.raises(IntegrityError, match="never goes back to planned"):
            async with session.begin_nested():
                await session.execute(text("UPDATE ledger_op SET state = 'planned' WHERE id = :id"), {"id": op.id})
        fresh = LedgerOp(account_key=ACCOUNT, kind="reject", trigger="owner", state="planned")
        session.add(fresh)
        await session.flush()
        with pytest.raises(IntegrityError, match="CHECK constraint failed"):
            async with session.begin_nested():
                await session.execute(text("INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement)"
                                           " VALUES (:op, 1, :f, 'move', 'not-a-place')"),
                                      {"op": fresh.id, "f": stranger.id})

    async def test_an_op_commits_only_once_every_required_step_is_verified(self, repo, world, session):
        op, _, incoming, outgoing, slot = await replace_op(repo, world)
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="P", recovery_folder_id="R")
        steps = await repo.steps(op.id)
        for step, parent in zip(steps[:3], ("P", "R", "season")):
            assert await repo.verify_step(step, StepState.PENDING, parent_id=parent, name=step.to_name)
        op_id, last_name = op.id, steps[3].to_name
        assert not await repo.advance(op_id, OpState.RUNNING, OpState.COMMITTED)
        session.expire_all()
        assert (await repo.get_op(op_id)).state is OpState.RUNNING
        assert await repo.advance(op_id, OpState.RUNNING, OpState.PLACED)
        [last] = [s for s in await repo.steps(op_id) if s.seq == 4]
        assert await repo.verify_step(last, StepState.PENDING, parent_id="versions", name=last_name)
        assert await repo.advance(op_id, OpState.PLACED, OpState.COMMITTED)


@pytest.mark.integration
class TestNamesAndAccounts:
    async def test_settling_a_name_never_reserved_keeps_the_current_one(self, repo, world, session):
        _, (slot, _) = world
        assert await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10", slot.id)
        assert await repo.settle_official_target(ACCOUNT, "season", "Show S01E10", slot.id)
        assert not await repo.settle_official_target(ACCOUNT, "season", "never reserved", slot.id)
        rows = (await session.execute(text("SELECT stem_key, state FROM official_target"))).all()
        assert rows == [("Show S01E10", "current")]

    async def test_an_op_never_names_a_file_of_another_account(self, repo, world):
        torrent, (slot, _) = world
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        incoming = await record(repo, "new", attempt_id=attempt.id)
        foreign = await repo.record_file(account_key="other", file_id="old", origin=CloudOrigin.ATTEMPT,
                                         kind=FileKind.VIDEO, placement=Placement.OFFICIAL, slot_id=slot.id,
                                         name="old.mkv")
        plan = plan_replace(target(slot), as_ledger(incoming), as_ledger(foreign), trigger=OpTrigger.OWNER,
                            multi_version=False)
        with pytest.raises(ValueError, match="another account"):
            await repo.open_op(plan, account_key=ACCOUNT, positions={})

    async def test_a_purge_claims_the_slots_of_what_it_trashes(self, repo, world, session):
        from module.domain.ledger_plan import plan_purge

        _, (slot, _) = world
        official = await record(repo, "old", placement=Placement.OFFICIAL, slot_id=slot.id)
        op = await repo.open_op(plan_purge([as_ledger(official)]), account_key=ACCOUNT, positions={})
        assert await session.scalar(select(EpisodeSlot.op_id).where(EpisodeSlot.id == slot.id)) == op.id


# Regressions of the second U1 review round (2026-12-03): only verify_step
# verifies, a trash step needs the cloud to show the file trashed or gone, a
# name settles whole, an op with no steps never commits, and an attempt
# belongs to one account.


@pytest.mark.integration
class TestVerifiedOnlyByEvidence:
    async def test_advance_step_never_verifies(self, repo, world, session):
        op, *_ = await replace_op(repo, world)
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="P", recovery_folder_id="R")
        steps = await repo.steps(op.id)
        for expected in (StepState.PENDING, StepState.SENT):
            with pytest.raises(ValueError, match="verify_step"):
                await repo.advance_step(steps[1].id, expected, StepState.VERIFIED)
        op_id = op.id
        session.expire_all()
        assert {s.state for s in await repo.steps(op_id)} == {StepState.PENDING}
        assert not await repo.advance(op_id, OpState.RUNNING, OpState.COMMITTED)

    async def test_advance_step_never_verifies_by_the_states_value(self, repo, world, session):
        op, *_ = await replace_op(repo, world)
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="P", recovery_folder_id="R")
        steps = await repo.steps(op.id)
        for step in steps:
            for expected in (StepState.PENDING, "pending"):
                with pytest.raises(ValueError, match="verify_step"):
                    await repo.advance_step(step.id, expected, StepState.VERIFIED.value)
        with pytest.raises(ValueError):
            await repo.advance_step(steps[0].id, "pending", "done")
        with pytest.raises(ValueError):
            await repo.advance_step(steps[0].id, "nowhere", StepState.SENT)
        assert await repo.advance_step(steps[0].id, "pending", "sent")
        op_id = op.id
        session.expire_all()
        assert [s.state for s in await repo.steps(op_id)] == [StepState.SENT] + [StepState.PENDING] * (len(steps) - 1)
        assert not await repo.advance(op_id, OpState.RUNNING, OpState.COMMITTED)

    async def test_a_trash_step_needs_the_file_seen_trashed_or_gone(self, repo, world, session):
        from module.domain.ledger_plan import plan_purge

        _, (slot, other) = world
        official = await record(repo, "old", placement=Placement.OFFICIAL, slot_id=slot.id)
        shelved = await record(repo, "tv", placement=Placement.SHELF, slot_id=other.id)
        op = await repo.open_op(plan_purge([as_ledger(official), as_ledger(shelved)]), account_key=ACCOUNT,
                                positions={})
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING)
        first, second = await repo.steps(op.id)
        assert not await repo.verify_step(first, StepState.PENDING, parent_id="season", name="old.mkv")
        assert not await repo.verify_step(first, StepState.PENDING, parent_id="season", name="old.mkv",
                                          seen=Seen.LIVE)
        assert not await repo.verify_step(first, StepState.PENDING, parent_id=None, name=None,
                                          seen=Seen.NOT_VISIBLE)
        op_id, refs = op.id, (official.id, shelved.id)
        session.expire_all()
        assert {s.state for s in await repo.steps(op_id)} == {StepState.PENDING}
        assert {r.placement for r in await repo.files(refs)} == {Placement.OFFICIAL, Placement.SHELF}
        assert not await repo.advance(op_id, OpState.RUNNING, OpState.COMMITTED)
        first, second = await repo.steps(op_id)
        assert await repo.verify_step(first, StepState.PENDING, parent_id="trash", name="old.mkv", seen=Seen.TRASHED)
        assert await repo.verify_step(second, StepState.PENDING, parent_id=None, name=None,
                                      seen=Seen.CONFIRMED_GONE)
        session.expire_all()
        assert [(r.placement, r.seen) for r in await repo.files(refs)] == [
            (Placement.TRASH, Seen.TRASHED), (Placement.TRASH, Seen.CONFIRMED_GONE)]
        assert await repo.advance(op_id, OpState.RUNNING, OpState.COMMITTED)

    async def test_a_move_step_seen_anything_but_live_writes_nothing(self, repo, world, session):
        op, *_ = await replace_op(repo, world)
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING, prepared_folder_id="P", recovery_folder_id="R")
        [first, *_] = await repo.steps(op.id)
        assert not await repo.verify_step(first, StepState.PENDING, parent_id="P", name=first.to_name,
                                          seen=Seen.TRASHED)
        assert await repo.verify_step(first, StepState.PENDING, parent_id="P", name=first.to_name)

    async def test_an_op_with_no_steps_never_commits(self, repo, session):
        empty = LedgerOp(account_key=ACCOUNT, kind="reject", trigger="owner", state=OpState.PLANNED)
        session.add(empty)
        await session.flush()
        assert await repo.advance(empty.id, OpState.PLANNED, OpState.RUNNING)
        assert not await repo.advance(empty.id, OpState.RUNNING, OpState.COMMITTED)
        assert await session.scalar(select(LedgerOp.state).where(LedgerOp.id == empty.id)) is OpState.RUNNING

    async def test_a_running_op_whose_steps_are_deleted_never_commits(self, repo, world, session):
        op, *_ = await replace_op(repo, world)
        await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING)
        with pytest.raises(IntegrityError, match="never deleted"):
            async with session.begin_nested():
                await session.execute(text("DELETE FROM ledger_step WHERE op_id = :id"), {"id": op.id})
        assert not await repo.advance(op.id, OpState.RUNNING, OpState.COMMITTED)


@pytest.mark.integration
class TestSettleAndAttemptAccounts:
    async def test_a_settle_the_database_refuses_keeps_the_current_name(self, repo, world, session):
        _, (slot, _) = world
        assert await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10", slot.id)
        assert await repo.settle_official_target(ACCOUNT, "season", "Show S01E10", slot.id)
        assert await repo.reserve_official_target(ACCOUNT, "season", "Show S01E10 (alt)", slot.id)
        await session.execute(text(
            "CREATE TEMP TRIGGER refuse_settle BEFORE UPDATE OF state ON official_target"
            " WHEN NEW.stem_key = 'Show S01E10 (alt)' BEGIN SELECT RAISE(ABORT, 'injected'); END"))
        assert not await repo.settle_official_target(ACCOUNT, "season", "Show S01E10 (alt)", slot.id)
        rows = (await session.execute(text("SELECT stem_key, state FROM official_target ORDER BY stem_key"))).all()
        assert rows == [("Show S01E10", "current"), ("Show S01E10 (alt)", "reserved")]

    async def test_a_file_or_an_op_never_names_an_attempt_of_another_account(self, repo, world, session):
        from module.domain.ledger_plan import OpPlan, StepPlan
        from module.domain.ledger_states import OpKind

        torrent, _ = world
        foreign = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key="other")
        with pytest.raises(ValueError, match="not an attempt of"):
            await record(repo, "new", attempt_id=foreign.id)
        with pytest.raises(ValueError, match="not an attempt of"):
            await record(repo, "new", attempt_id=999_999)
        mine = await record(repo, "mine")
        plan = OpPlan(OpKind.REJECT, OpTrigger.OWNER, foreign.id,
                      (StepPlan(mine.id, StepAction.TRASH, None, None, Placement.TRASH),))
        with pytest.raises(ValueError, match="not an attempt of"):
            await repo.open_op(plan, account_key=ACCOUNT, positions={})
        assert await session.scalar(select(text("count(*)")).select_from(LedgerOp)) == 0


# Regressions of the fourth U1 review round (2026-12-03): a state handed as
# its value is that state, so ``"committed"`` passes only where
# ``OpState.COMMITTED`` would, and a value that names no state raises.


@pytest.mark.integration
class TestStatesHandedAsValues:
    async def test_an_op_never_commits_by_the_states_value(self, repo, world, session):
        op, *_ = await replace_op(repo, world)
        assert await repo.advance(op.id, "planned", "running", prepared_folder_id="P", recovery_folder_id="R")
        steps = await repo.steps(op.id)
        assert await repo.verify_step(steps[0], "pending", parent_id="P", name=steps[0].to_name)
        op_id = op.id
        for new in (OpState.COMMITTED, "committed"):
            assert not await repo.advance(op_id, "running", new)
        session.expire_all()
        assert (await repo.get_op(op_id)).state is OpState.RUNNING
        assert [s.state for s in await repo.steps(op_id)] == [StepState.VERIFIED] + [StepState.PENDING] * 3
        assert [o.id for o in await repo.unfinished_ops()] == [op_id]
        claimed = await session.scalar(select(text("count(*)")).select_from(CloudFile).where(CloudFile.op_id == op_id))
        assert claimed == 2

    async def test_a_value_that_names_no_state_raises(self, repo, world):
        op, *_ = await replace_op(repo, world)
        with pytest.raises(ValueError):
            await repo.advance(op.id, "planned", "done")
        with pytest.raises(ValueError):
            await repo.advance(op.id, "nowhere", OpState.RUNNING)
        torrent, _ = world
        attempt = await repo.live_attempt(torrent.id)
        with pytest.raises(ValueError):
            await repo.advance_attempt(attempt.id, "submitting", "finished")
        with pytest.raises(ValueError):
            await repo.set_attempt_problem(attempt.id, "no_such_problem")
        with pytest.raises(ValueError):
            await repo.record_seen(1, "gone")
        with pytest.raises(ValueError):
            await repo.save_candidate(1, "bound")
        with pytest.raises(ValueError):
            await repo.record_file(account_key=ACCOUNT, file_id="x", origin="attempt", kind="movie")
        steps = await repo.steps(op.id)
        with pytest.raises(ValueError):
            await repo.verify_step(steps[0], "done", parent_id="P", name=steps[0].to_name)
        with pytest.raises(ValueError):
            await repo.add_compensation(steps[0], to_placement="elsewhere")

    async def test_values_are_written_as_their_states(self, repo, world, session):
        torrent, (slot, _) = world
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        assert await repo.advance_attempt(attempt.id, "submitting", "failed")
        row = await repo.record_file(account_key=ACCOUNT, file_id="v", origin="attempt", kind="video",
                                     placement="official", slot_id=slot.id, edition_kind="tv", name="v.mkv")
        assert (row.origin, row.kind, row.placement, row.edition_kind) == (
            CloudOrigin.ATTEMPT, FileKind.VIDEO, Placement.OFFICIAL, EditionKind.TV)
        attempt_id = attempt.id
        session.expire_all()
        finished = await session.scalar(text("SELECT finished_at FROM download_attempt WHERE id = :id"),
                                         {"id": attempt_id})
        assert finished is not None


# Regression of the first U2 review round (2026-12-03): a move never sets the
# row's identity or its state through ``values``, and a problem is read as
# the problem it names.


@pytest.mark.integration
class TestMovesSetOnlyWhatTheyMay:
    @pytest.mark.parametrize("column", ["state", "id", "account_key", "created_at"])
    async def test_an_op_move_never_sets_a_reserved_column(self, repo, world, session, column):
        op, *_ = await replace_op(repo, world)
        op_id = op.id
        with pytest.raises(ValueError, match="never sets"):
            await repo.advance(op_id, "planned", "running", **{column: "committed"})
        session.expire_all()
        assert (await repo.get_op(op_id)).state is OpState.PLANNED

    async def test_an_attempt_move_never_sets_its_state_and_reads_its_problem(self, repo, world, session):
        torrent, _ = world
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash, account_key=ACCOUNT)
        attempt_id = attempt.id
        with pytest.raises(ValueError, match="never sets"):
            await repo.advance_attempt(attempt_id, "submitting", "downloading", state="complete")
        with pytest.raises(ValueError):
            await repo.advance_attempt(attempt_id, "submitting", "downloading", problem="typo")
        problem = next(iter(AttemptProblem))
        assert await repo.advance_attempt(attempt_id, "submitting", "downloading", problem=problem.value)
        session.expire_all()
        stored = await session.get(DownloadAttempt, attempt_id)
        assert (stored.state, stored.problem) == (AttemptState.DOWNLOADING, problem)
