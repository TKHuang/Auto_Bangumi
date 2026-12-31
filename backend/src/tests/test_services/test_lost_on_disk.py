"""A file that is gone from the disk while qBittorrent goes on listing its
torrent as whole: whether a file is there is what the disk shows.

qBittorrent 5.1.4 said ``progress`` 1 forty seconds after the file was deleted
(``test_qbittorrent_contract.py`` has it on real ones). On that word a switch
and "keep the current one" deleted the last copy of an episode."""

import json
from datetime import datetime

import pytest
from sqlalchemy import select, update

from module.api.v1 import bangumi as bangumi_api
from module.conf import settings
from module.domain.episode_versions import HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    VersionSwap,
)
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.repositories.torrent import TorrentRepository
from module.services import bangumi_download, bangumi_rules, version_center
from module.services.bangumi_merge import merge_and_commit, undo_and_commit
from module.services.card_status import list_cards
from module.services.download_removal import count_cards_downloads
from module.services.downloader import qbittorrent
from module.services.episode_backfill import backfill_episode_slots
from module.services.shown import Shown
from module.services.version_swap import VersionSwapService, version_policy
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


async def press_retry(rig, torrent: int) -> None:
    async with rig.maker() as s:
        assert (await bangumi_api.retry_rename_conflict(torrent, session=s)).status_code == 200


async def look_again(rig, card: int) -> None:
    """The owner asks for the names of the card's files again."""
    async with rig.maker() as s:
        assert (await bangumi_api.retrigger_rename(card, session=s)).status_code == 200


async def pin_in_use(rig, torrent: int) -> None:
    async with rig.maker() as s:
        slot = await rig.slot(torrent)
        await EpisodeVersionRepository(s).set_pinned(slot.id, slot.active_member_id, slot.version)
        await s.commit()


async def counted(rig) -> tuple[int, int]:
    """The episodes the homepage calls complete, and all it has."""
    async with rig.maker() as s:
        [card] = await list_cards(s)
    return card.completed_count, card.episode_count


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


@pytest.mark.parametrize("nth", range(1, 11))
async def test_the_look_at_the_new_file_is_the_last_thing_before_the_old_one_goes(rig, monkeypatch, nth):
    """The new file goes from the disk right after the ``nth`` listing that
    shows it, unless the delete is the very next call."""
    card, v1 = await first_version(rig)
    await rig.release(card, V2, minutes=60, label="v2")
    path = f"{LIBRARY}/{SEASON}/{V2}.mkv"
    seen, armed, sent = 0, False, []

    def watched(name, call):
        def run(*args, **kwargs):
            nonlocal seen, armed
            if armed:
                armed = False
                if name == "torrents_delete":
                    sent.append("right after the look")
                else:
                    rig.client.lose(path)
            elif name == "torrents_delete":
                sent.append("v2" if path in rig.client.disk else "the only one")
            answer = call(*args, **kwargs)
            if name == "app_get_directory_content" and path in answer and not sent:
                seen += 1
                armed = seen == nth
            return answer
        return run

    for name in ("torrents_info", "torrents_files", "app_get_directory_content", "torrents_export",
                 "torrents_delete", "torrents_rename_file"):
        monkeypatch.setattr(rig.client, name, watched(name, getattr(rig.client, name)))
    await ticks(rig)

    assert seen >= nth, "the switch looks less often"
    assert "the only one" not in sent
    assert set(rig.disk().values()) in ({"v1"}, {"v2"})


@pytest.mark.parametrize("cut", ["killed", "timed out"])
@pytest.mark.parametrize("old", ["there", "lost"])
async def test_a_delete_without_an_answer_never_takes_the_file_that_follows(rig, monkeypatch, old, cut):
    """qBittorrent before 5.2 deletes what has the names a moment after it
    answers. The answer was lost, and the new version had the name by then;
    or the old file was still there, and read as somebody else's."""
    card, v1 = await first_version(rig)
    await pin_in_use(rig, v1)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    await switch_to(rig, v2)
    if old == "lost":
        await rig.lose(v1)
    delete = rig.client.torrents_delete

    def unanswered(**asked):
        monkeypatch.setattr(rig.client, "torrents_delete", delete)
        delete(**asked)
        raise Died() if cut == "killed" else TimeoutError()

    monkeypatch.setattr(rig.client, "torrents_delete", unanswered)
    try:
        await rig.tick()
    except Died:
        pass
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "v2"}
    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    await is_in_use(rig, v2)


async def test_a_text_file_of_a_lost_version_does_not_keep_it_in_use(rig):
    """Any file of the old torrent that is no subtitle was its video."""
    card, v1 = await first_version(rig, files=[f"{V1}.mkv", "notes.txt"], root="v1")
    await pin_in_use(rig, v1)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    await switch_to(rig, v2)
    await rig.lose(v1, ".mkv")
    await rig.lose(v2)
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "source_lost")
    assert (await page(rig, v1))["slot"]["active"] is None


# A name that is taken from a file that is gone


async def lost_and_replaced(rig) -> tuple[int, int, int]:
    """v1 is gone, v2 has the episode and its name; the torrent of v1 is held."""
    card, v1 = await first_version(rig)
    await rig.lose(v1)
    await look_again(rig, card)
    await rig.tick()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    await is_in_use(rig, v2)
    return card, v1, v2


async def test_a_version_put_back_under_the_name_it_was_given_can_be_switched_to(rig):
    """That name had no extension: the page listed a version that could be
    switched to, and no switch ever found a video of it."""
    _, v1, _ = await lost_and_replaced(rig)
    info_hash = (await rig.torrent(v1)).hash
    [name] = rig.client.torrents[info_hash].names
    rig.client.disk[f"{LIBRARY}/{SEASON}/{name}"] = info_hash
    await press_retry(rig, v1)
    await ticks(rig)
    assert await rig.status(v1) == ("standby", None, None)

    await switch_to(rig, v1)
    await ticks(rig)

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    assert rig.disk() == {OFFICIAL: "v1"}


async def test_the_name_it_is_given_is_nobodys(rig):
    """The file the owner has under that name was taken for the lost one, and
    went with its torrent."""
    card, v1 = await first_version(rig)
    info_hash = (await rig.torrent(v1)).hash
    await rig.lose(v1)
    theirs = [f"{info_hash}-0.old", f"{info_hash}-0.old.mkv"]
    for name in theirs:
        rig.put(f"{LIBRARY}/{SEASON}", name)
    await look_again(rig, card)
    await rig.tick()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    assert rig.disk()[OFFICIAL] == "v2" and await rig.status(v2) == DONE

    async with rig.maker() as s:
        shown = Shown(cards={card: (await rig.card(card)).version})
        assert (await bangumi_rules.disable_rule(s, card, True, shown)).status_code == 200
    await ticks(rig)
    assert rig.client.torrents == {}
    assert sorted(rig.in_folder(SEASON)) == sorted(theirs)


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


async def test_a_name_whose_file_was_deleted_before_the_first_look_is_not_taken_at_once(rig, monkeypatch):
    """AutoBangumi runs, and has not looked at qBittorrent yet when the owner
    deletes a torrent: that it is not in the first list says nothing, and
    before 5.0 qBittorrent cannot show that its file is still there."""
    rig.client.version = "4.6.7"
    [card] = await rig.show()
    await rig.release(card, V1, label="v1")
    old = rig.client.serve("old", [(OFFICIAL.rpartition("/")[2], b"old")])
    rig.client.hold("old", f"{LIBRARY}/{SEASON}", category="Personal")
    monkeypatch.setattr(qbittorrent, "_known", None)

    rig.client.torrents_delete(True, [old])
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v1"}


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


async def test_before_5_0_the_owners_own_delete_is_over_before_its_name_is_given(rig):
    """What the page tells the owner to do, and "Try again" right after it:
    qBittorrent answers before the file goes, and shows no file."""
    rig.client.version = "4.6.7"
    card, v1 = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    [swap] = await rig.swaps()
    rig.client.torrents_delete(True, [(await rig.torrent(v1)).hash])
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


async def test_keeping_the_current_one_looks_at_its_episode_and_not_at_its_extras(rig):
    """A menu the owner deselected is not there, and never was: the version
    in use is."""
    menu = "Extras/[Group] Show - 01 Menu.mkv"
    _, v2 = await with_a_menu(rig, menu, f"{V2}.mkv", f"{V2}.mkv")
    await switch_to(rig, v2)
    await ticks(rig)
    rig.client.deselect((await rig.torrent(v2)).hash, 0)
    [other] = await rig.show("Else")
    slot = await rig.slot(v2)
    async with rig.maker() as s:
        await s.execute(update(Bangumi).where(Bangumi.id == other).values(
            series_id=slot.series_id, group_name="B", mikan_subgroup_id=2))
        await EpisodeVersionRepository(s).set_pinned(slot.id, None, slot.version)
        await s.commit()
    theirs = await rig.release(other, "[B] Show - 06 [1080P]", subgroup=2, minutes=90, label="b1")
    await ticks(rig)
    assert (await rig.member(theirs)).hold_reason == "other_group"

    answer = await keep_current(rig, theirs)

    assert answer.status_code == 200, answer.msg_en
    assert rig.disk() == {OFFICIAL: "v2"}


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


OTHER = "[Other] Show - 06 [1080P]"


@pytest.mark.parametrize("asked", [False, True], ids=["nobody asked", "asked in the same step"])
async def test_a_file_in_use_that_is_gone_is_lost_once_another_release_is_decided_about(rig, asked):
    """The settle believed its rows: the new release was held against a file
    nobody has, and the owner asked to choose between the two."""
    card, v1 = await first_version(rig)
    await rig.lose(v1)
    if asked:
        await look_again(rig, card)
    other = await rig.release(card, OTHER, minutes=60, subgroup=2, label="other")
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "other"}
    await is_in_use(rig, other)
    assert (await rig.member(other)).hold_reason is None
    assert (await rig.member(v1)).file_state == MemberFileState.MISSING
    assert await not_renamed(rig) == {v1: ("conflict", "file_gone")}


async def test_what_is_left_of_it_stays_in_qbittorrent_under_another_name(rig):
    """Another group's release does not replace it by itself, so nobody asked
    to delete it. A recheck brings its video back next to the new one."""
    [card] = await rig.show()
    v1 = await rig.release(card, V1, [f"{V1}.mkv", "notes.txt"], root="v1", label="v1")
    await rig.tick()
    await rig.lose(v1, ".mkv")
    other = await rig.release(card, OTHER, minutes=60, subgroup=2, label="other")
    await ticks(rig)

    assert rig.in_folder(SEASON) == {"Show S01E06.mkv": "other", "notes.txt": "v1"}
    await is_in_use(rig, other)
    assert await rig.swaps() == [] and await not_renamed(rig) == {v1: ("conflict", "file_gone")}
    held = (await rig.downloader.held([(await rig.torrent(v1)).hash]))
    assert "Show S01E06.mkv" not in {file.name for torrent in held.values() for file in torrent.files}


@pytest.mark.parametrize("how", ["its torrent and file", "its torrent, and the file stays"])
async def test_a_file_in_use_whose_torrent_went_is_lost_only_with_its_file(rig, how):
    card, v1 = await first_version(rig)
    info_hash = (await rig.torrent(v1)).hash
    rig.client.torrents_delete(how == "its torrent and file", [info_hash])
    rig.client.settle()
    other = await rig.release(card, OTHER, minutes=60, subgroup=2, label="other")
    await ticks(rig)

    if how == "its torrent and file":
        assert rig.disk() == {OFFICIAL: "other"}
        await is_in_use(rig, other)
        assert await not_renamed(rig) == {v1: ("conflict", "not_held")}
    else:
        assert rig.disk()[OFFICIAL] == "v1"
        assert (await rig.member(other)).hold_reason == "other_group"
        assert (await rig.slot(v1)).active_member_id == (await rig.member(v1)).id


@pytest.mark.parametrize("nth", range(1, 9))
@pytest.mark.parametrize("cut", ["killed", "timed out", "timed out before"])
async def test_the_next_release_takes_the_episode_whatever_call_was_cut_off(rig, cut, nth):
    card, v1 = await first_version(rig)
    await rig.lose(v1)
    other = await rig.release(card, OTHER, minutes=60, subgroup=2, label="other")
    rig.downloader.fail_at(nth, Died() if cut == "killed" else TimeoutError(), lost=cut == "timed out before")
    try:
        await rig.tick()
    except Died:
        pass
    assert len(rig.downloader.calls) >= nth, "the tick makes fewer calls"
    rig.downloader.fail_at(None)
    await ticks(rig, 4)

    assert rig.disk() == {OFFICIAL: "other"}
    await is_in_use(rig, other)
    assert await not_renamed(rig) == {v1: ("conflict", "file_gone")}


# Which releases follow the one that took the place


async def another_took_it(rig) -> tuple[int, int, int]:
    """v1 is gone, and the release of another group has the episode."""
    card, v1 = await first_version(rig)
    await rig.lose(v1)
    other = await rig.release(card, OTHER, minutes=60, subgroup=2, label="other")
    await ticks(rig)
    await is_in_use(rig, other)
    return card, v1, other


async def keep_both(rig, torrent: int) -> None:
    member = await rig.member(torrent)
    async with rig.maker() as s:
        answer = await version_center.resolve_conflict(s, member.slot_id, "keep_both", member.id)
    assert (answer.status_code, answer.msg_en) == (200, "Kept both")


async def test_the_next_version_of_the_one_that_took_the_place_replaces_it(rig):
    """The episode went on following the group whose release is gone."""
    card, _, _ = await another_took_it(rig)
    newer = await rig.release(card, OTHER.replace("06", "06v2"), minutes=90, subgroup=2, label="other v2")
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "other v2"}
    await is_in_use(rig, newer)


async def test_a_lost_version_put_back_never_replaces_the_one_that_took_its_place(rig):
    """The page says to put it back and press "Retry rename": that deleted
    the release in use."""
    _, v1, other = await another_took_it(rig)
    info_hash = (await rig.torrent(v1)).hash
    [name] = rig.client.torrents[info_hash].names
    rig.client.disk[f"{LIBRARY}/{SEASON}/{name}"] = info_hash
    await press_retry(rig, v1)
    await ticks(rig, 4)

    assert set(rig.disk().values()) == {"v1", "other"} and await rig.swaps() == []
    await is_in_use(rig, other)


@pytest.mark.parametrize("how, name, group", [
    ("the first was lost", V2, 1),
    ("the owner switched to it, then followed the latest again", V2, 1),
    ("the owner switched to it, then followed the latest again", OTHER.replace("06", "06v2"), 2),
], ids=["the first was lost", "switched by hand", "switched by hand, and its own next version"])
async def test_keep_both_never_replaces_the_one_in_use(rig, how, name, group):
    if how == "the first was lost":
        card, _, other = await another_took_it(rig)
    else:
        card, _ = await first_version(rig)
        other = await rig.release(card, OTHER, minutes=60, subgroup=2, label="other")
        await ticks(rig)
        await switch_to(rig, other)
        await ticks(rig)
        async with rig.maker() as s:
            slot = await rig.slot(other)
            assert (await version_center.follow_latest(s, slot.id, slot.version)).status
        await ticks(rig)
        await is_in_use(rig, other)
    before = len(await rig.swaps())
    v2 = await rig.release(card, name, minutes=90, subgroup=group, label="v2")
    await ticks(rig)
    assert (await rig.member(v2)).hold_reason == "other_group"

    await keep_both(rig, v2)
    await ticks(rig, 4)

    assert set(rig.disk().values()) == {"other", "v2"} and len(await rig.swaps()) == before
    await is_in_use(rig, other)


# A question about a version that is gone


@pytest.mark.parametrize("lost", ["the held one", "the one in use"])
async def test_a_question_between_two_versions_ends_when_one_is_gone(rig, lost):
    """It went on, and "keep both" answered "Kept both" about one file."""
    ours, theirs = await held_beside(rig)
    gone, stays = (theirs, ours) if lost == "the held one" else (ours, theirs)
    await rig.lose(gone)
    await look_again(rig, (await rig.torrent(gone)).bangumi_id)
    await ticks(rig)

    member = await rig.member(theirs)
    async with rig.maker() as s:
        assert (await version_center.list_conflicts(s, None)).data["conflicts"] == []
        answer = await version_center.resolve_conflict(s, member.slot_id, "keep_both", member.id)
    assert (answer.status_code, answer.error_type) == (422, "member_not_held")
    answer = await keep_current(rig, theirs)
    assert (answer.status_code, answer.error_type) == (422, "member_not_held"), "nobody put it away before"
    assert await not_renamed(rig) == {gone: ("conflict", "file_gone")}
    assert (await rig.slot(stays)).active_member_id == (await rig.member(stays)).id
    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "a1" if stays == ours else "b1"}
    assert await rig.status(stays) == DONE


async def test_the_switches_the_question_stopped_go_on_after_it(rig):
    """A question about how names are read stops the switches of the whole show."""
    card, v1 = await first_version(rig)
    asked = await rig.release(card, NAME.format(ep=1), label="ep1")
    await rig.tick()
    async with rig.maker() as s:
        member = await rig.member(asked)
        assert await EpisodeVersionRepository(s).hold_member(
            member.id, HoldReason.MULTI_CANDIDATES, "?", member.version)
        await s.commit()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    assert rig.disk()[OFFICIAL] == "v1"
    assert await rig.status(v2) == ("standby", None, None)

    await rig.lose(asked)
    async with rig.maker() as s:
        await TorrentRepository(s).settle_again([asked])
        await s.commit()
    await ticks(rig, 4)

    assert rig.disk() == {OFFICIAL: "v2"}
    await is_in_use(rig, v2)


@pytest.mark.parametrize("gone", ["the other one asked about", "a bystander"])
async def test_a_question_about_a_misread_name_ends_only_with_one_it_was_about(rig, gone):
    """The owner is asked which of two was read as the wrong episode. The one
    left is decided about again, but not because a third is gone."""
    card, v1 = await first_version(rig)
    old = await rig.release(card, V1.replace("1080P", "1080P][BIG5"), minutes=-60, label="old")
    await rig.tick()
    async with rig.maker() as s:
        repo = EpisodeVersionRepository(s)
        if (held := await rig.member(old)).hold_reason is not None:
            assert await repo.clear_hold(held.id, held.version)
        await s.commit()
    asked = [await rig.release(card, name, minutes=60, label=label) for name, label in ((V2, "v2"), (V3, "v3"))]
    await rig.tick()
    assert [(await rig.member(torrent)).hold_reason for torrent in asked] == [HoldReason.MULTI_CANDIDATES] * 2
    if gone == "a bystander":
        async with rig.maker() as s:
            held = await rig.member(asked[1])
            assert await EpisodeVersionRepository(s).clear_hold(held.id, held.version)
            await s.commit()
    lost = old if gone == "a bystander" else asked[1]
    await rig.lose(lost)
    async with rig.maker() as s:
        await TorrentRepository(s).settle_again([lost])
        await s.commit()
    await ticks(rig, 4)

    assert (await rig.member(lost)).file_state is MemberFileState.MISSING
    if gone == "a bystander":
        assert (await rig.member(asked[0])).hold_reason is HoldReason.MULTI_CANDIDATES
        await is_in_use(rig, v1)
    else:
        await is_in_use(rig, asked[0])


@pytest.mark.parametrize("lost", ["the first", "the second"])
async def test_the_one_left_of_a_question_is_decided_again_when_the_show_is_edited_too(rig, lost):
    """One step found the one gone and wrote what it had found of the other
    before: a name taken by nobody, on no page that could end it."""
    card, v1 = await first_version(rig)
    asked = [await rig.release(card, name, minutes=60, label=label) for name, label in ((V2, "v2"), (V3, "v3"))]
    await rig.tick()
    assert [(await rig.member(torrent)).hold_reason for torrent in asked] == [HoldReason.MULTI_CANDIDATES] * 2
    gone, left = asked if lost == "the first" else asked[::-1]
    await rig.lose(gone)

    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig, 4)

    assert await rig.status(left) == DONE and await not_renamed(rig) == {gone: LOST[::2]}
    assert rig.disk() == {"New Show/Season 1/New Show S01E06.mkv": rig.names[(await rig.torrent(left)).hash]}


# What the homepage counts


def pack_of_three(rig, card: int):
    return rig.release(card, "[Group] Show [01-03][1080P]", [f"{NAME.format(ep=ep)}.mkv" for ep in (1, 2, 3)],
                       root="Pack", label="pack")


async def test_a_collection_none_of_whose_videos_is_left_is_not_complete(rig):
    """The homepage went on counting it."""
    [card] = await rig.show()
    pack = await pack_of_three(rig, card)
    await rig.tick()
    assert await counted(rig) == (1, 1)
    there = dict(rig.client.disk)
    await rig.lose(pack)
    await look_again(rig, card)
    await ticks(rig)
    assert await rig.status(pack) == LOST
    assert await counted(rig) == (0, 1)

    rig.client.disk |= there
    await press_retry(rig, pack)
    await ticks(rig)
    assert await rig.status(pack) == DONE and await counted(rig) == (1, 1)


@pytest.mark.parametrize("left", [[], [1, 3]], ids=["nothing is left", "two of three are left"])
async def test_a_collection_the_owner_lets_go_of_counts_only_what_is_there(rig, left):
    """Removed in qBittorrent with its files, it went on counting as complete
    after "Let it go"."""
    [card] = await rig.show()
    pack = await pack_of_three(rig, card)
    await rig.tick()
    if left:
        await rig.lose(pack, "02.mkv")
    else:
        rig.client.torrents_delete(True, [(await rig.torrent(pack)).hash])
        rig.client.settle()
    await look_again(rig, card)
    await ticks(rig)
    assert await not_renamed(rig) == {pack: ("conflict", "file_gone" if left else "not_held")}

    async with rig.maker() as s:
        assert (await version_center.let_go(s, pack)).status_code == 200
    await ticks(rig)
    assert await not_renamed(rig) == {} and await counted(rig) == ((1, 1) if left else (0, 1))


async def test_one_put_back_after_its_card_was_disabled_is_found_again(rig):
    """The episodes of a disabled card are still there to watch: its files
    are looked for as long as they were there once."""
    [card] = await rig.show()
    pack = await pack_of_three(rig, card)
    await rig.tick()
    there = dict(rig.client.disk)
    await rig.lose(pack)
    await look_again(rig, card)
    await ticks(rig)
    async with rig.maker() as s:
        shown = Shown(cards={card: (await rig.card(card)).version})
        assert (await bangumi_rules.disable_rule(s, card, False, shown)).status_code == 200

    rig.client.disk |= there
    await press_retry(rig, pack)
    await ticks(rig)
    assert await rig.status(pack) == DONE


# A file the owner deselected in qBittorrent


@pytest.mark.parametrize("files", [[f"{V1}.mkv"], [f"{V1}.mkv", "notes.txt"]], ids=["alone", "beside another file"])
async def test_a_video_deselected_in_qbittorrent_is_not_there_until_it_is_selected_and_comes(rig, files):
    """The torrent is complete without it: the settle named a file nobody has,
    and the episode was in use."""
    [card] = await rig.show()
    v1 = await rig.release(card, V1, files, root="v1" if len(files) > 1 else None, label="v1")
    info_hash = (await rig.torrent(v1)).hash
    rig.client.deselect(info_hash, 0)
    await ticks(rig)
    assert await rig.status(v1) == LOST and await not_renamed(rig) == {v1: ("conflict", "file_gone")}
    assert await counted(rig) == (0, 1)

    # The ways out the page names.
    rig.client.torrents_file_priority(info_hash, [0], 1)
    await press_retry(rig, v1)
    await ticks(rig)
    assert await rig.status(v1) == ("pending", None, None) and await not_renamed(rig) == {}
    rig.client.comes(info_hash, 0)
    await ticks(rig)
    await is_in_use(rig, v1)
    assert await counted(rig) == (1, 1)


async def test_the_next_release_takes_the_place_of_a_deselected_one(rig):
    [card] = await rig.show()
    v1 = await rig.release(card, V1, [f"{V1}.mkv", "notes.txt"], root="v1", label="v1")
    rig.client.deselect((await rig.torrent(v1)).hash, 0)
    await ticks(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    await is_in_use(rig, v2)


async def test_a_pack_with_a_deselected_episode_is_settled_for_the_others(rig):
    [card] = await rig.show()
    pack = await pack_of_three(rig, card)
    info_hash = (await rig.torrent(pack)).hash
    rig.client.deselect(info_hash, 1)
    await ticks(rig)

    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "pack", "Show S01E03.mkv": "pack"}
    assert await rig.status(pack) == LOST and (await rig.torrent(pack)).renamed_file_count == 2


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


@pytest.mark.parametrize("told", ["still asked", "let go"])
@pytest.mark.parametrize("edit, where", [
    ({"official_title": "New Show"}, "New Show/Season 1/New Show S01E06.mkv"),
    ({"offset": 1}, f"{SEASON}/Show S01E07.mkv"), ({"season": 2}, "Show/Season 2/Show S02E06.mkv"), (None, OFFICIAL),
], ids=["title", "offset", "season", "rename again"])
async def test_one_put_back_is_found_when_the_owner_asks_about_the_show_again(rig, edit, where, told):
    """Nothing looked at it again but "Retry rename", which one the owner let
    go of has not: the episode stayed missing with its file in the folder."""
    card, v1 = await first_version(rig)
    rig.put(f"{LIBRARY}/{SEASON}", "Other.mkv")
    there = dict(rig.client.disk)
    await rig.lose(v1)
    await look_again(rig, card)
    await ticks(rig)
    assert await rig.status(v1) == LOST
    if told == "let go":
        async with rig.maker() as s:
            assert (await version_center.let_go(s, v1)).status_code == 200

    rig.client.disk |= there
    if edit is None:
        await look_again(rig, card)
    else:
        assert (await rig.edit(card, **edit)).status_code == 200
    await ticks(rig)
    assert await rig.status(v1) == DONE and rig.disk()[where] == "v1"
    assert await not_renamed(rig) == {} and await counted(rig) == (1, 1)


async def test_one_that_is_gone_is_not_asked_about_once_another_has_its_episode(rig):
    card, v1 = await first_version(rig)
    await rig.lose(v1)
    other = await rig.release(card, OTHER, minutes=30, subgroup=2, label="other")
    await ticks(rig)
    assert await rig.status(v1) == LOST
    async with rig.maker() as s:
        assert (await version_center.let_go(s, v1)).status_code == 200

    await rig.edit(card, official_title="New Show")
    await ticks(rig)
    assert rig.disk() == {"New Show/Season 1/New Show S01E06.mkv": "other"}
    assert await not_renamed(rig) == {} and await rig.status(other) == DONE


@pytest.mark.parametrize("undone", [False, True], ids=["merged", "and undone"])
@pytest.mark.parametrize("twin", [False, True], ids=["of one card", "both cards list it"])
async def test_a_replaced_release_stays_gone_through_a_merge(rig, twin, undone):
    """That a switch deleted it was written on its episode alone, which a
    merge of two shows takes it out of: it was looked for again, called lost,
    and counted as an episode of its own."""
    loser, v1 = await first_version(rig)
    await rig.release(loser, V2, minutes=60, label="v2")
    await ticks(rig, 6)
    assert rig.disk() == {OFFICIAL: "v2"}
    [winner] = await rig.show("Final")
    if twin:
        gone = await rig.torrent(v1)
        async with rig.maker() as s:
            s.add(Torrent(bangumi_id=winner, name=gone.name, url="", hash=gone.hash, state=TorrentState.EXCLUDED))
            await s.commit()
    async with rig.maker() as s:
        history = await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
    await ticks(rig)
    if undone:
        async with rig.maker() as s:
            await undo_and_commit(s, history_id=history.id, undone_by="owner")
        await ticks(rig)

    assert rig.disk() == {OFFICIAL if undone else "Final/Season 1/Final S01E06.mkv": "v2"}
    assert await not_renamed(rig) == {}
    async with rig.maker() as s:
        # The next start gives a release from before its episode a place in it.
        await backfill_episode_slots(s, version_policy(settings.bangumi_manage), "advance")
        await s.commit()
        rows = (await s.execute(select(Torrent.held, SlotMember.file_state).outerjoin(
            SlotMember, SlotMember.torrent_id == Torrent.id).where(Torrent.state != TorrentState.EXCLUDED))).all()
    assert {state for held, state in rows if held is False} <= {None, MemberFileState.TRASHED}
    async with rig.maker() as s:
        assert sorted((c.completed_count, c.episode_count) for c in await list_cards(s)) == (
            [(0, 0), (1, 1)] if undone else [(1, 1)])


@pytest.mark.parametrize("since", ["gone", "downloaded again", "another card's", "the owner's own"])
async def test_what_an_older_program_deleted_is_told_by_the_downloader(rig, since):
    """It wrote that on the version alone, and left it there when the owner
    downloaded the torrent again."""
    card, v1 = await first_version(rig)
    await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig, 6)
    async with rig.maker() as s:
        await s.execute(update(Torrent).where(Torrent.id == v1).values(
            held=None, rename_status="pending"))
        await s.commit()
    old = await rig.torrent(v1)
    if since == "downloaded again":
        rig.client.hold(old.url, f"{LIBRARY}/{SEASON}")
    elif since == "another card's":
        [other] = await rig.show("Else")
        rig.client.hold(old.url, f"{LIBRARY}/Else/Season 1")
        async with rig.maker() as s:
            s.add(Torrent(bangumi_id=other, name=old.name, url=old.url, hash=old.hash, downloaded=True,
                          pikpak_cloud_path=f"{LIBRARY}/Else/Season 1"))
            await s.commit()
    elif since == "the owner's own":
        rig.client.hold(old.url, "/private/mine", category="Personal")

    await rig.tick()
    assert (await rig.torrent(v1)).held is (since == "downloaded again")
    if since != "downloaded again":
        assert await rig.status(v1) == DONE and await not_renamed(rig) == {}


@pytest.mark.parametrize("why", ["its filter", "it waits for review"])
async def test_a_torrent_a_card_never_had_is_not_told_gone(rig, why):
    """Another card has it, and goes with its files."""
    [a], [b] = await rig.show("Show"), await rig.show("Else")
    v1 = await rig.torrent(await rig.release(a, V1, label="v1"))
    async with rig.maker() as s:
        await s.execute(update(Bangumi).where(Bangumi.id == b).values(
            **{"filter": "1080"} if why == "its filter" else {"pending_review": True}))
        s.add(Torrent(bangumi_id=b, name=v1.name, url=v1.url, hash=v1.hash))
        await s.commit()
    await ticks(rig)
    async with rig.maker() as s:
        shown = Shown(cards={a: (await rig.card(a)).version})
        assert (await bangumi_rules.delete_rule(s, a, True, shown)).status_code == 200
    await ticks(rig)
    assert rig.client.torrents == {} and await not_renamed(rig) == {}


async def _both_have(rig, card, torrent, **said) -> Torrent:
    """Card ``card`` has this torrent of another card too."""
    t = await rig.torrent(torrent)
    async with rig.maker() as s:
        twin = Torrent(**{"bangumi_id": card, "name": t.name, "url": t.url, "hash": t.hash, "downloaded": True,
                          "pikpak_cloud_path": t.pikpak_cloud_path, "mikan_subgroup_id": 1,
                          "created_at": t.created_at} | said)
        s.add(twin)
        await s.commit()
    await ticks(rig)
    return twin


async def _merged(rig, winner: int, loser: int) -> int:
    async with rig.maker() as s:
        history = await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
    await ticks(rig, 8)
    return history.id


async def _undone(rig, history: int) -> tuple[dict[int, tuple[int, int]], list[tuple[int, str]]]:
    """What the cards count after the undo, and what is downloaded again."""
    async with rig.maker() as s:
        await undo_and_commit(s, history_id=history, undone_by="owner")
    await ticks(rig)
    async with rig.maker() as s:
        return ({card.id: (card.completed_count, card.episode_count) for card in await list_cards(s)},
                [(t.bangumi_id, t.name) for t in await TorrentRepository(s).get_sendable()])


@pytest.mark.parametrize("whose", ["winner", "loser"])
async def test_an_undo_shows_which_card_has_the_episode_no_more(rig, whose):
    """Both cards had v1; after the merge the v2 of one of them replaced it.
    The other one has none, and downloads none unless the owner says so."""
    [winner], [loser] = await rig.show("Show"), await rig.show("Alias")
    v1 = await rig.release(winner, V1, label="v1")
    await _both_have(rig, loser, v1)
    if whose == "loser":
        await rig.release(loser, V2, minutes=60, label="v2")
    history = await _merged(rig, winner, loser)
    if whose == "winner":
        await rig.release(winner, V2, minutes=60, label="v2")
        await ticks(rig, 8)
    assert rig.disk() == {OFFICIAL: "v2"}

    cards, again = await _undone(rig, history)
    assert (cards, again) == ({winner: (int(whose == "winner"), 1), loser: (int(whose == "loser"), 1)}, [])
    assert rig.disk() == {OFFICIAL if whose == "winner" else "Alias/Season 1/Alias S01E06.mkv": "v2"}
    assert await not_renamed(rig) == {}


async def test_an_undo_counts_the_episode_another_card_of_the_show_brought_since(rig):
    [winner] = await rig.show("Show")
    loser, other = await rig.show("Final", 1, "Group", "Other")
    await _both_have(rig, loser, await rig.release(winner, V1))
    history = await _merged(rig, winner, loser)
    await rig.release(winner, V2, minutes=60, label="v2")
    await ticks(rig, 6)
    await rig.release(other, OTHER, subgroup=2, minutes=120, label="other")
    await ticks(rig)
    cards, again = await _undone(rig, history)
    assert again == [] and cards[winner] == cards[loser] == (1, 1)


async def test_an_undo_leaves_a_release_the_winner_had_replaced_before_as_it_was(rig):
    """The merge gave its row the download of the loser."""
    [winner], [loser] = await rig.show("Show"), await rig.show("Final")
    v1 = await rig.release(winner, V1, label="v1")
    await ticks(rig)
    await rig.release(winner, V2, minutes=60, label="v2")
    await ticks(rig, 6)
    old, folder = await rig.torrent(v1), (await rig.card(loser)).save_path
    assert old.held is False
    rig.client.hold(old.url, folder)
    await _both_have(rig, loser, v1, pikpak_cloud_path=folder)
    cards, again = await _undone(rig, await _merged(rig, winner, loser))
    assert (cards, again) == ({winner: (1, 1), loser: (1, 1)}, [])
    now = await rig.torrent(v1)
    assert (now.downloaded, now.held, await rig.status(v1)) == (True, False, DONE)


async def _delete(rig, card: int, *, files: bool) -> None:
    async with rig.maker() as s:
        shown = Shown(cards={card: (await rig.card(card)).version})
        assert (await bangumi_rules.delete_rule(s, card, files, shown)).status_code == 200
    await ticks(rig)


@pytest.mark.parametrize("why", ["its filter", "its files were deleted"])
async def test_a_card_that_is_off_and_only_lists_a_torrent_takes_no_file_of_it_along(rig, why):
    """The card that had it is deleted, and leaves its files."""
    [card], [other] = await rig.show("Show"), await rig.show("Final")
    v1 = await rig.release(card, V1, label="v1")
    await ticks(rig)
    if why == "its filter":
        assert (await rig.edit(other, filter="1080")).status_code == 200
        await _both_have(rig, other, v1, downloaded=False, pikpak_cloud_path=None)
        async with rig.maker() as s:
            shown = Shown(cards={other: (await rig.card(other)).version})
            assert (await bangumi_rules.disable_rule(s, other, False, shown)).status_code == 200
        left, takes = card, other
    else:
        await _both_have(rig, other, v1)
        async with rig.maker() as s:
            shown = Shown(cards={card: (await rig.card(card)).version})
            assert (await bangumi_rules.disable_rule(s, card, True, shown)).status_code == 200
        await ticks(rig)
        left, takes = other, card
    await _delete(rig, left, files=False)
    async with rig.maker() as s:
        assert await count_cards_downloads(s, [takes]) == 0
    await _delete(rig, takes, files=True)
    assert list(rig.disk().values()) == ["v1"]


@pytest.mark.parametrize("found", ["whole", "its video lost", "its name taken"])
async def test_a_card_that_is_on_again_takes_the_torrent_that_was_left_there(rig, found):
    """It has the torrent from then on, whether its file gets a name or not,
    and takes it along when it is deleted with its files."""
    [card], [other] = await rig.show("Show"), await rig.show("Final")
    v1 = await rig.release(card, V1, [f"{V1}.mkv", "notes.txt"], root="v1", label="v1")
    await ticks(rig)
    twin = await _both_have(rig, other, v1, downloaded=False, pikpak_cloud_path=None)
    async with rig.maker() as s:
        shown = Shown(cards={other: (await rig.card(other)).version})
        assert (await bangumi_rules.disable_rule(s, other, False, shown)).status_code == 200
    await _delete(rig, card, files=False)
    theirs, video = "Final/Season 1/Final S01E06.mkv", f"{LIBRARY}/{OFFICIAL}"
    if found == "its video lost":
        rig.client.lose(video)
    elif found == "its name taken":
        rig.client.disk[f"{LIBRARY}/{theirs}"] = "the owner's"
    async with rig.maker() as s:
        assert (await bangumi_rules.enable_rule(s, other)).status_code == 200
    await ticks(rig)
    if found == "whole":
        assert rig.disk()[theirs] == "v1" and (await rig.torrent(twin.id)).held
    elif found == "its video lost":
        assert await not_renamed(rig) == {twin.id: LOST[::2]}
        [lost] = rig.client.torrents.values()
        rig.client.disk[f"{lost.folder}/{next(n for n in lost.names if n.endswith('.mkv'))}"] = lost.hash
        await look_again(rig, other)
        await ticks(rig)
        assert rig.disk()[theirs] == "v1"
    await _delete(rig, other, files=True)
    assert rig.client.torrents == {}
    assert rig.disk() == ({theirs: "the owner's"} if found == "its name taken" else {})


async def test_a_card_that_waited_for_a_torrent_has_what_a_switch_left_of_it(rig):
    """Its video was lost. The switch gave it up for the card that switched,
    and no card took its notes along."""
    [card], [other] = await rig.show("Show"), await rig.show("Final")
    v1 = await rig.release(card, V1, [f"{V1}.mkv", "notes.txt"], root="v1", label="v1")
    await ticks(rig)
    await _both_have(rig, other, v1, downloaded=False, pikpak_cloud_path=None)
    await rig.lose(v1, ".mkv")
    await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig, 6)
    await _delete(rig, card, files=True)
    assert (await rig.torrent(v1)) is None and list(rig.disk().values()) == ["v1"]
    await _delete(rig, other, files=True)
    assert rig.client.torrents == {} and rig.disk() == {}


@pytest.mark.parametrize("why", ["moved away", "a file of two torrents"])
async def test_what_a_switch_left_of_the_old_torrent_goes_with_its_card(rig, why):
    """Its video was lost, so the switch had none to retire, and its torrent
    stayed with its notes."""
    [card] = await rig.show()
    v1 = await rig.release(card, V1, [f"{V1}.mkv", "notes.txt"], root="v1", label="v1")
    await ticks(rig)
    old = await rig.torrent(v1)
    if why == "moved away":
        rig.client.torrents_set_location(f"{LIBRARY}/Overflow", [old.hash])
    else:
        rig.client.serve("foreign", [("notes.txt", b"encoded")])
        foreign = rig.client.hold("foreign", (await rig.card(card)).save_path, category="Personal")
    await rig.lose(v1, ".mkv")
    await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig, 6)
    assert old.hash in rig.client.torrents and "v2" in rig.disk().values()
    if why == "a file of two torrents":
        rig.client.torrents_delete(False, [foreign])
    await _delete(rig, card, files=True)
    assert rig.client.torrents == {}


async def test_an_episode_a_card_lacks_stays_missing_through_another_merge_and_undo(rig):
    [winner], [loser], [third] = await rig.show("Show"), await rig.show("Alias"), await rig.show("Final")
    v1 = await rig.release(winner, V1, label="v1")
    await _both_have(rig, loser, v1)
    await _both_have(rig, third, v1)
    first, second = await _merged(rig, winner, loser), await _merged(rig, winner, third)
    await rig.release(winner, V2, minutes=60, label="v2")
    await ticks(rig, 6)
    await _undone(rig, second)
    lacks = {winner: (1, 1), loser: (0, 1), third: (0, 1)}
    assert await _undone(rig, first) == (lacks, [])
    assert await _undone(rig, await _merged(rig, third, loser)) == (lacks, [])


async def test_a_card_takes_no_file_along_that_another_one_left(rig):
    """v1 was replaced on one card, and came again for another, which was
    deleted and left its files."""
    [card], [other] = await rig.show("Show"), await rig.show("Final")
    v1 = await rig.release(card, V1, label="v1")
    await ticks(rig)
    await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig, 6)
    folder = (await rig.card(other)).save_path
    rig.client.hold((await rig.torrent(v1)).url, folder)
    await _both_have(rig, other, v1, pikpak_cloud_path=folder)
    await _delete(rig, other, files=False)
    await _delete(rig, card, files=True)
    assert rig.disk() == {"Final/Season 1/Final S01E06.mkv": "v1"}


@pytest.mark.parametrize("told", ["still asked", "let go"])
async def test_a_lost_release_whose_place_is_taken_stays_so_through_a_merge(rig, told):
    """That another release has its episode stood on the episode alone."""
    loser, v1 = await first_version(rig)
    await rig.lose(v1)
    await rig.release(loser, OTHER, minutes=30, subgroup=2, label="other")
    await ticks(rig)
    if told == "let go":
        async with rig.maker() as s:
            assert (await version_center.let_go(s, v1)).status_code == 200
    before = await not_renamed(rig)
    assert before == ({} if told == "let go" else {v1: LOST[::2]})
    [winner] = await rig.show("Final")
    async with rig.maker() as s:
        await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
    await ticks(rig)
    assert await not_renamed(rig) == before and await counted(rig) == (1, 1)

    if told == "still asked":
        # It is back where qBittorrent looks for it, under the name it has
        # there since it gave up the episode's, and the owner asks for it.
        lost = rig.client.torrents[(await rig.torrent(v1)).hash]
        rig.client.disk[f"{lost.folder}/{lost.names[0]}"] = lost.hash
        await press_retry(rig, v1)
        await ticks(rig)
        assert await not_renamed(rig) == {} and (await rig.status(v1))[0] != "pending"
        assert (await rig.torrent(v1)).held


@pytest.mark.parametrize("name, group", [(V2, 1), (OTHER, 2)], ids=["next version", "other group"])
@pytest.mark.parametrize("told", ["still asked", "let go"])
async def test_a_lost_release_keeps_its_episode_through_a_merge_and_an_undo(rig, name, group, told):
    """The settle puts no release without a file in an episode, so one that
    lost it counted as an episode of its own from then on."""
    loser, v1 = await first_version(rig)
    await rig.lose(v1)
    await look_again(rig, loser)
    await ticks(rig)
    if told == "let go":
        async with rig.maker() as s:
            assert (await version_center.let_go(s, v1)).status_code == 200
    before = await not_renamed(rig)
    [winner] = await rig.show("Final")
    async with rig.maker() as s:
        history = await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
    await ticks(rig)
    assert await not_renamed(rig) == before and await counted(rig) == (0, 1)
    new = await rig.release(winner, name, minutes=60, subgroup=group, label="new")
    await ticks(rig)
    assert rig.disk() == {"Final/Season 1/Final S01E06.mkv": "new"} and await counted(rig) == (1, 1)

    async with rig.maker() as s:
        await undo_and_commit(s, history_id=history.id, undone_by="owner")
    await ticks(rig)
    async with rig.maker() as s:
        cards = {card.id: (card.completed_count, card.episode_count) for card in await list_cards(s)}
    assert cards == {loser: (0, 1), winner: (1, 1)} and await rig.status(new) == DONE


async def test_a_lost_release_stays_so_when_the_other_card_has_the_one_in_its_place(rig):
    """The merge drops the loser's row of that one, and the winner's stands
    for it."""
    loser, v1 = await first_version(rig)
    await rig.lose(v1)
    other = await rig.torrent(await rig.release(loser, OTHER, minutes=30, subgroup=2, label="other"))
    await ticks(rig)
    async with rig.maker() as s:
        assert (await version_center.let_go(s, v1)).status_code == 200
    [winner] = await rig.show("Final")
    async with rig.maker() as s:
        s.add(Torrent(bangumi_id=winner, name=other.name, url=other.url, hash=other.hash, downloaded=True,
                      pikpak_cloud_path=other.pikpak_cloud_path, mikan_subgroup_id=2))
        await s.commit()
    await ticks(rig)
    async with rig.maker() as s:
        await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
    await ticks(rig)
    assert await not_renamed(rig) == {} and await counted(rig) == (1, 1)


@pytest.mark.parametrize("both", [False, True], ids=["of one card", "of both cards"])
async def test_a_lost_release_an_older_program_left_in_two_episodes_is_in_one_after_a_merge(rig, both):
    loser, v1 = await first_version(rig)
    [winner] = await rig.show("Final")
    if both:
        await _both_have(rig, winner, v1)
    await rig.lose(v1)
    await look_again(rig, loser)
    await ticks(rig)
    async with rig.maker() as s:
        slot = EpisodeSlot(series_id=(await rig.card(loser)).series_id, season=1, episode_key="E07",
                           official_name="Show S01E07")
        s.add(slot)
        await s.flush()
        [member] = (await s.scalars(select(SlotMember).where(SlotMember.torrent_id == v1))).all()
        s.add(SlotMember(slot_id=slot.id, torrent_id=v1, file_state=member.file_state,
                         **{c: getattr(member, c) for c in ("group_key", "title_key", "shape", "file_path",
                                                            "first_seen_at")}))
        await s.commit()
    async with rig.maker() as s:
        await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
    await ticks(rig)
    async with rig.maker() as s:
        assert (await s.scalars(select(EpisodeSlot.official_name))).all() == ["Final S01E06"]
    assert await counted(rig) == (0, 1)


async def test_a_lost_release_both_cards_had_keeps_its_episode_through_a_merge(rig):
    """The loser's row said that it is gone, and goes; the winner's was told
    ``shared``."""
    [winner], [loser] = await rig.show("Final"), await rig.show("Show")
    v1 = await rig.torrent(await rig.release(loser, V1, label="v1"))
    await rig.tick()
    async with rig.maker() as s:
        twin = Torrent(bangumi_id=winner, name=v1.name, url=v1.url, hash=v1.hash, downloaded=True,
                       pikpak_cloud_path=v1.pikpak_cloud_path, mikan_subgroup_id=1)
        s.add(twin)
        await s.commit()
    await ticks(rig)
    await rig.lose(v1.id)
    await rig.release(loser, OTHER, minutes=30, subgroup=2, label="other")
    await ticks(rig)
    async with rig.maker() as s:
        await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
    await ticks(rig)
    assert await not_renamed(rig) == {twin.id: LOST[::2]} and await counted(rig) == (1, 1)


async def test_a_lost_release_both_cards_had_keeps_its_episode_through_an_undo(rig):
    [winner], [loser] = await rig.show("Final"), await rig.show("Show")
    v1 = await rig.release(loser, V1)
    await ticks(rig)
    await _both_have(rig, winner, v1)
    await rig.lose(v1)
    await rig.release(loser, OTHER, subgroup=2, minutes=60)
    await ticks(rig)
    cards, again = await _undone(rig, await _merged(rig, winner, loser))
    assert again == [] and cards[loser] == (1, 1)


async def test_a_lost_release_is_of_the_episode_it_was_known_by_after_a_merge(rig):
    """Its own name says no number: that of its video did, while it had one."""
    [loser], [winner] = await rig.show("Show"), await rig.show("Final", 2)
    v1 = await rig.release(loser, "Show", [f"{V1}.mkv"], label="v1")
    await ticks(rig)
    await rig.lose(v1)
    await look_again(rig, loser)
    await ticks(rig)
    await _merged(rig, winner, loser)
    assert (await rig.slot(v1)).episode_key == "E06"
    lost = rig.client.torrents[(await rig.torrent(v1)).hash]
    rig.client.disk[f"{lost.folder}/{lost.names[0]}"] = lost.hash
    await press_retry(rig, v1)
    await ticks(rig)
    assert rig.disk() == {"Final/Season 2/Final S02E06.mkv": "v1"} and await not_renamed(rig) == {}


async def test_a_release_two_episodes_disagree_about_is_looked_at_after_a_merge(rig):
    """An older program left it in two and wrote only in one that it is
    there."""
    [loser], [winner] = await rig.show("Show"), await rig.show("Final")
    v1 = await rig.release(loser, V1, label="v1")
    await ticks(rig)
    member = await rig.member(v1)
    async with rig.maker() as s:
        slot = EpisodeSlot(series_id=(await rig.card(loser)).series_id, season=1, episode_key="E07",
                           official_name="Show S01E07")
        s.add(slot)
        await s.flush()
        s.add(SlotMember(slot_id=slot.id, torrent_id=v1, file_state=MemberFileState.MISSING,
                         **{c: getattr(member, c) for c in ("group_key", "title_key", "shape", "file_path",
                                                            "first_seen_at")}))
        await s.commit()
    await _merged(rig, winner, loser)
    assert rig.disk() == {"Final/Season 1/Final S01E06.mkv": "v1"} and await rig.status(v1) == DONE


async def test_a_lost_release_that_leaves_the_one_in_its_place_is_looked_for_again(rig):
    """That one is of another card of the show, which is not merged."""
    one, two = await rig.show("Show", 1, "Group", "Other")
    v1 = await rig.release(one, V1, label="v1")
    await rig.tick()
    await rig.lose(v1)
    await rig.release(two, OTHER, minutes=30, subgroup=2, label="other")
    await ticks(rig)
    [final] = await rig.show("Final")
    async with rig.maker() as s:
        await merge_and_commit(s, winner_id=final, loser_id=one, merge_reason="test", merged_by="owner")
    await ticks(rig)
    lost = rig.client.torrents[(await rig.torrent(v1)).hash]
    rig.client.disk[f"{lost.folder}/{lost.names[0]}"] = lost.hash
    await look_again(rig, final)
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "other", "Final/Season 1/Final S01E06.mkv": "v1"}


async def test_a_retry_of_one_that_was_never_named_and_is_gone_is_answered(rig):
    """It waited for the owner, its file went, and the show was merged."""
    card, _ = await first_version(rig)
    other = await rig.release(card, OTHER, minutes=30, subgroup=2, label="other")
    await ticks(rig)
    await rig.lose(other)
    await look_again(rig, card)
    await ticks(rig)
    [final] = await rig.show("Final")
    async with rig.maker() as s:
        await merge_and_commit(s, winner_id=final, loser_id=card, merge_reason="test", merged_by="owner")
    await ticks(rig)
    rig.client.torrents_delete(True, [(await rig.torrent(other)).hash])
    await press_retry(rig, other)
    await ticks(rig)
    assert await not_renamed(rig) == {other: ("conflict", "not_held")}


async def test_the_old_release_put_back_while_its_switch_fails_is_named_again(rig, monkeypatch):
    card, v1 = await first_version(rig)
    old = await rig.torrent(v1)
    rig.client.torrents_delete(True, [old.hash])
    rig.client.settle()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    retired, stopped = VersionSwapService._old_retired, []

    async def no_answer_at_first(self, ctx):
        if not stopped:
            stopped.append(ctx.swap_id)
            raise RuntimeError("no answer")
        return await retired(self, ctx)
    monkeypatch.setattr(VersionSwapService, "_old_retired", no_answer_at_first)
    for _ in range(6):
        if not stopped:
            await rig.tick()
    assert stopped
    rig.client.hold(old.url, f"{LIBRARY}/{SEASON}")
    rig.client.torrents_delete(True, [(await rig.torrent(v2)).hash])
    await ticks(rig, 6)
    assert await rig.status(v1) == DONE and rig.disk() == {OFFICIAL: "v1"}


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
