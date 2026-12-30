"""What proves that something in PikPak ended: a download's task, a folder's
files, whose a file is, and the owner giving a deletion up. Each test does what
the owner does, reads what the page shows and looks into the cloud after."""

from __future__ import annotations

from typing import Optional

import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry
from module.domain.ledger_states import (
    AttemptState,
    MemberDisposition,
    OpState,
    Placement,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import SlotMember
from module.domain.models.ledger import CloudFile
from module.domain.models.torrent import Torrent
from module.domain.relocate import Relocation
from module.services import relocate
from module.services.inbox import InboxService
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV, Owner
from tests.test_ledger.test_pack_decision import _answer, _left, api  # noqa: F401
from tests.test_ledger.test_relocate import (
    SEASON_2,
    Mover,
    _mover,
    clean_old_folder,
    clean_once,
)
from tests.test_ledger.test_removal import (  # noqa: F401
    EP3,
    EP4,
    _folder,
    act,
    enable,
    file_row,
    purges,
    tick,
    trashed,
    two_episodes,
    use,
)
from tests.tidy_helpers import SEASON

SUBTITLE = "[A] Show - 03 [1080p].ass"


@pytest.fixture
async def ow(tmp_path, use, monkeypatch):  # noqa: F811
    async with ledger_session(tmp_path / "ends.db") as session:
        owner = use(Owner(session))
        monkeypatch.setitem(InboxService.__init__.__kwdefaults__, "now_fn", owner.clock)
        yield owner


async def attention(client) -> dict:
    return (await client.get("/api/v1/ledger/attention")).json()


async def personal(ow) -> str:
    """A folder of the owner's own."""
    with checked_entry("owner"):
        return await _folder(ow, "/Personal")


async def crashes(tmp_path, use, prepare, act_on, after) -> int:  # noqa: F811
    """``act_on`` with a crash after its first call, its second, ... until it
    needs no more; ``after`` runs each time. How many calls it takes."""
    calls = 0
    while True:
        calls += 1
        async with ledger_session(tmp_path / f"{calls}.db") as session:
            ow = use(Owner(session))
            made = await prepare(ow)
            ow.drive.crash_after(calls)
            try:
                await act_on(ow, made)
            except Crash:
                await session.rollback()
            crashed = ow.drive._crash_in is None
            ow.drive._crash_in = None
            await after(ow, made, calls)
        if not crashed:
            return calls


# A task that still writes


async def two_files(ow) -> tuple[Torrent, int, str]:
    """A download of a video and a subtitle, running; its attempt and task."""
    torrent = await ow.torrent("pack", {f"a/{EP3}": 700, f"a/{SUBTITLE}": 5})
    attempt_id = await ow.call("submit", torrent.id)
    task = (await ow.attempt(attempt_id)).pikpak_task_id
    ow.drive.start_task(task)
    return torrent, attempt_id, task


def arrive(ow, task: str) -> None:
    """Both files are written and the task is complete."""
    ow.drive.finish_task(task, {f"a/{EP3}": (700, MKV), f"a/{SUBTITLE}": (5, "text/x-ssa")}, root_name="pack")


async def all_there_still_running(ow) -> tuple[int, str, list[str]]:
    """Its card is deleted, every promised file is listed, and the task runs on."""
    torrent, attempt_id, task = await two_files(ow)
    assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
    arrive(ow, task)
    ow.drive.start_task(task)
    return attempt_id, task, [n.file_id for n in ow.drive.nodes.values() if n.name in (EP3, SUBTITLE)]


class TestARemovedDownloadStillWriting:
    async def test_nothing_is_trashed_until_its_task_stopped(self, ow, api):  # noqa: F811
        attempt_id, task, files = await all_there_still_running(ow)
        for _ in range(3):
            await tick(ow)
            ow.clock.tick(minutes=16)
        assert (await ow.attempt(attempt_id)).state is AttemptState.INVENTORYING
        assert not any(trashed(ow, f) for f in files) and await purges(ow) == []

        ow.drive.tasks[task].phase = "complete"
        for _ in range(2):
            await tick(ow)
            ow.clock.tick(minutes=16)
        assert (await ow.attempt(attempt_id)).state is AttemptState.COMPLETE
        assert all(trashed(ow, f) for f in files)
        assert await _left(api) == {} and (await attention(api))["count"] == 0

    async def test_a_task_the_list_leaves_out_stopped_after_half_an_hour(self, ow):
        _, task, files = await all_there_still_running(ow)
        await tick(ow)
        ow.drive.tasks.pop(task)
        ow.clock.tick(minutes=16)
        await tick(ow)
        ow.clock.tick(minutes=16)
        await tick(ow)
        assert not any(trashed(ow, f) for f in files)
        ow.clock.tick(minutes=16)
        await tick(ow)
        await tick(ow)
        assert all(trashed(ow, f) for f in files)

    async def test_giving_it_up_waits_for_the_task_too(self, ow, api):  # noqa: F811
        attempt_id, task, files = await all_there_still_running(ow)
        await tick(ow)
        giving_up = dict(kind="attempt", id=attempt_id, action="abandon")
        said = await _answer(api, **giving_up)
        assert (said["result"], said["code"]) == ("refused", "still_downloading")
        ow.drive.tasks.pop(task)
        said = await _answer(api, **giving_up)
        assert (said["result"], said["code"]) == ("waiting", "task_unlisted")
        assert not any(trashed(ow, f) for f in files)
        ow.clock.tick(minutes=31)
        said = await _answer(api, **giving_up)
        assert (said["result"], said["trashed"]) == ("done", 2)
        assert all(trashed(ow, f) for f in files)
        assert (await _answer(api, **giving_up))["code"] == "cannot_abandon"

    async def test_a_crash_after_any_call_leaves_no_file_behind(self, tmp_path, use):  # noqa: F811
        async def end(ow, made):
            ow.drive.tasks[made[1]].phase = "complete"
            await tick(ow)
            ow.clock.tick(minutes=16)
            await tick(ow)

        async def after(ow, made, calls):
            await end(ow, made)
            ow.clock.tick(minutes=16)
            await tick(ow)
            assert all(trashed(ow, f) for f in made[2]), calls
            assert [op.state for op in await purges(ow)] == [OpState.COMMITTED], calls

        assert await crashes(tmp_path, use, all_there_still_running, end, after) > 5


# A stopped deletion


async def stopped(ow, mode: str = "refuse") -> tuple[int, list[str], int]:
    """A card disabled with its files, whose first trash PikPak did not do."""
    torrent, _, files = await two_episodes(ow)
    card = torrent.bangumi_id
    ow.drive.fail_next_write(mode)
    assert (await act(ow, "disable_rule", card)).status
    for _ in range(4 if mode == "lost" else 0):
        await tick(ow)
    (op,) = await purges(ow)
    assert op.state is OpState.NEEDS_OWNER
    return card, files, op.id


class TestAStoppedDeletion:
    @pytest.mark.parametrize("mode, may_go", [("refuse", False), ("lost", True)])
    async def test_the_owner_ends_it_and_reads_where_the_files_are(self, ow, api, mode, may_go):  # noqa: F811
        card, files, op_id = await stopped(ow, mode)
        assert (await act(ow, "delete_rule", card, False)).status_code == 409
        (item,) = (await attention(api))["ops"]
        assert item["actions"] == ["retry", "discard"]

        said = await _answer(api, kind="op", id=op_id, action="discard")
        assert (said["result"], said["op_state"]) == ("done", "committed")
        kept = [f for f in files if not trashed(ow, f)]
        assert kept and [f["name"] for f in said["left"]] == [ow.drive.nodes[f].name for f in kept]
        assert {(f["folder"], f["read"]) for f in said["left"]} == {(SEASON, True)}
        assert said["left"][0]["may_go"] is may_go
        assert (await attention(api))["count"] == 0
        for file_id in kept:
            row = await file_row(ow, file_id)
            assert (row.placement, row.slot_id, row.op_id) == (Placement.GONE, None, None)

        again = await _answer(api, kind="op", id=op_id, action="discard")
        assert (again["result"], again["code"]) == ("refused", "op_not_waiting")
        assert (await act(ow, "delete_rule", card, False)).status
        await tick(ow)
        assert not any(trashed(ow, f) for f in kept)

    async def test_an_inbox_file_stays_listed_until_its_folder_goes(self, ow, api):  # noqa: F811
        torrent, _ = await ow.placed(EP3)
        standby, attempt = await ow.later(torrent, "[A] Show - 03 [2160p].mkv", size=720)
        await ow.tidy_attempt(attempt)
        (row,) = await ow.ledger(attempt)
        trash_of = {}

        def refuse_it(call, args):
            if call == "trash" and args[0] == row.file_id and not trash_of:
                trash_of[args[0]] = True
                ow.drive.fail_next_write("refuse")
        ow.drive.on_call = refuse_it
        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        (op,) = await purges(ow)
        said = await _answer(api, kind="op", id=op.id, action="discard")
        assert [f["name"] for f in said["left"]] == [standby.name]

        (shown,) = (await _left(api)).values()
        assert (shown["file_id"], shown["given_up"], shown["yours"], shown["can_trash"]) == (
            row.file_id, True, True, False)
        assert shown["folder"] == f"{INBOX}/a/{attempt}"
        assert (await _answer(api, kind="leftover", id=attempt, action="trash", files=[row.file_id]))[
            "code"] == "not_ours"
        assert not trashed(ow, row.file_id)

        ow.drive.nodes[row.file_id].parent_id = await personal(ow)
        folder = (await ow.attempt(attempt)).inbox_folder_id
        for _ in range(3):
            await ow.call("clean_inbox_folders")
            ow.clock.tick(days=1)
        assert trashed(ow, folder) and not trashed(ow, row.file_id)
        assert await _left(api) == {}

    async def test_the_disabled_card_can_be_enabled_and_downloads_again(self, ow):
        card, files, op_id = await stopped(ow)
        assert (await ow.op("discard", op_id)).result.value == "done"
        assert (await enable(ow, card)).status
        assert {t.downloaded for t in await ow.rows(Torrent)} == {False}
        assert not trashed(ow, files[0])

    async def test_a_file_the_owner_moved_or_removed_is_told_as_it_is(self, ow):
        _, files, op_id = await stopped(ow)
        left = [f for f in files if not trashed(ow, f)]
        ow.drive.nodes[left[0]].parent_id = await personal(ow)
        for gone in left[1:]:
            ow.drive.vanish(gone)
        said = await ow.op("discard", op_id)
        assert [(f.folder, f.read) for f in said.left] == [("/Personal", True)]
        assert not trashed(ow, left[0])

    async def test_a_file_pikpak_does_not_show_is_told_where_it_was_last(self, ow):
        _, files, op_id = await stopped(ow)
        ow.drive.blind(files[0], times=9)
        said = await ow.op("discard", op_id)
        assert (said.left[0].folder, said.left[0].read) == (SEASON, False)

    async def test_a_crash_after_any_call_and_a_second_press_end_it(self, tmp_path, use):  # noqa: F811
        async def discard(ow, made):
            await ow.op("discard", made[2])

        async def after(ow, made, calls):
            card, files, _ = made
            kept = [f for f in files if not trashed(ow, f)]
            (op,) = await purges(ow)
            if op.state is OpState.NEEDS_OWNER:
                await discard(ow, made)
            await tick(ow)
            (op,) = await purges(ow)
            assert op.state is OpState.COMMITTED, calls
            assert kept and not any(trashed(ow, f) for f in kept), calls
            assert (await act(ow, "delete_rule", card, False)).status, calls

        assert await crashes(tmp_path, use, stopped, discard, after) > 1


# An old folder of a show that moved


@pytest.fixture
async def mv(tmp_path, monkeypatch):
    async with ledger_session(tmp_path / "moved.db") as session:
        yield await _mover(session, monkeypatch)


async def moved(mv: Mover, **changes) -> tuple[Torrent, str]:
    """A show whose episode moved to another folder; its old Season folder."""
    torrent, _ = await mv.placed()
    old = mv.folder(SEASON)
    assert old is not None
    assert (await mv.edit(torrent, **(changes or {"season": 2}))).status_code == 202
    await mv.settle()
    return torrent, old


class TestTheOldSeasonFolder:
    @pytest.mark.parametrize("omitted_from", ["the first look", "both walks"])
    async def test_a_file_a_listing_leaves_out_is_not_trashed(self, mv, omitted_from):
        """One listing PikPak calls complete proves nothing. A file the ledger
        knows is asked for by its ID, so even two such listings do not."""
        _, old = await moved(mv)
        mine = mv.drive.put_file(old, "mine.ass", size=9)
        if omitted_from == "both walks":
            mv.drive.omit(mine)
            (row,) = await mv.rows(CloudFile)
            mv.session.add(CloudFile(
                account_key=row.account_key, file_id=mine, attempt_id=row.attempt_id, kind=row.kind, origin=row.origin,
                placement=Placement.GONE, seen=row.seen, seen_parent_id=old, seen_name="mine.ass", size=9))
            await mv.session.commit()
            assert await clean_old_folder(mv) == "kept:not_empty (1 files: mine.ass)"
        else:
            mv.drive.omit(mine, listings=1)
            assert await clean_old_folder(mv) == "kept:not_empty (1 files: mine.ass)"
        assert not trashed(mv, mine) and not trashed(mv, old)

    async def test_a_file_that_came_after_the_first_look_keeps_it(self, mv):
        _, old = await moved(mv)
        assert (await clean_once(mv)).cleanup == "pending:empty_once"
        mine = mv.drive.put_file(old, "mine.ass", size=9)
        mv.clock.tick(days=1)
        assert (await clean_once(mv)).cleanup == "kept:not_empty (1 files: mine.ass)"
        assert not trashed(mv, mine)

    async def test_the_walk_is_the_last_read_before_the_trash(self, mv):
        await moved(mv)
        await clean_once(mv)
        mv.clock.tick(days=1)
        await clean_once(mv)
        names = [name for name, _ in mv.drive.calls]
        trash = len(names) - 1 - names[::-1].index("trash")
        assert names[trash - 1] == "walk"

    async def test_the_show_edited_back_uses_the_folder_again(self, mv):
        torrent, old = await moved(mv)
        assert (await clean_once_of(mv, 0)) == "pending:empty_once"
        assert (await mv.edit(torrent, season=1)).status_code == 202
        mv.clock.tick(days=1)
        assert (await clean_once_of(mv, 0)) == "kept:in_ledger"
        await mv.settle()
        assert mv.names(SEASON) == ["Show S01E03.mkv"] and not trashed(mv, old)

    async def test_a_crash_after_any_call_trashes_only_the_empty_folder(self, tmp_path, monkeypatch):
        calls = 0
        while True:
            calls += 1
            async with ledger_session(tmp_path / f"clean{calls}.db") as session:
                mv = await _mover(session, monkeypatch)
                _, old = await moved(mv)
                mv.drive.crash_after(calls)
                try:
                    await clean_old_folder(mv)
                except Crash:
                    await session.rollback()
                crashed = mv.drive._crash_in is None
                mv.drive._crash_in = None
                assert await clean_old_folder(mv) == "trashed", calls
                assert mv.drive.write_calls.count(("trash", (old,))) == 1, calls
                assert mv.names(SEASON_2) == ["Show S02E03.mkv"], calls
            if not crashed:
                break
        assert calls > 5


async def clean_once_of(mv: Mover, which: int) -> Optional[str]:
    await mv.run(relocate, "clean_old_folders", mv.session, mv.drive, library_path=LIBRARY, now_fn=mv.clock)
    rel = Relocation.read((await mv.relocates())[which].relocation)
    return None if rel is None else rel.cleanup


# A pinned folder


class TestAPinnedFolder:
    async def pin(self, mv: Mover, folder: str) -> None:
        """The show has a second card, and every card a folder of its own."""
        mv.session.add(Bangumi(series_id=mv._series, group_name="B"))
        await mv.session.flush()
        await mv.session.execute(update(Bangumi).values(path_override=folder))
        await mv.session.commit()

    async def pins(self, mv: Mover) -> list[Optional[str]]:
        return [card.path_override for card in await mv.rows(Bangumi)]

    async def test_a_move_of_the_show_clears_every_pin_once_it_is_done(self, mv):
        torrent, _ = await mv.placed()
        await self.pin(mv, SEASON)
        assert (await mv.edit(torrent, season=2)).status_code == 202
        assert await self.pins(mv) == [SEASON, SEASON]
        await mv.settle()
        assert await self.pins(mv) == [None, None]

    @pytest.mark.parametrize("changes", [{"official_title": "Renamed"}, {"season": 2}, {"year": "2026"}])
    async def test_an_edit_that_moves_no_file_clears_every_pin_at_once(self, mv, changes):
        torrent = await mv.torrent(EP3, length=700)
        await self.pin(mv, f"{LIBRARY}/Mine")
        assert (await mv.edit(torrent, **changes)).status_code == 200
        assert await self.pins(mv) == [None, None]

    async def test_an_edit_of_the_offset_keeps_them(self, mv):
        torrent, _ = await mv.placed()
        await self.pin(mv, SEASON)
        assert (await mv.edit(torrent, offset=1)).status_code == 202
        await mv.settle()
        assert mv.names(SEASON) == ["Show S01E04.mkv"]
        assert await self.pins(mv) == [SEASON, SEASON]


# Whose a file is


async def unproven(ow) -> tuple[int, str, str]:
    """A deleted card's download with no file list, ended; in its folder the
    owner took one file out and put one of the same size in."""
    ow.fail_fetch = True
    torrent = await ow.torrent("pack", {f"a/{EP3}": 700, f"a/{EP4}": 701})
    attempt_id = await ow.call("submit", torrent.id)
    task = (await ow.attempt(attempt_id)).pikpak_task_id
    root = ow.drive.finish_task(task, {EP3: (700, MKV), EP4: (701, MKV)}, root_name="pack")
    (own, taken) = (next(n for n in ow.drive.nodes.values() if n.name == name) for name in (EP3, EP4))
    taken.parent_id = await personal(ow)
    mine = ow.drive.put_file(root, "owner.mkv", size=701, mime_type=MKV)
    assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
    for _ in range(4):
        await tick(ow)
        ow.clock.tick(minutes=16)
    return attempt_id, own.file_id, mine


class TestFilesNothingProvesItsOwn:
    async def test_they_stay_and_the_owner_is_asked(self, ow, api):  # noqa: F811
        attempt_id, own, mine = await unproven(ow)
        assert not trashed(ow, own) and not trashed(ow, mine)
        (item,) = (await attention(api))["attempts"]
        assert (item["attempt_id"], item["unwanted"], item["torrent_name"]) == (attempt_id, True, "pack")
        assert item["actions"][0] == "confirm_files" and "abandon" in item["actions"]
        assert sorted(f["path"].rsplit("/")[-1] for f in item["candidates"]["files"]) == sorted([EP3, "owner.mkv"])

    async def test_given_up_they_stay_and_are_listed(self, ow, api):  # noqa: F811
        attempt_id, own, mine = await unproven(ow)
        assert (await _answer(api, kind="attempt", id=attempt_id, action="abandon"))["result"] == "done"
        for _ in range(3):
            await tick(ow)
            await ow.call("clean_inbox_folders")
            ow.clock.tick(days=1)
        assert (await ow.attempt(attempt_id)).state is AttemptState.ABANDONED
        assert not trashed(ow, own) and not trashed(ow, mine)
        assert (await attention(api))["count"] == 0
        left = await _left(api)
        assert {f["file_id"] for f in left.values()} == {own, mine}
        assert not any(f["can_trash"] for f in left.values())

    async def confirm(self, client, attempt_id: int, fingerprint: str):
        return await client.post(f"/api/v1/ledger/attempts/{attempt_id}/confirm-files",
                                 json={"fingerprint": fingerprint})

    async def test_confirmed_they_go_to_the_trash_and_never_into_the_library(self, ow, api):  # noqa: F811
        attempt_id, own, mine = await unproven(ow)
        (item,) = (await attention(api))["attempts"]
        said = await self.confirm(api, attempt_id, item["candidates"]["fingerprint"])
        assert (said.status_code, said.json()["result"], said.json()["trashed"]) == (200, "done", 2)
        assert trashed(ow, own) and trashed(ow, mine) and ow.names(SEASON) == []
        assert (await attention(api))["count"] == 0
        again = await self.confirm(api, attempt_id, item["candidates"]["fingerprint"])
        assert again.status_code == 422

    async def test_a_file_put_in_since_the_page_read_them_stops_the_confirm(self, ow, api):  # noqa: F811
        attempt_id, own, mine = await unproven(ow)
        (item,) = (await attention(api))["attempts"]
        late = ow.drive.put_file(ow.drive.nodes[own].parent_id, "late.mkv", size=3, mime_type=MKV)
        said = await self.confirm(api, attempt_id, item["candidates"]["fingerprint"])
        assert (said.status_code, said.json()["code"]) == (409, "listing_changed")
        assert not any(trashed(ow, f) for f in (own, mine, late))

    async def test_one_file_the_owner_swapped_in_is_not_its_own(self, ow):
        """The task names its one file by ID: another of that size is not it."""
        ow.fail_fetch = True
        torrent = await ow.torrent(EP3, length=700)
        attempt_id = await ow.call("submit", torrent.id)
        attempt = await ow.attempt(attempt_id)
        own = ow.drive.finish_task(attempt.pikpak_task_id, {EP3: (700, MKV)})
        ow.drive.nodes[own].parent_id = await personal(ow)
        mine = ow.drive.put_file(attempt.inbox_folder_id, "owner.mkv", size=700, mime_type=MKV)
        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        for _ in range(5):
            await tick(ow)
            ow.clock.tick(minutes=16)
        assert not trashed(ow, own) and not trashed(ow, mine)

    async def test_a_crash_after_any_call_of_the_confirm_ends_it(self, tmp_path, use):  # noqa: F811
        async def confirm(ow, made):
            await ow.confirm(made[0])
            await tick(ow)

        async def after(ow, made, calls):
            attempt = await ow.attempt(made[0])
            if attempt.state is AttemptState.INVENTORYING:
                await confirm(ow, made)
            await tick(ow)
            await tick(ow)
            assert trashed(ow, made[1]) and trashed(ow, made[2]), calls
            assert {op.state for op in await ow.ops()} == {OpState.COMMITTED}, calls

        assert await crashes(tmp_path, use, unproven, confirm, after) > 2


# A file the owner took out of the inbox


async def standby_moved_out(ow, downloaded: bool = True) -> tuple[Torrent, Torrent, str]:
    """A second release waits in the inbox; the owner moved its video away."""
    torrent, _ = await ow.placed(EP3)
    standby, attempt = await ow.later(torrent, "[A] Show - 03 [2160p].mkv", size=720)
    await ow.tidy_attempt(attempt)
    await ow.session.execute(update(Torrent).values(downloaded=downloaded))
    await ow.session.commit()
    (row,) = await ow.ledger(attempt)
    ow.drive.nodes[row.file_id].parent_id = await personal(ow)
    return torrent, standby, row.file_id


class TestAReleaseTheOwnerTookOut:
    async def let_go(self, ow, made, calls=None) -> None:
        _, standby, file_id = made
        row = await file_row(ow, file_id)
        assert not trashed(ow, file_id), calls
        assert (row.placement, row.slot_id, row.op_id) == (Placement.GONE, None, None), calls
        (member,) = await ow.members(SlotMember.torrent_id == standby.id)
        assert member.disposition is not MemberDisposition.AWAITING_OWNER, calls

    @pytest.mark.parametrize("downloaded", [True, False])
    async def test_it_waits_for_nobody_once_the_card_is_disabled(self, ow, api, downloaded):  # noqa: F811
        made = await standby_moved_out(ow, downloaded)
        assert (await act(ow, "disable_rule", made[0].bangumi_id)).status
        await self.let_go(ow, made)
        assert (await enable(ow, made[0].bangumi_id)).status
        shown = (await api.get("/api/v1/ledger/versions")).json()
        assert shown["waiting_count"] == 0 and (await attention(api))["count"] == 0

    async def test_a_crash_after_any_call_lets_it_go_too(self, tmp_path, use):  # noqa: F811
        async def disable(ow, made):
            await act(ow, "disable_rule", made[0].bangumi_id)

        async def after(ow, made, calls):
            await tick(ow)
            await tick(ow)
            await self.let_go(ow, made, calls)

        assert await crashes(tmp_path, use, standby_moved_out, disable, after) > 3


async def test_a_wanted_download_is_done_while_its_task_still_runs(ow):
    """The task rule holds what a removal trashes, not what the owner watches:
    a download whose files are all there is placed at once."""
    _, attempt_id, task = await two_files(ow)
    arrive(ow, task)
    ow.drive.start_task(task)
    await tick(ow)
    assert (await ow.attempt(attempt_id)).state is AttemptState.COMPLETE
    assert "Show S01E03.mkv" in ow.names(SEASON)
