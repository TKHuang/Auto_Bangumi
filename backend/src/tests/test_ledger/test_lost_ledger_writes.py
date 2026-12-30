"""A ledger write that changes no row, with no error (2026-12-25, prod op
116: a stale page hid ``cloud_file`` 167 from two UPDATEs while the op went
on to ``committed``).

``lose`` plays it with a trigger that skips the rows it names: SQLite answers
the UPDATE as usual and counts them out. The cloud did its part by then, so
the op stops for the owner (``ledger_write_lost``), nothing is moved again by
itself, and a retry reads the files where they are and writes what is
missing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from module.conf import settings
from module.domain.ledger_states import (
    FileKind,
    MemberDisposition,
    OpState,
    Placement,
    StepState,
    TargetState,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot
from module.domain.models.ledger import CloudFile, LedgerOp
from module.domain.models.torrent import RenameStatus
from module.services.ledger_center import attention
from module.services.ledger_ops import Result
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, ledger_session
from tests.ledger_ops_helpers import Owner
from tests.pack_helpers import Packs
from tests.test_ledger import test_u5a_fix1
from tests.test_ledger.test_rc01_rc14_u5a import official_of, waiting_release
from tests.tidy_helpers import SEASON

VERSIONS = f"{SEASON}/.versions"
LOST = "ledger_write_lost"

deletes = test_u5a_fix1.deletes


@pytest.fixture
async def ow(tmp_path):
    async with ledger_session(tmp_path / "lost.db") as session:
        yield Owner(session)


async def lose(ow, table: str, when: str) -> None:
    await ow.session.execute(text(f"CREATE TRIGGER lost_write BEFORE UPDATE ON {table} WHEN {when} "
                                  "BEGIN SELECT RAISE(IGNORE); END"))
    await ow.session.commit()


async def heal(ow) -> None:
    await ow.session.execute(text("DROP TRIGGER lost_write"))
    await ow.session.commit()


def kept(row, *names):
    """The row's values: a turn that rolls back expires the rows themselves."""
    return SimpleNamespace(**{name: getattr(row, name) for name in ("id", *names)})


async def ready(ow):
    """E03 plays A's video, B's waits: ``(slot, member, old, new, torrent)``."""
    _, later, attempt, slot, member = await waiting_release(ow)
    (old,) = await official_of(ow, slot.id)
    (new,) = [r for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO]
    return kept(slot, "version"), kept(member), kept(old, "file_id"), kept(new, "file_id"), kept(later)


async def one(ow, model, row_id):
    (row,) = await ow.rows(model, model.id == row_id)
    return row


async def last_op(ow) -> LedgerOp:
    return (await ow.ops())[-1]


def trashes(ow) -> list:
    return [args for name, args in ow.drive.write_calls if name == "trash"]


async def assert_replaced(ow, slot, old, new, torrent) -> None:
    """The replace ended as one with no write lost."""
    op = await last_op(ow)
    assert (op.state, op.error_code) == (OpState.COMMITTED, None)
    assert all(s.state is StepState.VERIFIED for s in await ow.steps(op.id))
    fresh_old, fresh_new = await one(ow, CloudFile, old.id), await one(ow, CloudFile, new.id)
    assert (fresh_new.placement, fresh_new.slot_id, fresh_new.op_id) == (Placement.OFFICIAL, slot.id, None)
    assert (fresh_old.placement, fresh_old.slot_id, fresh_old.op_id) == (Placement.SHELF, slot.id, None)
    members = {m.file_ref: m for m in await ow.members()}
    fresh = await one(ow, EpisodeSlot, slot.id)
    assert (fresh.active_member_id, fresh.op_id) == (members[new.id].id, None)
    assert (members[new.id].disposition, members[new.id].cloud_file_id) == (MemberDisposition.KEPT, new.file_id)
    assert [(t.slot_id, t.state) for t in await ow.targets()] == [(slot.id, TargetState.CURRENT)]
    assert (await ow.torrent_row(torrent.id)).rename_status is RenameStatus.DONE
    assert ow.drive.path_of(new.file_id) == f"{SEASON}/Show S01E03.mkv"
    assert ow.drive.path_of(old.file_id) == f"{VERSIONS}/Show S01E03 - Previous.mkv"
    assert ow.names(SEASON) == [".versions", "Show S01E03.mkv"] and not trashes(ow)


class TestTheFileRow:
    """The incident: every UPDATE misses the new video's row from the moment
    it is in the Season folder."""

    async def lost(self, ow):
        slot, member, old, new, later = await ready(ow)
        await lose(ow, "cloud_file", f"OLD.id = {new.id} AND OLD.placement = 'prepared'")
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        return slot, old, new, later, decision

    async def test_a_placement_that_changed_no_row_never_commits(self, ow):
        slot, old, new, later, decision = await self.lost(ow)
        assert (decision.result, decision.code) == (Result.NEEDS_OWNER, LOST)
        op = await last_op(ow)
        assert (op.state, op.error_code, op.finished_at) == (OpState.NEEDS_OWNER, LOST, None)
        assert (await one(ow, EpisodeSlot, slot.id)).active_member_id != (
            {m.file_ref: m.id for m in await ow.members()}[new.id])
        assert (await ow.torrent_row(later.id)).rename_status is not RenameStatus.DONE
        assert ow.drive.path_of(new.file_id) == f"{SEASON}/Show S01E03.mkv"
        assert ow.drive.path_of(old.file_id) == f"{INBOX}/ops/{op.id}/recovery/Show S01E03.mkv"
        assert not trashes(ow)

    async def test_no_tick_moves_a_file_until_the_owner_retries_and_a_retry_only_adds_the_record(self, ow):
        slot, old, new, later, _ = await self.lost(ow)
        op_id, writes = (await last_op(ow)).id, len(ow.drive.write_calls)
        for _ in range(3):
            await ow.tidy_pass()
        again = await ow.op("retry", op_id)
        assert (again.result, again.code) == (Result.NEEDS_OWNER, LOST)
        assert len(ow.drive.write_calls) == writes
        await heal(ow)
        await ow.tidy_pass()
        assert (await last_op(ow)).state is OpState.NEEDS_OWNER and len(ow.drive.write_calls) == writes
        assert (await ow.op("retry", op_id)).result is Result.DONE
        assert new.file_id not in [args[0] for _, args in ow.drive.write_calls[writes:]]
        await assert_replaced(ow, slot, old, new, later)

    async def test_the_owner_sees_the_episode_and_only_a_retry(self, ow):
        slot, *_ = await self.lost(ow)
        await heal(ow)
        (item,) = (await attention(ow.session))["ops"]
        await ow.session.commit()
        assert (item["slots"], item["error_code"], item["actions"]) == ([slot.id], LOST, ["retry"])
        assert item["in_recovery"] and not item["placed"]
        refused = await ow.op("rollback", item["op_id"])
        assert (refused.result, refused.code) == (Result.REFUSED, "write_in_flight")

    async def test_the_stop_keeps_where_the_read_found_the_file(self, ow):
        slot, member, _, new, _ = await ready(ow)
        await lose(ow, "cloud_file", f"OLD.id = {new.id} AND OLD.placement = 'prepared' "
                                     "AND NEW.placement = 'official'")
        await ow.op("replace", slot.id, member.id, slot.version)
        row = await one(ow, CloudFile, new.id)
        assert (row.placement, row.seen_parent_id) == (Placement.PREPARED, ow.folder(SEASON))
        assert ow.folder(SEASON) in (await last_op(ow)).error_detail

    async def test_a_restart_before_the_stop_was_written_reads_back_and_finishes(self, ow, tmp_path, monkeypatch):
        slot, member, old, new, later = await ready(ow)
        await lose(ow, "cloud_file", f"OLD.id = {new.id} AND OLD.placement = 'prepared'")

        async def crash(*_args):
            raise Crash("the process died before the op was stopped")

        monkeypatch.setattr(ow.executor, "_write_lost", crash)
        with pytest.raises(Crash):
            await ow.op("replace", slot.id, member.id, slot.version)
        op = await last_op(ow)
        assert op.state is OpState.RUNNING
        assert [s.state for s in await ow.steps(op.id)][2] is StepState.SENT
        await heal(ow)
        writes = len(ow.drive.write_calls)
        async with ledger_session(tmp_path / "lost.db") as session:
            restarted = Owner(session, drive=ow.drive)
            await restarted.tidy_pass()
            assert new.file_id not in [args[0] for _, args in ow.drive.write_calls[writes:]]
            await assert_replaced(restarted, slot, old, new, later)

    async def test_a_restart_after_the_stop_waits_for_the_owner(self, ow, tmp_path):
        slot, old, new, later, _ = await self.lost(ow)
        await heal(ow)
        writes = len(ow.drive.write_calls)
        async with ledger_session(tmp_path / "lost.db") as session:
            restarted = Owner(session, drive=ow.drive)
            await restarted.tidy_pass()
            op = await last_op(restarted)
            assert op.state is OpState.NEEDS_OWNER and len(ow.drive.write_calls) == writes
            assert (await restarted.op("retry", op.id)).result is Result.DONE
            await assert_replaced(restarted, slot, old, new, later)


class TestTheClaims:
    @pytest.mark.parametrize("table", ["cloud_file", "episode_slot"])
    async def test_a_claim_that_was_not_freed_never_commits(self, ow, table):
        slot, member, old, new, later = await ready(ow)
        row_id = new.id if table == "cloud_file" else slot.id
        await lose(ow, table, f"OLD.id = {row_id} AND OLD.op_id IS NOT NULL AND NEW.op_id IS NULL")
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        assert (decision.result, decision.code) == (Result.NEEDS_OWNER, LOST)
        op_id = (await last_op(ow)).id
        assert all(s.state is StepState.VERIFIED for s in await ow.steps(op_id))
        assert (await ow.torrent_row(later.id)).rename_status is not RenameStatus.DONE
        assert {f.op_id for f in await ow.rows(CloudFile)} == {op_id}
        writes = len(ow.drive.write_calls)
        await ow.tidy_pass()
        assert (await ow.op("retry", op_id)).code == LOST
        await heal(ow)
        assert (await ow.op("retry", op_id)).result is Result.DONE
        assert len(ow.drive.write_calls) == writes
        await assert_replaced(ow, slot, old, new, later)

    async def test_a_rollback_whose_claims_were_not_freed_waits_too(self, ow):
        slot, member, old, new, _ = await ready(ow)

        def lose_new(name, args):
            if name == "move" and args[0] == old.file_id:
                ow.drive.nodes[new.file_id].trashed = True

        ow.drive.on_call = lose_new
        await lose(ow, "cloud_file", f"OLD.id = {old.id} AND OLD.op_id IS NOT NULL AND NEW.op_id IS NULL")
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        ow.drive.on_call = None
        assert (decision.result, decision.code) == (Result.NEEDS_OWNER, LOST)
        assert ow.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"
        writes = len(ow.drive.write_calls)
        await heal(ow)
        assert (await ow.op("retry", (await last_op(ow)).id)).op_state == "rolled_back"
        assert len(ow.drive.write_calls) == writes
        (still,) = await official_of(ow, slot.id)
        assert (still.id, still.op_id) == (old.id, None)


OTHER_WRITES = {
    "the old video's place on the shelf": ("cloud_file", "OLD.id = {old} AND NEW.placement = 'shelf'"),
    "the episode's current version": ("episode_slot", "NEW.active_member_id IS NOT OLD.active_member_id"),
    "the new version's member": ("slot_member", "OLD.file_ref = {new} AND NEW.disposition = 'kept'"),
    "the official name": ("official_target", "NEW.state = 'current'"),
    "the torrent's end": ("torrent", "NEW.renamed_at IS NOT NULL AND OLD.renamed_at IS NULL"),
}


@pytest.mark.parametrize("table,when", OTHER_WRITES.values(), ids=OTHER_WRITES)
async def test_every_write_a_replace_ends_on_stops_it_when_lost(ow, table, when):
    slot, member, old, new, later = await ready(ow)
    await lose(ow, table, when.format(old=old.id, new=new.id))
    decision = await ow.op("replace", slot.id, member.id, slot.version)
    assert (decision.result, decision.code) == (Result.NEEDS_OWNER, LOST)
    op_id, writes = (await last_op(ow)).id, len(ow.drive.write_calls)
    await ow.tidy_pass()
    assert len(ow.drive.write_calls) == writes and not trashes(ow)
    await heal(ow)
    assert (await ow.op("retry", op_id)).result is Result.DONE
    await assert_replaced(ow, slot, old, new, later)


async def test_a_move_that_could_not_be_noted_is_not_sent(ow):
    slot, member, old, new, later = await ready(ow)
    await lose(ow, "ledger_step", "NEW.state = 'sent' AND NEW.to_placement = 'official'")
    decision = await ow.op("replace", slot.id, member.id, slot.version)
    assert (decision.result, decision.code) == (Result.NEEDS_OWNER, LOST)
    into_season = ("move", (new.file_id, ow.folder(SEASON)))
    assert into_season not in ow.drive.write_calls
    await heal(ow)
    assert (await ow.op("retry", (await last_op(ow)).id)).result is Result.DONE
    assert ow.drive.write_calls.count(into_season) == 1
    await assert_replaced(ow, slot, old, new, later)


async def test_a_rollback_that_could_not_be_noted_moves_nothing_on(ow):
    """The old video never goes on to the shelf while the new one is gone."""
    slot, member, old, new, _ = await ready(ow)

    def lose_new(name, args):
        if name == "move" and args[0] == old.file_id:
            ow.drive.nodes[new.file_id].trashed = True

    ow.drive.on_call = lose_new
    await lose(ow, "ledger_op", "NEW.state = 'rolling_back'")
    decision = await ow.op("replace", slot.id, member.id, slot.version)
    ow.drive.on_call = None
    op_id = (await last_op(ow)).id
    assert (decision.result, decision.code) == (Result.NEEDS_OWNER, LOST)
    assert ow.drive.path_of(old.file_id) == f"{INBOX}/ops/{op_id}/recovery/Show S01E03.mkv"
    await heal(ow)
    assert (await ow.op("retry", op_id)).op_state == "rolled_back"
    assert ow.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"


async def test_a_replace_with_every_write_in_place_is_not_stopped(ow):
    slot, member, old, new, later = await ready(ow)
    assert (await ow.op("replace", slot.id, member.id, slot.version)).result is Result.DONE
    await ow.tidy_pass()
    await assert_replaced(ow, slot, old, new, later)


async def test_one_episode_of_a_pack_that_stops_leaves_the_others_done(tmp_path):
    async with ledger_session(tmp_path / "pack.db") as session:
        ow = Packs(session)
        old = {n: SimpleNamespace(file_id=o.file_id) for n, o in (await ow.old_season()).items()}
        attempt_id = await ow.full(await ow.pack())
        slots = {n: (await ow.slot(f"E{n:02d}")).id for n in (1, 2, 3, 4)}
        new = {n: kept(row, "file_id") for row in await ow.ledger(attempt_id) for n in slots
               if row.slot_id == slots[n]}
        await lose(ow, "cloud_file", f"OLD.id = {new[2].id} AND OLD.placement = 'prepared'")
        pack = await ow.the_pack()

        reply = await ow.one("replace", pack, episodes=ow.picks(pack, (1, 2, 3, 4)))

        assert (reply.result.value, reply.code) == ("needs_owner", "partial")
        assert [(d["slot_id"], d["code"]) for d in reply.followups if d["result"] != "done"] == [(slots[2], LOST)]
        for n in (1, 3, 4):
            row = await one(ow, CloudFile, new[n].id)
            assert (row.placement, row.op_id) == (Placement.OFFICIAL, None)
            assert ow.drive.path_of(old[n].file_id) == f"{VERSIONS}/Show S01E{n:02d} - Previous.mkv"
        assert ow.drive.path_of(new[2].file_id) == f"{SEASON}/Show S01E02.mkv"
        assert "/recovery/" in ow.drive.path_of(old[2].file_id) and not trashes(ow)
        (stopped,) = [o for o in await ow.ops() if o.state is OpState.NEEDS_OWNER]
        await heal(ow)
        writes = len(ow.drive.write_calls)
        assert (await ow.op("retry", stopped.id)).result is Result.DONE
        assert {args[0] for _, args in ow.drive.write_calls[writes:]} == {old[2].file_id}
        assert ow.drive.path_of(old[2].file_id) == f"{VERSIONS}/Show S01E02 - Previous.mkv"
        assert await ow.card() == (4, 4)


async def test_one_reject_of_a_dropped_pack_that_stops_leaves_the_others_done(tmp_path):
    async with ledger_session(tmp_path / "drop.db") as session:
        ow = Packs(session)
        await ow.old_season()
        attempt_id = await ow.full(await ow.pack())
        slot_id = (await ow.slot("E02")).id
        new = {row.slot_id: kept(row, "file_id") for row in await ow.ledger(attempt_id)}
        await lose(ow, "cloud_file", f"OLD.id = {new[slot_id].id} AND NEW.placement = 'trash'")

        reply = await ow.one("drop", await ow.the_pack())

        assert (reply.result.value, reply.code) == ("needs_owner", "trash_stopped")
        assert (reply.trashed, reply.stopped) == (len(new) - 1, 1)
        (stopped,) = [o for o in await ow.ops() if o.state is OpState.NEEDS_OWNER]
        assert (stopped.id, stopped.error_code) == ((await one(ow, CloudFile, new[slot_id].id)).op_id, LOST)
        assert {(await one(ow, CloudFile, r.id)).placement for s, r in new.items() if s != slot_id} == {
            Placement.TRASH}
        await heal(ow)
        assert (await ow.op("retry", stopped.id)).result is Result.DONE
        assert (await one(ow, CloudFile, new[slot_id].id)).placement is Placement.TRASH


async def test_a_delete_with_a_lost_record_ends_with_the_retry(ow, deletes):
    torrent, attempt = await ow.placed()
    card = torrent.bangumi_id
    (video,) = [kept(r, "file_id") for r in await ow.ledger(attempt)]
    await lose(ow, "cloud_file", f"OLD.id = {video.id} AND NEW.placement = 'trash'")
    answer = await deletes(card)
    assert answer.status and "Needs you" in answer.msg_en and not await ow.rows(Bangumi, Bangumi.id == card)
    op = await last_op(ow)
    assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, LOST)
    await heal(ow)
    assert (await ow.op("retry", op.id)).result is Result.DONE
    assert trashes(ow) == [(video.file_id,)]
    assert (await one(ow, CloudFile, video.id)).placement is Placement.TRASH


async def test_a_retry_that_could_not_be_noted_never_goes_past_its_step(ow):
    """The old video never goes to the shelf over a step the retry skipped."""
    slot, member, old, new, later = await ready(ow)
    planted = []

    def take_name(name, args):
        if name == "move" and args[0] == old.file_id and not planted:
            planted.append(ow.drive.put_file(ow.folder(VERSIONS), "Show S01E03 - Previous.mkv", size=3))

    ow.drive.on_call = take_name
    decision = await ow.op("replace", slot.id, member.id, slot.version)
    ow.drive.on_call = None
    assert (decision.result, decision.code) == (Result.NEEDS_OWNER, "name_taken")
    op_id, writes = (await last_op(ow)).id, len(ow.drive.write_calls)
    ow.drive.vanish(planted[0])
    await lose(ow, "ledger_step", "OLD.state = 'failed' AND NEW.state = 'sent'")
    again = await ow.op("retry", op_id)
    assert (again.result, again.code) == (Result.NEEDS_OWNER, "name_taken")
    assert (await last_op(ow)).state is OpState.NEEDS_OWNER and len(ow.drive.write_calls) == writes
    await heal(ow)
    assert (await ow.op("retry", op_id)).result is Result.DONE
    await assert_replaced(ow, slot, old, new, later)


async def test_a_subtitle_failure_that_could_not_be_noted_stops_instead_of_trying_for_ever(ow):
    stem = "[A] Show - 03 [1080p]"
    ow.drive.put_file(await ow.drive.ensure_folder(SEASON), "Show S01E03.tc.ass", size=1)
    _, attempt = await ow.single(stem, files={f"{stem}.mkv": (700, "video/x-matroska"),
                                              f"{stem}.tc.ass": (9, "text/x-ass")})
    await lose(ow, "ledger_step", "NEW.state = 'failed'")
    async with asyncio.timeout(10):
        await ow.tidy_attempt(attempt)
    op = await last_op(ow)
    assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, LOST)
    assert ow.names(SEASON).count("Show S01E03.mkv") == 1
    await heal(ow)
    assert (await ow.op("retry", op.id)).result is Result.DONE


async def test_a_stop_that_could_not_be_noted_leaves_its_step_open_for_the_next_pass(ow):
    """A failed step of an op that is not stopped would never run again, and
    the owner would never be asked."""
    slot, member, old, new, later = await ready(ow)
    planted = []

    def take_name(name, args):
        if name == "move" and args[0] == old.file_id and not planted:
            planted.append(ow.drive.put_file(ow.folder(VERSIONS), "Show S01E03 - Previous.mkv", size=3))

    ow.drive.on_call = take_name
    await lose(ow, "ledger_op", "NEW.state = 'needs_owner'")
    decision = await ow.op("replace", slot.id, member.id, slot.version)
    ow.drive.on_call = None
    assert decision.result is Result.WAITING
    writes = len(ow.drive.write_calls)
    await ow.executor.recover_running_ops()
    assert (await last_op(ow)).state is OpState.PLACED and len(ow.drive.write_calls) == writes
    await heal(ow)
    ow.drive.vanish(planted[0])
    await ow.executor.recover_running_ops()
    assert (await last_op(ow)).state is OpState.COMMITTED
    await assert_replaced(ow, slot, old, new, later)
