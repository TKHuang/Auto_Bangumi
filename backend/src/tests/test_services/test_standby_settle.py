"""A release that stands by is decided once: until a switch, an edit or a new
release asks, a tick asks qBittorrent nothing about its show."""

import pytest

from module.conf import settings
from module.domain.models.episode_version import SwapStep
from module.domain.models.torrent import RenameStatus
from module.repositories.episode_version import EpisodeVersionRepository
from module.services import renamer, version_center
from tests.show_rig import NAME

V2, V3 = "[Group] Show - 01v2 [1080P]", "[Group] Show - 01v3 [1080P]"
SEASON = "Show/Season 1"
DONE = ("done", None, None)


@pytest.fixture(autouse=True)
def _only_the_ticks_run(monkeypatch):
    monkeypatch.setattr(version_center, "_wake", lambda: None)


async def calls_of_a_tick(rig) -> list[str]:
    rig.downloader.fail_at(None)
    await rig.tick()
    return rig.downloader.calls


async def standing_by(rig, monkeypatch, why: str) -> tuple[int, int, int]:
    """v1 in use and v2 beside it, which nothing puts in its place."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    if why == "pinned":
        async with rig.maker() as s:
            slot = await rig.slot(v1)
            await EpisodeVersionRepository(s).set_pinned(slot.id, slot.active_member_id, slot.version)
            await s.commit()
    elif why == "upgrades off":
        monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", False)
    else:
        monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "trash")
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await rig.tick()
    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "v1", f"{V2}.mkv": "v2"}
    return card, v1, v2


@pytest.mark.parametrize("why", ["pinned", "upgrades off", "no recycle bin"])
async def test_a_tick_with_nothing_to_do_asks_qbittorrent_nothing(rig, monkeypatch, why):
    """Every tick listed the folder and read every file of the show again."""
    _, _, v2 = await standing_by(rig, monkeypatch, why)

    assert [await calls_of_a_tick(rig) for _ in range(3)] == [[], [], []]
    assert (await rig.torrent(v2)).rename_status is RenameStatus.STANDBY
    assert (await rig.torrent(v2)).renamed_at is None, "its file has no official name"


async def test_a_switch_to_it_runs_and_the_tick_after_it_is_quiet(rig, monkeypatch):
    _, _, v2 = await standing_by(rig, monkeypatch, "pinned")
    async with rig.maker() as s:
        slot, member = await rig.slot(v2), await rig.member(v2)
        assert (await version_center.switch(s, slot.id, member.id, slot.version)).status_code == 202
    await rig.tick()

    assert [s.step for s in await rig.swaps()] == [SwapStep.DONE]
    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "v2"} and await rig.status(v2) == DONE
    assert await calls_of_a_tick(rig) == []


async def test_it_is_switched_to_once_the_owner_lets_a_replaced_file_be_deleted(rig, monkeypatch):
    """The slots are compared from the database on every tick, whatever ``rename_status`` says."""
    _, _, v2 = await standing_by(rig, monkeypatch, "no recycle bin")
    monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")
    for _ in range(2):
        await rig.tick()

    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "v2"} and await rig.status(v2) == DONE


async def test_an_edit_takes_it_along(rig, monkeypatch):
    card, _, v2 = await standing_by(rig, monkeypatch, "pinned")
    await rig.edit(card, official_title="New Show")
    await rig.tick()

    assert rig.disk() == {"New Show/Season 1/New Show S01E01.mkv": "v1", f"New Show/Season 1/{V2}.mkv": "v2"}
    assert (await rig.status(v2))[0] == "standby" and await calls_of_a_tick(rig) == []


async def test_a_new_release_is_compared_and_it_still_stands_by(rig, monkeypatch):
    card, _, v2 = await standing_by(rig, monkeypatch, "upgrades off")
    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", True)
    v3 = await rig.release(card, V3, minutes=90, label="v3")
    for _ in range(3):
        await rig.tick()

    assert rig.in_folder(SEASON)["Show S01E01.mkv"] == "v3" and await rig.status(v3) == DONE
    assert (await rig.status(v2))[0] == "standby" and await calls_of_a_tick(rig) == []


async def test_it_takes_the_place_of_a_file_in_use_that_is_gone(rig, monkeypatch):
    """No event tells the settle: the slot has no file in use, so it is due."""
    _, v1, v2 = await standing_by(rig, monkeypatch, "upgrades off")
    async with rig.maker() as s:
        await EpisodeVersionRepository(s).clear_active((await rig.slot(v1)).id)
        await s.commit()
    rig.client.torrents_delete(True, [(await rig.torrent(v1)).hash])
    rig.client.settle()
    await rig.tick()

    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "v2"} and await rig.status(v2) == DONE


async def test_the_other_release_of_a_pinned_episode_without_a_file_does_not_wake_every_tick(rig, monkeypatch):
    """The pin says which release the episode waits for, so v2 is decided."""
    _, v1, v2 = await standing_by(rig, monkeypatch, "pinned")
    async with rig.maker() as s:
        await EpisodeVersionRepository(s).clear_active((await rig.slot(v1)).id)
        await s.commit()
    await rig.tick()

    assert await calls_of_a_tick(rig) == [] and (await rig.status(v2))[0] == "standby"


async def test_the_names_of_a_torrent_that_is_gone_are_forgotten(rig):
    """Item 5: they were kept until its rename was done, so for ever."""
    [card] = await rig.show()
    torrent = await rig.release(card, NAME.format(ep=1), ["readme.txt"])
    await rig.tick()
    info_hash = (await rig.torrent(torrent)).hash
    assert info_hash in renamer._original_names
    async with rig.maker() as s:
        await s.delete(await s.get(type(await rig.torrent(torrent)), torrent))
        await s.commit()

    await rig.tick()

    assert info_hash not in renamer._original_names
