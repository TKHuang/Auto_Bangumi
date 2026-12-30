"""An answer to a pack is decided in one turn and carried out after it, and a
file that stays in the inbox stays on the page: whatever stops the answer, two
ticks end with the ledger and the cloud agreeing."""

from __future__ import annotations

from typing import Optional

import httpx
import pytest
from fastapi import FastAPI

from module.api.middleware.auth import get_current_user
from module.api.v1 import ledger as ledger_api
from module.database.engine import get_db_session
from module.domain.ledger_states import (
    AttemptState,
    MemberDisposition,
    OpKind,
    OpState,
    Placement,
    Seen,
)
from module.domain.models.ledger import CloudFile
from module.scheduler.jobs import rss_refresh
from module.services.downloader.cloud_drive import DriveError
from module.services.pack_actions import PackItem
from module.services.pack_view import PackAction
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, ledger_session
from tests.ledger_ops_helpers import MKV
from tests.pack_helpers import NAME, SIZES, Packs, episode_file
from tests.test_ledger.test_removal import (  # noqa: F401  (use: a fixture)
    act,
    tick,
    use,
)
from tests.test_ledger.test_u5a_api import _Checked


@pytest.fixture
async def ow(tmp_path, use):  # noqa: F811
    async with ledger_session(tmp_path / "packs.db") as session:
        yield use(Packs(session))


@pytest.fixture(autouse=True)
def woken(monkeypatch) -> list[int]:
    sent: list[int] = []
    monkeypatch.setattr(rss_refresh, "wake_inbox_dispatch", sent.extend)
    return sent


@pytest.fixture
async def api(ow, monkeypatch):
    monkeypatch.setattr(ledger_api, "_drive", lambda: ow.drive)
    app = FastAPI()
    app.include_router(ledger_api.router, prefix="/api/v1")
    app.add_middleware(_Checked)

    async def user():
        return "owner"

    async def db():
        yield ow.session

    app.dependency_overrides[get_current_user] = user
    app.dependency_overrides[get_db_session] = db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ab") as client:
        yield client


async def _short(ow, numbers=(1, 2)):
    """A pack PikPak cut short: these episodes of four arrived."""
    await ow.old_season()
    torrent = await ow.pack()
    return torrent, await ow.partial(torrent, ow.arrived(numbers), root_name=torrent.name)


def _id(ow, name: str) -> str:
    (found,) = [n.file_id for n in ow.drive.nodes.values() if n.name == name and not n.is_folder]
    return found


async def _agree(ow) -> None:
    """The ledger holds exactly what the cloud shows, and no op is open."""
    for f in await ow.rows(CloudFile):
        seen = (await ow.drive.stat(f.file_id)).seen
        assert (seen is Seen.LIVE) is (Placement(f.placement) not in (Placement.TRASH, Placement.GONE)), (
            f.source_rel_path, f.placement, seen)
        assert f.op_id is None, f.source_rel_path
    assert {op.state for op in await ow.ops()} <= {OpState.COMMITTED}


async def _ticks(ow) -> None:
    await tick(ow)
    await tick(ow)


def _nth_trash(ow, which: int, mode: str) -> None:
    """The ``which``-th trash from now fails as ``mode``."""
    seen = []

    def on_call(name, args):
        if name == "trash":
            seen.append(args)
            if len(seen) == which:
                ow.drive.fail_next_write(mode)
    ow.drive.on_call = on_call


async def _versions(api) -> dict:
    return (await api.get("/api/v1/ledger/versions")).json()


async def _left(api) -> dict[str, dict]:
    return {f["name"]: f for f in (await _versions(api))["leftovers"]}


async def _answer(api, **item) -> dict:
    reply = await api.post("/api/v1/ledger/answers", json={"items": [item]})
    assert reply.status_code == 200, reply.text
    return reply.json()["results"][0]


async def _trash(api, shown: dict) -> dict:
    return await _answer(api, kind="leftover", id=shown["attempt_id"], action="trash", files=[shown["file_id"]])


def _as_seen(shown: dict) -> dict:
    """A leftover without the time it was last seen: every look renews it."""
    return {k: v for k, v in shown.items() if k != "seen_at"}


# C9: the decision is one turn


@pytest.mark.parametrize("whole", [False, True], ids=["stopped", "waiting"])
@pytest.mark.parametrize("then", [None, "drop", "redownload"])
async def test_a_drop_cut_short_after_any_call_ends_in_two_ticks(tmp_path, use, then, whole):  # noqa: F811
    calls = 0
    while True:
        calls += 1
        async with ledger_session(tmp_path / f"{calls}.db") as session:
            ow = use(Packs(session))
            if whole:
                await ow.old_season()
                torrent = await ow.pack()
                await ow.full(torrent)
            else:
                torrent, _ = await _short(ow)
            torrent_id = torrent.id
            pack = await ow.the_pack()
            counted = [f.file_id for f in pack.inbox]
            ow.drive.crash_after(calls)
            try:
                await ow.one("drop", pack)
            except Crash:
                await session.rollback()
            crashed = ow.drive._crash_in is None
            ow.drive._crash_in = None
            decided = await ow.excluded(torrent_id)
            assert decided or not any(name == "trash" for name, _ in ow.drive.write_calls), calls
            if then == "drop":
                assert (await ow.one("drop", pack)).result.value == "done", calls
            elif then and (decided or not whole):
                said = await ow.one("redownload", await ow.the_pack())
                if said.code == "op_in_flight":  # the drop still deletes
                    assert decided and await ow.excluded(torrent_id), calls
                    await _ticks(ow)
                    said = await ow.one("redownload", await ow.the_pack())
                assert said.result.value == "done", calls
            await _ticks(ow)
            await _agree(ow)
            if decided or then == "drop":
                assert all(ow.drive.nodes[f].trashed for f in counted), calls
                assert (await ow.excluded(torrent_id)) is (then != "redownload"), calls
        if not crashed:
            break
    assert calls > 4


@pytest.mark.parametrize("which", [1, 2])
@pytest.mark.parametrize("mode, answer, leaving", [("phantom", "done", 0), ("unsent", "done", 1)])
async def test_an_unanswered_trash_is_on_its_way_never_kept(ow, mode, answer, leaving, which):
    torrent, _ = await _short(ow)
    pack = await ow.the_pack()
    _nth_trash(ow, which, mode)

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.code) == (answer, None)
    left = reply.leaving
    assert (left > 0) is (leaving > 0) and reply.trashed + left == 2
    assert await ow.excluded(torrent.id)
    await _ticks(ow)
    await _agree(ow)
    assert all(ow.drive.nodes[f.file_id].trashed for f in pack.inbox)


async def test_a_slow_cloud_is_said_and_a_tick_finishes(ow, api):
    await _short(ow)
    pack = await ow.the_pack()
    slow = _id(ow, episode_file(2))
    seen = []

    def hide(name, args):  # it was read in its folder; from the trash on it is not
        if name == "trash" and not seen:
            seen.append(args)
            ow.drive.blind(slow, 99)
    ow.drive.on_call = hide

    reply = await _answer(api, kind="pack", id=pack.torrent.id, attempt_id=pack.attempt.id, action="pack_drop",
                          files=[f.file_id for f in pack.inbox])

    assert (reply["result"], reply["trashed"], reply["leaving"]) == ("done", 1, 1)
    shown = await _versions(api)
    assert [c["status"] for c in shown["collections"]] == ["unwanted"]
    # On its way out is not left behind.
    assert (shown["collections"][0]["inbox"], shown["leftovers"]) == ([], [])
    again = await ow.one("drop", pack)
    assert (again.result.value, again.leaving) == ("done", 1)
    ow.drive._blind.clear()
    await _ticks(ow)
    await _agree(ow)


async def test_a_refused_trash_waits_under_needs_you_and_the_decision_stands(ow, api):
    torrent, attempt_id = await _short(ow)
    _nth_trash(ow, 1, "refuse")

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code) == ("needs_owner", "trash_stopped")
    assert await ow.excluded(torrent.id)
    assert (await ow.attempt(attempt_id)).state is AttemptState.ABANDONED
    (op,) = [o for o in await ow.ops() if o.state is OpState.NEEDS_OWNER]
    assert (await _versions(api))["leftovers"] == []
    assert (await _answer(api, kind="op", id=op.id, action="retry"))["result"] == "done"
    await _agree(ow)


async def _during_the_reads(ow, monkeypatch, change) -> None:
    """Run ``change`` once, after the drop listed the folder."""
    walk, done = ow.drive.walk, []

    async def walked(folder_id):
        found = await walk(folder_id)
        if not done:
            done.append(folder_id)
            await change()
        return found
    monkeypatch.setattr(ow.drive, "walk", walked)


async def _unchanged(ow, torrent_id: int) -> None:
    assert not any(name == "trash" for name, _ in ow.drive.write_calls)
    assert not await ow.excluded(torrent_id)
    assert await ow.ops() == []


async def test_a_download_that_moved_on_during_the_reads_changes_nothing(ow, monkeypatch):
    torrent, attempt_id = await _short(ow)
    torrent_id, pack = torrent.id, await ow.the_pack()

    async def abandoned():
        await ow.run(ow.actions().attempts, "abandon", attempt_id)
    await _during_the_reads(ow, monkeypatch, abandoned)

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.code) == ("conflict", "changed")
    await _unchanged(ow, torrent_id)


async def test_an_old_video_found_gone_during_the_reads_keeps_the_packs_file(ow, monkeypatch):
    await _short(ow)
    pack = await ow.the_pack()
    slot = await ow.slot("E02")

    async def gone():
        ow.drive.vanish(_id(ow, "Show S01E02.mkv"))
        await ow.audit(slot.id)
    await _during_the_reads(ow, monkeypatch, gone)

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.trashed) == ("needs_owner", 1)
    assert not ow.drive.nodes[_id(ow, episode_file(2))].trashed
    await _ticks(ow)
    await _agree(ow)


async def test_another_op_on_the_packs_files_refuses_the_drop_whole(ow):
    old = await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)
    await ow.audit(old[1].slot_id)
    torrent_id, pack = torrent.id, await ow.the_pack()
    pick = next(e for e in pack.episodes if e.number == 1)
    assert (await ow.bind(old[1].slot_id, old[1].file_id)).result.value == "done"
    trashes = len([c for c in ow.drive.write_calls if c[0] == "trash"])
    ow.drive.crash_after(8)
    with pytest.raises(Crash):
        await ow.op("replace", old[1].slot_id, pick.member_id, None)
    await ow.session.rollback()
    assert (await ow.slot("E01")).op_id is not None

    counted = frozenset(f["id"] for f in (await ow.the_pack()).json()["inbox"])
    (reply,) = await ow.decide(PackItem(torrent_id, (await ow.the_pack()).attempt.id, PackAction.DROP, counted))

    assert (reply.result.value, reply.code) == ("conflict", "op_in_flight")
    assert len([c for c in ow.drive.write_calls if c[0] == "trash"]) == trashes
    assert not await ow.excluded(torrent_id)
    await ow.settle()
    (left,) = [p for p in await ow.packs() if p.torrent.id == torrent_id]
    assert [e.state for e in left.episodes] == ["official", "waiting", "waiting", "waiting"]


async def test_a_dropped_pack_is_no_longer_the_owners_pick(ow, woken):
    torrent, _ = await _short(ow)
    assert (await ow.one("redownload", await ow.the_pack())).result.value == "done"
    assert (await ow.torrent_row(torrent.id)).picked
    await ow.partial(torrent, ow.arrived((1,)), root_name=torrent.name)

    assert (await ow.one("drop", await ow.the_pack())).result.value == "done"

    assert await ow.excluded(torrent.id)
    assert not (await ow.torrent_row(torrent.id)).picked


async def test_a_dropped_whole_pack_is_rejected_and_can_be_taken_back(ow, api):
    await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)
    ow.drive.on_call = lambda name, args: ow.drive.blind(args[0], 99) if name == "trash" else None

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.trashed, reply.leaving) == ("done", 0, 4)
    shown = await _versions(api)
    # Decided: nothing of it is asked again while it is on its way out.
    assert (shown["waiting_count"], [c["status"] for c in shown["collections"]]) == (0, ["unwanted"])
    assert not any(e["awaiting"] or e["set_aside"] for s in shown["shows"] for e in s["episodes"])
    assert (await api.get("/api/v1/ledger/attention")).json()["count"] == 0
    ow.drive.on_call = None
    ow.drive._blind.clear()
    await _ticks(ow)
    await _agree(ow)
    mine = [m for m in await ow.members() if m.torrent_id == torrent.id]
    assert [m.disposition for m in mine] == [MemberDisposition.REJECTED] * 4
    assert (await ow.op("take_back", mine[0].slot_id, mine[0].id, None)).result.value == "done"


async def test_every_cut_and_subtitle_goes_in_one_decision(ow):
    """A subtitle named after neither cut goes with the last of them."""
    await ow.old_season((1, 2))
    files = {"[V] Show - 01.mkv": 500, "[V] Show - 02 [TV].mkv": 600, "[V] Show - 02 [Uncensored].mkv": 550,
             "[V] Show - 02.ass": 6}
    torrent = await ow.torrent("[V] Show [01-02]", files, group="V")
    attempt_id = await ow.complete(
        torrent, {p: (s, MKV if p.endswith("mkv") else "text/x-ssa") for p, s in files.items()},
        root_name=torrent.name)
    await ow.sent(torrent.id)
    await ow.tidy_attempt(attempt_id)
    pack = await ow.the_pack()
    assert len(pack.inbox) == 4

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.trashed) == ("done", 4)
    assert {Placement(f.placement) for f in await ow.ledger(attempt_id)} == {Placement.TRASH}
    assert {o.kind for o in await ow.ops()} >= {OpKind.REJECT}
    await _agree(ow)


async def test_a_drop_after_two_downloads_takes_each_file_once(ow):
    torrent, _ = await _short(ow)
    await ow.one("redownload", await ow.the_pack())
    await ow.full(torrent)
    pack = await ow.the_pack()
    assert len(pack.inbox) == 6

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.trashed) == ("done", 6)
    await _agree(ow)


# C13: what stays in the inbox stays on the page


async def _lost_e02(ow):
    """A stopped pack with E01 and E02, dropped after the old E02 went: its
    own E02 is kept, for it may be the only one."""
    torrent, attempt_id = await _short(ow)
    ow.drive.vanish(_id(ow, "Show S01E02.mkv"))
    await ow.audit((await ow.slot("E02")).id)
    pack = await ow.the_pack()
    assert [f.path for f in pack.inbox if f.held] == [f"{NAME}/{episode_file(2)}"]
    return torrent, attempt_id, pack


async def test_a_file_a_drop_kept_is_listed_through_everything_and_can_be_trashed(ow, api):
    torrent, attempt_id, pack = await _lost_e02(ow)
    torrent_id, card = torrent.id, torrent.bangumi_id
    reply = await ow.one("drop", pack)
    assert (reply.result.value, reply.trashed) == ("needs_owner", 1)

    kept = (await _left(api))[episode_file(2)]
    assert (kept["size"], kept["folder"], kept["show"], kept["season"], kept["episode"], kept["yours"]) == (
        SIZES[2], f"{INBOX}/a/{attempt_id}/{NAME}", "Show", 1, "第 2 集", False)
    assert kept["seen_at"]
    # downloaded again, queued and then whole
    assert (await ow.one("redownload", await ow.the_pack())).result.value == "done"
    assert _as_seen((await _left(api))[episode_file(2)]) == _as_seen(kept)
    second = await ow.full(torrent)
    assert list(await _left(api)) == [episode_file(2)]
    # the new download dropped too, its files kept
    await ow.one("drop", await ow.the_pack(), trash=False)
    assert await ow.excluded(torrent_id)
    assert _as_seen((await _left(api))[episode_file(2)]) == _as_seen(kept)
    # the card goes, its files stay
    assert (await act(ow, "delete_rule", card, files=False)).status
    left = await _left(api)
    assert (left[episode_file(2)]["file_id"], left[episode_file(2)]["episode"]) == (kept["file_id"], "第 2 集")
    assert "Show" in left[episode_file(2)]["show"]
    assert (await ow.attempt(second)).state is AttemptState.COMPLETE

    trashed = await _trash(api, left[episode_file(2)])

    assert (trashed["result"], trashed["trashed"]) == ("done", 1)
    assert ow.drive.nodes[kept["file_id"]].trashed
    assert kept["file_id"] not in [f["file_id"] for f in (await _versions(api))["leftovers"]]
    await _agree(ow)


async def test_the_files_of_a_whole_pack_kept_before_its_card_went_are_listed(ow, api):
    await ow.old_season()
    torrent = await ow.pack()
    card = torrent.bangumi_id
    await ow.full(torrent)
    await ow.one("drop", await ow.the_pack(), trash=False)
    assert await _left(api) == {}  # on the Shelf, under their episodes
    assert (await act(ow, "delete_rule", card, files=False)).status

    left = await _left(api)

    assert sorted(left) == [episode_file(n) for n in (1, 2, 3, 4)]
    assert (await _trash(api, left[episode_file(3)]))["result"] == "done"
    assert sorted(await _left(api)) == [episode_file(n) for n in (1, 2, 4)]


@pytest.mark.parametrize("trash", [True, False])
async def test_a_hash_named_file_that_stays_is_listed_as_its_episode(ow, api, trash):
    await ow.old_season()
    torrent = await ow.pack()
    await ow.partial(torrent)
    file_id = _id(ow, torrent.hash)
    if trash:  # the old E03 went, so the drop keeps the file though it was counted
        ow.drive.vanish(_id(ow, "Show S01E03.mkv"))
        await ow.audit((await ow.slot("E03")).id)

    await ow.one("drop", await ow.the_pack(), trash=trash)

    (kept,) = (await _left(api)).values()
    assert (kept["file_id"], kept["episode"], kept["yours"]) == (file_id, "第 3 集", False)
    assert (await _trash(api, kept))["result"] == "done"
    assert ow.drive.nodes[file_id].trashed
    await _agree(ow)


async def test_a_download_again_lists_what_the_first_one_left_and_forgets_what_went(ow, api):
    torrent, attempt_id = await _short(ow)
    ow.drive.vanish(_id(ow, episode_file(1)))

    assert (await ow.one("redownload", await ow.the_pack())).result.value == "done"

    assert list(await _left(api)) == [episode_file(2)]
    assert {f.source_rel_path.rsplit("/")[-1]: Placement(f.placement) for f in await ow.ledger(attempt_id)} == {
        episode_file(1): Placement.GONE, episode_file(2): Placement.INBOX}


@pytest.mark.parametrize("how", ["error", "blind"])
async def test_a_download_again_never_waits_for_the_cloud(ow, api, monkeypatch, woken, how):
    torrent, _ = await _short(ow)
    if how == "error":
        async def unread(_folder):
            raise DriveError("timed out")
        monkeypatch.setattr(ow.drive, "walk", unread)
    else:
        for number in (1, 2):
            ow.drive.omit(_id(ow, episode_file(number)))
            ow.drive.blind(_id(ow, episode_file(number)), 99)

    assert (await ow.one("redownload", await ow.the_pack())).result.value == "done"

    assert woken == [torrent.id]
    assert sorted(await _left(api)) == [episode_file(1), episode_file(2)]


async def test_a_file_of_the_owners_is_shown_as_theirs_and_never_trashed(ow, api):
    torrent, attempt_id = await _short(ow)
    root = (await ow.attempt(attempt_id)).root_file_id
    mine = ow.drive.put_file(root, "my-episode.mkv", 7781, MKV)

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "files_left", 2)
    shown = (await _left(api))["my-episode.mkv"]
    assert (shown["yours"], shown["can_trash"], shown["size"]) == (True, False, 7781)
    assert (await _trash(api, shown))["code"] == "not_ours"
    await ow.one("redownload", await ow.the_pack())
    assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
    await _ticks(ow)
    assert not ow.drive.nodes[mine].trashed
    assert list(await _left(api)) == ["my-episode.mkv"]


async def _one_left(ow, api) -> dict:
    torrent, _ = await _short(ow, (2,))
    await ow.one("drop", await ow.the_pack(), trash=False)
    return (await _left(api))[episode_file(2)]


async def test_a_left_file_goes_in_two_ticks_whatever_stops_the_answer(tmp_path, use):  # noqa: F811
    calls = 0
    while True:
        calls += 1
        async with ledger_session(tmp_path / f"{calls}.db") as session:
            ow = use(Packs(session))
            await _short(ow, (2,))
            await ow.one("drop", await ow.the_pack(), trash=False)
            (row,) = await ow.rows(CloudFile, CloudFile.placement == Placement.INBOX)
            ow.drive.crash_after(calls)
            try:
                await ow.run(ow.leftovers(), "trash", row.attempt_id, [row.file_id])
            except Crash:
                await session.rollback()
            crashed = ow.drive._crash_in is None
            ow.drive._crash_in = None
            assert (await ow.run(ow.leftovers(), "trash", row.attempt_id, [row.file_id])).result.value == "done"
            await _ticks(ow)
            await _agree(ow)
            assert ow.drive.nodes[row.file_id].trashed
        if not crashed:
            break
    assert calls > 1


@pytest.mark.parametrize("why, answer", [
    (None, ("done", None)), ("unlisted", ("waiting", "file_unlisted")), ("error", ("waiting", "drive_error")),
    ("running", ("refused", "folder_untouchable")), ("renamed", ("refused", "folder_untouchable"))])
async def test_a_file_given_up_before_it_was_recorded_is_proven_first(ow, api, monkeypatch, why, answer):
    """As a download given up before the ledger recorded what it proves."""
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.partial(torrent, root_name=torrent.name)
    await ow.run(ow.actions().attempts, "abandon", attempt_id)
    assert await ow.ledger(attempt_id) == []
    (kept,) = (await _left(api)).values()
    assert (kept["yours"], kept["can_trash"], kept["episode"]) == (False, True, "第 3 集")
    attempt = await ow.attempt(attempt_id)
    if why == "unlisted":
        ow.drive.omit(kept["file_id"])
        ow.drive.blind(kept["file_id"], 99)
    elif why == "error":
        async def unread(_folder):
            raise DriveError("timed out")
        monkeypatch.setattr(ow.drive, "walk", unread)
    elif why == "running":
        ow.drive.start_task(attempt.pikpak_task_id)
    elif why == "renamed":
        ow.drive.nodes[attempt.inbox_folder_id].name = "mine"

    reply = await _trash(api, kept)

    assert (reply["result"], reply["code"]) == answer
    assert ow.drive.nodes[kept["file_id"]].trashed is (why is None)
    still = [f | {"seen_at": None} for f in (await _left(api)).values()]
    assert still == ([] if why in (None, "renamed") else [kept])  # a renamed folder is the owner's


async def test_the_file_of_one_episode_given_up_is_listed_too(ow, api):
    await ow.old_season((1,))
    name = "[B] Show - 02 [TV].mkv"
    torrent = await ow.torrent("[B] Show - 02 [TV+Uncensored]", {name: 50, "[B] Show - 02 [Uncensored].mkv": 60},
                               group="B")
    attempt_id = await ow.partial(torrent, {name: (50, MKV)}, root_name=torrent.name)
    assert await _left(api) == {}  # it waits under Needs you

    await ow.run(ow.actions().attempts, "abandon", attempt_id)

    assert (await _left(api))[name]["episode"] == "第 2 集"


@pytest.mark.parametrize("how, answer", [
    ("trashed", ("done", None)), ("deleted", ("done", None)), ("moved", ("needs_owner", "not_trashed"))])
async def test_a_left_file_the_owner_took_leaves_the_list_and_stays_theirs(ow, api, how, answer):
    kept = await _one_left(ow, api)
    if how == "trashed":
        ow.drive.nodes[kept["file_id"]].trashed = True
    elif how == "deleted":
        ow.drive.vanish(kept["file_id"])
    else:
        ow.drive.nodes[kept["file_id"]].parent_id = ow.make("Elsewhere")

    reply = await _trash(api, kept)

    assert (reply["result"], reply["code"]) == answer
    assert await _left(api) == {}
    if how == "moved":
        assert reply.get("trashed", 0) == 0
        assert not ow.drive.nodes[kept["file_id"]].trashed


async def test_only_a_left_file_is_trashed_from_the_list(ow, api):
    """A file of a download that goes on, or in the library, is not one."""
    torrent, attempt_id = await _short(ow)
    (first, _) = await ow.ledger(attempt_id)
    reply = await _trash(api, {"attempt_id": attempt_id, "file_id": first.file_id})
    assert (reply["result"], reply["code"]) == ("conflict", "changed")
    assert (await _trash(api, {"attempt_id": 99999, "file_id": first.file_id}))["code"] == "not_found"
    assert not any(name == "trash" for name, _ in ow.drive.write_calls)


async def test_another_accounts_file_is_neither_listed_nor_trashed(ow, api):
    kept: Optional[dict] = await _one_left(ow, api)
    ow.drive.account_key = "fake:another"
    assert await _left(api) == {}
    assert (await _trash(api, kept))["code"] == "not_found"
