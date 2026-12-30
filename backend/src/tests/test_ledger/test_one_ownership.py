"""Whose a file in PikPak is: one rule for what a page lists, what it counts, what
an answer trashes and what it says. Each test does what the owner does, reads
the page and looks into the cloud after."""

from __future__ import annotations

import pytest

from module.concurrency.mutation import checked_entry
from module.conf import settings
from module.domain.ledger_states import (
    AttemptState,
    MemberDisposition,
    OpKind,
    OpState,
    Placement,
)
from module.domain.models.episode_version import SlotMember
from module.domain.models.ledger import CloudFile
from module.scheduler.jobs import rss_refresh
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import InboxService
from module.services.ledger_runtime import ledger_tick
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, ledger_session
from tests.ledger_ops_helpers import MKV
from tests.pack_helpers import NAME, SIZES, Packs, episode_file
from tests.test_ledger.test_pack_decision import (  # noqa: F401  (api: a fixture)
    _answer,
    _id,
    _left,
    _one_left,
    _short,
    _trash,
    _versions,
    api,
)
from tests.test_ledger.test_removal import (  # noqa: F401  (use: a fixture)
    EP3,
    act,
    file_row,
    trashed,
    use,
)
from tests.tidy_helpers import SEASON

EP3_2160 = "[A] Show - 03 [2160p].mkv"
EP3_ASS = "[A] Show - 03 [2160p].ass"


@pytest.fixture(autouse=True)
def quiet(monkeypatch) -> None:
    monkeypatch.setattr(rss_refresh, "wake_inbox_dispatch", lambda ids: None)


@pytest.fixture
def owned(use, monkeypatch):  # noqa: F811
    """The production tick runs on the test's drive, clock and torrents."""
    def _owned(owner: Packs) -> Packs:
        defaults = InboxService.__init__.__kwdefaults__
        monkeypatch.setitem(defaults, "now_fn", owner.clock)
        monkeypatch.setitem(defaults, "fetcher", owner.fetch)
        return use(owner)
    return _owned


@pytest.fixture
async def ow(tmp_path, owned):
    async with ledger_session(tmp_path / "owned.db") as session:
        yield owned(Packs(session))


async def minutes(ow, passes: int = 2) -> None:
    """The rename job's ledger pass, as production runs it."""
    for _ in range(passes):
        with checked_entry("job: rename"):
            await ledger_tick(ow.session, settings, ow.drive)
        ow.clock.tick(minutes=11)


async def crashes(tmp_path, owned, prepare, act_on, after) -> int:
    """``act_on`` with a crash after its first call, its second, ... until it
    needs no more; ``after`` runs each time. How many calls it takes."""
    calls = 0
    while True:
        calls += 1
        async with ledger_session(tmp_path / f"crash{calls}.db") as session:
            ow = owned(Packs(session))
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


async def drop(api) -> dict:  # noqa: F811
    """The owner drops the pack the page shows, with every file it counts."""
    (pack,) = (await _versions(api))["collections"]
    return await _answer(api, kind="pack", id=pack["torrent_id"], attempt_id=pack["attempt_id"], action="pack_drop",
                         files=[f["id"] for f in pack["inbox"]])


async def again(api) -> dict:  # noqa: F811
    (pack,) = (await _versions(api))["collections"]
    return await _answer(api, kind="pack", id=pack["torrent_id"], attempt_id=pack["attempt_id"],
                         action="pack_redownload")


async def elsewhere(ow, file_id: str) -> None:
    """The owner moves the file into a folder of their own."""
    ow.drive.nodes[file_id].parent_id = ow.make("Personal")


async def beside(ow, attempt_id: int) -> str:
    """A folder of the owner's in the download's, beside the task's root."""
    return ow.drive.put_folder((await ow.attempt(attempt_id)).inbox_folder_id, "mine")


# 1: one file per entry of the torrent


class TestASecondFileOfAnEpisode:
    @pytest.mark.parametrize("first", ["there", "moved out", "trashed"])
    async def test_it_is_the_owners_on_every_page_and_in_every_answer(self, ow, api, first):  # noqa: F811
        torrent, attempt_id = await _short(ow, (1,))
        card, name = torrent.bangumi_id, torrent.hash
        mine = ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, name, SIZES[1], MKV)
        own = _id(ow, episode_file(1))
        if first == "moved out":
            await elsewhere(ow, own)
        elif first == "trashed":
            ow.drive.nodes[own].trashed = True

        said = await drop(api)

        assert said["result"] == "needs_owner" and name in said["detail"]
        shown = (await _left(api))[name]
        assert (shown["file_id"], shown["yours"], shown["can_trash"]) == (mine, True, False)
        assert (await _trash(api, shown))["code"] == "not_ours"
        assert (await again(api))["result"] == "done"
        assert (await act(ow, "delete_rule", card)).status
        await minutes(ow)
        assert not trashed(ow, mine) and trashed(ow, own) is (first != "moved out")
        assert await ow.rows(CloudFile, CloudFile.file_id == mine) == []
        assert (await _left(api))[name]["yours"]

    async def test_of_two_that_could_be_it_neither_is_taken(self, ow, api):  # noqa: F811
        await ow.old_season()
        torrent = await ow.pack()
        attempt_id = await ow.partial(torrent, root_name=torrent.name)
        root = (await ow.attempt(attempt_id)).root_file_id
        ow.drive.put_file(ow.drive.put_folder(root, "more"), torrent.hash, SIZES[3], MKV)

        said = await drop(api)

        assert (said["result"], said["code"], said["not_trashed"], said["uncounted"]) == (
            "needs_owner", "not_trashed", 1, 1)
        both = [f for f in (await _versions(api))["leftovers"] if f["name"] == torrent.hash]
        assert [(f["yours"], f["can_trash"]) for f in both] == [(True, False)] * 2
        assert not any(name == "trash" for name, _ in ow.drive.write_calls)

    async def test_one_put_in_after_the_downloads_own_left_is_not_taken(self, ow, api):  # noqa: F811
        await ow.old_season()
        torrent = await ow.pack()
        attempt_id = await ow.partial(torrent, root_name=torrent.name)
        root = (await ow.attempt(attempt_id)).root_file_id
        await elsewhere(ow, _id(ow, torrent.hash))
        mine = ow.drive.put_file(root, torrent.hash, SIZES[3], MKV)

        await drop(api)
        await minutes(ow)

        (shown,) = (await _versions(api))["leftovers"]
        assert (shown["file_id"], shown["yours"], shown["can_trash"]) == (mine, True, False)
        assert not trashed(ow, mine)

    async def test_the_files_own_name_in_the_torrent_proves_it_too(self, ow, api):  # noqa: F811
        """One that arrived after the last inventory, and before the owner gave
        the download up, is its own when it has the name and the size."""
        _, attempt_id = await _short(ow, (1,))
        late = ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, episode_file(2), SIZES[2], MKV)

        said = await drop(api)

        assert (said["code"], said["trashed"]) == ("files_left", 1)  # the page never counted it
        shown = (await _left(api))[episode_file(2)]
        assert (shown["file_id"], shown["yours"], shown["episode"]) == (late, False, "第 2 集")
        assert (await _trash(api, shown))["trashed"] == 1


# 2 and 5: the list and its trash


async def _hash_named_left(ow) -> tuple[int, str]:
    """A download given up with one file the info-hash names, not recorded."""
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.partial(torrent, root_name=torrent.name)
    return attempt_id, _id(ow, torrent.hash)


class TestTheListAndItsTrash:
    async def test_a_renamed_download_folder_is_not_touched(self, ow, api):  # noqa: F811
        kept = await _one_left(ow, api)
        assert (await file_row(ow, kept["file_id"])).placement is Placement.INBOX
        attempt = await ow.attempt(kept["attempt_id"])
        ow.drive.nodes[attempt.inbox_folder_id].name = "mine"

        said = await _trash(api, kept)

        assert (said["result"], said["code"]) == ("refused", "folder_untouchable")
        assert not trashed(ow, kept["file_id"])
        assert kept["name"] not in await _left(api)
        assert (await file_row(ow, kept["file_id"])).placement is Placement.GONE

    @pytest.mark.parametrize("dropped", [False, True])
    async def test_nor_by_a_card_deleted_with_its_files_or_the_cleanup(self, ow, dropped):
        torrent, attempt_id = await _short(ow, (2,))
        if dropped:
            await ow.one("drop", await ow.the_pack(), trash=False)
        folder, own = (await ow.attempt(attempt_id)).inbox_folder_id, _id(ow, episode_file(2))
        ow.drive.nodes[folder].name = "mine"

        await act(ow, "delete_rule", torrent.bangumi_id)
        for _ in range(4):
            await minutes(ow, 1)
            ow.clock.tick(hours=25)

        assert not trashed(ow, own) and not trashed(ow, folder)

    async def test_a_file_beside_the_downloads_root_is_not_offered(self, ow, api):  # noqa: F811
        torrent, attempt_id = await _short(ow, (1,))
        mine = ow.drive.put_file(await beside(ow, attempt_id), torrent.hash, SIZES[2], MKV)
        await ow.run(ow.actions().attempts, "recheck", attempt_id)
        await ow.run(ow.actions().attempts, "abandon", attempt_id)

        shown = (await _left(api))[torrent.hash]
        assert (shown["yours"], shown["can_trash"]) == (True, False)
        assert (await _trash(api, shown))["code"] == "not_ours"
        assert not trashed(ow, mine)

    async def test_one_moved_beside_it_since_the_page_was_read_is_refused(self, ow, api):  # noqa: F811
        attempt_id, own = await _hash_named_left(ow)
        await ow.run(ow.actions().attempts, "abandon", attempt_id)
        (shown,) = (await _left(api)).values()
        assert shown["can_trash"]
        ow.drive.nodes[own].parent_id = await beside(ow, attempt_id)

        said = await _trash(api, shown)

        assert (said["result"], said["code"]) == ("refused", "not_ours")
        assert not trashed(ow, own)
        (shown,) = (await _left(api)).values()
        assert (shown["yours"], shown["can_trash"]) == (True, False)

    @pytest.mark.parametrize("recorded", [False, True])
    async def test_one_the_owner_took_out_is_named_never_done(self, ow, api, recorded):  # noqa: F811
        if recorded:
            kept = await _one_left(ow, api)
        else:
            attempt_id, _ = await _hash_named_left(ow)
            await ow.run(ow.actions().attempts, "abandon", attempt_id)
            (kept,) = (await _left(api)).values()
        await elsewhere(ow, kept["file_id"])

        said = await _trash(api, kept)

        assert (said["result"], said["code"]) == ("needs_owner", "not_trashed")
        assert kept["name"] in said["detail"]
        assert not trashed(ow, kept["file_id"]) and await _left(api) == {}


# 3: a download given up before it was read in full


async def _half_read(ow) -> tuple[int, list[str]]:
    """Two of four files arrived; every listing so far left the second out."""
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.call("submit", torrent.id)
    await ow.sent(torrent.id)
    ow.drive.finish_task((await ow.attempt(attempt_id)).pikpak_task_id, ow.arrived((1, 2)), root_name=torrent.name)
    files = [_id(ow, episode_file(n)) for n in (1, 2)]
    ow.drive.omit(files[1])
    for _ in range(4):
        await ow.call("advance", attempt_id)
        ow.clock.tick(hours=1)
    return attempt_id, files


async def _give_up(ow, how: str = "redownload") -> None:
    pack = await ow.the_pack()
    said = await ow.one(how, pack, trash=False)
    assert said.result.value == "done"


def _looks(ow, folder_id: str) -> int:
    return ow.drive.calls.count(("walk", (folder_id,)))


class TestADownloadGivenUpUnread:
    @pytest.mark.parametrize("how", ["redownload", "drop"])
    async def test_a_tick_finds_what_the_answer_did_not_wait_for(self, ow, api, monkeypatch, how):  # noqa: F811
        attempt_id, files = await _half_read(ow)
        folder = (await ow.attempt(attempt_id)).inbox_folder_id
        with monkeypatch.context() as broken:
            async def unread(_folder):
                raise DriveError("timed out")
            broken.setattr(ow.drive, "walk", unread)
            await _give_up(ow, how)
        assert list(await _left(api)) == [episode_file(1)]
        ow.drive.break_listing(folder)
        await minutes(ow)
        assert list(await _left(api)) == [episode_file(1)]
        ow.drive.mend_listing(folder)
        ow.drive.unomit(files[1])

        await minutes(ow)

        left = await _left(api)
        assert {n: (f["file_id"], f["can_trash"]) for n, f in left.items()} == {
            episode_file(n): (files[n - 1], True) for n in (1, 2)}
        looked = _looks(ow, folder)
        await minutes(ow, 4)
        assert _looks(ow, folder) == looked  # read in full once: no more looks
        for shown in left.values():
            assert (await _trash(api, shown))["trashed"] == 1
        assert all(trashed(ow, f) for f in files)

    async def test_what_its_task_still_brings_is_listed(self, ow, api):  # noqa: F811
        _, attempt_id = await _short(ow, (1,))
        attempt = await ow.attempt(attempt_id)
        task, root = attempt.pikpak_task_id, attempt.root_file_id
        ow.drive.start_task(task)
        await _give_up(ow)
        await minutes(ow)
        ow.drive.put_file(root, episode_file(2), SIZES[2], MKV)
        ow.drive.tasks[task].phase = "complete"

        await minutes(ow)

        assert sorted(await _left(api)) == [episode_file(1), episode_file(2)]

    async def test_a_folder_that_is_gone_is_looked_at_once(self, ow, api):  # noqa: F811
        attempt_id, _ = await _half_read(ow)
        await _give_up(ow)
        folder = (await ow.attempt(attempt_id)).inbox_folder_id
        ow.drive.nodes[folder].trashed = True
        await minutes(ow)
        assert await _left(api) == {}
        seen = len([c for c in ow.drive.calls if c == ("stat", (folder,))])
        await minutes(ow, 3)
        assert len([c for c in ow.drive.calls if c == ("stat", (folder,))]) == seen

    async def test_a_crash_after_any_call_lists_them_all_in_the_end(self, tmp_path, owned):
        async def prepare(ow):
            made = await _half_read(ow)
            await _give_up(ow)
            ow.drive.unomit(made[1][1])
            return made

        async def look(ow, _made):
            with checked_entry("job: rename"):
                await ledger_tick(ow.session, settings, ow.drive)

        async def after(ow, made, calls):
            ow.clock.tick(minutes=11)
            await minutes(ow)
            rows = {f.file_id: f.placement for f in await ow.ledger(made[0])}
            assert rows == dict.fromkeys(made[1], Placement.INBOX), calls
            assert not any(trashed(ow, f) for f in made[1]), calls

        assert await crashes(tmp_path, owned, prepare, look, after) > 4


# 4 and 6: an answer names each counted file it did not trash


class TestACountedFileThatStays:
    @pytest.mark.parametrize("recorded", [True, False])
    async def test_a_drop_names_one_the_owner_moved(self, ow, api, recorded):  # noqa: F811
        if recorded:
            await _short(ow, (1, 2))
            taken, name, trashed_too = _id(ow, episode_file(2)), episode_file(2), 1
        else:
            _, taken = await _hash_named_left(ow)
            name, trashed_too = ow.drive.nodes[taken].name, 0
        (pack,) = (await _versions(api))["collections"]
        assert taken in [f["id"] for f in pack["inbox"]]
        await elsewhere(ow, taken)

        said = await drop(api)

        assert (said["result"], said["code"], said.get("trashed", 0)) == ("needs_owner", "not_trashed", trashed_too)
        assert name in said["detail"]
        assert not trashed(ow, taken)

    async def test_a_replace_names_one_the_ledger_never_held(self, ow, api, monkeypatch):  # noqa: F811
        """The first download's file was counted and only a drop takes it."""
        _, left = await _hash_named_left(ow)
        torrent = (await ow.the_pack()).torrent
        with monkeypatch.context() as broken:
            async def unread(_folder):
                raise DriveError("timed out")
            broken.setattr(ow.drive, "walk", unread)
            await _give_up(ow)
        assert await ow.rows(CloudFile, CloudFile.file_id == left) == []
        await ow.full(torrent)
        pack = await ow.the_pack()
        old = next(e for e in pack.episodes if e.number == 1)
        await ow.audit(old.slot.id)
        pack = await ow.the_pack()
        (pick,) = ow.picks(pack, (1,))
        said = await _answer(
            api, kind="pack", id=pack.torrent.id, attempt_id=pack.attempt.id, action="pack_replace", files=[left],
            episodes=[{"slot_id": pick.slot_id, "member_id": pick.member_id,
                       "shown_slot_version": pick.shown_slot_version,
                       "bind": {"member_id": pick.bind.member_id, "file_id": pick.bind.file_id,
                                "fingerprint": pick.bind.fingerprint}}])

        assert (said["result"], said["code"]) == ("needs_owner", "not_trashed")
        assert torrent.hash in said["detail"]
        assert not trashed(ow, left)


# 7: a stopped reject


async def _waiting_version(ow, *, subtitle: bool = False) -> dict:
    """E03 plays; another release of it waits in the inbox."""
    torrent, _ = await ow.placed(EP3)
    if subtitle:
        standby = await ow.torrent("[A] Show - 03 [2160p]", {EP3_2160: 720, EP3_ASS: 5}, salt="subtitled")
        attempt = await ow.complete(standby, {EP3_2160: (720, MKV), EP3_ASS: (5, "text/x-ssa")},
                                    root_name=standby.name)
    else:
        standby, attempt = await ow.later(torrent, EP3_2160, size=720)
    await ow.tidy_attempt(attempt)
    (member,) = await ow.members(SlotMember.torrent_id == standby.id)
    return {"card": torrent.bangumi_id, "member": member.id, "slot": member.slot_id, "attempt": attempt,
            "torrent": standby.id, "file": (await ow.ledger(attempt))[0].file_id, "place": f"{INBOX}/a/{attempt}"}


async def _shelved_version(ow) -> dict:
    """The waiting release replaced E03: the old one is on the shelf."""
    made = await _waiting_version(ow)
    slot = await ow.slot()
    assert (await ow.op("replace", made["slot"], made["member"], slot.version)).result.value == "done"
    (old,) = [m for m in await ow.members(SlotMember.slot_id == made["slot"]) if m.id != made["member"]]
    (row,) = await ow.rows(CloudFile, CloudFile.id == old.file_ref)
    assert row.placement is Placement.SHELF
    return made | {"member": old.id, "file": row.file_id, "torrent": old.torrent_id, "attempt": row.attempt_id,
                   "place": f"{SEASON}/.versions"}


async def _stopped_reject(ow, made: dict, mode: str = "refuse") -> int:
    ow.drive.fail_next_write(mode)
    slot = await ow.slot()
    await ow.op("reject", made["slot"], made["member"], slot.version)
    for _ in range(4 if mode == "lost" else 0):
        await minutes(ow, 1)
    (op,) = [o for o in await ow.ops() if o.kind is OpKind.REJECT]
    assert op.state is OpState.NEEDS_OWNER
    return op.id


async def _episode(api) -> dict:  # noqa: F811
    (show,) = (await _versions(api))["shows"]
    (episode,) = show["episodes"]
    return episode


VERSIONS = pytest.mark.parametrize("version", [_waiting_version, _shelved_version], ids=["waiting", "shelved"])


class TestAStoppedReject:
    @VERSIONS
    @pytest.mark.parametrize("mode, may_go", [("refuse", False), ("lost", True)])
    async def test_the_owner_ends_it_and_reads_where_the_file_is(self, ow, api, version, mode, may_go):  # noqa: F811
        made = await version(ow)
        op_id = await _stopped_reject(ow, made, mode)
        assert (await act(ow, "delete_rule", made["card"], False)).status_code == 409
        (item,) = (await api.get("/api/v1/ledger/attention")).json()["ops"]
        assert item["actions"] == ["retry", "discard"]

        said = await _answer(api, kind="op", id=op_id, action="discard")

        assert (said["result"], said["op_state"]) == ("done", "committed")
        (left,) = said["left"]
        assert (left["folder"], left["read"], left["may_go"]) == (made["place"], True, may_go)
        assert left["name"] == ow.drive.nodes[made["file"]].name
        assert not trashed(ow, made["file"])
        row = await file_row(ow, made["file"])
        assert (row.placement, row.slot_id, row.op_id) == (Placement.GONE, None, None)
        assert (await api.get("/api/v1/ledger/attention")).json()["count"] == 0

        # Decided: nobody is asked again, and nothing of the episode is held.
        episode = await _episode(api)
        assert (episode["busy"], episode["awaiting"], episode["set_aside"], episode["shelf"]) == (False, [], [], [])
        (shown,) = [m for m in episode["rejected"] if m["member_id"] == made["member"]]
        assert (shown["disposition"], shown["can_take_back"]) == ("rejected", False)
        await minutes(ow)
        assert (await _episode(api))["awaiting"] == [] and not trashed(ow, made["file"])
        assert (await _answer(api, kind="op", id=op_id, action="discard"))["code"] == "op_not_waiting"
        assert (await act(ow, "delete_rule", made["card"], False)).status

    async def test_the_kept_inbox_file_is_listed_as_the_owners(self, ow, api):  # noqa: F811
        made = await _waiting_version(ow)
        op_id = await _stopped_reject(ow, made)
        await _answer(api, kind="op", id=op_id, action="discard")

        shown = (await _left(api))[EP3_2160]

        assert (shown["file_id"], shown["folder"]) == (made["file"], made["place"])
        assert (shown["given_up"], shown["yours"], shown["can_trash"]) == (True, True, False)
        assert (await _trash(api, shown))["code"] == "not_ours"
        await elsewhere(ow, made["file"])
        for _ in range(3):
            await minutes(ow, 1)
            ow.clock.tick(days=1)
        assert await _left(api) == {} and not trashed(ow, made["file"])

    async def test_a_kept_shelf_file_is_no_inbox_leftover(self, ow, api):  # noqa: F811
        made = await _shelved_version(ow)
        await _answer(api, kind="op", id=await _stopped_reject(ow, made), action="discard")
        assert await _left(api) == {}

    async def test_a_refused_subtitle_stops_it_too_and_is_listed(self, ow, api):  # noqa: F811
        """The video went; a subtitle nobody trashed was on no page."""
        made = await _waiting_version(ow, subtitle=True)
        rows = {r.source_rel_path.rsplit("/")[-1]: r.file_id for r in await ow.ledger(made["attempt"])}
        sent = []

        def refuse_the_subtitle(call, args):
            if call == "trash":
                sent.append(args[0])
                if args[0] == rows[EP3_ASS] and sent.count(args[0]) == 1:
                    ow.drive.fail_next_write("refuse")
        ow.drive.on_call = refuse_the_subtitle
        slot = await ow.slot()
        reply = await ow.op("reject", made["slot"], made["member"], slot.version)
        assert (reply.result.value, reply.code) == ("needs_owner", "write_refused")
        assert trashed(ow, rows[EP3_2160]) and not trashed(ow, rows[EP3_ASS])

        said = await _answer(api, kind="op", id=reply.op_id, action="discard")

        assert [f["name"] for f in said["left"]] == [EP3_ASS]
        assert list(await _left(api)) == [EP3_ASS]
        (member,) = await ow.members(SlotMember.id == made["member"])
        assert member.disposition is MemberDisposition.REJECTED

    async def test_a_packs_download_is_done_once_its_last_file_is_given_up(self, ow, api):  # noqa: F811
        """E01 of the pack plays, its other video waits: the reject of that one
        was all the torrent waited for."""
        old = await ow.old_season((1,))
        torrent = await ow.pack((1, 2))
        await ow.full(torrent, (1, 2))
        assert (await ow.torrent_row(torrent.id)).renamed_at is None
        (member,) = [m for m in await ow.members(SlotMember.slot_id == old[1].slot_id) if m.torrent_id == torrent.id]
        ow.drive.fail_next_write("refuse")
        op = await ow.op("reject", old[1].slot_id, member.id, None)
        assert op.result.value == "needs_owner"

        assert (await _answer(api, kind="op", id=op.op_id, action="discard"))["result"] == "done"

        assert (await ow.torrent_row(torrent.id)).renamed_at is not None

    @VERSIONS
    async def test_a_crash_after_any_call_and_a_second_press_end_it(self, tmp_path, owned, version):
        async def prepare(ow):
            made = await version(ow)
            return made | {"op": await _stopped_reject(ow, made)}

        async def discard(ow, made):
            await ow.op("discard", made["op"])

        async def after(ow, made, calls):
            (op,) = [o for o in await ow.ops() if o.id == made["op"]]
            if op.state is OpState.NEEDS_OWNER:
                await discard(ow, made)
            await minutes(ow)
            (op,) = [o for o in await ow.ops() if o.id == made["op"]]
            assert op.state is OpState.COMMITTED, calls
            assert not trashed(ow, made["file"]), calls
            (member,) = await ow.members(SlotMember.id == made["member"])
            assert member.disposition is MemberDisposition.REJECTED, calls
            assert (await act(ow, "delete_rule", made["card"], False)).status, calls

        assert await crashes(tmp_path, owned, prepare, discard, after) > 1


async def test_the_page_and_the_ledger_agree_on_an_unfinished_download(ow, api):  # noqa: F811
    """What the pack's page counts is what a look then records."""
    attempt_id, own = await _hash_named_left(ow)
    (pack,) = (await _versions(api))["collections"]
    assert [f["id"] for f in pack["inbox"]] == [own]
    assert (await ow.attempt(attempt_id)).state is AttemptState.INVENTORYING
    await _give_up(ow, "redownload")
    row = await file_row(ow, own)
    assert (row.manifest_index, row.source_rel_path) == (2, f"{NAME}/{row.seen_name}")
