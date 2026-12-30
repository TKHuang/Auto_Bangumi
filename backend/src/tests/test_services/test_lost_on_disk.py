"""A file that is gone from the disk while qBittorrent goes on listing its
torrent as whole: whether a file is there is what the disk shows.

qBittorrent 5.1.4 said ``progress`` 1 forty seconds after the file was deleted
(``test_qbittorrent_contract.py`` has it on real ones). On that word a switch
and "keep the current one" deleted the last copy of an episode."""

import json
from datetime import datetime

import pytest
from sqlalchemy import update

from module.api.v1 import bangumi as bangumi_api
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    MemberFileState,
    SwapStep,
    VersionSwap,
)
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.services import bangumi_download, version_center
from tests.show_rig import LIBRARY, NAME, Died

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

V1, V2, V3 = "[Group] Show - 06 [1080P]", "[Group] Show - 06v2 [1080P]", "[Group] Show - 06v3 [1080P]"
SEASON = "Show/Season 1"
OFFICIAL = f"{SEASON}/Show S01E06.mkv"
DONE = ("done", None, None)
LOST = ("conflict", None, "file_gone")


@pytest.fixture(autouse=True)
def _only_the_ticks_run(rig, monkeypatch):
    monkeypatch.setattr(version_center, "_wake", lambda: None)
    monkeypatch.setattr(bangumi_api, "wake_after_edit", lambda: None)
    monkeypatch.setattr(bangumi_download, "create_downloader", lambda _settings: rig.downloader)


async def ticks(rig, count=3):
    for _ in range(count):
        await rig.tick()


async def first_version(rig, **release) -> tuple[int, int]:
    [card] = await rig.show()
    v1 = await rig.release(card, V1, label="v1", **release)
    await rig.tick()
    return card, v1


async def page(rig, torrent: int) -> dict:
    """The episode of ``torrent`` as its page reads it."""
    async with rig.maker() as s:
        detail = await version_center.episode_detail(s, (await rig.slot(torrent)).id)
    assert detail is not None
    return detail


async def switch_to(rig, torrent: int) -> None:
    async with rig.maker() as s:
        slot, member = await rig.slot(torrent), await rig.member(torrent)
        answer = await version_center.switch(s, slot.id, member.id, slot.version)
    assert answer.status_code == 202, answer.msg_en


async def retry(rig, swap: int):
    async with rig.maker() as s:
        return await version_center.retry_swap(s, swap)


async def not_renamed(rig) -> dict[int, tuple[str, str | None]]:
    async with rig.maker() as s:
        answer = await bangumi_api.list_rename_conflicts(bangumi_id=None, session=s)
    return {row["torrent_id"]: (row["status"], row["error"]) for row in json.loads(answer.body)["conflicts"]}


async def is_in_use(rig, torrent: int) -> None:
    """The episode has this release, for the page and on the disk."""
    slot = await page(rig, torrent)
    assert slot["slot"]["active"]["member_id"] == (await rig.member(torrent)).id
    assert rig.disk()[OFFICIAL] == rig.names[(await rig.torrent(torrent)).hash]
    assert await rig.status(torrent) == DONE


async def has_no_file(rig, torrent: int) -> None:
    """The episode says so, and that this release has none."""
    slot = await page(rig, torrent)
    assert (slot["slot"]["state"], slot["slot"]["active"]) == ("empty", None)
    assert (await rig.member(torrent)).file_state == MemberFileState.MISSING


def deletes(rig, monkeypatch) -> list[set[str]]:
    """What was on the disk each time qBittorrent was sent a delete."""
    seen: list[set[str]] = []
    delete = rig.client.torrents_delete

    def look_first(delete_files, torrent_hashes):
        seen.append(set(rig.disk().values()))
        return delete(delete_files, torrent_hashes)

    monkeypatch.setattr(rig.client, "torrents_delete", look_first)
    return seen


# 1. A switch


async def test_a_switch_never_deletes_the_only_video_left(rig):
    """The delete of the old file never got out; before the next tick the new
    file went from the disk. The old one was deleted, and the swap was done."""
    card, v1 = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    retire = rig.downloader.inner.retire_file

    async def no_answer(*_):
        raise TimeoutError

    rig.downloader.inner.retire_file = no_answer
    await ticks(rig)
    assert (await rig.swaps())[0].step == SwapStep.STAGED
    await rig.lose(v2)
    rig.downloader.inner.retire_file = retire
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "source_dead")
    assert rig.disk() == {OFFICIAL: "v1"}
    await is_in_use(rig, v1)
    assert (await rig.member(v2)).file_state == MemberFileState.MISSING
    assert (await retry(rig, swap.id)).status_code == 422


LAST_LOOK = 13
"""The call of the tick that switches whose answer says done: what goes after
it is for the next look at the episode."""


@pytest.mark.parametrize("cut, nth", [
    *(("answered", nth) for nth in range(1, LAST_LOOK)),
    *((cut, nth) for cut in ("killed", "timed out", "timed out before") for nth in range(1, LAST_LOOK + 1))])
async def test_no_loss_between_two_calls_deletes_the_last_copy(rig, monkeypatch, cut, nth):
    """v2 goes from the disk with the ``nth`` call of the switch, which is
    answered, or cut off."""
    card, v1 = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    seen = deletes(rig, monkeypatch)

    async def lost():
        await rig.lose(v2)

    if cut == "answered":
        rig.downloader.fail_at(None)
    else:
        rig.downloader.fail_at(nth, Died() if cut == "killed" else TimeoutError(), lost=cut == "timed out before")
    rig.downloader.after[nth] = lost
    try:
        await rig.tick()
    except Died:
        pass
    assert not rig.downloader.after, "the switch makes fewer calls"
    rig.downloader.fail_at(None)
    await ticks(rig, 4)

    assert all("v2" in on_disk for on_disk in seen), "the old file went while the new one was not there"
    assert all(swap.step in FINISHED_SWAP_STEPS for swap in await rig.swaps())
    on_disk = set(rig.disk().values())
    assert "v2" not in on_disk
    # In use is what is there, under its name; done is never said of the lost one.
    if "v1" in on_disk:
        await is_in_use(rig, v1)
    else:
        await has_no_file(rig, v2)
    assert (await rig.edit(card, offset=1)).status_code == 200
    v3 = await rig.release(card, V3, minutes=90, label="v3")
    await ticks(rig)
    assert rig.disk() == {f"{SEASON}/Show S01E07.mkv": "v3"}
    assert (await rig.slot(v3)).active_member_id == (await rig.member(v3)).id


async def test_a_file_in_use_that_is_gone_from_the_disk_is_replaced_like_any_other(rig):
    """Its torrent goes with what is left of it: it would hold the name, and
    a recheck would bring the old file back over the new one."""
    [card] = await rig.show()
    v1 = await rig.release(card, V1, [f"{V1}.mkv", f"{V1}.sc.ass"], root="v1", label="v1")
    await rig.tick()
    await rig.lose(v1, ".mkv")
    v2 = await rig.release(card, V2, [f"{V2}.mkv", f"{V2}.zh.ass"], root="v2", minutes=60, label="v2")
    await ticks(rig)

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    assert rig.in_folder(SEASON) == {"Show S01E06.mkv": "v2", "Show S01E06.zh.ass": "v2"}
    await is_in_use(rig, v2)
    assert (await rig.torrent(v1)).hash not in rig.client.torrents


async def test_a_file_in_use_lost_before_its_delete_got_out_does_not_stop_the_switch(rig):
    card, v1 = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    retire = rig.downloader.inner.retire_file

    async def no_answer(*_):
        raise TimeoutError

    rig.downloader.inner.retire_file = no_answer
    await ticks(rig)
    await rig.lose(v1)
    rig.downloader.inner.retire_file = retire
    await ticks(rig)

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    await is_in_use(rig, v2)


@pytest.mark.parametrize("nth", range(1, 15))
@pytest.mark.parametrize("cut", ["killed", "timed out", "timed out before"])
async def test_such_a_switch_ends_the_same_whatever_call_was_cut_off(rig, cut, nth):
    card, v1 = await first_version(rig)
    await rig.lose(v1)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    rig.downloader.fail_at(nth, Died() if cut == "killed" else TimeoutError(), lost=cut == "timed out before")
    try:
        await rig.tick()
    except Died:
        pass
    assert len(rig.downloader.calls) >= nth, "the switch makes fewer calls"
    rig.downloader.fail_at(None)
    await ticks(rig, 4)

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    assert rig.disk() == {OFFICIAL: "v2"}
    await is_in_use(rig, v2)
    assert (await rig.torrent(v1)).hash not in rig.client.torrents


# 3. In use and done


async def test_a_switch_never_calls_a_file_in_use_that_went_right_after_it_was_placed(rig):
    card, v1 = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")

    async def lost():
        await rig.lose(v2)

    rig.downloader.meanwhile["place_file"] = lost
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "source_lost")
    assert rig.disk() == {}
    await has_no_file(rig, v2)
    assert [(await rig.member(t)).file_state for t in (v1, v2)] == [MemberFileState.TRASHED, MemberFileState.MISSING]

    # qBittorrent still lists v2 under the official name.
    v3 = await rig.release(card, V3, minutes=90, label="v3")
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v3"}
    await is_in_use(rig, v3)


def after_it_was_written_in_use(rig, do) -> None:
    """``do`` once the switch saw its new file in place, before its last look."""
    async def placed():
        rig.downloader.meanwhile["list_folder"] = do

    rig.downloader.meanwhile["place_file"] = placed


@pytest.mark.parametrize("gone", ["from the disk", "from qBittorrent"])
async def test_nor_one_that_went_right_after_it_was_seen_in_place(rig, gone):
    card, _ = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")

    async def lost():
        if gone == "from the disk":
            await rig.lose(v2)
        else:
            rig.client.torrents_delete(True, [(await rig.torrent(v2)).hash])

    after_it_was_written_in_use(rig, lost)
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "source_lost")
    await has_no_file(rig, v2)


async def test_nor_one_that_went_while_its_subtitles_were_named(rig):
    """The switch is over then, and the settle says it."""
    card, _ = await first_version(rig)
    v2 = await rig.release(card, V2, [f"{V2}.mkv", f"{V2}.sc.ass"], root="v2", minutes=60, label="v2")

    async def lost():
        await rig.lose(v2, ".mkv")

    rig.downloader.meanwhile["torrents_rename_file"] = lost
    await ticks(rig)

    assert (await rig.swaps())[0].step == SwapStep.DONE and await rig.status(v2) == LOST
    await has_no_file(rig, v2)


@pytest.mark.parametrize("ends", [False, True], ids=["in time", "too late"])
@pytest.mark.parametrize("call", ["retire_file", "place_file"])
async def test_a_new_file_that_downloads_again_is_in_use_only_once_it_is_whole(rig, call, ends):
    """A recheck after the old file went. Past the time limit the switch ends,
    and the settle goes on."""
    card, _ = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    torrent = rig.client.torrents[(await rig.torrent(v2)).hash]

    async def rechecked():
        torrent.progress = 0.0

    rig.downloader.meanwhile[call] = rechecked
    await ticks(rig)
    assert (await rig.swaps())[0].step == SwapStep.OLD_RETIRED
    assert (await rig.slot(v2)).active_member_id != (await rig.member(v2)).id
    if ends:
        async with rig.maker() as s:
            await s.execute(update(VersionSwap).values(deadline_at=datetime(2020, 1, 1)))
            await s.commit()
        await rig.tick()
        assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.FAILED, "timeout")]
        assert (await page(rig, v2))["slot"]["state"] == "empty"
        assert (await rig.edit(card, offset=0, official_title="New Show")).status_code == 200
    torrent.progress = 1.0
    await ticks(rig)

    title = "New Show" if ends else "Show"
    assert rig.disk() == {f"{title}/Season 1/{title} S01E06.mkv": "v2"}
    assert (await rig.slot(v2)).active_member_id == (await rig.member(v2)).id
    assert await rig.status(v2) == DONE


async def test_a_new_file_renamed_before_the_switch_was_done_gets_its_name_back(rig):
    card, _ = await first_version(rig)
    v2 = await rig.release(card, V2, [f"{V2}.mkv", f"{V2}.zh.ass"], root="v2", minutes=60, label="v2")

    async def renamed():
        rig.client.settle()
        rig.client.torrents_rename_file((await rig.torrent(v2)).hash, "Show S01E06.mkv", "mine.mkv")
        rig.client.settle()

    after_it_was_written_in_use(rig, renamed)
    await ticks(rig)

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.FAILED, "downloader_error")]
    await is_in_use(rig, v2)


# 2. Keep the current one


async def held_beside(rig) -> tuple[int, int]:
    a, b = await rig.show("Show", 1, "A", "B")
    ours = await rig.release(a, "[A] Show - 01 [1080P]", label="a1")
    await rig.tick()
    theirs = await rig.release(b, "[B] Show - 01 [1080P]", subgroup=2, minutes=9, label="b1")
    await rig.tick()
    assert (await rig.member(theirs)).hold_reason == "other_group"
    return ours, theirs


async def keep_current(rig, torrent: int):
    member = await rig.member(torrent)
    async with rig.maker() as s:
        return await version_center.resolve_conflict(s, member.slot_id, "keep_current", member.id)


async def nothing_was_put_away(rig, answer, torrent: int) -> None:
    assert (answer.status_code, answer.error_type) == (409, "retire_refused")
    assert "nothing was changed" in answer.msg_en and "没有改动任何东西" in answer.msg_zh
    await ticks(rig)
    assert "b1" in rig.disk().values()
    assert (await rig.member(torrent)).hold_reason == "other_group"


async def test_keeping_the_current_one_never_deletes_the_last_copy(rig):
    ours, theirs = await held_beside(rig)
    await rig.lose(ours)

    answer = await keep_current(rig, theirs)

    assert "no longer on the disk" in answer.msg_en and "已经不在硬盘上" in answer.msg_zh
    await nothing_was_put_away(rig, answer, theirs)


async def test_nor_when_the_file_goes_while_qbittorrent_is_asked_or_does_not_answer(rig):
    _, theirs = await held_beside(rig)
    rig.downloader.fail_at(1)
    answer = await keep_current(rig, theirs)
    assert (answer.status_code, answer.error_type) == (502, "downloader_error")
    rig.downloader.fail_at(None)

    files = rig.client.torrents_files

    def lost_right_after(torrent_hash):
        found = files(torrent_hash)
        rig.client.torrents_files = files
        rig.client.lose(f"{LIBRARY}/{SEASON}/Show S01E01.mkv")
        return found

    rig.client.torrents_files = lost_right_after
    await nothing_was_put_away(rig, await keep_current(rig, theirs), theirs)


# qBittorrent before 5.0 cannot show what is on the disk


async def test_before_5_0_a_switch_that_would_delete_says_why_it_does_not(rig):
    rig.client.version = "4.6.7"
    card, v1 = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code, swap.retired_file_id) == (SwapStep.FAILED, "cannot_see_disk", None)
    assert rig.disk() == {OFFICIAL: "v1", f"{SEASON}/{V2}.mkv": "v2"}
    await is_in_use(rig, v1)

    # What the page tells the owner to do.
    rig.client.torrents_delete(True, [(await rig.torrent(v1)).hash])
    rig.client.settle()
    assert (await retry(rig, swap.id)).status_code == 202
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v2"}
    await is_in_use(rig, v2)


async def test_before_5_0_keeping_the_current_one_deletes_nothing(rig):
    rig.client.version = "4.6.7"
    _, theirs = await held_beside(rig)

    answer = await keep_current(rig, theirs)

    assert "5.0" in answer.msg_en and "5.0" in answer.msg_zh
    await nothing_was_put_away(rig, answer, theirs)


# 5. Which file is read


async def with_a_menu(rig, first: str, second: str, wanted: str) -> tuple[int, int]:
    """A version of episode 6 from before, whose torrent has a second video.
    Only the ``wanted`` one is in the Season folder itself."""
    card, v1 = await first_version(rig)
    v2 = await rig.release(card, V2, [first, second], root="v2", minutes=60, label="v2",
                           rename_status="standby")
    async with rig.maker() as s:
        slot = await rig.slot(v1)
        repo = EpisodeVersionRepository(s)
        await repo.add_member(slot.id, v2, "", release_facts(await rig.member(v1)), MemberFileState.READY)
        await s.commit()
    assert [n for n in rig.in_folder(SEASON) if "/" not in n and n != "Show S01E06.mkv"] == [wanted]
    return v1, v2


async def test_a_switch_reads_the_file_it_renames_not_the_first_of_its_torrent(rig):
    _, v2 = await with_a_menu(rig, "Extras/[Group] Show - 01 Menu.mkv", f"{V2}.mkv", f"{V2}.mkv")
    await switch_to(rig, v2)
    await ticks(rig)

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    assert rig.in_folder(SEASON) == {"Show S01E06.mkv": "v2", "Extras/[Group] Show - 01 Menu.mkv": "v2"}


async def test_a_switch_never_puts_another_video_of_the_torrent_under_the_name(rig):
    other = "[Group] Show - 09 [1080P].mkv"
    v1, v2 = await with_a_menu(rig, f"Main/{V2}.mkv", other, other)
    await switch_to(rig, v2)
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "verify_mismatch")
    assert "E09" in swap.error_detail
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v1"
    await is_in_use(rig, v1)


# 7. The version switched to is gone before anything was done


@pytest.mark.parametrize("gone", ["from the disk", "from qBittorrent"])
async def test_a_requested_switch_to_a_version_that_is_gone_lets_the_next_one_through(rig, gone):
    card, v1 = await first_version(rig)
    async with rig.maker() as s:
        slot = await rig.slot(v1)
        await EpisodeVersionRepository(s).set_pinned(slot.id, slot.active_member_id, slot.version)
        await s.commit()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    await switch_to(rig, v2)
    if gone == "from the disk":
        await rig.lose(v2)
    else:
        rig.client.torrents_delete(True, [(await rig.torrent(v2)).hash])
        rig.client.settle()
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code, swap.retired_file_id) == (SwapStep.FAILED, "source_dead", None)
    await is_in_use(rig, v1)
    assert (await rig.member(v2)).file_state == MemberFileState.MISSING
    assert (await rig.slot(v2)).pinned_member_id is None
    [shown] = [m for m in (await page(rig, v2))["members"] if m["torrent_id"] == v2]
    assert (shown["can_switch"], shown["file_state"]) == (False, "missing")
    assert (await retry(rig, swap.id)).status_code == 422

    v3 = await rig.release(card, V3, minutes=90, label="v3")
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v3"}
    await is_in_use(rig, v3)


# The settle


@pytest.mark.parametrize("change", ["rename again", "new title"])
async def test_the_settle_says_that_a_file_is_gone_and_never_that_it_is_in_place(rig, change):
    card, v1 = await first_version(rig)
    async with rig.maker() as s:
        slot = await rig.slot(v1)
        await EpisodeVersionRepository(s).set_pinned(slot.id, slot.active_member_id, slot.version)
        await s.commit()
    await rig.lose(v1)
    if change == "new title":
        assert (await rig.edit(card, official_title="New Show")).status_code == 200
    else:
        async with rig.maker() as s:
            assert (await bangumi_api.retrigger_rename(card, session=s)).status_code == 200
    await rig.tick()

    assert await rig.status(v1) == LOST and await not_renamed(rig) == {v1: ("conflict", "file_gone")}
    await has_no_file(rig, v1)
    assert (await rig.slot(v1)).pinned_member_id is None
    rig.downloader.fail_at(None)
    await rig.tick()
    assert rig.downloader.calls == [], "nothing is asked again until the owner does something"

    # qBittorrent still lists it, under the name the next version gets.
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    title = "New Show" if change == "new title" else "Show"
    assert rig.disk() == {f"{title}/Season 1/{title} S01E06.mkv": "v2"}
    assert (await rig.slot(v2)).active_member_id == (await rig.member(v2)).id


async def test_a_file_that_is_gone_is_let_go_or_downloaded_again(rig):
    card, v1 = await first_version(rig)
    await rig.lose(v1)
    await rig.edit(card, official_title="New Show")
    await rig.tick()
    async with rig.maker() as s:
        assert (await version_center.let_go(s, v1)).status_code == 200
    assert await not_renamed(rig) == {}

    async with rig.maker() as s:
        answer = await bangumi_download.redownload_torrent(s, v1)
    assert answer.status_code == 200, answer.msg_en
    await ticks(rig)
    assert rig.disk() == {"New Show/Season 1/New Show S01E06.mkv": "v1"}
    assert await rig.status(v1) == DONE
    assert (await rig.slot(v1)).active_member_id == (await rig.member(v1)).id


async def test_a_version_that_stands_by_takes_the_place_of_a_file_that_is_gone(rig):
    card, v1 = await first_version(rig)
    async with rig.maker() as s:
        slot = await rig.slot(v1)
        await EpisodeVersionRepository(s).set_pinned(slot.id, slot.active_member_id, slot.version)
        await s.commit()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    assert (await rig.status(v2))[0] == "standby"
    await rig.lose(v1)
    async with rig.maker() as s:
        await bangumi_api.retrigger_rename(card, session=s)
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "v2"}
    await is_in_use(rig, v2)


async def test_a_new_release_that_is_gone_before_it_was_named_is_never_in_use(rig):
    [card] = await rig.show()
    v1 = await rig.release(card, V1, label="v1")
    await rig.lose(v1)
    await ticks(rig)

    assert await rig.status(v1) == LOST
    assert (await rig.torrent(v1)).renamed_at is None
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    await is_in_use(rig, v2)


@pytest.mark.parametrize("nth", range(1, 6))
@pytest.mark.parametrize("cut", ["answered", "killed", "timed out", "timed out before"])
async def test_the_settle_writes_no_file_as_there_that_went_before_its_last_look(rig, cut, nth):
    """The file goes with the ``nth`` call of the step that names it, which is
    answered, or cut off."""
    [card] = await rig.show()
    v1 = await rig.release(card, V1, label="v1")

    async def lost():
        await rig.lose(v1)

    if cut == "answered":
        rig.downloader.fail_at(None)
    else:
        rig.downloader.fail_at(nth, Died() if cut == "killed" else TimeoutError(), lost=cut == "timed out before")
    rig.downloader.after[nth] = lost
    try:
        await rig.tick()
    except Died:
        pass

    assert not rig.downloader.after, "the step makes fewer calls"
    assert (await rig.torrent(v1)).renamed_at is None and await rig.status(v1) != DONE
    rig.downloader.fail_at(None)
    await ticks(rig)
    assert await rig.status(v1) == LOST


async def test_a_pack_with_a_file_the_owner_deleted_is_settled_for_the_others(rig):
    [card] = await rig.show()
    names = {ep: NAME.format(ep=ep) for ep in (1, 2, 3)}
    pack = await rig.release(card, "[Group] Show [01-03][1080P]", [f"{n}.mkv" for n in names.values()],
                             root="Pack", label="pack")
    await rig.tick()
    assert await rig.status(pack) == DONE
    rig.client.lose(f"{LIBRARY}/{SEASON}/Show S01E02.mkv")

    assert (await rig.edit(card, offset=1)).status_code == 200
    await ticks(rig)

    assert rig.in_folder(SEASON) == {"Show S01E02.mkv": "pack", "Show S01E04.mkv": "pack"}
    assert await rig.status(pack) == LOST
    row = await rig.torrent(pack)
    assert (row.renamed_file_count, row.renamed_at is not None) == (2, True)


async def test_a_subtitle_the_owner_deleted_is_no_reason_to_wait(rig):
    [card] = await rig.show()
    v1 = await rig.release(card, V1, [f"{V1}.mkv", f"{V1}.sc.ass"], root="v1", label="v1")
    await rig.tick()
    await rig.lose(v1, ".ass")
    await rig.edit(card, official_title="New Show")
    await ticks(rig)

    assert rig.disk() == {"New Show/Season 1/New Show S01E06.mkv": "v1"}
    assert await rig.status(v1) == DONE
