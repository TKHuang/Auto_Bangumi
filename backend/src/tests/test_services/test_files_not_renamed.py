"""The version center with qBittorrent lists every file the settle could not put
in place, under exactly one of its two headings, each with a way out: after
it, a new release of that episode takes its place."""

import json
from datetime import datetime

import pytest

from module.api.v1 import bangumi as bangumi_api
from module.conf import settings
from module.domain.episode_versions import EpisodeKey
from module.domain.models.episode_version import MemberFileState, SwapStep, SwapTrigger
from module.domain.models.torrent import RenameStatus, Torrent
from module.repositories.episode_version import EpisodeVersionRepository
from module.services import bangumi_download, version_center
from module.services.downloader.interface import RenameOutcome
from tests.show_rig import LIBRARY, NAME

V2 = "[Group] Show - 01v2 [1080P]"
V3 = "[Group] Show - 01v3 [1080P]"
DONE = ("done", None, None)
NEW = "New Show/Season 1"


@pytest.fixture(autouse=True)
def _only_the_ticks_run(rig, monkeypatch):
    monkeypatch.setattr(version_center, "_wake", lambda: None)
    monkeypatch.setattr(bangumi_download, "create_downloader", lambda _settings: rig.downloader)


async def ticks(rig, count=3):
    for _ in range(count):
        await rig.tick()


async def not_renamed(rig) -> dict[int, tuple[str, str | None, str | None]]:
    """What "Files not renamed" lists; no torrent is under both headings."""
    async with rig.maker() as s:
        answer = await bangumi_api.list_rename_conflicts(bangumi_id=None, session=s)
        held = (await version_center.list_conflicts(s, None)).data["conflicts"]
    rows = {row["torrent_id"]: (row["status"], row["error"], row["conflict_target"])
            for row in json.loads(answer.body)["conflicts"]}
    assert not rows.keys() & {m["torrent_id"] for c in held for m in c["held"]}
    return rows


async def press_retry(rig, torrent: int) -> None:
    async with rig.maker() as s:
        assert (await bangumi_api.retry_rename_conflict(torrent, session=s)).status_code == 200


async def let_go(rig, torrent: int):
    async with rig.maker() as s:
        return await version_center.let_go(s, torrent)


async def named(rig, **files) -> tuple[int, int]:
    """A show with episode 1 in place."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1", **files)
    await rig.tick()
    return card, v1


async def forget(rig, torrent: int) -> None:
    """The owner removes the torrent in qBittorrent; its file stays."""
    rig.client.torrents.pop((await rig.torrent(torrent)).hash)


async def not_held(rig) -> tuple[int, int]:
    card, v1 = await named(rig)
    await forget(rig, v1)
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await rig.tick()
    assert await not_renamed(rig) == {v1: ("conflict", "not_held", None)}
    return card, v1


async def the_next_release_takes_the_place(rig, card: int, folder=NEW, name="New Show S01E01.mkv") -> None:
    new = await rig.release(card, V3, minutes=600, label="v3")
    await ticks(rig)
    assert rig.in_folder(folder).get(name) == "v3", (rig.disk(), [(s.step, s.error_code) for s in await rig.swaps()])
    slot = await rig.slot(new)
    assert (slot.active_member_id, await rig.status(new)) == ((await rig.member(new)).id, DONE)
    assert await not_renamed(rig) == {}


# The torrent is gone from qBittorrent


async def test_a_file_qbittorrent_no_longer_has_is_listed_and_downloaded_again(rig):
    card, v1 = await not_held(rig)
    async with rig.maker() as s:
        assert (await bangumi_download.redownload_torrent(s, v1)).status_code == 200
    await ticks(rig)

    assert await rig.status(v1) == DONE and await not_renamed(rig) == {}
    await the_next_release_takes_the_place(rig, card)


async def test_a_file_the_owner_lets_go_of_leaves_the_episode_to_the_next_release(rig):
    card, v1 = await not_held(rig)

    answer = await let_go(rig, v1)

    assert answer.status_code == 200 and answer.msg_en and answer.msg_zh
    assert (await rig.member(v1)).file_state == MemberFileState.MISSING
    assert (await rig.slot(v1)).active_member_id is None
    assert await not_renamed(rig) == {}
    assert "Show/Season 1/Show S01E01.mkv" in rig.disk(), "letting go touches no file"
    await ticks(rig)
    assert await not_renamed(rig) == {}
    await the_next_release_takes_the_place(rig, card)


async def test_a_release_that_waited_for_it_takes_the_place_once_it_is_let_go(rig):
    """The switch failed with ``in_use_not_held``; nothing else has to be pressed."""
    card, v1 = await not_held(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.FAILED, "in_use_not_held")]

    assert (await let_go(rig, v1)).status_code == 200
    await ticks(rig)

    assert rig.in_folder(NEW) == {"New Show S01E01.mkv": "v2"} and await rig.status(v2) == DONE


async def test_letting_go_takes_a_pin_on_it_away(rig):
    card, v1 = await not_held(rig)
    async with rig.maker() as s:
        slot = await rig.slot(v1)
        await EpisodeVersionRepository(s).set_pinned(slot.id, slot.active_member_id, slot.version)
        await s.commit()

    assert (await let_go(rig, v1)).status_code == 200

    assert (await rig.slot(v1)).pinned_member_id is None
    await the_next_release_takes_the_place(rig, card)


async def test_only_a_file_that_waits_for_it_can_be_let_go(rig):
    _, v1 = await named(rig)
    before = await rig.status(v1), (await rig.slot(v1)).active_member_id

    assert (await let_go(rig, v1)).status_code == 409
    assert (await let_go(rig, 999)).status_code == 404
    assert (await rig.status(v1), (await rig.slot(v1)).active_member_id) == before


async def test_nothing_is_let_go_while_a_swap_of_the_show_changes_files(rig):
    card, v1 = await not_held(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await rig.tick()
    async with rig.maker() as s:
        repo = EpisodeVersionRepository(s)
        swap = await repo.create_swap((await rig.slot(v1)).id, (await rig.member(v2)).id, SwapTrigger.MANUAL_SWITCH)
        swap.step = SwapStep.OLD_RETIRED
        await s.commit()

    refused = await let_go(rig, v1)

    assert (refused.status_code, refused.error_type) == (409, "swap_in_flight")
    assert await not_renamed(rig) == {v1: ("conflict", "not_held", None)}


async def test_a_file_let_go_of_can_be_downloaded_again(rig):
    card, v1 = await not_held(rig)
    await let_go(rig, v1)
    async with rig.maker() as s:
        assert (await bangumi_download.redownload_torrent(s, v1)).status_code == 200
    await ticks(rig)
    assert rig.in_folder(NEW) == {"New Show S01E01.mkv": "v1"} and await rig.status(v1) == DONE


# Another show's card has the torrent


async def test_a_torrent_another_shows_card_names_is_listed_and_let_go(rig):
    [a] = await rig.show("Other")
    ours = await rig.release(a, NAME.format(ep=1), label="v1")
    await rig.tick()
    [b] = await rig.show("Show")
    row, theirs = await rig.torrent(ours), await rig.member(ours)
    async with rig.maker() as s:
        # Both cards named it once, as older programs did.
        twin = Torrent(bangumi_id=b, name=row.name, hash=row.hash, url=row.url, downloaded=True,
                       rename_status=RenameStatus.DONE, renamed_at=datetime(2026, 11, 9), created_at=row.created_at)
        s.add(twin)
        await s.flush()
        repo = EpisodeVersionRepository(s)
        slot, _ = await repo.get_or_create_slot(EpisodeKey((await rig.card(b)).series_id, 1, "E01"), "Show S01E01")
        from module.repositories.episode_version import release_facts
        member, _ = await repo.add_member(slot.id, twin.id, "", release_facts(theirs), MemberFileState.READY)
        await repo.place(slot.id, member.id, slot.version)
        await s.commit()
        shared = twin.id
    await rig.edit(b, official_title="New Show")
    await rig.tick()
    assert await not_renamed(rig) == {shared: ("conflict", "shared", None)}

    assert (await let_go(rig, shared)).status_code == 200
    await ticks(rig)

    assert rig.disk()["Other/Season 1/Other S01E01.mkv"] == "v1"
    await the_next_release_takes_the_place(rig, b)


# What qBittorrent did not do


async def test_files_qbittorrent_does_not_move_are_listed_until_it_does(rig):
    card, v1 = await named(rig)
    await rig.edit(card, official_title="New Show")
    rig.client.refused_folders = ("/downloads",)
    await ticks(rig)
    assert await not_renamed(rig) == {v1: ("error", "move", None)}

    rig.client.refused_folders = ()
    await rig.tick()
    await the_next_release_takes_the_place(rig, card)


async def test_files_qbittorrent_does_not_rename_are_listed_until_it_does(rig, monkeypatch):
    card, v1 = await named(rig)
    await rig.edit(card, official_title="New Show")

    async def refuse(*_):
        return RenameOutcome.ERROR

    with monkeypatch.context() as m:
        m.setattr(rig.downloader.inner, "torrents_rename_file", refuse)
        await ticks(rig)
        assert await not_renamed(rig) == {v1: ("error", "downloader", None)}
    await rig.tick()
    await the_next_release_takes_the_place(rig, card)


# A subtitle never stands in the way of its video


SEASON = "Show/Season 1"


async def test_a_subtitle_qbittorrent_does_not_rename_leaves_the_episode_in_place(rig, monkeypatch):
    rename = rig.downloader.inner.torrents_rename_file

    async def refuse(info, old, new, put_in):
        return RenameOutcome.ERROR if new.endswith(".ass") else await rename(info, old, new, put_in)

    monkeypatch.setattr(rig.downloader.inner, "torrents_rename_file", refuse)
    name = NAME.format(ep=1)
    card, v1 = await named(rig, files=[f"{name}.mkv", f"{name}.sc.ass"], root="Pack")

    assert await not_renamed(rig) == {v1: ("error", "subtitle", None)}
    assert (await rig.slot(v1)).active_member_id == (await rig.member(v1)).id
    assert (await rig.torrent(v1)).renamed_at is not None, "the episode is there to watch"
    await the_next_release_takes_the_place(rig, card, SEASON, "Show S01E01.mkv")


async def test_a_subtitle_whose_language_nothing_tells_is_told_once(rig):
    """It never reads better: every tick tried it again and the episode was never in place."""
    name = NAME.format(ep=1)
    card, v1 = await named(rig, files=[f"{name}.mkv", f"{name}.ass"], root="Pack")

    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "v1", f"{name}.ass": "v1"}
    assert await not_renamed(rig) == {v1: ("conflict", "subtitle", None)}
    rig.downloader.fail_at(None)
    await rig.tick()
    assert rig.downloader.calls == []
    await the_next_release_takes_the_place(rig, card, SEASON, "Show S01E01.mkv")


async def test_a_subtitle_whose_name_is_taken_says_which(rig):
    name = NAME.format(ep=1)
    rig.put(f"{LIBRARY}/{SEASON}", "Show S01E01.zh.ass")
    card, v1 = await named(rig, files=[f"{name}.mkv", f"{name}.sc.ass"], root="Pack")

    assert await not_renamed(rig) == {v1: ("conflict", "subtitle", "Show S01E01.zh.ass")}
    assert rig.in_folder(SEASON)["Show S01E01.mkv"] == "v1"
    assert (await rig.member(v1)).hold_reason is None

    del rig.client.disk[f"{LIBRARY}/{SEASON}/Show S01E01.zh.ass"]
    await press_retry(rig, v1)
    await rig.tick()
    assert await rig.status(v1) == DONE
    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "v1", "Show S01E01.zh.ass": "v1"}
    await the_next_release_takes_the_place(rig, card, SEASON, "Show S01E01.mkv")


# A taken name


async def test_a_taken_name_is_listed_and_free_once_the_owner_moves_that_file(rig):
    card, v1 = await named(rig)
    rig.put(f"{LIBRARY}/{NEW}", "New Show S01E01.mkv")
    await rig.edit(card, official_title="New Show")
    await rig.tick()
    assert await not_renamed(rig) == {v1: ("conflict", None, "New Show S01E01.mkv")}

    del rig.client.disk[f"{LIBRARY}/{NEW}/New Show S01E01.mkv"]
    await press_retry(rig, v1)
    await rig.tick()

    assert await rig.status(v1) == DONE
    await the_next_release_takes_the_place(rig, card)


# What the owner answered is not a file that could not be renamed


@pytest.mark.parametrize("answer", ["keep_both", "use_this"])
async def test_an_answered_release_is_under_neither_heading(rig, answer, monkeypatch):
    a, b = await rig.show("Show", 1, "A", "B")
    await rig.release(a, "[A] Show - 01 [1080P]", label="a1")
    await rig.tick()
    theirs = await rig.release(b, "[B] Show - 01 [1080P]", subgroup=2, minutes=9, label="b1")
    await rig.tick()
    member = await rig.member(theirs)
    assert member.hold_reason == "other_group" and await not_renamed(rig) == {}

    async with rig.maker() as s:
        said = await version_center.resolve_conflict(s, member.slot_id, answer, member.id)
    assert said.status_code in (200, 202), said.msg_en
    assert await not_renamed(rig) == {}
    await ticks(rig)
    assert await not_renamed(rig) == {}
    assert settings.bangumi_manage.replaced_file_action == "delete"
    assert set(rig.disk().values()) == ({"a1", "b1"} if answer == "keep_both" else {"b1"})
