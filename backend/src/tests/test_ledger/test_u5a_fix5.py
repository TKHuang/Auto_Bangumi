"""Regressions of the fifth U5a review round (2026-12-05): what proves that
a write in flight can move its file no more.

Round 4 kept one write per file open, but two paths still let a write
PikPak may run close: ``PikPakDrive._write`` logged in again and sent the
write a second time after a 5xx whose body said ``unauthenticated``, and
took a connection error of that second attempt for "never sent" (Sol R5,
Verify R5); and a read of the file where the write goes closed it even when
the owner had put it there, after the op stopped for them (Sol R5, Verify
R5) or in a ledger from before writes were kept open (``*``), where two
writes may be queued. PikPak moves by file ID whenever it runs a write, so
each of those left a queued move that took a committed video back out of
the Season folder, or put a rolled back one in beside the old.

Now a write goes on the wire once, and a read where it goes closes it only
while that read is proof: the write is known to have gone out once, its op
was not stopped for the owner with it open, and no read caught the file
somewhere else meanwhile. Otherwise only the file gone for good closes it;
the op waits ``write_unconfirmed`` and nothing of the file moves."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry, downloader_lane, serialized
from module.domain.ledger_states import StepState
from module.domain.models.ledger import LedgerStep
from module.domain.stop_record import WRITE_UNCONFIRMED
from module.services.downloader.cloud_drive import (
    DriveError,
    WriteNotSent,
    WriteOutcomeUnknown,
    WriteUnauthorized,
)
from module.services.downloader.pikpak.drive import PikPakDrive
from module.services.ledger_executor import PASSES_FOR_OWNER
from tests.test_ledger.test_rc01_rc14_u5a import official_of
from tests.test_ledger.test_u5a_api import episodes, two_waiting
from tests.test_ledger.test_u5a_fix1 import act
from tests.test_ledger.test_u5a_fix4 import (
    NAME,
    Moves,
    api,
    attention,
    job,
    ow,
    owner_action,
    replace,
    scenario,
    videos,
)
from tests.tidy_helpers import SEASON

__all__ = ["api", "job", "ow"]


class _Session:
    def __init__(self, client):
        self.client = SimpleNamespace(PIKPAK_API_HOST="pikpak.invalid", httpx_client=client, get_headers=dict)
        self.recoveries = 0

    async def ensure_valid_token(self):
        return None

    async def recover_revoked_session(self, _error):
        self.recoveries += 1


def _wire(first, requests, on_request=None):
    async def handle(request):
        requests.append(request)
        if on_request is not None:
            await on_request(len(requests))
        if len(requests) > 1:
            return httpx.Response(200, json={"task_id": "again"})
        if isinstance(first, Exception):
            raise first
        status, body = first
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


async def _hop_stopped(ow, api, job, monkeypatch):
    slot_id, old, new, season = await scenario(ow)
    moves = Moves(ow, monkeypatch, lambda f, to: f == new and ow.drive.path_of(to).endswith("/prepared"))
    op_id = (await replace(api)).json()["op_id"]
    for _ in range(PASSES_FOR_OWNER):
        await job()
    (item,) = await attention(api)
    assert (item["error_code"], item["actions"]) == (WRITE_UNCONFIRMED, ["retry"])
    return slot_id, old, new, op_id, moves


async def _owner_moves(ow, moves, file_id, folder):
    with checked_entry("the owner moves the file in PikPak"):
        async with downloader_lane():
            await moves.original(file_id, folder)


async def _plant(ow, step_id, detail):
    with checked_entry("a step as an earlier executor left it"):
        async with serialized(ow.session):
            await ow.session.execute(update(LedgerStep).where(LedgerStep.id == step_id).values(detail=detail))
            await ow.session.commit()


async def _still_stopped(ow, api, job, op_id):
    before = len(ow.drive.write_calls)
    await job()
    retry = await owner_action(api, op_id, "retry")
    assert (retry.status_code, retry.json()["code"]) == (202, WRITE_UNCONFIRMED)
    for verb in ("rollback", "restore"):
        denied = await owner_action(api, op_id, verb)
        assert (denied.status_code, denied.json()["code"]) == (422, "write_in_flight")
    assert ow.drive.write_calls[before:] == [], "nothing of the file is sent while its write is unproven"


# The transport: one write, one request


@pytest.mark.parametrize(("first", "kind", "recoveries"), [
    ((500, {"error": "unauthenticated"}), WriteOutcomeUnknown, 0),
    ((503, {"error": "unauthenticated", "error_description": "please re-login"}), WriteOutcomeUnknown, 0),
    ((408, {"error": "request_timeout"}), WriteOutcomeUnknown, 0),
    ((401, {"error": "unauthenticated", "error_description": "please re-login"}), WriteUnauthorized, 1),
    ((401, {"error": "permission_denied"}), WriteUnauthorized, 0),
    ((403, {"error": "permission_denied"}), DriveError, 0),
    (httpx.ReadTimeout("answer lost"), WriteOutcomeUnknown, 0),
    (httpx.ConnectError("no connection"), WriteNotSent, 0),
], ids=["500_revoked", "503_revoked", "408", "401_revoked", "401", "403", "read_timeout", "connect"])
async def test_a_write_goes_on_the_wire_once_whatever_it_answers(first, kind, recoveries):
    requests = []
    async with _wire(first, requests) as client:
        session = _Session(client)
        drive = PikPakDrive(session, account_key="pikpak:offline")
        with checked_entry("one move"), pytest.raises(DriveError) as raised:
            async with downloader_lane():
                await drive.move("F1", "D1")
    assert type(raised.value) is kind
    assert len(requests) == 1 and requests[0].url.path.endswith("files:batchMove")
    assert session.recoveries == recoveries


async def test_a_read_still_logs_in_again_and_reads_once_more():
    requests = []
    async with _wire((400, {"error": "invalid_grant", "error_description": "invalid refresh token"}),
                     requests) as client:
        session = _Session(client)
        drive = PikPakDrive(session, account_key="pikpak:offline")
        with checked_entry("one read"):
            await drive.stat("F1")
    assert (len(requests), session.recoveries) == (2, 1)


@pytest.mark.parametrize("lands", ["before_the_stop", "after_the_stop"])
async def test_a_500_that_took_the_official_move_is_never_taken_for_unsent(ow, api, job, monkeypatch, lands):
    """Sol R5: PikPak queued the move and answered 500 ``unauthenticated``;
    the second attempt would have failed to connect, and the ledger closed
    the first as never sent. Now the move went out once and stays open."""
    slot_id, old, new, season = await scenario(ow)
    moves = Moves(ow, monkeypatch, lambda f, to: (f, to) == (new, season))
    queue = ow.drive.move
    requests = []

    async def accept(count):
        if count == 1:
            await queue(new, season)

    async with _wire((500, {"error": "unauthenticated"}), requests, accept) as client:
        drive = PikPakDrive(_Session(client), account_key=ow.drive.account_key)

        async def move(file_id, to):
            if (file_id, to) == (new, season):
                return await drive.move(file_id, to)
            return await queue(file_id, to)

        monkeypatch.setattr(ow.drive, "move", move)
        op_id = (await replace(api)).json()["op_id"]
        (official,) = [s for s in await ow.steps(op_id) if s.state is StepState.SENT]
        assert f"open=move:{season}@" in official.detail
        if lands == "before_the_stop":
            await job()
            await moves.land(source_checked=False)
            await job()
            assert (await ow.ops())[-1].state.value == "committed"
            assert (await official_of(ow, slot_id))[0].file_id == new
            assert ow.drive.path_of(old).startswith(f"{SEASON}/.versions/")
        else:
            for _ in range(PASSES_FOR_OWNER + 1):
                await job()
            await moves.land(source_checked=False)
            await _still_stopped(ow, api, job, op_id)
            assert "/recovery/" in ow.drive.path_of(old)
    assert len(requests) == 1 and moves.pending == []
    assert videos(ow) == [NAME] and ow.drive.path_of(new) == f"{SEASON}/{NAME}"


async def test_a_401_applied_nothing_and_the_move_goes_on_the_next_pass(ow, api, job, monkeypatch):
    slot_id, old, new, season = await scenario(ow)
    original = ow.drive.move
    calls = []

    async def move(file_id, to):
        if (file_id, to) == (new, season):
            calls.append(to)
            if len(calls) == 1:
                raise WriteUnauthorized("PikPak POST files:batchMove: HTTP 401 unauthenticated; not sent again")
        await original(file_id, to)

    monkeypatch.setattr(ow.drive, "move", move)
    answer = await replace(api)
    assert (answer.status_code, answer.json()["op_state"]) == (202, "running")
    await job()
    assert (await ow.ops())[-1].state.value == "committed"
    assert calls == [season, season]
    assert (await official_of(ow, slot_id))[0].file_id == new
    assert ow.drive.path_of(old).startswith(f"{SEASON}/.versions/")


# A read where the write goes is proof only while nothing else moved the file


@pytest.mark.parametrize("then", ["tick", "retry"])
async def test_the_owners_move_to_where_a_stopped_hop_goes_is_no_proof(ow, api, job, monkeypatch, then):
    """Sol R5, Verify R5: the owner put the release in ``prepared/`` after
    the op stopped; the ledger committed, and the hop PikPak still held took
    the official video back out of the Season folder."""
    slot_id, old, new, op_id, moves = await _hop_stopped(ow, api, job, monkeypatch)
    (_, _, prepared) = moves.pending[0]
    await _owner_moves(ow, moves, new, prepared)
    if then == "tick":
        await job()
    await _still_stopped(ow, api, job, op_id)
    assert ow.drive.path_of(old) == f"{SEASON}/{NAME}", "the old video keeps playing"
    await moves.land(source_checked=False)
    await _still_stopped(ow, api, job, op_id)
    assert videos(ow) == [NAME] and ow.drive.path_of(old) == f"{SEASON}/{NAME}"
    assert (await official_of(ow, slot_id))[0].file_id == old
    assert len(moves.sent) == 1 and moves.pending == []


async def test_a_file_caught_astray_makes_its_later_landing_read_no_proof(ow, api, job, monkeypatch):
    slot_id, old, new, season = await scenario(ow)
    moves = Moves(ow, monkeypatch, lambda f, to: f == new and ow.drive.path_of(to).endswith("/prepared"))
    op_id = (await replace(api)).json()["op_id"]
    (_, _, prepared) = moves.pending[0]
    away = ow.drive.put_folder("", "Personal")
    await _owner_moves(ow, moves, new, away)
    await job()
    (hop,) = [s for s in await ow.steps(op_id) if s.state is StepState.SENT]
    assert f"open=?move:{prepared}@" in hop.detail
    await _owner_moves(ow, moves, new, prepared)
    for _ in range(PASSES_FOR_OWNER):
        await job()
    (item,) = await attention(api)
    assert item["error_code"] == WRITE_UNCONFIRMED and "neither the write nor the folder" in item["error_detail"]
    await moves.land(source_checked=False)
    await _still_stopped(ow, api, job, op_id)
    assert ow.drive.path_of(old) == f"{SEASON}/{NAME}" and videos(ow) == [NAME]
    assert (await official_of(ow, slot_id))[0].file_id == old


async def test_a_file_gone_for_good_closes_an_unproven_write_and_the_tick_goes_on(ow, api, job, monkeypatch):
    slot_id, old, new, op_id, moves = await _hop_stopped(ow, api, job, monkeypatch)
    await job()
    assert (await ow.ops())[-1].error_code == WRITE_UNCONFIRMED
    ow.drive.vanish(new)
    await job()
    (item,) = await attention(api)
    assert (item["op_id"], item["error_code"]) == (op_id, "file_lost")
    assert ow.drive.path_of(old) == f"{SEASON}/{NAME}"
    assert (await official_of(ow, slot_id))[0].file_id == old
    assert len(moves.sent) == 1


# A ledger from before: any number of writes may be queued


@pytest.mark.parametrize("shape", ["legacy", "before_one_request"])
@pytest.mark.parametrize("segment", ["hop", "official"])
async def test_an_earlier_executors_sent_step_never_closes_by_a_read(ow, api, job, monkeypatch, shape, segment):
    """Sol R5, Verify R5: a ``sent`` step from before round 4 (no ``open=``)
    may stand for two accepted moves; one landing closed it, the op (or the
    next one) went on, and the second took the file out again. A step from
    round 4 (no ``@``) may hide a resend by the transport."""
    slot_id, old, new, season = await scenario(ow)

    def picked(f, to):
        return f == new and (to == season if segment == "official" else ow.drive.path_of(to).endswith("/prepared"))

    moves = Moves(ow, monkeypatch, picked)
    op_id = (await replace(api)).json()["op_id"]
    (pending,) = moves.pending
    moves.pending.append(pending)
    to = pending[2]
    (sent,) = [s for s in await ow.steps(op_id) if s.state is StepState.SENT]
    await _plant(ow, sent.id, f"may_land=move:{to}" + ("" if shape == "legacy" else f"; open=move:{to}"))
    await moves.land(source_checked=False)
    for _ in range(PASSES_FOR_OWNER):
        await job()
    (item,) = await attention(api)
    assert item["error_code"] == WRITE_UNCONFIRMED and "before each write went out once" in item["error_detail"]
    shown = (await episodes(api))["E03"]
    if shown["shelf"]:
        switched = await act(api, shown, "switch", shown["shelf"][0])
        assert switched.status_code in (409, 422)
    await moves.land(source_checked=False)
    await _still_stopped(ow, api, job, op_id)
    assert len(videos(ow)) <= 1 and moves.pending == []
    if segment == "hop":
        assert ow.drive.path_of(old) == f"{SEASON}/{NAME}"
        assert (await official_of(ow, slot_id))[0].file_id == old


# The lock is the file's and its op's: another episode goes on


async def test_another_episode_goes_on_while_one_waits_unproven(ow, api, job, monkeypatch):
    await two_waiting(ow)
    shown = await episodes(api)
    e3, e4 = shown["E03"], shown["E04"]
    new3 = e3["awaiting"][0]["file"]["file_id"]
    new4 = e4["awaiting"][0]["file"]["file_id"]
    season = ow.folder(SEASON)
    moves = Moves(ow, monkeypatch, lambda f, to: (f, to) == (new3, season))
    first = await act(api, e3, "replace", e3["awaiting"][0])
    for _ in range(PASSES_FOR_OWNER):
        await job()
    (item,) = await attention(api)
    assert (item["op_id"], item["error_code"]) == (first.json()["op_id"], WRITE_UNCONFIRMED)
    again = await act(api, (await episodes(api))["E03"], "replace", e3["awaiting"][0])
    assert again.status_code in (409, 422)
    other = await act(api, (await episodes(api))["E04"], "replace", e4["awaiting"][0])
    assert (other.status_code, other.json()["op_state"]) == (200, "committed")
    assert (await episodes(api))["E04"]["active"]["file"]["file_id"] == new4
    assert moves.sent == [(new3, season)]
