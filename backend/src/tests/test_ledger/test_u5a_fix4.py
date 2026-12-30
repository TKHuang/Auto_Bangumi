"""Regressions of the fourth U5a review round (2026-12-04): no write of a
file is sent while an earlier one may still land.

PikPak's ``batchMove`` answers at once, moves by file ID in the background
and promises no order (``u2-pikpak-contract.md``). The ledger sent a move
again whenever a pass read the file still where it was, so two writes of
one file could be in flight; if the earlier landed after a later step, by
file ID, it took the file out of where the ledger had put it: a committed
official video back into ``prepared/`` (Sol R4, Verify R4), or a rolled
back release into the Season folder beside the old video. ``Moves`` keeps
every write the drive accepted and lands each later by file ID, with or
without a check of the folder it was sent from; every order ends the same
now, because there is only ever one.

A write stays open (``Writes.open``) until the drive refused it, it never
left (``WriteNotSent``), a read shows it landed or the file is gone: an
accepted write, a lost answer and a crash at the send all wait, sending
nothing, and after ``PASSES_FOR_OWNER`` passes the op stops for the owner
(``write_unconfirmed``), who may only retry, which reads it again. Since
the fifth round (``test_u5a_fix5.py``) a landing read after that stop is
no proof (the owner may have moved the file there): the op stays stopped,
nothing sent, and the late landing moves nothing the ledger relies on."""

from __future__ import annotations

from contextlib import asynccontextmanager
from functools import partial

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from module.concurrency.mutation import checked_entry, downloader_lane
from module.domain.ledger_states import FileKind, StepState
from module.domain.stop_record import WRITE_UNCONFIRMED
from module.scheduler.jobs import rename
from module.services import ledger_runtime
from module.services.downloader.cloud_drive import DriveError, WriteOutcomeUnknown
from module.services.ledger_executor import PASSES_FOR_OWNER
from tests.fake_drive import Crash
from tests.ledger_ops_helpers import Owner
from tests.test_ledger import test_u5a_api
from tests.test_ledger.test_rc01_rc14_u5a import official_of, waiting_release
from tests.test_ledger.test_u5a_api import episodes
from tests.test_ledger.test_u5a_fix1 import act
from tests.tidy_helpers import SEASON

ow = test_u5a_api.ow
api = test_u5a_api.api
NAME = "Show S01E03.mkv"
SUFFIXED = "Show S01E03(1).mkv"
REPLAYS = ("fifo", "late_source_check", "late_id_only")


class Moves:
    """Every move ``delay`` picks is accepted and kept; ``land`` lands the
    oldest by file ID, wherever the file is then, or (``source_checked``)
    only while it is still in the folder it was sent from."""

    def __init__(self, owner, monkeypatch, delay):
        self.owner = owner
        self.original = owner.drive.move
        self.pending = []
        self.sent = []

        async def move(file_id, target):
            if delay(file_id, target):
                self.sent.append((file_id, target))
                self.pending.append((file_id, owner.drive.nodes[file_id].parent_id, target))
                return
            await self.original(file_id, target)

        monkeypatch.setattr(owner.drive, "move", move)

    async def land(self, *, source_checked: bool):
        file_id, source, target = self.pending.pop(0)
        with checked_entry("an accepted move lands"):
            async with downloader_lane():
                if not source_checked or self.owner.drive.nodes[file_id].parent_id == source:
                    await self.original(file_id, target)


@pytest.fixture
async def job(ow, monkeypatch):
    """The scheduled ``rename_job`` with its ledger branch as written, on
    the test session and FakeDrive; settle reads run without waiting."""

    @asynccontextmanager
    async def session():
        yield ow.session

    make_tidy = ledger_runtime.tidy_service

    def tidy(*args, **kwargs):
        result = make_tidy(*args, **kwargs)
        result.executor.sleep = ow._sleep
        return result

    monkeypatch.setattr(rename, "AsyncSessionLocal", session)
    monkeypatch.setattr(rename, "ledger_tick", partial(ledger_runtime.ledger_tick, drive=ow.drive))
    monkeypatch.setattr(ledger_runtime, "tidy_service", tidy)

    async def tick():
        with checked_entry("test:rename_job"):
            await rename.rename_job()

    return tick


async def scenario(ow):
    _, _, attempt, slot, _ = await waiting_release(ow)
    old = (await official_of(ow, slot.id))[0].file_id
    new = next(row.file_id for row in await ow.ledger(attempt) if row.kind is FileKind.VIDEO)
    return slot.id, old, new, ow.folder(SEASON)


async def replace(api):
    shown = (await episodes(api))["E03"]
    return await act(api, shown, "replace", shown["awaiting"][0])


async def attention(api):
    return (await api.get("/api/v1/ledger/attention")).json()["ops"]


async def owner_action(api, op_id, verb):
    return await api.post(f"/api/v1/ledger/ops/{op_id}/{verb}")


def videos(ow):
    return [name for name in ow.names(SEASON) if name.endswith(".mkv")]


# The two R4 probes, each in every landing order


@pytest.mark.parametrize("replay", REPLAYS)
async def test_an_official_move_in_flight_is_sent_once_and_its_rollback_leaves_nothing_to_land(
        ow, api, job, monkeypatch, replay):
    slot_id, old, new, season = await scenario(ow)
    inbox = ow.drive.nodes[new].parent_id
    original_name = ow.drive.nodes[new].name
    moves = Moves(ow, monkeypatch, lambda f, to: (f, to) == (new, season))
    answer = await replace(api)
    assert (answer.status_code, answer.json()["op_state"]) == (202, "running")
    op_id = answer.json()["op_id"]
    await job()
    assert len(moves.pending) == 1, "the official move was sent again while the first may still land"
    stranger = ow.drive.put_file(season, NAME, size=27)
    if replay == "fifo":
        await moves.land(source_checked=True)
    else:
        for _ in range(PASSES_FOR_OWNER):
            await job()
        (item,) = await attention(api)
        assert (item["error_code"], item["actions"]) == (WRITE_UNCONFIRMED, ["retry"])
        for verb in ("rollback", "restore"):
            denied = await owner_action(api, op_id, verb)
            assert (denied.status_code, denied.json()["code"]) == (422, "write_in_flight")
        await moves.land(source_checked=replay == "late_source_check")
        before = len(ow.drive.write_calls)
        retry = await owner_action(api, op_id, "retry")
        assert (retry.status_code, retry.json()["code"]) == (202, WRITE_UNCONFIRMED)
        await job()
        (item,) = await attention(api)
        assert (item["error_code"], item["actions"]) == (WRITE_UNCONFIRMED, ["retry"])
        assert ow.drive.write_calls[before:] == [] and moves.pending == [] and len(moves.sent) == 1
        assert ow.drive.path_of(new) == f"{SEASON}/{SUFFIXED}"
        assert "/recovery/" in ow.drive.path_of(old)
        denied = await owner_action(api, op_id, "rollback")
        assert (denied.status_code, denied.json()["code"]) == (422, "write_in_flight")
        return
    await job()
    (item,) = await attention(api)
    assert item["error_code"] == "name_taken" and "rollback" in item["actions"]
    assert ow.drive.path_of(new) == f"{SEASON}/{SUFFIXED}"
    assert "/recovery/" in ow.drive.path_of(old)
    ow.drive.vanish(stranger)
    rollback = await owner_action(api, op_id, "rollback")
    assert (rollback.status_code, rollback.json()["op_state"]) == (200, "rolled_back")
    await job()
    assert moves.pending == [] and len(moves.sent) == 1
    assert (await official_of(ow, slot_id))[0].file_id == old
    assert await attention(api) == []
    assert videos(ow) == [NAME] and original_name not in ow.names(SEASON)
    assert ow.drive.path_of(old) == f"{SEASON}/{NAME}"
    assert ow.drive.nodes[new].parent_id == inbox


@pytest.mark.parametrize("replay", REPLAYS)
async def test_a_hop_into_prepared_in_flight_is_sent_once_and_the_commit_stays(ow, api, job, monkeypatch, replay):
    slot_id, old, new, season = await scenario(ow)
    moves = Moves(ow, monkeypatch, lambda f, to: f == new and ow.drive.path_of(to).endswith("/prepared"))
    answer = await replace(api)
    assert (answer.status_code, answer.json()["op_state"]) == (202, "running")
    op_id = answer.json()["op_id"]
    await job()
    assert len(moves.pending) == 1, "the hop was sent again while the first may still land"
    assert (await ow.ops())[-1].state.value == "running"
    assert ow.drive.path_of(old) == f"{SEASON}/{NAME}", "the old video left before the new one was in prepared/"
    if replay == "fifo":
        await moves.land(source_checked=True)
        await job()
    else:
        for _ in range(PASSES_FOR_OWNER):
            await job()
        (item,) = await attention(api)
        assert (item["error_code"], item["actions"]) == (WRITE_UNCONFIRMED, ["retry"])
        await moves.land(source_checked=replay == "late_source_check")
        await job()
        retry = await owner_action(api, op_id, "retry")
        assert (retry.status_code, retry.json()["code"]) == (202, WRITE_UNCONFIRMED)
        assert moves.pending == [] and len(moves.sent) == 1
        assert ow.drive.path_of(old) == f"{SEASON}/{NAME}", "the old video plays while the op waits"
        assert "/prepared/" in ow.drive.path_of(new)
        assert (await official_of(ow, slot_id))[0].file_id == old
        return
    await job()
    assert (await ow.ops())[-1].state.value == "committed"
    assert moves.pending == [] and len(moves.sent) == 1
    (video,) = await official_of(ow, slot_id)
    assert video.file_id == new and video.seen_parent_id == season
    assert await attention(api) == []
    assert ow.drive.path_of(new) == f"{SEASON}/{NAME}"
    assert ow.drive.path_of(old).startswith(f"{SEASON}/.versions/")


# Accepted, answer lost, crash at the send, refused, never sent


@pytest.mark.parametrize("answer", ["accepted", "answer_lost"])
async def test_an_official_move_that_lands_late_is_waited_for_and_never_sent_again(ow, api, job, monkeypatch, answer):
    slot_id, old, new, season = await scenario(ow)
    original = ow.drive.move
    refused = []

    async def move(file_id, parent):
        if (file_id, parent) != (new, season):
            return await original(file_id, parent)
        if ow.drive.late_moves(new) or ow.drive.path_of(new).startswith(SEASON):
            refused.append(parent)
            raise DriveError("HTTP 403 refusing a later write")
        ow.drive.move_lag = 50
        try:
            await original(file_id, parent)
        finally:
            ow.drive.move_lag = 0
        if answer == "answer_lost":
            raise WriteOutcomeUnknown("HTTP 408 after accepting the move")

    monkeypatch.setattr(ow.drive, "move", move)
    response = await replace(api)
    op_id = response.json()["op_id"]
    for _ in range(PASSES_FOR_OWNER - 2):
        await job()
    assert (await ow.ops())[-1].state.value == "running"
    ow.drive.land_now(new)
    await job()
    assert (await ow.ops())[-1].state.value == "committed"
    assert refused == [] and ow.drive.overlapping_writes == []
    assert (await official_of(ow, slot_id))[0].file_id == new
    assert ow.drive.path_of(new) == f"{SEASON}/{NAME}"
    assert ow.drive.path_of(old).startswith(f"{SEASON}/.versions/")
    assert (await owner_action(api, op_id, "retry")).json()["code"] == "op_not_waiting"


@pytest.mark.parametrize("stage", ["hop", "official"])
async def test_a_crash_after_a_write_was_sent_reads_it_back_and_never_sends_it_again(ow, api, monkeypatch, stage):
    slot_id, old, new, season = await scenario(ow)
    original = ow.drive.move
    sends = []

    def picked(file_id, parent):
        if file_id != new:
            return False
        return parent == season if stage == "official" else ow.drive.path_of(parent).endswith("/prepared")

    async def move(file_id, parent):
        if not picked(file_id, parent):
            return await original(file_id, parent)
        sends.append(parent)
        ow.drive.move_lag = 50
        ow.drive.crash_after(1)
        try:
            await original(file_id, parent)
        finally:
            ow.drive.move_lag = 0

    monkeypatch.setattr(ow.drive, "move", move)
    view = (await episodes(api))["E03"]
    old_session = ow.session
    with pytest.raises(Crash):
        await act(api, view, "replace", view["awaiting"][0])
    await old_session.rollback()
    async with async_sessionmaker(old_session.bind, expire_on_commit=False)() as session:
        restarted = Owner(session, drive=ow.drive)
        ow.session = session
        try:
            for _ in range(PASSES_FOR_OWNER - 1):
                await restarted.tidy_pass()
            assert (await restarted.ops())[-1].state.value == "running"
            ow.drive.land_now(new)
            await restarted.tidy_pass()
            assert (await restarted.ops())[-1].state.value == "committed"
            assert len(sends) == 1 and ow.drive.overlapping_writes == []
            assert (await official_of(restarted, slot_id))[0].file_id == new
            assert ow.drive.path_of(new) == f"{SEASON}/{NAME}"
            assert ow.drive.path_of(old).startswith(f"{SEASON}/.versions/")
        finally:
            ow.session = old_session


async def test_a_crash_at_the_send_boundary_stops_for_a_retry_and_the_owners_own_move_is_no_proof(
        ow, api, monkeypatch):
    slot_id, old, new, season = await scenario(ow)
    original = ow.drive.move
    sends = []

    async def move(file_id, parent):
        if (file_id, parent) != (new, season):
            return await original(file_id, parent)
        sends.append(parent)
        raise Crash("the process stopped before the move left")

    monkeypatch.setattr(ow.drive, "move", move)
    view = (await episodes(api))["E03"]
    old_session = ow.session
    with pytest.raises(Crash):
        await act(api, view, "replace", view["awaiting"][0])
    await old_session.rollback()
    async with async_sessionmaker(old_session.bind, expire_on_commit=False)() as session:
        restarted = Owner(session, drive=ow.drive)
        ow.session = session
        try:
            op_id = (await restarted.ops())[-1].id
            for _ in range(PASSES_FOR_OWNER - 1):
                await restarted.tidy_pass()
                assert (await restarted.ops())[-1].state.value == "running"
            await restarted.tidy_pass()
            op = (await restarted.ops())[-1]
            assert (op.state.value, op.error_code) == ("needs_owner", WRITE_UNCONFIRMED)
            (official,) = [s for s in await restarted.steps(op_id) if s.state is StepState.SENT]
            assert f"open=?move:{season}@" in official.detail, "a stop takes the landing read's proof away"
            assert all(s.compensates is None for s in await restarted.steps(op_id))
            (item,) = await attention(api)
            assert (item["op_id"], item["actions"]) == (op_id, ["retry"])
            for verb in ("rollback", "restore"):
                denied = await owner_action(api, op_id, verb)
                assert (denied.status_code, denied.json()["code"]) == (422, "write_in_flight")
            before = len(ow.drive.write_calls)
            retry = await owner_action(api, op_id, "retry")
            assert (retry.status_code, retry.json()["code"]) == (202, WRITE_UNCONFIRMED)
            assert ow.drive.write_calls[before:] == [] and sends == [season]
            assert "/recovery/" in ow.drive.path_of(old)
            with checked_entry("the owner moves the release where the ledger was taking it"):
                async with downloader_lane():
                    await original(new, season)
                    await ow.drive.rename(new, NAME)
            before = len(ow.drive.write_calls)
            retry = await owner_action(api, op_id, "retry")
            assert (retry.status_code, retry.json()["code"]) == (202, WRITE_UNCONFIRMED)
            assert ow.drive.write_calls[before:] == [] and sends == [season]
            assert "/recovery/" in ow.drive.path_of(old)
        finally:
            ow.session = old_session


async def test_a_move_that_never_left_is_sent_again_and_rolls_nothing_back(ow, api, job):
    slot_id, old, new, season = await scenario(ow)
    unsent = []

    def never_left(name, args):
        if name == "move" and args == (new, season) and not unsent:
            unsent.append(args)
            ow.drive.fail_next_write("unsent")

    ow.drive.on_call = never_left
    response = await replace(api)
    assert (response.status_code, response.json()["op_state"]) == (202, "running")
    await job()
    assert (await ow.ops())[-1].state.value == "committed"
    assert [args for name, args in ow.drive.write_calls if name == "move" and args == (new, season)] == [
        (new, season), (new, season)]
    assert (await official_of(ow, slot_id))[0].file_id == new
    assert ow.drive.path_of(old).startswith(f"{SEASON}/.versions/")


async def test_a_write_not_landed_stops_for_the_owner_and_a_landing_after_the_stop_is_no_proof(
        ow, api, job, monkeypatch):
    slot_id, old, new, season = await scenario(ow)
    moves = Moves(ow, monkeypatch, lambda f, to: (f, to) == (new, season))
    answer = await replace(api)
    op_id = answer.json()["op_id"]
    for _ in range(PASSES_FOR_OWNER):
        await job()
    (item,) = await attention(api)
    assert (item["error_code"], item["actions"], item["placed"]) == (WRITE_UNCONFIRMED, ["retry"], False)
    assert "may still land" in item["error_detail"]
    for _ in range(2):
        await job()
    assert len(moves.sent) == 1 and "/recovery/" in ow.drive.path_of(old)
    retry = await owner_action(api, op_id, "retry")
    assert (retry.status_code, retry.json()["code"]) == (202, WRITE_UNCONFIRMED)
    assert len(moves.sent) == 1, "the owner's retry reads, it never sends again"
    await moves.land(source_checked=False)
    await job()
    (item,) = await attention(api)
    assert (item["error_code"], item["actions"]) == (WRITE_UNCONFIRMED, ["retry"])
    assert len(moves.sent) == 1 and moves.pending == []
    assert "/recovery/" in ow.drive.path_of(old)
    assert ow.drive.path_of(new) == f"{SEASON}/{NAME}"
