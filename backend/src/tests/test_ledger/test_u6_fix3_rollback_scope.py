"""U6 fix 3: a compensating write is held to the season scope as a forward
one is. A replace that took an old video the owner bound to ``recovery/``
and then stopped may be put back (the owner's ``rollback`` / ``restore``)
or roll back by itself (its new video read gone) only while the Season
folder the confirm approved, read by its ID up its chain, is still at the
approved path and the season's rules name it alone. Otherwise no new write
is sent: the owner's request is refused (``left_confirmed_season``, or
``season_unreadable`` while the folder cannot be read) and the op waits as
it was; a rollback that started stops ``left_confirmed_season`` or waits.
The check runs after the name check's listing, right before the write.
FakeDrive, FastAPI and SQLite only; each test asserts the drive's writes."""

from __future__ import annotations

import pytest

from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, LIBRARY
from tests.test_ledger import test_u6_legacy_binding_api as binding_api
from tests.test_ledger.test_u6_fix2_resume_scope import Resumed, _edit_year
from tests.test_ledger.test_u6_legacy_binding_api import confirmation
from tests.tidy_helpers import SEASON

lib = binding_api.lib
api = binding_api.api

LEDGER = "/api/v1/ledger"
LEFT = "left_confirmed_season"
PUT_BACK = f"{SEASON}/Show S01E03.mkv"


async def _cut_off(lib, api) -> Resumed:
    """Confirm the old video over HTTP, replace it and crash once it is in
    the op's ``recovery/`` folder."""
    old = await lib.old_episode()
    await lib.arrive(old)
    url = f"{LEDGER}/episodes/{old.slot_id}"
    assert (await api.post(f"{url}/legacy-audit")).json()["code"] == "candidate"
    shown = (await api.get(f"{LEDGER}/versions/{old.slot_id}")).json()
    assert (await api.post(f"{url}/legacy-bind", json=confirmation(shown, old.file_id))).status_code == 200
    shown = (await api.get(f"{LEDGER}/versions/{old.slot_id}")).json()
    (waiting,) = shown["awaiting"]

    def on_call(method, args):
        if method == "move" and args[0] == old.file_id:
            lib.drive.on_call = None
            lib.drive.crash_after(1)

    lib.drive.on_call = on_call
    with pytest.raises(Crash):
        await api.post(f"{url}/replace", json={"member_id": waiting["member_id"],
                                               "shown_slot_version": shown["slot_version"]})
    await lib.session.rollback()
    (op,) = await lib.ops()
    run = Resumed(lib, old, waiting["file"]["file_id"], op.id)
    assert lib.drive.path_of(old.file_id).startswith(f"{INBOX}/ops/{op.id}/recovery/")
    return run


async def _drift(lib, run: Resumed, change: str, monkeypatch) -> None:
    folder = lib.drive.nodes[run.season]
    if change == "rename":
        folder.name = "Season 2"
    elif change == "move":
        folder.parent_id = lib.make(f"{LIBRARY}/Archived Show")
    else:
        assert await _edit_year(lib, run, "2027", monkeypatch) != SEASON


async def _waiting_op(api, run: Resumed) -> dict:
    reply = await api.get(f"{LEDGER}/attention")
    (op,) = reply.json()["ops"]
    assert (op["op_id"], op["state"]) == (run.op_id, "needs_owner")
    return op


def _in_recovery(lib, run: Resumed) -> bool:
    return lib.drive.path_of(run.old.file_id).startswith(f"{INBOX}/ops/{run.op_id}/recovery/")


@pytest.mark.parametrize("change", ["rename", "move", "rules"])
@pytest.mark.parametrize("action", ["rollback", "restore"])
async def test_put_back_outside_the_confirmed_season_sends_nothing(lib, api, monkeypatch, change, action):
    run = await _cut_off(lib, api)
    await _drift(lib, run, change, monkeypatch)
    await run.tick()
    before = await _waiting_op(api, run)
    assert before["error_code"] == LEFT and before["in_recovery"]
    run.mark_now()

    reply = await api.post(f"{LEDGER}/ops/{run.op_id}/{action}")

    assert reply.status_code == 422
    assert (reply.json()["result"], reply.json()["code"]) == ("refused", LEFT)
    assert run.writes() == []
    assert _in_recovery(lib, run)
    after = await _waiting_op(api, run)
    assert (after["error_code"], after["rolling_back"], after["actions"]) == (
        LEFT, False, before["actions"])


async def test_put_back_waits_while_the_season_cannot_be_read(lib, api, monkeypatch):
    run = await _cut_off(lib, api)
    await _drift(lib, run, "rename", monkeypatch)
    await run.tick()
    lib.drive.nodes[run.season].name = "Season 1"
    lib.drive.blind(run.season, 1)
    run.mark_now()

    reply = await api.post(f"{LEDGER}/ops/{run.op_id}/rollback")

    assert reply.status_code == 422 and reply.json()["code"] == "season_unreadable"
    assert run.writes() == [] and _in_recovery(lib, run)
    assert (await _waiting_op(api, run))["rolling_back"] is False
    reply = await api.post(f"{LEDGER}/ops/{run.op_id}/rollback")
    assert (reply.status_code, reply.json()["result"]) == (200, "rolled_back")
    assert lib.drive.path_of(run.old.file_id) == PUT_BACK


@pytest.mark.parametrize("change", ["rename", "rules"])
async def test_put_back_once_the_season_is_restored(lib, api, monkeypatch, change):
    run = await _cut_off(lib, api)
    await _drift(lib, run, change, monkeypatch)
    await run.tick()
    if change == "rename":
        lib.drive.nodes[run.season].name = "Season 1"
    else:
        assert await _edit_year(lib, run, None, monkeypatch) == SEASON

    reply = await api.post(f"{LEDGER}/ops/{run.op_id}/rollback")

    assert (reply.status_code, reply.json()["result"]) == (200, "rolled_back")
    assert lib.drive.path_of(run.old.file_id) == PUT_BACK
    assert lib.drive.path_of(run.incoming).startswith(f"{INBOX}/")
    assert (await api.get(f"{LEDGER}/attention")).json()["ops"] == []


@pytest.mark.parametrize("change", ["rename", "move", "rules"])
async def test_a_lost_new_video_does_not_compensate_outside_the_season(lib, api, monkeypatch, change):
    run = await _cut_off(lib, api)
    await _drift(lib, run, change, monkeypatch)
    lib.drive.vanish(run.incoming)

    await run.tick()

    assert run.writes() == []
    assert _in_recovery(lib, run)
    op = await _waiting_op(api, run)
    assert (op["error_code"], op["rolling_back"], op["actions"]) == (LEFT, True, ["retry"])
    assert "no new write was sent" in op["error_detail"]
    assert (await api.post(f"{LEDGER}/ops/{run.op_id}/retry")).json()["code"] == LEFT
    assert run.writes() == [] and _in_recovery(lib, run)


async def test_a_lost_new_video_rolls_back_once_the_season_is_restored(lib, api, monkeypatch):
    run = await _cut_off(lib, api)
    await _drift(lib, run, "rename", monkeypatch)
    lib.drive.vanish(run.incoming)
    await run.tick()
    lib.drive.nodes[run.season].name = "Season 1"

    reply = await api.post(f"{LEDGER}/ops/{run.op_id}/retry")

    assert reply.json()["op_state"] == "rolled_back"
    assert run.writes() == [("move", (run.old.file_id, run.season))]
    assert lib.drive.path_of(run.old.file_id) == PUT_BACK


async def test_a_lost_new_video_waits_while_the_season_cannot_be_read(lib, api, monkeypatch):
    run = await _cut_off(lib, api)
    lib.drive.vanish(run.incoming)
    lib.drive.blind(run.season, 1)

    await run.tick()

    assert run.writes() == [] and _in_recovery(lib, run)
    assert (await run.op()).state.value == "rolling_back"
    await run.tick()
    assert (await run.op()).state.value == "rolled_back"
    assert lib.drive.path_of(run.old.file_id) == PUT_BACK


async def test_a_lost_new_video_in_the_same_season_rolls_back(lib, api):
    run = await _cut_off(lib, api)
    lib.drive.vanish(run.incoming)

    await run.tick()

    assert (await run.op()).state.value == "rolled_back"
    assert run.writes() == [("move", (run.old.file_id, run.season))]
    assert lib.drive.path_of(run.old.file_id) == PUT_BACK


def _rename_while_listed(lib, run: Resumed):
    def hook(method, args):
        if method == "children" and args == (run.season,):
            lib.drive.nodes[run.season].name = "Season 2"
            lib.drive.on_call = None
    return hook


async def test_season_renamed_while_its_names_are_listed_sends_no_new_video(lib, api):
    run = await _cut_off(lib, api)
    lib.drive.on_call = _rename_while_listed(lib, run)

    await run.tick()

    assert run.writes() == []
    assert lib.drive.path_of(run.incoming).startswith(f"{INBOX}/ops/{run.op_id}/prepared/")
    op = await _waiting_op(api, run)
    assert (op["error_code"], op["rolling_back"]) == (LEFT, False)


async def test_season_renamed_while_a_put_back_lists_it_sends_no_old_video(lib, api, monkeypatch):
    run = await _cut_off(lib, api)
    await _drift(lib, run, "rename", monkeypatch)
    await run.tick()
    lib.drive.nodes[run.season].name = "Season 1"
    lib.drive.on_call = _rename_while_listed(lib, run)

    await api.post(f"{LEDGER}/ops/{run.op_id}/rollback")

    assert ("move", (run.old.file_id, run.season)) not in run.writes()
    assert _in_recovery(lib, run)
    op = await _waiting_op(api, run)
    assert (op["error_code"], op["rolling_back"]) == (LEFT, True)


async def test_the_season_is_read_after_the_name_listing_and_before_the_move(lib, api):
    run = await _cut_off(lib, api)
    mark = len(lib.drive.calls)

    await run.tick()

    assert (await run.op()).state.value == "committed"
    assert lib.drive.path_of(run.incoming) == f"{SEASON}/Show S01E03.mkv"
    calls = lib.drive.calls[mark:]
    placed = calls.index(("move", (run.incoming, run.season)))
    listed = max(i for i, call in enumerate(calls[:placed]) if call == ("children", (run.season,)))
    assert ("stat", (run.season,)) in calls[listed:placed]
