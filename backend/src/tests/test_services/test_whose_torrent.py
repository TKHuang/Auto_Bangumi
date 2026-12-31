"""AutoBangumi changes a torrent in qBittorrent only when it is its own, and a
file only when it is that torrent's.

qBittorrent has one torrent per info-hash and any number of torrents per file.
A release of a show may be there because the owner added it for themselves, and
two torrents may name one file: whoever moves, renames or deletes by the hash
or by the name alone takes the owner's files."""

import json

import pytest
from sqlalchemy import update

import main as program
from module.api.v1 import bangumi as bangumi_api
from module.conf import settings
from module.domain.models.episode_version import MemberFileState, SwapStep
from module.domain.models.torrent import Torrent
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs import rename as rename_module
from module.services import bangumi_download, bangumi_rules, version_center
from module.services.bangumi_merge import merge_and_commit, undo_and_commit
from module.services.download_submit import send
from module.services.shown import Shown
from tests.show_rig import FOREIGN, LIBRARY, NAME, Died

V2 = "[Group] Show - 01v2 [1080P]"
V3 = "[Group] Show - 01v3 [1080P]"
SEASON = "Show/Season 1"
OFFICIAL = f"{SEASON}/Show S01E01.mkv"
MINE = "/private"
DONE = ("done", None, None)
OWNERS = ("conflict", None, "owners")
SAME_FILE = ("error", None, "same_file")


@pytest.fixture(autouse=True)
def _only_the_ticks_run(rig, monkeypatch):
    monkeypatch.setattr(version_center, "_wake", lambda: None)
    monkeypatch.setattr(bangumi_api, "wake_after_edit", lambda: None)
    monkeypatch.setattr(bangumi_download, "create_downloader", lambda _settings: rig.downloader)


async def ticks(rig, count=3):
    for _ in range(count):
        await rig.tick()


async def held(rig, torrent: int):
    """The torrent as qBittorrent has it."""
    rig.client.settle()
    return rig.client.torrents[(await rig.torrent(torrent)).hash]


async def not_renamed(rig) -> dict[int, tuple[str, str | None]]:
    async with rig.maker() as s:
        answer = await bangumi_api.list_rename_conflicts(bangumi_id=None, session=s)
    return {row["torrent_id"]: (row["status"], row["error"]) for row in json.loads(answer.body)["conflicts"]}


async def press_retry(rig, torrent: int) -> None:
    async with rig.maker() as s:
        assert (await bangumi_api.retry_rename_conflict(torrent, session=s)).status_code == 200


async def let_go(rig, torrent: int) -> None:
    async with rig.maker() as s:
        assert (await version_center.let_go(s, torrent)).status_code == 200


async def episodes_done(rig, card: int) -> int:
    """What the card counts as downloaded."""
    async with rig.maker() as s:
        episodes = (await TorrentRepository(s).card_episodes([card]))[card].episodes
    return sum(episode.done_since is not None for episode in episodes)


async def the_owners(rig, card: int, name=NAME.format(ep=1), *, folder=MINE, category="Personal", **release) -> int:
    """A release of the show whose torrent the owner added themselves, before
    AutoBangumi was to send it."""
    torrent = await rig.release(card, name, held=False, downloaded=False, pikpak_cloud_path=None, label="mine",
                                **release)
    rig.client.hold((await rig.torrent(torrent)).url, folder, category=category)
    async with rig.maker() as s:
        stand = await send(s, rig.downloader, [torrent])
    assert torrent in stand.already
    return torrent


async def test_one_that_was_never_named_is_told_gone_too(rig):
    """The owner removes the torrent of their own that stood for the episode
    and presses "Retry rename": the row waited for ever, on no page."""
    [card] = await rig.show()
    mine = await the_owners(rig, card)
    await ticks(rig)
    assert await not_renamed(rig) == {mine: ("conflict", "owners")}
    rig.client.torrents_delete(True, [(await rig.torrent(mine)).hash])

    await press_retry(rig, mine)
    await ticks(rig)
    assert await not_renamed(rig) == {mine: ("conflict", "not_held")}


async def untouched(rig, torrent: int, name=f"{NAME.format(ep=1)}.mkv", folder=MINE) -> None:
    there = await held(rig, torrent)
    assert (there.folder, there.names) == (folder, [name])
    assert rig.client.disk[f"{folder}/{name}"] == there.hash


# A torrent of the owner's own


async def test_the_owners_own_torrent_is_never_the_file_that_has_the_name(rig):
    """It was never AutoBangumi's, so a file of no torrent under the name of
    the episode does not make it a download that is in place."""
    [card] = await rig.show()
    mine = await the_owners(rig, card)
    await ticks(rig)
    rig.put(f"{LIBRARY}/{SEASON}", "Show S01E01.mkv")
    await press_retry(rig, mine)
    await ticks(rig)
    assert await rig.status(mine) == OWNERS and await episodes_done(rig, card) == 0


@pytest.mark.parametrize("category", ["Personal", ""], ids=["in a category", "in none"])
async def test_the_owners_own_torrent_stays_as_it_is_and_the_page_says_so(rig, category):
    """The settle moved it into the library and renamed it there."""
    [card] = await rig.show()
    mine = await the_owners(rig, card, category=category)
    await ticks(rig)

    await untouched(rig, mine)
    assert await rig.status(mine) == OWNERS
    assert await not_renamed(rig) == {mine: ("conflict", "owners")}
    assert await episodes_done(rig, card) == 0
    assert (await rig.edit(card, official_title="New Show", offset=1)).status_code == 200
    await ticks(rig)
    await untouched(rig, mine)


async def test_the_next_release_takes_the_place_of_the_owners_own_once_it_is_let_go(rig):
    [card] = await rig.show()
    mine = await the_owners(rig, card)
    await rig.tick()

    await let_go(rig, mine)
    assert await not_renamed(rig) == {}
    v3 = await rig.release(card, V3, minutes=600, label="v3")
    await ticks(rig)

    assert rig.disk()[OFFICIAL] == "v3" and await rig.status(v3) == DONE
    assert await episodes_done(rig, card) == 1
    await untouched(rig, mine)


async def test_the_owners_own_torrent_handed_over_is_moved_and_named(rig):
    """What the page tells the owner to do."""
    [card] = await rig.show()
    mine = await the_owners(rig, card)
    await rig.tick()

    (await held(rig, mine)).category = "Bangumi"
    await press_retry(rig, mine)
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "mine"} and await rig.status(mine) == DONE
    assert await not_renamed(rig) == {} and await episodes_done(rig, card) == 1


async def test_one_handed_over_and_taken_back_is_the_owners_again(rig):
    """The move that was refused in between had made the owner's folder one
    AutoBangumi named."""
    [card] = await rig.show()
    mine = await the_owners(rig, card)
    await rig.tick()
    (await held(rig, mine)).category = "Bangumi"
    await press_retry(rig, mine)
    rig.downloader.fail_at(4, lost=True)
    await rig.tick()
    assert rig.downloader.calls[3] == "move_torrent"
    rig.downloader.fail_at(None)
    (await held(rig, mine)).category = "Personal"
    await ticks(rig)

    await untouched(rig, mine)
    assert await rig.status(mine) == OWNERS


async def test_downloading_it_again_says_that_it_is_the_owners_own(rig):
    [card] = await rig.show()
    mine = await the_owners(rig, card)
    await rig.tick()

    async with rig.maker() as s:
        said = await bangumi_download.redownload_torrent(s, mine)
    await ticks(rig)

    assert "leaves that torrent alone" in said.msg_en and "不会动那个种子" in said.msg_zh
    await untouched(rig, mine)
    assert await rig.status(mine) == OWNERS


async def test_a_card_deleted_with_its_files_leaves_the_owners_own(rig):
    [card] = await rig.show()
    ours = (await rig.episodes(card, 2))[2]
    await rig.tick()
    mine = await the_owners(rig, card)
    await rig.tick()

    async with rig.maker() as s:
        answer = await bangumi_rules.delete_rule(s, card, True, Shown(cards={card: (await rig.card(card)).version}))
    assert answer.status and "neither AutoBangumi's category nor its folder" in answer.msg_en
    await ticks(rig)

    rig.client.settle()
    assert [t.names for t in rig.client.torrents.values()] == [[f"{NAME.format(ep=1)}.mkv"]]
    assert list(rig.client.disk) == [f"{MINE}/{NAME.format(ep=1)}.mkv"]
    assert await rig.torrent(ours) is None and await rig.torrent(mine) is None


async def taken_over(rig, torrent: int, folder=MINE) -> None:
    """The owner makes a torrent of AutoBangumi's their own in qBittorrent."""
    there = await held(rig, torrent)
    there.category = "Personal"
    rig.client.torrents_set_location(folder, [there.hash])
    rig.client.settle()


async def test_a_torrent_the_owner_took_over_is_theirs(rig):
    """It was put back into the library on the next edit."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    await taken_over(rig, v1)
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)

    await untouched(rig, v1, "Show S01E01.mkv")
    assert await rig.status(v1) == OWNERS and await episodes_done(rig, card) == 0
    assert (await rig.member(v1)).file_state == MemberFileState.MISSING
    v3 = await rig.release(card, V3, minutes=600, label="v3")
    await ticks(rig)
    assert rig.disk()["New Show/Season 1/New Show S01E01.mkv"] == "v3" and await rig.status(v3) == DONE
    await untouched(rig, v1, "Show S01E01.mkv")


async def test_a_switch_to_a_release_the_owner_took_over_keeps_the_old_file(rig):
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    v2 = await rig.release(card, V2, minutes=60, label="v2")

    async def theirs():
        await taken_over(rig, v2, f"{LIBRARY}/{SEASON}/mine")

    # Once the switch was written, before its first look.
    rig.downloader.meanwhile["original_names"] = theirs
    await ticks(rig, 4)

    assert rig.disk() == {OFFICIAL: "v1", f"{SEASON}/mine/{V2}.mkv": "v2"}
    assert await rig.status(v1) == DONE
    assert all(swap.error_code == "source_dead" for swap in await rig.swaps())


async def test_keeping_a_release_the_owner_took_over_deletes_no_other(rig):
    """The episode was left without a file: the other release went, and the one
    kept is no file of the library any more."""
    a, b = await rig.show("Show", 1, "A", "B")
    kept = await rig.release(a, "[A] Show - 01 [1080P]", label="a1")
    await rig.tick()
    other = await rig.release(b, "[B] Show - 01 [1080P]", subgroup=2, minutes=9, label="b1")
    await rig.tick()
    await taken_over(rig, kept)
    member = await rig.member(other)

    async with rig.maker() as s:
        answer = await version_center.resolve_conflict(s, member.slot_id, "keep_current", member.id)
    await ticks(rig)

    assert answer.status_code == 409
    assert "b1" in rig.disk().values() and (await held(rig, other)).category == "Bangumi"
    await untouched(rig, kept, "Show S01E01.mkv")


@pytest.mark.parametrize("nth", range(1, 10))
@pytest.mark.parametrize("how", ["times out before", "times out after", "dies after"])
async def test_a_torrent_without_the_category_stays_autobangumis_whatever_becomes_of_a_move(rig, how, nth):
    """The owner may take the category away. The folder says whose it is, so
    AutoBangumi writes the folder down before it asks for the move: with the
    answer lost and the card changed again, neither folder is the card's."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    (await held(rig, v1)).category = ""
    assert (await rig.edit(card, official_title="Second")).status_code == 200

    error = Died() if how == "dies after" else TimeoutError()
    rig.downloader.fail_at(nth, error, lost=how == "times out before")
    try:
        await rig.tick()
    except Died:
        pass
    rig.downloader.fail_at(None)
    assert (await rig.edit(card, official_title="Third")).status_code == 200
    await ticks(rig)

    assert rig.disk() == {"Third/Season 1/Third S01E01.mkv": "v1"}
    assert await rig.status(v1) == DONE
    assert (await rig.torrent(v1)).moving_to is None


@pytest.mark.parametrize("nth", range(1, 10))
@pytest.mark.parametrize("undone", [False, True], ids=["merged", "merged and undone"])
async def test_a_merge_after_a_move_without_an_answer_keeps_whose_it_is(rig, undone, nth):
    """The row that goes has the only note of the folder the torrent was to
    be moved to: the row that stands for it takes that over with the rest."""
    [loser] = await rig.show("Alias")
    [winner] = await rig.show()
    v1 = await rig.release(loser, NAME.format(ep=1), label="v1")
    async with rig.maker() as s:
        row = await s.get(Torrent, v1)
        s.add(Torrent(bangumi_id=winner, name=row.name, url=row.url, hash=row.hash, mikan_subgroup_id=1))
        await s.commit()
    await rig.tick()
    (await held(rig, v1)).category = ""
    assert (await rig.edit(loser, official_title="Second")).status_code == 200
    rig.downloader.fail_at(nth, Died())
    try:
        await rig.tick()
    except Died:
        pass
    rig.downloader.fail_at(None)

    async with rig.maker() as s:
        history = await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
        if undone:
            await undo_and_commit(s, history_id=history.id, undone_by="owner")
    await ticks(rig)

    show = "Second" if undone else "Show"
    assert rig.disk() == {f"{show}/Season 1/{show} S01E01.mkv": "v1"}


async def both_have_it(rig) -> tuple[int, int, int, int]:
    """Two shows with one torrent, which has no category any more. The first
    named its file; the other one found it held. Both cards and their rows."""
    [first] = await rig.show("Alias")
    [second] = await rig.show()
    v1 = await rig.release(first, NAME.format(ep=1), label="v1")
    await rig.tick()
    (await held(rig, v1)).category = ""
    async with rig.maker() as s:
        row = await s.get(Torrent, v1)
        other = Torrent(bangumi_id=second, name=row.name, url=row.url, hash=row.hash, mikan_subgroup_id=1)
        s.add(other)
        await s.commit()
        assert other.id in (await send(s, rig.downloader, [other.id])).held
    await ticks(rig)
    return first, second, v1, other.id


async def test_a_row_that_finds_its_torrent_held_names_the_folder_it_is_in(rig):
    _, _, v1, other = await both_have_it(rig)
    assert (await rig.torrent(other)).pikpak_cloud_path == (await held(rig, v1)).folder


@pytest.mark.parametrize("edited", [False, True], ids=["where it was found", "moved since"])
async def test_a_merge_of_two_cards_that_both_have_it_keeps_where_it_is(rig, edited):
    """The kept row named the folder it would have been sent to: the torrent
    read as the owner's own."""
    loser, winner, _, other = await both_have_it(rig)
    title = "Alias"
    if edited:
        title = "Second"
        assert (await rig.edit(loser, official_title=title)).status_code == 200
        await ticks(rig)
    assert rig.disk() == {f"{title}/Season 1/{title} S01E01.mkv": "v1"}

    async with rig.maker() as s:
        history = await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v1"} and await rig.status(other) == DONE

    async with rig.maker() as s:
        await undo_and_commit(s, history_id=history.id, undone_by="owner")
    await ticks(rig)
    assert rig.disk() == {f"{title}/Season 1/{title} S01E01.mkv": "v1"}
    assert await rig.status(other) == ("conflict", None, "shared")
    [row] = [t for t in await rig.torrents() if t.bangumi_id == loser]
    assert await rig.status(row.id) == DONE and row.downloaded and (await rig.torrent(other)).downloaded


async def test_an_undo_gives_a_torrent_whose_file_is_gone_back_to_the_card_that_named_it(rig):
    """The merge gave the kept row the word that the file is gone, and the
    undo left it there: once put back, the file went to the wrong show."""
    loser, winner, _, other = await both_have_it(rig)
    [named] = [t for t in await rig.torrents() if t.bangumi_id == loser]
    there = dict(rig.client.disk)
    await rig.lose(named.id)
    async with rig.maker() as s:
        assert (await bangumi_api.retrigger_rename(loser, session=s)).status_code == 200
    await ticks(rig)
    assert await rig.status(named.id) == ("conflict", None, "file_gone")

    async with rig.maker() as s:
        history = await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="test", merged_by="owner")
        await undo_and_commit(s, history_id=history.id, undone_by="owner")
    rig.client.disk |= there
    await ticks(rig)

    assert rig.disk() == {"Alias/Season 1/Alias S01E01.mkv": "v1"}
    assert await rig.status(other) == ("conflict", None, "shared")


async def test_a_card_deleted_leaves_the_other_one_where_the_torrent_is(rig):
    loser, _, _, other = await both_have_it(rig)
    assert (await rig.edit(loser, official_title="Second")).status_code == 200
    await ticks(rig)
    async with rig.maker() as s:
        shown = Shown(cards={loser: (await rig.card(loser)).version})
        assert "another card has it too" in (await bangumi_rules.delete_rule(s, loser, True, shown)).msg_en
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "v1"} and await rig.status(other) == DONE


async def test_a_download_of_an_older_program_names_its_folder_before_the_first_edit(rig, monkeypatch):
    monkeypatch.setattr(program, "AsyncSessionLocal", rig.maker)
    monkeypatch.setattr(settings.downloader, "type", "qbittorrent")
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    (await held(rig, v1)).category = ""
    async with rig.maker() as s:
        await s.execute(update(Torrent).values(pikpak_cloud_path=None))
        await s.commit()

    await program._name_folders()
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)

    assert rig.disk() == {"New Show/Season 1/New Show S01E01.mkv": "v1"}
    assert await rig.status(v1) == DONE


# A library below qBittorrent's default folder


ELSEWHERE = f"/private/archive/Bangumi/{SEASON}"


@pytest.fixture
def relative(monkeypatch):
    monkeypatch.setattr(settings.downloader, "path", "Bangumi")


@pytest.mark.usefixtures("relative")
async def test_a_folder_that_only_ends_like_the_shows_is_not_the_shows(rig):
    """``/private/archive/Bangumi/Show/Season 1`` read as the show's folder:
    the card's delete took the owner's torrent there with its files."""
    [card] = await rig.show(root_path="Bangumi/Show")
    mine = await the_owners(rig, card, folder=ELSEWHERE)
    await ticks(rig)
    await untouched(rig, mine, folder=ELSEWHERE)
    assert await rig.status(mine) == OWNERS

    async with rig.maker() as s:
        assert (await bangumi_rules.delete_rule(
            s, card, True, Shown(cards={card: (await rig.card(card)).version}))).status
    await ticks(rig)
    assert list(rig.client.disk) == [f"{ELSEWHERE}/{NAME.format(ep=1)}.mkv"] and rig.client.torrents


@pytest.mark.usefixtures("relative")
async def test_a_download_in_such_a_folder_goes_to_the_shows_own(rig):
    """It was taken for in place, and named where no library looks."""
    [card] = await rig.show(root_path="Bangumi/Show")
    v1 = await rig.release(card, NAME.format(ep=1), folder=ELSEWHERE, label="v1")
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "v1"} and await rig.status(v1) == DONE
    v2 = await rig.release(card, V2, minutes=60, folder=f"{LIBRARY}/{SEASON}", label="v2")
    await ticks(rig, 4)
    assert rig.disk() == {OFFICIAL: "v2"} and await rig.status(v2) == DONE
    assert [swap.step for swap in await rig.swaps()] == [SwapStep.DONE]


async def test_a_folder_whose_name_differs_by_a_space_is_another_one(rig):
    """On the disk ``Show`` and `` Show`` are two. The owner's own torrent in
    the second went with the card."""
    [card] = await rig.show()
    spaced = f"{LIBRARY}/ {SEASON}"
    mine = await the_owners(rig, card, folder=spaced)
    await ticks(rig)
    assert await rig.status(mine) == OWNERS
    await untouched(rig, mine, folder=spaced)

    async with rig.maker() as s:
        assert (await bangumi_rules.delete_rule(
            s, card, True, Shown(cards={card: (await rig.card(card)).version}))).status
    await ticks(rig)
    assert rig.client.torrents and rig.client.disk[f"{spaced}/{NAME.format(ep=1)}.mkv"]


async def test_a_download_in_such_a_folder_is_moved_to_the_shows_own(rig):
    """It was taken for in place, where no library looks for the show."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), folder=f"{LIBRARY}/ {SEASON}", label="v1")
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "v1"} and await rig.status(v1) == DONE


async def test_two_shows_may_have_such_folders(rig):
    await rig.show(" Else")
    [card] = await rig.show()
    await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()

    assert (await rig.edit(card, official_title="Else")).status_code == 200
    await ticks(rig)
    assert rig.disk() == {"Else/Season 1/Else S01E01.mkv": "v1"}


# What the owner does while a delete is on its way


@pytest.mark.parametrize("theirs", ["another folder", "a file more"])
async def test_a_torrent_that_changed_since_it_was_looked_at_is_not_deleted(rig, theirs):
    """The owner takes it over between the look and the delete: it went with
    its files from where they had put it."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    torrent = await held(rig, v1)
    if theirs == "another folder":
        torrent.category = ""

    async def taken_over():
        rig.client.settle()
        if theirs == "another folder":
            rig.client.torrents_set_location("/private", [torrent.hash])
        else:
            rig.client.torrents_rename_file(torrent.hash, "Show S01E01.mkv", "mine.mkv")
            rig.client.settle()

    rig.downloader.meanwhile["held"] = taken_over
    async with rig.maker() as s:
        answer = await bangumi_rules.delete_rule(
            s, card, True, Shown(cards={card: (await rig.card(card)).version}))
    assert "has not confirmed yet that 1 torrent and its files are gone" in answer.msg_en
    assert [call for call in rig.client.calls if call[0] == "delete"] == []
    await ticks(rig)

    if theirs == "another folder":
        assert rig.disk() == {"/private/Show S01E01.mkv": "v1"} and list(rig.client.torrents) == [torrent.hash]
    else:
        # It is AutoBangumi's still, and goes as it is now.
        assert rig.disk() == {} and rig.client.torrents == {}


# A file in a folder of a pack


EXTRA = f"SPs/{NAME.format(ep=1)}.mkv"


async def pack_moved_onto(rig, there) -> tuple[int, int]:
    [card] = await rig.show()
    pack = await rig.release(card, "[Group] Show [01-02][1080P]", [EXTRA, f"{NAME.format(ep=2)}.mkv"],
                             root="Pack", label="pack")
    await there(rig)
    assert (await rig.edit(card, official_title="New")).status_code == 200
    await ticks(rig)
    return card, pack


async def test_a_move_never_takes_a_file_in_a_folder_below(rig):
    """Only the folder itself was looked at: the torrent then named the
    owner's file for its own, and its own stayed behind."""
    async def the_owners_file(rig):
        rig.put(f"{LIBRARY}/New/Season 1", EXTRA)

    _, pack = await pack_moved_onto(rig, the_owners_file)

    assert rig.disk() == {f"New/Season 1/{EXTRA}": FOREIGN, f"{SEASON}/{EXTRA}": "pack",
                          f"{SEASON}/{NAME.format(ep=2)}.mkv": "pack"}
    # The page names the file in the way.
    assert await rig.status(pack) == ("conflict", EXTRA, None)
    del rig.client.disk[f"{LIBRARY}/New/Season 1/{EXTRA}"]
    await press_retry(rig, pack)
    await ticks(rig)
    assert rig.disk() == {f"New/Season 1/New S01E0{n}.mkv": "pack" for n in (1, 2)}


async def test_nor_the_file_of_a_torrent_that_is_saved_elsewhere(rig):
    """A torrent saved in the show's folder names a file in its season, and
    qBittorrent before 5.0 lists no folder."""
    rig.client.version = "4.6.7"

    async def beside_it(rig):
        await beside(rig, "", folder=f"{LIBRARY}/New", root="Other",
                     files=[(f"Season 1/{NAME.format(ep=2)}.mkv", b"theirs"), ("n.ass", b"n")])

    _, pack = await pack_moved_onto(rig, beside_it)

    assert await rig.status(pack) == ("conflict", f"{NAME.format(ep=2)}.mkv", None)
    assert rig.disk()[f"New/Season 1/{NAME.format(ep=2)}.mkv"] == "other"


# A file two torrents name


async def beside(rig, name: str, folder=f"{LIBRARY}/{SEASON}", *, files=None, root=None, progress=1.0,
                 category="Personal") -> str:
    """Another torrent with a file of that name in that folder; its hash."""
    url = f"https://example.test/{len(rig.client.torrents)}-beside.torrent"
    info_hash = rig.client.serve(url, files or [(name, b"another content")], root)
    rig.names[info_hash] = "other"
    content = dict(rig.client.disk)
    rig.client.hold(url, folder, progress=progress, category=category)
    rig.client.disk |= content  # The file on the disk is still the first one's.
    return info_hash


async def ends_once_one_is_left(rig, torrent: int, other: str, disk: dict[str, str]) -> None:
    """What the page tells the owner: remove one in qBittorrent, without its
    files, and have the other looked at again."""
    rig.client.torrents.pop(other)
    await ticks(rig)
    assert rig.disk() == disk
    assert await rig.status(torrent) == DONE and await not_renamed(rig) == {}


async def test_a_file_another_torrent_has_too_is_neither_named_nor_moved(rig):
    """The rename took the owner's file from their torrent."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    other = await beside(rig, f"{NAME.format(ep=1)}.mkv")
    before = rig.disk()
    await ticks(rig)

    assert rig.disk() == before
    assert await rig.status(v1) == SAME_FILE and await not_renamed(rig) == {v1: ("error", "same_file")}
    assert rig.client.torrents[other].names == [f"{NAME.format(ep=1)}.mkv"]
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)
    assert rig.disk() == before and await rig.status(v1) == SAME_FILE
    await ends_once_one_is_left(rig, v1, other, {"New Show/Season 1/New Show S01E01.mkv": "v1"})


async def test_two_releases_with_one_file_name_wait_until_one_is_left(rig):
    """Two groups publish ``01.mkv``: one file, and qBittorrent calls both whole."""
    a, b = await rig.show("Show", 1, "A", "B")
    first = await rig.release(a, "[A] Show - 01 [1080P]", ["01.mkv"], label="a1")
    second = await rig.release(b, "[B] Show - 02 [1080P]", ["01.mkv"], subgroup=2, minutes=9, label="b2")
    before = rig.disk()
    await ticks(rig)

    assert rig.disk() == before and len(before) == 1
    assert [await rig.status(t) for t in (first, second)] == [SAME_FILE] * 2
    # The file on the disk is of the one held last.
    rig.client.torrents.pop((await rig.torrent(first)).hash)
    await ticks(rig)
    assert rig.disk() == {f"{SEASON}/Show S01E02.mkv": "b2"} and await rig.status(second) == DONE
    assert await not_renamed(rig) == {first: ("conflict", "not_held")}


async def test_the_one_that_has_nothing_yet_does_not_hold_up_the_first(rig):
    """qBittorrent reads the second one 0 % until the first has its own name."""
    a, b = await rig.show("Show", 1, "A", "B")
    first = await rig.release(a, "[A] Show - 01 [1080P]", ["01.mkv"], label="a1")
    second = await rig.release(b, "[B] Show - 02 [1080P]", ["01.mkv"], subgroup=2, minutes=9, progress=0,
                               label="b2")
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "a1"}
    assert await rig.status(first) == DONE and await rig.status(second) == ("pending", None, None)
    torrent = await held(rig, second)
    rig.client.disk[f"{torrent.folder}/01.mkv"] = torrent.hash
    torrent.progress = 1.0
    await ticks(rig)
    assert rig.disk() == {OFFICIAL: "a1", f"{SEASON}/Show S01E02.mkv": "b2"}


async def test_a_file_shared_in_a_folder_of_a_pack_stays_as_it_is(rig):
    """No listing of the show's folder names it."""
    [card] = await rig.show()
    third = f"SPs/{NAME.format(ep=3)}.mkv"
    pack = await rig.release(card, "[Group] Show [01-03][1080P]",
                             [f"{NAME.format(ep=1)}.mkv", f"{NAME.format(ep=2)}.mkv", third], root="Pack", label="pack")
    other = await beside(rig, "", files=[(third, b"theirs"), ("SPs/n.ass", b"n")], root="Other")
    await ticks(rig)

    assert await rig.status(pack) == SAME_FILE
    assert f"{SEASON}/{third}" in rig.disk() and third in rig.client.torrents[other].names
    rig.client.torrents.pop(other)
    await ticks(rig)
    assert f"{SEASON}/{third}" not in rig.disk() and await rig.status(pack) == DONE


async def test_a_switch_to_a_file_another_torrent_has_too_keeps_the_old_one(rig):
    """The old file went, and the new one was the owner's."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    v2 = await rig.release(card, V2, minutes=60, label="v2")

    async def shared():
        rig.shared = await beside(rig, f"{V2}.mkv")

    rig.downloader.meanwhile["original_names"] = shared
    await ticks(rig, 4)

    assert rig.disk() == {OFFICIAL: "v1", f"{SEASON}/{V2}.mkv": "v2"} and await rig.status(v1) == DONE
    [swap] = await rig.swaps()
    assert (swap.step, swap.error_code) == (SwapStep.FAILED, "same_file")
    rig.client.torrents.pop(rig.shared)
    async with rig.maker() as s:
        assert (await version_center.retry_swap(s, swap.id)).status_code == 202
    await ticks(rig, 4)
    assert rig.disk() == {OFFICIAL: "v2"} and await rig.status(v2) == DONE


@pytest.mark.parametrize("nth", range(1, 12))
@pytest.mark.parametrize("how", ["times out before", "times out after", "dies after"])
async def test_no_lost_answer_gives_one_release_the_file_of_the_other(rig, how, nth):
    a, b = await rig.show("Show", 1, "A", "B")
    first = await rig.release(a, "[A] Show - 01 [1080P]", ["01.mkv"], label="a1")
    second = await rig.release(b, "[B] Show - 02 [1080P]", ["01.mkv"], subgroup=2, minutes=9, progress=0,
                               label="b2")
    error = Died() if how == "dies after" else TimeoutError()
    rig.downloader.fail_at(nth, error, lost=how == "times out before")
    for _ in range(2):
        try:
            await rig.tick()
        except Died:
            pass
    rig.downloader.fail_at(None)
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "a1"}
    assert await rig.status(first) == DONE and await rig.status(second) == ("pending", None, None)


# Names from before official names dropped vN


@pytest.fixture
def starts(monkeypatch):
    """The next tick is the first one after a start."""
    def start() -> None:
        monkeypatch.setattr(rename_module, "_legacy_names_converged", False)
    return start


async def named_by_an_older_program(rig, **release) -> tuple[int, int]:
    """v2 in use as ``Show S01E01v2``."""
    [card] = await rig.show()
    v2 = await rig.release(card, V2, minutes=60, label="v2", **release)
    await rig.tick()
    torrent = await held(rig, v2)
    folder = f"{LIBRARY}/{SEASON}"
    for index, name in enumerate(torrent.names):
        torrent.names[index] = name.replace("S01E01", "S01E01v2")
        rig.client.disk[f"{folder}/{torrent.names[index]}"] = rig.client.disk.pop(f"{folder}/{name}")
    return card, v2


async def test_a_start_never_renames_a_strangers_file_with_an_old_name(rig, starts):
    """It went by the name in the folder, and named any torrent that had it."""
    [card] = await rig.show()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await rig.tick()
    rig.client.torrents_delete(True, [(await rig.torrent(v2)).hash])
    rig.client.settle()
    other = await beside(rig, "Show S01E01v2.mkv")
    before = rig.disk()

    starts()
    await ticks(rig)

    assert rig.disk() == before == {f"{SEASON}/Show S01E01v2.mkv": "other"}
    assert rig.client.torrents[other].names == ["Show S01E01v2.mkv"]


async def test_a_start_names_the_release_in_use_with_its_subtitles(rig, starts):
    _, v2 = await named_by_an_older_program(rig, files=[f"{V2}.mkv", f"{V2}.sc.ass"], root="v2")
    assert rig.disk() == {f"{SEASON}/Show S01E01v2.mkv": "v2", f"{SEASON}/Show S01E01v2.zh.ass": "v2"}

    starts()
    await rig.tick()

    assert rig.disk() == {OFFICIAL: "v2", f"{SEASON}/Show S01E01.zh.ass": "v2"} and await rig.status(v2) == DONE


@pytest.mark.parametrize("nth", range(1, 9))
@pytest.mark.parametrize("how", ["times out before", "times out after", "dies after"])
async def test_a_start_that_is_cut_off_is_done_by_the_next_one(rig, starts, how, nth):
    _, v2 = await named_by_an_older_program(rig)
    starts()
    error = Died() if how == "dies after" else TimeoutError()
    rig.downloader.fail_at(nth, error, lost=how == "times out before")
    try:
        await rig.tick()
    except Died:
        starts()
    rig.downloader.fail_at(None)
    await ticks(rig)

    assert rig.disk() == {OFFICIAL: "v2"} and await rig.status(v2) == DONE


async def test_an_old_name_the_owner_has_beside_the_official_one_stays(rig, starts):
    """Two names side by side are a question to the owner."""
    _, v2 = await named_by_an_older_program(rig)
    rig.put(f"{LIBRARY}/{SEASON}", "Show S01E01.mp4")
    before = rig.disk()

    starts()
    await ticks(rig)

    assert rig.disk() == before
    assert (await rig.slot(v2)).active_member_id == (await rig.member(v2)).id
