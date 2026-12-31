"""How a version swap ends when what it needs is gone (qBittorrent), and what
"keep the current one" asks before it deletes the other release.

A swap past ``requested`` refuses every edit, merge and undo of its show, so
it must end whatever the owner or qBittorrent did to the files meanwhile, and
the episode must say what it has afterwards."""

from datetime import datetime

import pytest
from sqlalchemy import update

from module.conf import settings
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    MemberFileState,
    SwapStep,
    VersionSwap,
)
from module.domain.models.torrent import RenameStatus, Torrent
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs import rename as rename_module
from module.services import bangumi_rules, version_center
from module.services.bangumi_merge import merge_and_commit
from module.services.downloader.interface import (
    DownloaderRefused,
    DownloaderUnsupported,
    RenameOutcome,
)
from module.services.shown import Shown
from tests.show_rig import FOREIGN, LIBRARY, Died

V1, V2, V3 = "[Group] Show - 06 [1080P]", "[Group] Show - 06v2 [1080P]", "[Group] Show - 06v3 [1080P]"
OFFICIAL = "Show/Season 1/Show S01E06.mkv"
DONE = ("done", None, None)


@pytest.fixture(autouse=True)
def _only_the_ticks_run(monkeypatch):
    """A button of the page wakes the job in the background; here each tick
    is the test's own."""
    monkeypatch.setattr(version_center, "_wake", lambda: None)


async def ticks(rig, count=3):
    for _ in range(count):
        await rig.tick()


async def first_version(rig, *groups) -> tuple[list[int], int]:
    cards = await rig.show("Show", 1, *groups)
    v1 = await rig.release(cards[0], V1, label="v1")
    await rig.tick()
    assert rig.disk() == {OFFICIAL: "v1"}
    return cards, v1


async def removed_by_the_owner(rig, torrent: int) -> None:
    """The owner deletes the torrent with its files in qBittorrent."""
    rig.client.torrents_delete(True, [(await rig.torrent(torrent)).hash])
    rig.client.settle()


async def downloaded_again(rig, torrent: int) -> None:
    row = await rig.torrent(torrent)
    async with rig.maker() as s:
        await TorrentRepository(s).queue_again([torrent])
        await s.commit()
    rig.client.hold(row.url, row.pikpak_cloud_path)
    async with rig.maker() as s:
        await s.execute(update(Torrent).where(Torrent.id == torrent).values(downloaded=True))
        await s.commit()


async def page(rig, torrent: int) -> dict:
    """The episode of ``torrent`` as its page reads it."""
    async with rig.maker() as s:
        return (await version_center.episode_detail(s, (await rig.slot(torrent)).id))["slot"]


async def retry(rig, swap: int):
    async with rig.maker() as s:
        return await version_center.retry_swap(s, swap)


async def past_the_time_limit(rig) -> None:
    async with rig.maker() as s:
        await s.execute(update(VersionSwap).values(deadline_at=datetime(2020, 1, 1)))
        await s.commit()


async def lost_after_the_old_file_went(rig, v2_name=V2, **release) -> tuple[list[int], int, int]:
    """The owner deletes v2 right after the swap to it deleted v1."""
    cards, v1 = await first_version(rig, *release.pop("groups", ()))
    v2 = await rig.release(cards[0], v2_name, minutes=60, label="v2")

    async def gone():
        await removed_by_the_owner(rig, v2)

    rig.downloader.meanwhile["retire_file"] = gone
    return cards, v1, v2


# The release switched to is gone


async def test_a_swap_whose_release_is_gone_ends_and_the_episode_has_no_file_in_use(rig):
    """The rename to the official name answered ERROR for good, so the swap
    never ended and every edit of the show answered 409."""
    [card], v1, v2 = await lost_after_the_old_file_went(rig)
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "source_lost")
    slot = await page(rig, v2)
    assert (slot["state"], slot["active"], slot["swap"]["error_code"]) == ("empty", None, "source_lost")
    assert [(await rig.member(t)).file_state for t in (v1, v2)] == [MemberFileState.TRASHED, MemberFileState.MISSING]
    assert rig.disk() == {}
    answer = await rig.edit(card, official_title="New Show")
    assert answer.status_code == 200, answer.msg_en


async def test_the_show_can_be_merged_after_such_a_swap(rig):
    [a, b], _, _ = await lost_after_the_old_file_went(rig, groups=("A", "B"))
    await ticks(rig)
    async with rig.maker() as s:
        await merge_and_commit(s, winner_id=b, loser_id=a, merge_reason="manual", merged_by="api")
    assert (await rig.card(b)).id == b


@pytest.mark.parametrize("which", ["v1", "v2", "v3"])
async def test_any_version_downloaded_after_it_becomes_the_file_of_the_episode(rig, which):
    [card], v1, v2 = await lost_after_the_old_file_went(rig)
    await ticks(rig)
    if which == "v3":
        torrent = await rig.release(card, V3, minutes=90, label="v3")
    else:
        torrent = {"v1": v1, "v2": v2}[which]
        await downloaded_again(rig, torrent)

    await ticks(rig)

    assert rig.disk() == {OFFICIAL: which}
    slot = await page(rig, torrent)
    assert slot["active"]["member_id"] == (await rig.member(torrent)).id
    assert await rig.status(torrent) == DONE
    assert which != "v2" or slot["swap"] is None


async def test_the_version_the_owner_pinned_and_lost_leaves_the_episode_to_the_next_one(rig):
    [card], v1 = await first_version(rig)
    async with rig.maker() as s:
        slot = await rig.slot(v1)
        await EpisodeVersionRepository(s).set_pinned(slot.id, (await rig.member(v1)).id, slot.version)
        await s.commit()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    async with rig.maker() as s:
        slot, member = await rig.slot(v2), await rig.member(v2)
        assert (await version_center.switch(s, slot.id, member.id, slot.version)).status_code == 202

    async def gone():
        await removed_by_the_owner(rig, v2)

    rig.downloader.meanwhile["retire_file"] = gone
    await ticks(rig)
    assert (await rig.swaps())[-1].error_code == "source_lost"
    assert (await rig.slot(v2)).pinned_member_id is None

    v3 = await rig.release(card, V3, minutes=90, label="v3")
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v3"}
    assert (await rig.slot(v3)).active_member_id == (await rig.member(v3)).id


CUTS = ["killed", "timed out", "timed out before"]


@pytest.mark.parametrize("nth", range(1, 16))
@pytest.mark.parametrize("kind", CUTS)
async def test_a_swap_whose_release_is_gone_ends_whatever_call_was_lost(rig, kind, nth):
    [card], v1, v2 = await lost_after_the_old_file_went(rig)
    rig.downloader.fail_at(nth, Died() if kind == "killed" else TimeoutError(), lost=kind == "timed out before")
    try:
        await ticks(rig, 2)
    except Died:
        pass
    rig.downloader.fail_at(None)
    await ticks(rig, 4)

    swaps = await rig.swaps()
    assert all(swap.step in FINISHED_SWAP_STEPS for swap in swaps)
    assert (await rig.edit(card, offset=1)).status_code == 200
    await rig.tick()
    # Nothing in use is said of the episode exactly when it has no file.
    in_use = (await rig.slot(v2)).active_member_id
    on_disk = set(rig.disk().values())
    assert in_use == {"v1": (await rig.member(v1)).id, "v2": (await rig.member(v2)).id}.get(
        next(iter(on_disk), ""))
    assert "v2" not in on_disk


async def test_a_swap_whose_release_goes_before_the_old_file_does_keeps_the_old_one(rig):
    cards, v1 = await first_version(rig)
    v2 = await rig.release(cards[0], V2, minutes=60, label="v2")
    # The retire was written and its call never got out; then v2 went.
    retire = rig.downloader.inner.retire_file

    async def no_answer(*_):
        raise TimeoutError

    rig.downloader.inner.retire_file = no_answer
    await ticks(rig)
    assert (await rig.swaps())[0].step == SwapStep.STAGED
    await removed_by_the_owner(rig, v2)
    rig.downloader.inner.retire_file = retire
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "source_dead")
    assert rig.disk() == {OFFICIAL: "v1"}
    assert (await page(rig, v1))["active"]["member_id"] == (await rig.member(v1)).id
    assert (await rig.member(v2)).file_state == MemberFileState.MISSING

    # What the page tells the owner to do.
    await downloaded_again(rig, v2)
    await ticks(rig)
    assert (await retry(rig, swap.id)).status_code == 202
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v2"}


async def test_a_name_taken_after_the_old_file_went_is_free_again_once_the_owner_moves_that_file(rig):
    [card], _ = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")

    async def taken():
        rig.client.settle()
        rig.put(f"{LIBRARY}/Show/Season 1", "Show S01E06.mkv")

    rig.downloader.meanwhile["retire_file"] = taken
    await ticks(rig)
    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "name_taken")
    slot = await page(rig, v2)
    assert (slot["state"], slot["active"]) == ("empty", None)

    del rig.client.disk[f"{LIBRARY}/{OFFICIAL}"]
    assert (await retry(rig, swap.id)).status_code == 202
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v2"}
    assert (await rig.slot(v2)).active_member_id == (await rig.member(v2)).id


async def test_an_old_file_set_aside_gets_its_name_back(rig):
    """With a qBittorrent 4.x an older AutoBangumi renamed the old file to
    ``<hash>.old`` before it deleted it. The delete never happened and v2 is
    gone."""
    cards, v1 = await first_version(rig)
    v2 = await rig.release(cards[0], V2, minutes=60, label="v2")
    retire = rig.downloader.inner.retire_file
    old = (await rig.torrent(v1)).hash

    async def aside(*_):
        rig.client.torrents_rename_file(old, "Show S01E06.mkv", f"{old}.old")
        rig.client.settle()
        raise TimeoutError

    rig.downloader.inner.retire_file = aside
    await rig.tick()
    await removed_by_the_owner(rig, v2)
    rig.downloader.inner.retire_file = retire
    await ticks(rig)

    assert (await rig.swaps())[0].error_code == "source_dead"
    assert rig.disk() == {OFFICIAL: "v1"} and await rig.status(v1) == DONE


# qBittorrent refuses for good


async def test_a_name_qbittorrent_never_gives_ends_the_swap(rig, monkeypatch):
    [card], _ = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")

    async def refuse(*_):
        return RenameOutcome.ERROR

    with monkeypatch.context() as m:
        m.setattr(rig.downloader.inner, "place_file", refuse)
        await ticks(rig)
        assert (await rig.swaps())[0].step == SwapStep.OLD_RETIRED
        await past_the_time_limit(rig)
        await rig.tick()
        [swap] = await rig.swaps()
        assert (swap.step, swap.error_code) == (SwapStep.FAILED, "downloader_error")
        assert (await rig.edit(card, offset=1)).status_code == 200

    await ticks(rig)
    assert rig.disk() == {"Show/Season 1/Show S01E07.mkv": "v2"}
    assert (await rig.slot(v2)).active_member_id == (await rig.member(v2)).id


async def test_an_old_file_qbittorrent_never_deletes_ends_the_swap(rig, monkeypatch):
    [card], v1 = await first_version(rig)
    await rig.release(card, V2, minutes=60, label="v2")

    async def refuse(*_):
        raise DownloaderRefused("qBittorrent still has it")

    monkeypatch.setattr(rig.downloader.inner, "retire_file", refuse)
    await ticks(rig)
    assert (await rig.swaps())[0].step == SwapStep.STAGED
    await past_the_time_limit(rig)
    await rig.tick()

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "retire_refused")
    assert (await page(rig, v1))["active"]["member_id"] == (await rig.member(v1)).id
    assert (await rig.edit(card, official_title="New Show")).status_code == 200


async def test_a_downloader_that_does_not_answer_never_ends_a_swap(rig, monkeypatch):
    [card], _ = await first_version(rig)
    await rig.release(card, V2, minutes=60, label="v2")

    async def silent(*_):
        raise TimeoutError

    with monkeypatch.context() as m:
        m.setattr(rig.downloader.inner, "place_file", silent)
        await ticks(rig)
        await past_the_time_limit(rig)
        await ticks(rig)
        assert (await rig.swaps())[0].step == SwapStep.OLD_RETIRED
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v2"}


# A step the downloader cannot do at all


SEASON = "Show/Season 1"


async def test_a_subtitle_of_the_owners_beside_the_new_release_never_locks_the_show(rig):
    """The swap took a file of no torrent for one of v2's, which qBittorrent
    cannot rename, and stayed at ``placed``: every edit answered 409."""
    [card], _ = await first_version(rig)
    rig.put(f"{LIBRARY}/{SEASON}", f"{V2}.chs.ass")
    await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    assert rig.in_folder(SEASON) == {"Show S01E06.mkv": "v2", f"{V2}.chs.ass": FOREIGN}
    answer = await rig.edit(card, official_title="New Show")
    assert answer.status_code == 200, answer.msg_en


@pytest.mark.parametrize("calls", [("place_file",), ("retire_file",), ("list_folder",),
                                   ("list_folder", "retire_file", "place_file")], ids="+".join)
async def test_what_the_downloader_cannot_do_ends_the_swap(rig, monkeypatch, calls):
    [card], v1 = await first_version(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")

    def cannot(name):
        do = getattr(rig.downloader.inner, name)

        async def call(*args, **kwargs):
            if any(s.step not in (SwapStep.REQUESTED, *FINISHED_SWAP_STEPS) for s in await rig.swaps()):
                raise DownloaderUnsupported(name)
            return await do(*args, **kwargs)

        return call

    for name in calls:
        monkeypatch.setattr(rig.downloader.inner, name, cannot(name))
    await ticks(rig)

    assert [s.step for s in await rig.swaps() if s.step not in FINISHED_SWAP_STEPS] == []
    answer = await rig.edit(card, offset=1)
    assert answer.status_code == 200, answer.msg_en
    await ticks(rig)
    found = rig.in_folder(SEASON)
    in_use = {(await rig.member(t)).id: label for t, label in ((v1, "v1"), (v2, "v2"))}
    assert found["Show S01E07.mkv"] == in_use[(await rig.slot(v2)).active_member_id]


@pytest.mark.parametrize("owners", [False, True])
async def test_a_release_with_subtitles_is_replaced_as_a_whole(rig, owners):
    """v1's torrent of a video and its subtitles was refused, so no newer
    version ever took its place. The owner's own subtitle stays."""
    [card] = await rig.show()
    v1 = await rig.release(card, V1, [f"{V1}.mkv", f"{V1}.sc.ass", f"{V1}.tc.ass"], root="v1", label="v1")
    await rig.tick()
    assert set(rig.in_folder(SEASON)) == {"Show S01E06.mkv", "Show S01E06.zh.ass", "Show S01E06.zh-tw.ass"}
    if owners:
        rig.put(f"{LIBRARY}/{SEASON}", "Show S01E06.en.ass")
    v2 = await rig.release(card, V2, [f"{V2}.mkv", f"{V2}.zh.ass"], root="v2", minutes=60, label="v2")
    await ticks(rig)

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    assert rig.in_folder(SEASON) == {"Show S01E06.mkv": "v2", "Show S01E06.zh.ass": "v2"} | (
        {"Show S01E06.en.ass": FOREIGN} if owners else {})
    assert [(await rig.member(t)).file_state for t in (v1, v2)] == [MemberFileState.TRASHED, MemberFileState.READY]


async def test_old_version_names_are_put_right_beside_a_subtitle_of_the_owners(rig, monkeypatch):
    """One name the downloader cannot give stopped the whole pass on every tick."""
    [card] = await rig.show()
    folder = f"{LIBRARY}/{SEASON}"
    for ep, own in ((6, False), (7, True)):
        name = f"[Group] Show - {ep:02d}v2 [1080P]"
        await rig.release(card, name, label=f"ep{ep}")
        await rig.tick()
        [torrent] = [t for t in rig.client.torrents.values() if t.names == [f"Show S01E{ep:02d}.mkv"]]
        torrent.names = [f"Show S01E{ep:02d}v2.mkv"]
        rig.client.disk[f"{folder}/{torrent.names[0]}"] = rig.client.disk.pop(f"{folder}/Show S01E{ep:02d}.mkv")
        if not own:
            rig.put(folder, f"Show S01E{ep:02d}v2.chs.ass")
    monkeypatch.setattr(rename_module, "_legacy_names_converged", False)
    await rig.tick()

    assert rig.in_folder(SEASON) == {
        "Show S01E06.mkv": "ep6", "Show S01E07.mkv": "ep7", "Show S01E06v2.chs.ass": FOREIGN}


# The file in use is not in its place


async def in_use_lost(rig) -> tuple[int, int]:
    """qBittorrent no longer has v1, which the page says since an edit."""
    [card], v1 = await first_version(rig)
    await removed_by_the_owner(rig, v1)
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await rig.tick()
    assert await rig.status(v1) == ("conflict", None, "not_held")
    return card, v1


async def test_a_swap_from_a_file_qbittorrent_no_longer_has_ends_with_that_reason(rig):
    card, v1 = await in_use_lost(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code, swap.retired_file_id) == (SwapStep.FAILED, "in_use_not_held", None)
    assert rig.in_folder("New Show/Season 1") == {f"{V2}.mkv": "v2"}

    # What the page tells the owner to do.
    await downloaded_again(rig, v1)
    await ticks(rig)
    assert (await retry(rig, swap.id)).status_code == 202
    await ticks(rig)
    assert rig.disk() == {"New Show/Season 1/New Show S01E06.mkv": "v2"}
    assert (await rig.slot(v2)).active_member_id == (await rig.member(v2)).id


async def test_a_swap_from_a_file_whose_name_is_taken_ends_with_that_reason(rig):
    [card], v1 = await first_version(rig)
    rig.put(f"{LIBRARY}/New Show/Season 1", "New Show S01E06.mkv")
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await rig.tick()
    assert (await rig.status(v1))[0] == "conflict"
    await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "in_use_not_in_place")
    assert {"v1", "v2"} <= set(rig.disk().values())


async def test_a_swap_waits_for_a_file_in_use_that_is_still_put_in_place(rig):
    [card], v1 = await first_version(rig)
    await rig.release(card, V2, minutes=60, label="v2")
    async with rig.maker() as s:
        await s.execute(update(Torrent).where(Torrent.id == v1).values(rename_status=RenameStatus.ERROR))
        await s.commit()
    await ticks(rig, 4)
    assert rig.disk() == {OFFICIAL: "v2"} and (await rig.swaps())[0].step == SwapStep.DONE


@pytest.mark.parametrize("nth", range(1, 12))
@pytest.mark.parametrize("kind", CUTS)
async def test_such_a_swap_ends_whatever_call_was_lost(rig, kind, nth):
    card, v1 = await in_use_lost(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    rig.downloader.fail_at(nth, Died() if kind == "killed" else TimeoutError(), lost=kind == "timed out before")
    try:
        await ticks(rig, 2)
    except Died:
        pass
    rig.downloader.fail_at(None)
    await ticks(rig, 4)

    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "in_use_not_held")
    assert rig.in_folder("New Show/Season 1") == {f"{V2}.mkv": "v2"}
    assert (await rig.slot(v2)).active_member_id == (await rig.member(v1)).id


# Keep the current one


async def held_beside(rig) -> tuple[int, int, int, int]:
    """Episode 1 of card A in use, the one of card B waiting for the owner."""
    a, b = await rig.show("Show", 1, "A", "B")
    ours = await rig.release(a, "[A] Show - 01 [1080P]", label="a1")
    await rig.tick()
    theirs = await rig.release(b, "[B] Show - 01 [1080P]", subgroup=2, minutes=9, label="b1")
    await rig.tick()
    assert (await rig.member(theirs)).hold_reason == "other_group"
    return a, b, ours, theirs


async def keep_current(rig, torrent: int):
    member = await rig.member(torrent)
    async with rig.maker() as s:
        return await version_center.resolve_conflict(s, member.slot_id, "keep_current", member.id)


async def test_the_only_file_of_an_episode_is_never_put_away_for_one_that_is_gone(rig):
    """The question ends with the file it was about, also for a page that
    still shows it, and the other release takes the episode."""
    a, _, _, theirs = await held_beside(rig)
    asked = await rig.member(theirs)
    async with rig.maker() as s:
        shown = Shown(cards={a: (await rig.card(a)).version})
        assert (await bangumi_rules.disable_rule(s, a, True, shown)).status_code == 200
    assert set(rig.disk().values()) == {"b1"}

    async with rig.maker() as s:
        answer = await version_center.resolve_conflict(s, asked.slot_id, "keep_current", asked.id)
    assert (answer.status_code, answer.error_type) == (422, "member_not_held")
    assert (await rig.torrent(theirs)).downloaded

    await ticks(rig)
    assert set(rig.disk().values()) == {"b1"}
    assert (await rig.slot(theirs)).active_member_id == (await rig.member(theirs)).id


@pytest.mark.parametrize("what", ["removed in qBittorrent", "downloading again"])
async def test_nor_for_one_qbittorrent_does_not_hold_whole(rig, what):
    _, _, ours, theirs = await held_beside(rig)
    if what == "downloading again":
        rig.client.torrents[(await rig.torrent(ours)).hash].progress = 0.4
    else:
        await removed_by_the_owner(rig, ours)

    answer = await keep_current(rig, theirs)

    assert (answer.status_code, answer.error_type) == (409, "retire_refused")
    assert "b1" in rig.disk().values() and (await rig.member(theirs)).hold_reason == "other_group"


async def test_the_other_release_goes_while_the_one_in_use_is_there(rig):
    _, _, _, theirs = await held_beside(rig)
    assert (await keep_current(rig, theirs)).status_code == 200
    assert set(rig.disk().values()) == {"a1"}
