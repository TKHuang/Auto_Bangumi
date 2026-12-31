"""The disk of the library goes away under a running qBittorrent (a NAS that
restarts, a drive that is unplugged) and comes back.

Its folders then read as not there, or as empty where the mount point stays,
and every torrent goes on reading whole. That is no word that the files are
gone: everything waits and nothing is written until the library is seen. A
library that is really empty makes nothing wait."""

import json
from datetime import datetime

import pytest
from sqlalchemy import select, update

from module.api.v1 import bangumi as bangumi_api
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    MemberFileState,
    SlotMember,
    SwapStep,
    VersionSwap,
)
from module.domain.models.owed import DownloaderRemoval
from module.repositories.downloader_removal import DownloaderRemovalRepository
from module.scheduler.jobs import rename as rename_module
from module.services import bangumi_download, bangumi_rules, version_center
from module.services.download_removal import left_files
from module.services.shown import Shown
from tests.show_rig import LIBRARY, NAME, Died

V1, V2 = NAME.format(ep=1), "[Group] Show - 01v2 [1080P]"
SEASON = "Show/Season 1"
OFFICIAL = f"{SEASON}/Show S01E01.mkv"
DONE = ("done", None, None)
PENDING = ("pending", None, None)


@pytest.fixture(autouse=True)
def _only_the_ticks_run(rig, monkeypatch):
    monkeypatch.setattr(version_center, "_wake", lambda: None)
    monkeypatch.setattr(bangumi_api, "wake_after_edit", lambda: None)
    monkeypatch.setattr(bangumi_download, "create_downloader", lambda _settings: rig.downloader)


@pytest.fixture(params=[True, False], ids=["an empty mount point", "no folder"])
def goes(request, rig):
    """The disk at a folder goes. The adapter reads both alike, so the tests
    that go through every call take the first alone."""
    def away(folder: str = LIBRARY) -> None:
        rig.client.away(folder, mount_point=request.param)
    return away


async def ticks(rig, count=3):
    for _ in range(count):
        await rig.tick()


async def first_version(rig) -> tuple[int, int]:
    [card] = await rig.show()
    v1 = await rig.release(card, V1, label="v1")
    await rig.tick()
    assert rig.disk() == {OFFICIAL: "v1"}
    return card, v1


async def not_renamed(rig) -> dict[int, tuple[str, str | None]]:
    async with rig.maker() as s:
        answer = await bangumi_api.list_rename_conflicts(bangumi_id=None, session=s)
    return {row["torrent_id"]: (row["status"], row["error"]) for row in json.loads(answer.body)["conflicts"]}


async def delete(rig, card: int):
    """The card goes with its files."""
    async with rig.maker() as s:
        return await bangumi_rules.delete_rule(s, card, True, Shown(cards={card: (await rig.card(card)).version}))


async def owed(rig) -> list[str]:
    """The torrents qBittorrent still has to delete."""
    async with rig.maker() as s:
        return [row.info_hash for row in await DownloaderRemovalRepository(s).owed()]


async def in_use(rig, torrent: int) -> None:
    slot, member = await rig.slot(torrent), await rig.member(torrent)
    assert slot.active_member_id == member.id and member.file_state == MemberFileState.READY
    assert await rig.status(torrent) == DONE


# The settle


async def test_an_edit_while_the_disk_is_away_waits_for_it(rig, goes):
    """Both episodes were called gone and taken from the card. A move sent
    then changes only the torrent: its files come back in the old folder."""
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2)
    await rig.tick()
    goes()

    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)
    assert {torrent.folder for torrent in rig.client.torrents.values()} == {f"{LIBRARY}/{SEASON}"}
    assert [await rig.status(t) for t in ids.values()] == [PENDING] * 2 and await not_renamed(rig) == {}
    assert [(await rig.member(t)).file_state for t in ids.values()] == [MemberFileState.READY] * 2

    rig.client.back()
    await ticks(rig)
    assert rig.disk() == {f"New Show/Season 1/New Show S01E0{n}.mkv": f"ep{n}" for n in (1, 2)}
    for torrent in ids.values():
        await in_use(rig, torrent)


async def test_a_qbittorrent_started_without_the_disk_is_waited_for_too(rig, goes):
    """It reads its torrents as ``missingFiles`` and 0 %, also once the disk
    is back, until it looks at them again."""
    card, v1 = await first_version(rig)
    goes()
    rig.client.restart()
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)
    assert await rig.status(v1) == PENDING and await not_renamed(rig) == {}

    rig.client.back()
    await ticks(rig)
    rig.client.restart()
    await ticks(rig)

    assert rig.disk() == {"New Show/Season 1/New Show S01E01.mkv": "v1"}
    await in_use(rig, v1)


@pytest.mark.parametrize("nth", range(1, 9))
async def test_a_disk_that_goes_between_two_calls_of_a_settle_loses_no_episode(rig, nth):
    card, v1 = await first_version(rig)
    assert (await rig.edit(card, official_title="New Show", offset=1)).status_code == 200

    async def away():
        rig.client.away(LIBRARY)

    rig.downloader.fail_at(None)
    rig.downloader.after[nth] = away
    await ticks(rig)
    assert rig.client._unmounted is not None, "the settle makes fewer calls"
    assert await not_renamed(rig) == {}
    rig.client.back()
    await ticks(rig)

    assert rig.disk() == {"New Show/Season 1/New Show S01E02.mkv": "v1"}
    await in_use(rig, v1)


async def test_one_disk_that_is_away_holds_up_no_show_of_another(rig, goes):
    """A card may have its files outside the library."""
    [away], [here] = await rig.show("Else", root_path="/media/Else"), await rig.show()
    one = await rig.release(away, "[Group] Else - 01 [1080P]", label="else")
    two = await rig.release(here, V1, label="v1")
    await rig.tick()
    goes("/media")
    for card, title in ((away, "New Else"), (here, "New Show")):
        assert (await rig.edit(card, official_title=title)).status_code == 200
    await ticks(rig)
    assert rig.disk()["New Show/Season 1/New Show S01E01.mkv"] == "v1" and await rig.status(two) == DONE
    assert await rig.status(one) == PENDING

    rig.client.back()
    await ticks(rig)
    await in_use(rig, one)
    assert (await rig.card(away)).save_path in {torrent.folder for torrent in rig.client.torrents.values()}


async def test_a_removal_that_waits_for_its_disk_holds_up_no_other_episode(rig, goes):
    """The rows of both episodes name one folder. The torrent of the second was
    moved to another disk in qBittorrent, and is to be downloaded again."""
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2)
    await rig.tick()
    rig.client.settle()
    elsewhere = (await rig.torrent(ids[2])).hash
    rig.client.torrents_set_location("/media/Show/Season 1", [elsewhere])
    goes("/media")
    async with rig.maker() as s:
        await bangumi_download.redownload_torrent(s, ids[2])
    assert await owed(rig) == [elsewhere]

    third = await rig.release(card, NAME.format(ep=3), label="ep3")
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "ep1", f"{SEASON}/Show S01E03.mkv": "ep3"}
    await in_use(rig, third)
    assert await owed(rig) == [elsewhere]

    rig.client.back()
    await rig.tick()
    assert await owed(rig) == [] and elsewhere not in rig.client.torrents


async def test_a_card_outside_the_library_does_not_need_the_library(rig, goes):
    _, v1 = await first_version(rig)
    goes()
    [card] = await rig.show("Else", root_path="/media/Else")
    other = await rig.release(card, "[Group] Else - 01 [1080P]", label="else")
    await ticks(rig)

    assert rig.disk() == {"/media/Else/Season 1/Else S01E01.mkv": "else"}
    await in_use(rig, other)
    rig.client.back()
    await in_use(rig, v1)


async def test_names_of_an_older_program_wait_for_the_disk(rig, goes, monkeypatch):
    [card] = await rig.show()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await rig.tick()
    [torrent] = rig.client.torrents.values()
    torrent.names = ["Show S01E01v2.mkv"]
    rig.client.disk[f"{LIBRARY}/{SEASON}/Show S01E01v2.mkv"] = rig.client.disk.pop(f"{LIBRARY}/{OFFICIAL}")
    goes()
    monkeypatch.setattr(rename_module, "_legacy_names_converged", False)
    await ticks(rig)
    rig.client.back()
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "v2"}
    await in_use(rig, v2)


# A switch


@pytest.mark.parametrize("nth", range(1, 19))
async def test_a_switch_waits_for_the_disk_at_each_step_past_its_time_limit(rig, nth):
    """The new file read as gone: the switch ended, or the old one was given
    up. Neither was."""
    card, _ = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")

    async def away():
        rig.client.away(LIBRARY)

    rig.downloader.fail_at(None)
    rig.downloader.after[nth] = away
    await ticks(rig)
    assert rig.client._unmounted is not None, "the switch makes fewer calls"
    before = [(swap.step, swap.error_code) for swap in await rig.swaps()]
    async with rig.maker() as s:
        await s.execute(update(VersionSwap).where(VersionSwap.step.not_in(FINISHED_SWAP_STEPS))
                        .values(deadline_at=datetime(2020, 1, 1)))
        await s.commit()
    await ticks(rig)
    assert [(swap.step, swap.error_code) for swap in await rig.swaps()] == before
    assert not any(code for _, code in before) and await not_renamed(rig) == {}
    async with rig.maker() as s:
        assert MemberFileState.MISSING not in (await s.execute(select(SlotMember.file_state))).scalars().all()
    rig.client.back()
    await ticks(rig, 4)

    assert [(swap.step, swap.error_code) for swap in await rig.swaps()] == [(SwapStep.DONE, None)]
    assert rig.disk() == {OFFICIAL: "v2"}
    await in_use(rig, v2)


async def test_keeping_the_current_one_deletes_nothing_while_the_disk_is_away(rig, goes):
    """With the disk back the release put away would be in no torrent."""
    a, b = await rig.show("Show", 1, "A", "B")
    await rig.release(a, "[A] Show - 01 [1080P]", label="a1")
    await rig.tick()
    theirs = await rig.release(b, "[B] Show - 01 [1080P]", subgroup=2, minutes=9, label="b1")
    await rig.tick()
    member = await rig.member(theirs)

    async def keep_current():
        async with rig.maker() as s:
            return await version_center.resolve_conflict(s, member.slot_id, "keep_current", member.id)

    goes()
    answer = await keep_current()
    assert answer.status_code == 409 and "disk may not be connected" in answer.msg_en
    assert "没有改动任何东西" in answer.msg_zh and "硬盘可能没有连接" in answer.msg_zh
    await ticks(rig)
    rig.client.back()
    assert sorted(rig.disk().values()) == ["a1", "b1"] and (await rig.member(theirs)).hold_reason == "other_group"

    assert (await keep_current()).status_code == 200
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "a1"}


# A removal


async def test_a_deleted_cards_files_go_once_the_disk_is_back(rig, goes):
    """qBittorrent let the torrent go, and the files came back without one."""
    card, _ = await first_version(rig)
    goes()

    answer = await delete(rig, card)
    assert answer.status and "the disk may not be connected" in answer.msg_en and "硬盘可能没有连接" in answer.msg_zh
    await ticks(rig)
    assert len(rig.client.torrents) == len(await owed(rig)) == 1

    rig.client.back()
    await rig.tick()
    assert rig.disk() == {} and rig.client.torrents == {} and await owed(rig) == []


async def test_a_removal_that_waits_for_its_disk_holds_up_no_other(rig, goes):
    [away], [here] = await rig.show("Else", root_path="/media/Else"), await rig.show()
    await rig.release(away, "[Group] Else - 01 [1080P]", label="else")
    await rig.release(here, V1, label="v1")
    await rig.tick()
    goes("/media")
    async with rig.maker() as s:
        shown = Shown(cards={card: (await rig.card(card)).version for card in (away, here)})
        answer = await bangumi_rules.delete_rules(s, [away, here], True, shown)
    assert answer.status and "1 torrent is not deleted yet" in answer.msg_en

    assert [torrent.folder for torrent in rig.client.torrents.values()] == ["/media/Else/Season 1"]
    [card] = await rig.show("Third")
    third = await rig.release(card, "[Group] Third - 01 [1080P]", label="third")
    await ticks(rig)
    await in_use(rig, third)
    rig.client.back()
    await rig.tick()
    assert rig.disk() == {"Third/Season 1/Third S01E01.mkv": "third"} and await owed(rig) == []


async def test_a_removal_goes_by_the_disk_the_torrent_is_on(rig, goes):
    """The rows name one folder. One of the torrents was moved to another disk
    in qBittorrent, and stays AutoBangumi's by its category."""
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2, 3)
    await rig.tick()
    rig.client.settle()
    elsewhere = (await rig.torrent(ids[1])).hash
    rig.client.torrents_set_location("/media/Show/Season 1", [elsewhere])
    goes("/media")

    answer = await delete(rig, card)
    assert answer.status and "1 torrent is not deleted yet" in answer.msg_en, answer.msg_en
    assert rig.disk() == {} and list(rig.client.torrents) == [elsewhere] == await owed(rig)
    await ticks(rig)
    assert await owed(rig) == [elsewhere]
    rig.client.back()
    await rig.tick()
    assert rig.disk() == {} and rig.client.torrents == {} and await owed(rig) == []


@pytest.mark.parametrize("nth", range(1, 5))
@pytest.mark.parametrize("how", ["times out before", "times out after", "dies after"])
async def test_a_removal_cut_off_while_the_disk_is_away_loses_no_file(rig, how, nth):
    card, _ = await first_version(rig)
    rig.client.away(LIBRARY)
    rig.downloader.fail_at(nth, Died() if how == "dies after" else TimeoutError(), lost=how == "times out before")
    try:
        await delete(rig, card)
        await ticks(rig)
    except Died:
        pass
    rig.downloader.fail_at(None)
    await ticks(rig)
    assert len(rig.client.torrents) == 1
    rig.client.back()
    await ticks(rig)

    assert rig.disk() == {} and rig.client.torrents == {} and await owed(rig) == []


@pytest.mark.parametrize("ask", ["delete", "edit"])
async def test_a_disk_mounted_below_the_library_is_waited_for_too(rig, goes, ask):
    """The library lists the folder of another disk and so was seen: every
    file on the one that is away read as deleted."""
    nas = f"{LIBRARY}/NAS"
    [other], [card] = await rig.show("Else"), await rig.show(root_path=f"{nas}/Show")
    await rig.release(other, "[Group] Else - 01 [1080P]", label="else")
    v1 = await rig.release(card, V1, label="v1")
    await rig.tick()
    before = rig.disk()
    goes(nas)

    if ask == "delete":
        assert "1 torrent is not deleted yet" in (await delete(rig, card)).msg_en
    else:
        assert (await rig.edit(card, offset=1)).status_code == 200
    await ticks(rig)
    assert await not_renamed(rig) == {}
    if ask == "edit":
        assert (await rig.member(v1)).file_state == MemberFileState.READY
    rig.client.back()
    assert rig.disk() == before
    await ticks(rig)

    left = {} if ask == "delete" else {"NAS/Show/Season 1/Show S01E02.mkv": "v1"}
    assert rig.disk() == {"Else/Season 1/Else S01E01.mkv": "else"} | left
    assert await owed(rig) == []


async def test_files_that_stayed_are_listed_while_the_disk_is_away(rig, goes):
    """They read as gone and left the page, and came back with the disk."""
    [card], [other] = await rig.show(), await rig.show("Else")
    await rig.release(card, V1, label="v1")
    await rig.release(other, "[Group] Else - 01 [1080P]", label="else")
    await rig.tick()
    rig.client.settle()
    rig.client.stuck.add(f"{LIBRARY}/{OFFICIAL}")
    await delete(rig, card)
    await ticks(rig)

    async def listed() -> list[object]:
        async with rig.maker() as s:
            return [row["files"] for row in await left_files(s)]

    assert await listed() == [[f"{LIBRARY}/{OFFICIAL}"]]
    goes()
    await ticks(rig)
    assert await listed() == [[f"{LIBRARY}/{OFFICIAL}"]]
    rig.client.back()
    await ticks(rig)
    assert await listed() == [[f"{LIBRARY}/{OFFICIAL}"]]
    rig.client.lose(f"{LIBRARY}/{OFFICIAL}")
    await ticks(rig)
    assert await listed() == []


# A library that is really empty


@pytest.mark.parametrize("left", ["the show's folder", "nothing"])
async def test_a_library_whose_last_show_was_deleted_makes_nothing_wait(rig, left):
    card, _ = await first_version(rig)
    assert "disk" not in (await delete(rig, card)).msg_en
    assert rig.client.torrents == {} and await owed(rig) == []
    if left == "nothing":
        rig.client.folders = {"/downloads", LIBRARY}
    [card] = await rig.show("Else")
    other = await rig.release(card, "[Group] Else - 01 [1080P]", progress=0, label="else")
    await rig.tick()
    [torrent] = rig.client.torrents.values()
    assert await rig.status(other) == PENDING

    rig.client.disk[f"{torrent.folder}/{torrent.names[0]}"] = torrent.hash
    torrent.progress = 1.0
    await rig.tick()
    assert rig.disk() == {"Else/Season 1/Else S01E01.mkv": "else"}
    await in_use(rig, other)


async def test_an_episode_deleted_by_hand_is_gone_while_the_library_is_seen(rig):
    """Also the last file there is: its show's folder says that the disk is there."""
    card, v1 = await first_version(rig)
    await rig.lose(v1)
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)
    assert await not_renamed(rig) == {v1: ("conflict", "file_gone")}


async def test_a_library_emptied_by_hand_waits_until_its_torrents_are_removed(rig):
    """It looks like a disk that is away; the removal says what ends it."""
    card, _ = await first_version(rig)
    rig.client.disk.clear()
    rig.client.folders = {"/downloads", LIBRARY}

    answer = await delete(rig, card)
    assert "remove the torrent in qBittorrent" in answer.msg_en and "移除这些种子" in answer.msg_zh
    await ticks(rig)
    assert len(await owed(rig)) == 1
    rig.client.torrents.clear()
    await rig.tick()

    async with rig.maker() as s:
        assert (await s.execute(select(DownloaderRemoval))).scalars().all() == []
