"""Regressions of the third U5a review round (2026-12-04): two daily
problems, each reproduced by two independent probes.

P1-C ``retry-subtitles`` judges each subtitle a committed op failed to move
by the episode's official video now and the ledger's file IDs: after a
switch back it never installs the other cut's subtitle nor shelves the
official cut's own, it finishes the official cut's subtitle a switch left in
an earlier op's ``prepared/``, and it answers ``done`` only once nothing is
left pending. P1-E a refusal of one segment of a step (a hop, a rename, a
move) whose earlier segments were read back stops the op for the owner at
once, in ``placed`` and ``rolling_back`` too; a step whose earlier write of
the refused segment may still land never compensates, stops for the owner
after ``REFUSALS_FOR_OWNER`` refusals in a row, and is never rolled back by
the owner while that write may land."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from module.domain.ledger_states import FileKind, Placement, StepState
from module.services.downloader.cloud_drive import DriveError
from module.services.ledger_executor import REFUSALS_FOR_OWNER, WRITES_MAY_LAND
from tests.fake_drive import Crash
from tests.ledger_ops_helpers import Owner
from tests.test_ledger import test_u5a_api
from tests.test_ledger.test_rc01_rc14_u5a import official_of, waiting_release
from tests.test_ledger.test_u5a_api import episodes
from tests.test_ledger.test_u5a_fix1 import act
from tests.test_ledger.test_u5a_fix2 import cuts, row_of
from tests.tidy_helpers import SEASON

ow = test_u5a_api.ow
api = test_u5a_api.api

ATTENTION = "/api/v1/ledger/attention"


async def switch(api):
    slot = (await episodes(api))["E03"]
    answer = await act(api, slot, "switch", slot["shelf"][0])
    assert (answer.status_code, answer.json()["op_state"]) == (200, "committed"), answer.json()
    return slot["slot_id"]


async def attention(api, field):
    return (await api.get(ATTENTION)).json()[field]


async def retry_subtitles(api, slot_id):
    return await api.post(f"/api/v1/ledger/episodes/{slot_id}/retry-subtitles")


def refusing(ow, monkeypatch, refused):
    original = ow.drive.move

    async def move(file_id, parent):
        if refused(file_id, parent):
            raise DriveError("HTTP 403 refusing this move")
        await original(file_id, parent)

    monkeypatch.setattr(ow.drive, "move", move)
    return original


# P1-C


async def test_retry_after_switching_back_never_installs_the_other_cuts_subtitle(ow, api, monkeypatch):
    _, attempt = await ow.placed("[A] Show - 03", files=cuts(3))
    tv = row_of(await ow.ledger(attempt), "03 [TV].tc.ass").file_id
    inbox = ow.drive.path_of(tv)
    original = refusing(ow, monkeypatch, lambda file_id, _: file_id == tv)
    slot_id = await switch(api)
    assert ow.drive.path_of(tv) == inbox and await attention(api, "subtitles")
    monkeypatch.setattr(ow.drive, "move", original)
    await switch(api)
    assert (await episodes(api))["E03"]["active"]["edition_kind"] == "uncensored"
    assert await attention(api, "subtitles") == []
    before = len(ow.drive.write_calls)
    answer = await retry_subtitles(api, slot_id)
    assert (answer.status_code, answer.json()["code"]) == (422, "nothing_to_retry")
    assert ow.drive.write_calls[before:] == [] and ow.drive.path_of(tv) == inbox
    await switch(api)
    assert ow.drive.path_of(tv) == f"{SEASON}/Show S01E03.tc.ass"


async def test_retry_after_switching_back_keeps_the_official_cuts_own_subtitle(ow, api, monkeypatch):
    files = {**cuts(3, "sc"), "Uncensored/[A] Show - 03 [Uncensored].tc.ass": (13, "text/plain")}
    _, attempt = await ow.placed("[A] Show - 03", files=files)
    unc = row_of(await ow.ledger(attempt), "03 [Uncensored].tc.ass").file_id
    official = ow.drive.path_of(unc)
    original = refusing(ow, monkeypatch, lambda file_id, _: file_id == unc)
    slot_id = await switch(api)
    assert ow.drive.path_of(unc) == official and await attention(api, "subtitles")
    monkeypatch.setattr(ow.drive, "move", original)
    await switch(api)
    assert await attention(api, "subtitles") == []
    answer = await retry_subtitles(api, slot_id)
    assert (answer.status_code, answer.json()["code"]) == (422, "nothing_to_retry")
    assert ow.drive.path_of(unc) == official


async def test_retry_finishes_the_official_cuts_subtitle_a_switch_left_in_prepared(ow, api, monkeypatch):
    files = {**cuts(3, uncensored_subtitle=True), "[A] Show - 03.sc.ass": (18, "text/plain")}
    _, attempt = await ow.placed("[A] Show - 03", files=files)
    rows = await ow.ledger(attempt)
    unc, tv = (row_of(rows, f"03 [{cut}].tc.ass").file_id for cut in ("Uncensored", "TV"))
    shared = row_of(rows, "Show - 03.sc.ass").file_id
    manual = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.en.ass", size=17)
    await switch(api)
    await switch(api)
    assert ow.drive.path_of(tv).startswith(f"{SEASON}/.versions/")
    original = refusing(ow, monkeypatch, lambda file_id, _: file_id == unc)
    slot_id = await switch(api)
    assert "/prepared/" in ow.drive.path_of(tv) and ow.drive.path_of(unc) == f"{SEASON}/Show S01E03.tc.ass"
    (listed,) = await attention(api, "subtitles")
    assert sorted(f["file_id"] for f in listed["files"]) == sorted([unc, tv])
    monkeypatch.setattr(ow.drive, "move", original)
    before = len(ow.drive.write_calls)
    answer = await retry_subtitles(api, slot_id)
    assert (answer.status_code, answer.json()["result"]) == (200, "done")
    shelf = (await episodes(api))["E03"]["shelf"][0]["file"]["name"]
    assert ow.drive.path_of(unc) == f"{SEASON}/.versions/{shelf[:-len('.mkv')]}.tc.ass"
    assert ow.drive.path_of(tv) == f"{SEASON}/Show S01E03.tc.ass"
    assert ow.drive.path_of(shared) == f"{SEASON}/Show S01E03.sc.ass"
    assert ow.drive.path_of(manual) == f"{SEASON}/Show S01E03.en.ass"
    assert not any(args[0] in (shared, manual) for _, args in ow.drive.write_calls[before:] if args)
    placement = next(r.placement for r in await ow.ledger(attempt) if r.file_id == tv)
    assert placement is Placement.OFFICIAL
    await ow.tidy_pass()
    assert await attention(api, "subtitles") == []


async def test_retry_answers_needs_owner_while_a_subtitle_is_still_left(ow, api, monkeypatch):
    _, attempt = await ow.placed("[A] Show - 03", files=cuts(3, uncensored_subtitle=True))
    old = row_of(await ow.ledger(attempt), "03 [Uncensored].tc.ass").file_id
    original = refusing(ow, monkeypatch, lambda file_id, _: file_id == old)
    slot_id = await switch(api)
    monkeypatch.setattr(ow.drive, "move", original)
    shelf = (await episodes(api))["E03"]["shelf"][0]["file"]["name"]
    name = shelf.removesuffix(".mkv") + ".tc.ass"
    owners = ow.drive.put_file(ow.folder(f"{SEASON}/.versions"), name, size=7)
    answer = await retry_subtitles(api, slot_id)
    body = answer.json()
    assert (answer.status_code, body["result"], body["op_state"], body["code"]) == (
        202, "needs_owner", "committed", "subtitle_failed"), body
    assert "name_taken" in body["detail"]
    assert ow.drive.path_of(owners) == f"{SEASON}/.versions/{name}"
    assert [f["file_id"] for s in await attention(api, "subtitles") for f in s["files"]] == [old]
    ow.drive.vanish(owners)
    answer = await retry_subtitles(api, slot_id)
    assert (answer.status_code, answer.json()["result"]) == (200, "done")
    assert ow.drive.path_of(old) == f"{SEASON}/.versions/{name}"
    assert await attention(api, "subtitles") == []


# P1-E


async def test_a_shelf_move_refused_after_its_hop_and_rename_stops_for_the_owner(ow, api, monkeypatch):
    _, _, attempt, slot, _ = await waiting_release(ow)
    old = (await official_of(ow, slot.id))[0].file_id
    new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
    original = refusing(ow, monkeypatch, lambda file_id, parent: file_id == old
                        and ow.drive.path_of(parent).endswith("/.versions"))
    e3 = (await episodes(api))["E03"]
    answer = await act(api, e3, "replace", e3["awaiting"][0])
    body = answer.json()
    assert (answer.status_code, body["result"], body["code"]) == (202, "needs_owner", "write_refused")
    assert "/prepared/" in ow.drive.path_of(old) and ow.drive.path_of(new) == f"{SEASON}/Show S01E03.mkv"
    (item,) = await attention(api, "ops")
    assert (item["op_id"], item["placed"], item["actions"]) == (body["op_id"], True, ["retry"])
    monkeypatch.setattr(ow.drive, "move", original)
    retry = await api.post(f"/api/v1/ledger/ops/{body['op_id']}/retry")
    assert (retry.status_code, retry.json()["op_state"]) == (200, "committed")
    assert ow.drive.path_of(old) == f"{SEASON}/.versions/Show S01E03 - Previous.mkv"


async def test_a_compensation_refused_after_its_rename_stops_for_the_owner(ow, api, monkeypatch):
    _, _, attempt, slot, _ = await waiting_release(ow)
    old = (await official_of(ow, slot.id))[0].file_id
    new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
    inbox, season = ow.drive.nodes[new].parent_id, ow.folder(SEASON)
    original = refusing(ow, monkeypatch, lambda file_id, parent: file_id == new and parent in (season, inbox))
    e3 = (await episodes(api))["E03"]
    answer = await act(api, e3, "replace", e3["awaiting"][0])
    body = answer.json()
    assert (answer.status_code, body["result"], body["code"]) == (202, "needs_owner", "write_refused")
    (item,) = await attention(api, "ops")
    assert (item["rolling_back"], item["actions"]) == (True, ["retry"])
    assert "/recovery/" in ow.drive.path_of(old)
    rollback = await api.post(f"/api/v1/ledger/ops/{body['op_id']}/rollback")
    assert (rollback.status_code, rollback.json()["code"]) == (422, "already_rolling_back")
    monkeypatch.setattr(ow.drive, "move", original)
    retry = await api.post(f"/api/v1/ledger/ops/{body['op_id']}/retry")
    assert (retry.status_code, retry.json()["op_state"]) == (200, "rolled_back")
    assert ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"
    assert ow.drive.nodes[new].parent_id == inbox


async def test_a_crashed_official_move_refused_in_a_row_stops_for_a_retry_only(ow, api, monkeypatch):
    _, _, attempt, slot, _ = await waiting_release(ow)
    old = (await official_of(ow, slot.id))[0].file_id
    new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
    original, season = ow.drive.move, ow.folder(SEASON)
    answers = []

    async def move(file_id, parent):
        if (file_id, parent) != (new, season):
            return await original(file_id, parent)
        if not answers:
            answers.append("crash")
            ow.drive.move_lag = 500
            ow.drive.crash_after(1)
            try:
                await original(file_id, parent)
            finally:
                ow.drive.move_lag = 0
        answers.append("403")
        raise DriveError("HTTP 403 refusing the move after the restart")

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
            for _ in range(REFUSALS_FOR_OWNER - 1):
                await restarted.tidy_pass()
                assert (await restarted.ops())[-1].state.value == "running"
            await restarted.tidy_pass()
            assert (await restarted.ops())[-1].state.value == "needs_owner"
            assert answers == ["crash"] + ["403"] * REFUSALS_FOR_OWNER
            steps = await restarted.steps(op_id)
            assert all(s.compensates is None for s in steps)
            (failed,) = [s for s in steps if s.state is StepState.FAILED]
            assert WRITES_MAY_LAND in failed.detail
            assert "/recovery/" in ow.drive.path_of(old)
            (item,) = await attention(api, "ops")
            assert (item["op_id"], item["actions"]) == (op_id, ["retry"])
            rollback = await api.post(f"/api/v1/ledger/ops/{op_id}/rollback")
            assert (rollback.status_code, rollback.json()["code"]) == (422, "write_in_flight")
            assert "/recovery/" in ow.drive.path_of(old)
            ow.drive._lagging[new] = (0, ow.drive._lagging[new][1])
            retry = await api.post(f"/api/v1/ledger/ops/{op_id}/retry")
            assert (retry.status_code, retry.json()["op_state"]) == (200, "committed")
            assert ow.drive.path_of(new) == f"{SEASON}/Show S01E03.mkv"
            assert ow.drive.path_of(old).startswith(f"{SEASON}/.versions/")
        finally:
            ow.session = old_session


async def test_a_name_taken_on_a_resend_of_the_official_move_is_never_rolled_back(ow, api, monkeypatch):
    _, _, attempt, slot, _ = await waiting_release(ow)
    old = (await official_of(ow, slot.id))[0].file_id
    new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
    original, season = ow.drive.move, ow.folder(SEASON)

    async def move(file_id, parent):
        if (file_id, parent) == (new, season):
            ow.drive.move_lag = 500
            try:
                await original(file_id, parent)
            finally:
                ow.drive.move_lag = 0
            return
        await original(file_id, parent)

    monkeypatch.setattr(ow.drive, "move", move)
    view = (await episodes(api))["E03"]
    answer = await act(api, view, "replace", view["awaiting"][0])
    op_id = answer.json()["op_id"]
    assert (answer.status_code, answer.json()["result"]) == (202, "waiting")
    ow.drive.put_file(season, "Show S01E03.mp4", size=5)
    await ow.tidy_pass()
    op = (await ow.ops())[-1]
    assert (op.state.value, op.error_code) == ("needs_owner", "name_taken")
    (item,) = await attention(api, "ops")
    assert item["actions"] == ["retry"]
    rollback = await api.post(f"/api/v1/ledger/ops/{op_id}/rollback")
    assert (rollback.status_code, rollback.json()["code"]) == (422, "write_in_flight")
    assert "/recovery/" in ow.drive.path_of(old)


async def test_a_first_refusal_of_the_official_move_still_rolls_back_and_offers_rollback_after(ow, api, monkeypatch):
    _, _, attempt, slot, _ = await waiting_release(ow)
    old = (await official_of(ow, slot.id))[0].file_id
    new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
    season = ow.folder(SEASON)
    refusing(ow, monkeypatch, lambda file_id, parent: (file_id, parent) == (new, season))
    view = (await episodes(api))["E03"]
    answer = await act(api, view, "replace", view["awaiting"][0])
    assert (answer.status_code, answer.json()["op_state"]) == (200, "rolled_back")
    assert ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"
