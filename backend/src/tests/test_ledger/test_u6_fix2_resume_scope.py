"""U6 fix 2: a replace that already took an old video the owner bound to
its ``recovery/`` folder goes on (the scheduled pass after a restart, the
owner's retry) only while the Season folder its confirm approved, read by
its ID up its chain, is still at the approved path and the account and the
season's rules agree. The first step is no longer pending and the ledger
has the video in ``recovery``, so the checks before the op's first write and
before the write that takes it from the library no longer apply. A write
already sent is read back and recorded first; no new write goes out of
scope, the op is not committed and never rolled back by itself. FakeDrive
only; each test asserts every write the drive saw."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from module.concurrency.mutation import checked_entry
from module.conf import settings
from module.domain.ledger_states import OpState, Placement, StepState
from module.domain.models.ledger import LedgerStep
from module.models.bangumi import BangumiUpdate
from module.repositories.bangumi import BangumiRepository
from module.services import bangumi_rules
from module.services.ledger_executor import LEFT_SCOPE
from module.services.ledger_ops import Result
from module.services.ledger_runtime import ledger_tick
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.legacy_binding_helpers import Librarian
from tests.tidy_helpers import SEASON

SHELVED = f"{SEASON}/.versions/Show S01E03 - Previous.mkv"


@pytest.fixture
async def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    async with ledger_session(tmp_path / "u6-resume.db") as session:
        yield Librarian(session)


class Resumed:
    """A replace of a bound old video cut off once a write of it landed."""

    def __init__(self, lib, old, incoming: str, op_id: int):
        self.lib, self.old, self.incoming, self.op_id = lib, old, incoming, op_id
        self.season = lib.season_id()
        self.rule_id = old.torrent.bangumi_id
        self.mark = len(lib.drive.write_calls)

    def mark_now(self) -> None:
        self.mark = len(self.lib.drive.write_calls)

    def writes(self) -> list:
        return self.lib.drive.write_calls[self.mark:]

    async def tick(self) -> None:
        """The scheduled pass (``ledger_tick``) a restart runs first."""
        with checked_entry("u6-resume-test:ledger_tick"):
            await ledger_tick(self.lib.session, settings, self.lib.drive)

    async def op(self):
        (op,) = [op for op in await self.lib.ops() if op.id == self.op_id]
        return op

    async def steps(self) -> list[LedgerStep]:
        return await self.lib.steps(self.op_id)


async def _cut_off(lib, *, after) -> Resumed:
    """Bind the old video, replace it and crash right after the first write
    ``after(method, args, old, incoming)`` picks took effect."""
    old = await lib.old_episode()
    await lib.arrive(old)
    assert (await lib.bind(old.slot_id, old.file_id)).result is Result.DONE
    shown = await lib.view(old.slot_id)
    (waiting,) = shown["awaiting"]
    incoming = waiting["file"]["file_id"]

    def on_call(method, args):
        if after(method, args, old.file_id, incoming):
            lib.drive.on_call = None
            lib.drive.crash_after(1)

    lib.drive.on_call = on_call
    with pytest.raises(Crash):
        await lib.op("replace", old.slot_id, waiting["member_id"], shown["slot_version"])
    await lib.session.rollback()
    (op,) = await lib.ops()
    assert op.state is OpState.RUNNING
    return Resumed(lib, old, incoming, op.id)


def _into_recovery(method, args, old, incoming):
    return method == "move" and args[0] == old


def _new_into_season(lib):
    return lambda method, args, old, incoming: method == "move" and args == (incoming, lib.season_id())


async def _in_recovery(lib) -> Resumed:
    run = await _cut_off(lib, after=_into_recovery)
    assert "/recovery/" in lib.drive.path_of(run.old.file_id)
    return run


def _renamed(run: Resumed) -> None:
    run.lib.drive.nodes[run.season].name = "Season 2"


def _moved_whole(run: Resumed) -> None:
    run.lib.drive.nodes[run.season].parent_id = run.lib.make(f"{LIBRARY}/Archived Show")


async def _edit_year(lib, run: Resumed, year, monkeypatch) -> str:
    """The owner edits the rule's year in the WebUI (``update_rule``); PikPak
    moves no cloud file for a new save path."""
    async def leave_files_alone(*args):
        return []

    monkeypatch.setattr(bangumi_rules, "create_downloader",
                        lambda _: SimpleNamespace(move_torrent=leave_files_alone))
    rule_id = run.rule_id
    rule = await BangumiRepository(lib.session).get_by_id(rule_id)
    update = BangumiUpdate(year=year, version=rule.version, series_version=rule.series.version)
    await lib.session.commit()
    with checked_entry("u6-resume-test:edit-rule"):
        answer = await bangumi_rules.update_rule(lib.session, rule_id, update)
    assert answer.status_code == 200, answer
    await lib.session.commit()
    return (await BangumiRepository(lib.session).get_by_id(rule_id)).save_path


async def _assert_held(run: Resumed, recovered: str) -> None:
    """Nothing new was written, the op waits for the owner, nothing rolls back."""
    lib = run.lib
    assert run.writes() == []
    op = await run.op()
    assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, LEFT_SCOPE), (op.state, op.error_code)
    steps = await run.steps()
    assert all(s.compensates is None for s in steps)
    assert lib.drive.path_of(run.old.file_id) == recovered
    (bound,) = await lib.bound()
    assert bound.placement is Placement.RECOVERY
    (stopped,) = [s for s in steps if StepState(s.state) is StepState.FAILED]
    assert stopped.detail.startswith(f"{LEFT_SCOPE}: "), stopped.detail


async def _assert_done(run: Resumed) -> None:
    lib = run.lib
    op = await run.op()
    assert op.state is OpState.COMMITTED, (op.state, op.error_code, op.error_detail)
    assert lib.drive.path_of(run.old.file_id) == SHELVED
    assert lib.drive.path_of(run.incoming) == f"{SEASON}/Show S01E03.mkv"


class TestTheScheduledPassAfterARestart:
    async def test_in_the_same_season_it_finishes(self, lib):
        run = await _in_recovery(lib)
        await run.tick()
        await _assert_done(run)

    @pytest.mark.parametrize("change", [_renamed, _moved_whole], ids=lambda f: f.__name__.strip("_"))
    async def test_a_season_folder_renamed_or_moved_whole_stops_it(self, lib, change):
        run = await _in_recovery(lib)
        recovered = lib.drive.path_of(run.old.file_id)
        change(run)
        run.mark_now()
        await run.tick()
        await _assert_held(run, recovered)
        assert "/Season 1/" not in lib.drive.path_of(run.incoming) and "/Season 2/" not in lib.drive.path_of(
            run.incoming)
        (step,) = [s for s in await run.steps() if StepState(s.state) is StepState.FAILED]
        assert "season_folder_moved" in step.detail, step.detail

    async def test_a_rule_edited_to_another_folder_stops_it(self, lib, monkeypatch):
        run = await _in_recovery(lib)
        recovered = lib.drive.path_of(run.old.file_id)
        assert await _edit_year(lib, run, "2027", monkeypatch) != SEASON
        run.mark_now()
        await run.tick()
        await _assert_held(run, recovered)
        (step,) = [s for s in await run.steps() if StepState(s.state) is StepState.FAILED]
        assert "season_rules_changed" in step.detail, step.detail

    async def test_a_season_folder_that_cannot_be_read_waits_then_goes_on(self, lib):
        run = await _in_recovery(lib)
        recovered = lib.drive.path_of(run.old.file_id)
        lib.drive.blind(run.season, 2)
        run.mark_now()
        await run.tick()
        assert run.writes() == []
        assert (await run.op()).state is OpState.RUNNING
        assert lib.drive.path_of(run.old.file_id) == recovered
        await run.tick()
        await run.tick()
        await _assert_done(run)


class TestTheOwnerAfterAStop:
    async def test_a_retry_while_still_out_of_scope_sends_nothing(self, lib):
        run = await _in_recovery(lib)
        recovered = lib.drive.path_of(run.old.file_id)
        _renamed(run)
        await run.tick()
        run.mark_now()
        decision = await lib.op("retry", run.op_id)
        assert decision.result is not Result.DONE, decision
        await _assert_held(run, recovered)

    async def test_the_folder_named_back_and_a_retry_finish_it(self, lib):
        run = await _in_recovery(lib)
        _renamed(run)
        await run.tick()
        lib.drive.nodes[run.season].name = "Season 1"
        decision = await lib.op("retry", run.op_id)
        assert decision.result is Result.DONE, decision
        await _assert_done(run)

    async def test_the_rule_put_back_and_a_retry_finish_it(self, lib, monkeypatch):
        run = await _in_recovery(lib)
        await _edit_year(lib, run, "2027", monkeypatch)
        await run.tick()
        assert await _edit_year(lib, run, None, monkeypatch) == SEASON
        decision = await lib.op("retry", run.op_id)
        assert decision.result is Result.DONE, decision
        await _assert_done(run)


class TestAWriteAlreadySent:
    async def test_it_is_read_back_and_recorded_but_nothing_more_is_sent(self, lib):
        """Cut off right after the new video's move into the Season folder
        landed: the next pass records it there, then sends nothing of the
        old video once the folder was renamed."""
        run = await _cut_off(lib, after=_new_into_season(lib))
        recovered = lib.drive.path_of(run.old.file_id)
        assert "/recovery/" in recovered
        _renamed(run)
        run.mark_now()
        await run.tick()
        assert run.writes() == []
        op = await run.op()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, LEFT_SCOPE), (op.state, op.error_code)
        placed = [s for s in await run.steps() if s.to_placement == Placement.OFFICIAL and s.target_slot_id]
        assert [StepState(s.state) for s in placed] == [StepState.VERIFIED]
        assert lib.drive.path_of(run.old.file_id) == recovered
        assert all(s.compensates is None for s in await run.steps())

    async def test_in_the_same_season_it_finishes(self, lib):
        run = await _cut_off(lib, after=_new_into_season(lib))
        await run.tick()
        await _assert_done(run)
