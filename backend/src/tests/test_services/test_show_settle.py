"""A card edit with qBittorrent says what is wanted; the settle moves and names
the files until they are there (``services/renamer.py``)."""

import asyncio
from contextlib import ExitStack
from datetime import datetime
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.concurrency import rename_lock as rename_lock_module
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.episode_version import SwapStep, SwapTrigger, VersionSwap
from module.domain.models.owed import DownloaderRemoval
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent
from module.repositories.episode_version import EpisodeVersionRepository
from module.scheduler.jobs import rename as rename_module
from module.services import bangumi_rules, renamer
from module.services.bangumi_merge import merge_and_commit, undo_and_commit
from module.services.downloader.interface import RenameOutcome
from module.services.mikan_errors import ServiceError
from module.services.shown import Shown
from module.services.version_swap import (
    VersionSwapService,
    switch_rules,
    version_policy,
)
from tests.fake_qbittorrent import FakeClient
from tests.show_rig import (
    FOREIGN,
    LIBRARY,
    NAME,
    Died,
    ShowRig,
    Unsteady,
    adapter,
    installed,
)

DONE = ("done", None, None)


@pytest_asyncio.fixture
async def rig(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ab.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    client = FakeClient("5.1.4")
    downloader = Unsteady(adapter(client))
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.bangumi_manage, "rename_method", "advance")
    monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")
    monkeypatch.setattr(rename_lock_module, "_rename_lock", asyncio.Lock())
    monkeypatch.setattr(rename_module, "_legacy_names_converged", True)
    monkeypatch.setattr(bangumi_rules, "create_downloader", lambda _settings: downloader)
    monkeypatch.setattr(renamer, "MOVE_WAIT", 0.0, raising=False)
    with ExitStack() as stack:
        installed(stack, maker, downloader)
        yield ShowRig(maker, client, downloader)
    await engine.dispose()


async def ticks(rig, count=2):
    for _ in range(count):
        await rig.tick()


# The edit


async def test_an_edit_answers_before_any_file_moves_and_the_next_tick_moves_them(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2)
    await rig.tick()
    before = {ep: (await rig.torrent(i)).renamed_at for ep, i in ids.items()}
    rig.downloader.fail_at(None)

    answer = await rig.edit(card, official_title="New Show", year="2024")

    assert (answer.status_code, rig.downloader.calls) == (200, [])
    assert "2" in answer.msg_en and answer.data["save_path"] == f"{LIBRARY}/New Show (2024)/Season 1"
    assert {(await rig.status(i))[0] for i in ids.values()} == {"pending"}
    await rig.tick()
    assert rig.disk() == {"New Show (2024)/Season 1/New Show S01E01.mkv": "ep1",
                          "New Show (2024)/Season 1/New Show S01E02.mkv": "ep2"}
    assert [await rig.status(i) for i in ids.values()] == [DONE, DONE]
    # The episode was there to watch all along: nothing announces it as new.
    assert {ep: (await rig.torrent(i)).renamed_at for ep, i in ids.items()} == before
    row = await rig.card(card)
    assert (row.path_override, row.series.root_path) == (None, f"{LIBRARY}/New Show (2024)")
    assert row.series.normalized_title == "newshow"


async def test_the_other_cards_files_move_with_the_show(rig):
    """Item 5: only the edited card's files moved; the other card's stayed
    in the old folder, and new versions of the pinned card were never compared."""
    a, b = await rig.show("Show", 1, "A", "B")
    first = await rig.release(a, NAME.format(ep=1), label="a1")
    second = await rig.release(b, "[Other] Show - 02 [1080P]", subgroup=2, label="b2")
    await rig.tick()

    await rig.edit(a, official_title="New Show")
    await rig.tick()

    folder = "New Show/Season 1"
    assert rig.disk() == {f"{folder}/New Show S01E01.mkv": "a1", f"{folder}/New Show S01E02.mkv": "b2"}
    assert (await rig.card(a)).save_path == (await rig.card(b)).save_path == f"{LIBRARY}/{folder}"
    assert [await rig.status(first), await rig.status(second)] == [DONE, DONE]
    await rig.release(a, NAME.format(ep=3), minutes=5, label="a3")
    v2 = await rig.release(a, "[Group] Show - 03v2 [1080P]", minutes=9, label="a3v2")
    await ticks(rig, 3)
    assert rig.in_folder(folder)["New Show S01E03.mkv"] == "a3v2"
    assert await rig.status(v2) == DONE and [s.step for s in await rig.swaps()] == [SwapStep.DONE]


@pytest.mark.parametrize("what", ["killed", "timeout", "another write"])
async def test_a_move_whose_answer_is_lost_never_leaves_the_rule_behind_the_files(rig, what):
    """Item 6: the files moved, the rule kept the old title and folder, and
    the next episode went to the old folder."""
    [card] = await rig.show()
    await rig.episodes(card, 1)
    await rig.tick()

    async def meanwhile():
        if what == "killed":
            raise Died
        if what == "timeout":
            raise TimeoutError
        async with rig.maker() as s:
            await s.execute(update(Series).values(mikan_bangumi_id=99, version=Series.version + 1))
            await s.commit()

    rig.downloader.meanwhile["move_torrent"] = meanwhile
    try:
        await rig.edit(card, official_title="New Show")
        await rig.tick()
    except Died:
        pass
    await ticks(rig)

    assert (await rig.card(card)).save_path == f"{LIBRARY}/New Show/Season 1"
    assert rig.disk() == {"New Show/Season 1/New Show S01E01.mkv": "ep1"}


async def test_an_edit_in_the_middle_of_a_move_is_never_covered_by_the_older_one(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1)
    await rig.tick()
    await rig.edit(card, official_title="First")
    rows = []

    async def second_edit():
        async def save():
            rows.append(await rig.edit(card, official_title="Second"))
        await asyncio.create_task(save())

    rig.downloader.meanwhile["move_torrent"] = second_edit
    await rig.tick()

    assert rows[0].status_code == 200
    if (await rig.status(ids[1]))[0] == "done":
        assert rig.disk() == {"Second/Season 1/Second S01E01.mkv": "ep1"}
    await rig.tick()
    assert rig.disk() == {"Second/Season 1/Second S01E01.mkv": "ep1"}
    assert await rig.status(ids[1]) == DONE


async def test_a_second_edit_before_the_first_is_settled(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2)
    await rig.tick()

    await rig.edit(card, official_title="First")
    await rig.edit(card, official_title="Second", season=2)
    await rig.tick()

    assert rig.disk() == {"Second/Season 2/Second S02E01.mkv": "ep1", "Second/Season 2/Second S02E02.mkv": "ep2"}
    assert [await rig.status(i) for i in ids.values()] == [DONE, DONE]


async def test_an_edit_back_to_the_old_title_touches_no_file(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1)
    await rig.tick()
    before = rig.disk()

    await rig.edit(card, official_title="New Show")
    await rig.edit(card, official_title="Show")
    rig.client.calls.clear()
    await rig.tick()

    assert (rig.disk(), rig.client.calls) == (before, [])
    assert await rig.status(ids[1]) == DONE


async def test_an_offset_shift_by_one_over_a_run_of_episodes_with_subtitles(rig):
    """P9: every rename met the next episode's old name and stopped on a conflict."""
    [card] = await rig.show()
    ids = await rig.episodes(card, *range(1, 7), subtitles=True)
    await rig.tick()
    old = await rig.slot(ids[1])

    answer = await rig.edit(card, offset=1)
    await rig.tick()

    assert answer.status_code == 200, answer.msg_en
    expected = {}
    for ep in range(1, 7):
        expected[f"Show S01E{ep + 1:02d}.mkv"] = f"ep{ep}"
        expected[f"Show S01E{ep + 1:02d}.zh.ass"] = f"ep{ep}"
    assert rig.in_folder("Show/Season 1") == expected
    assert [await rig.status(i) for i in ids.values()] == [DONE] * 6
    slot = await rig.slot(ids[1])
    assert (slot.id, slot.episode_key, slot.official_name) == (old.id, "E02", "Show S01E02")
    assert slot.active_member_id == old.active_member_id

    await rig.edit(card, offset=0)
    await rig.tick()
    assert set(rig.in_folder("Show/Season 1")) == {n for ep in range(1, 7)
                                                   for n in (f"Show S01E{ep:02d}.mkv", f"Show S01E{ep:02d}.zh.ass")}
    assert (await rig.slot(ids[1])).episode_key == "E01"


async def test_an_offset_on_a_never_named_release_does_not_read_as_a_disagreement(rig):
    """The file name read with the offset, the torrent name without."""
    [card] = await rig.show()
    await rig.edit(card, offset=12)
    ids = await rig.episodes(card, 1)
    await rig.tick()

    assert await rig.status(ids[1]) == DONE
    assert rig.in_folder("Show/Season 1") == {"Show S01E13.mkv": "ep1"}


async def test_two_files_that_trade_names(rig):
    """Named before for the other's episode: each wants the name the other has."""
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2)
    await rig.tick()
    for torrent in rig.client.torrents.values():
        torrent.names = [n.replace("E01", "Ex").replace("E02", "E01").replace("Ex", "E02") for n in torrent.names]
    folder = f"{LIBRARY}/Show/Season 1"
    disk = rig.client.disk
    disk[f"{folder}/Show S01E01.mkv"], disk[f"{folder}/Show S01E02.mkv"] = (
        disk[f"{folder}/Show S01E02.mkv"], disk[f"{folder}/Show S01E01.mkv"])

    async with rig.maker() as s:
        await s.execute(update(Torrent).values(rename_status=RenameStatus.PENDING))
        await s.commit()
    await rig.tick()

    assert rig.in_folder("Show/Season 1") == {"Show S01E01.mkv": "ep1", "Show S01E02.mkv": "ep2"}
    assert [await rig.status(i) for i in ids.values()] == [DONE, DONE]


async def test_an_offset_edit_keeps_the_pinned_version(rig):
    """P9: the episode got a new slot without the pin, so v2 took the name and
    the pinned v1 was deleted."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    slot = await rig.slot(v1)
    async with rig.maker() as s:
        assert await EpisodeVersionRepository(s).set_pinned(slot.id, slot.active_member_id, slot.version)
        await s.commit()
    await rig.release(card, "[Group] Show - 01v2 [1080P]", minutes=60, label="v2")
    await ticks(rig)
    assert sorted(rig.disk().values()) == ["v1", "v2"]

    assert (await rig.edit(card, offset=12)).status_code == 200
    await ticks(rig)

    assert rig.disk()["Show/Season 1/Show S01E13.mkv"] == "v1"
    assert sorted(rig.disk().values()) == ["v1", "v2"]
    now = await rig.slot(v1)
    assert (now.id, now.episode_key, now.pinned_member_id) == (slot.id, "E13", slot.active_member_id)
    assert await rig.swaps() == []


async def test_a_new_version_is_followed_after_an_edit_of_the_title(rig):
    """P8: the edit pinned the card to a folder, which turned versions off."""
    [card] = await rig.show()
    await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    await rig.edit(card, official_title="New Show")
    await rig.tick()

    v2 = await rig.release(card, "[Group] Show - 01v2 [1080P]", minutes=60, label="v2")
    await ticks(rig)

    assert (await rig.card(card)).path_override is None
    assert [s.step for s in await rig.swaps()] == [SwapStep.DONE]
    assert rig.disk() == {"New Show/Season 1/New Show S01E01.mkv": "v2"} and await rig.status(v2) == DONE


async def test_a_pack_keeps_its_numbers_when_it_is_renamed_again_or_cut_off_halfway(rig):
    """P10: each rename read the names of the last one and added the offset again."""
    [card] = await rig.show()
    await rig.edit(card, offset=12)
    pack = await rig.release(card, "[Group] Show [01-03][1080P]",
                             [f"[Group] Show - {ep:02d} [1080P].mkv" for ep in range(1, 4)], root="Pack", label="pack")

    async def cut_off():
        raise Died

    rig.downloader.meanwhile["torrents_rename_file"] = cut_off
    with pytest.raises(Died):
        await rig.tick()
    expected = {f"Show S01E{ep:02d}.mkv" for ep in range(13, 16)}
    assert len(expected & set(rig.in_folder("Show/Season 1"))) == 1

    await ticks(rig)
    assert set(rig.disk()) == {f"Show/Season 1/{name}" for name in expected}

    for _ in range(2):
        async with rig.maker() as s:
            await bangumi_rules.retrigger_rename(s, card)
        await rig.tick()
        assert set(rig.disk()) == {f"Show/Season 1/{name}" for name in expected}
    assert await rig.status(pack) == DONE


async def test_a_pack_shifts_and_moves_as_one(rig):
    [card] = await rig.show()
    pack = await rig.release(card, "[Group] Show [01-04][1080P]",
                             [f"[Group] Show - {ep:02d} [1080P].mkv" for ep in range(1, 5)], root="Pack", label="pack")
    await rig.tick()
    assert set(rig.in_folder("Show/Season 1")) == {f"Show S01E{ep:02d}.mkv" for ep in range(1, 5)}

    await rig.edit(card, offset=2, season=2)
    await rig.tick()

    assert set(rig.disk()) == {f"Show/Season 2/Show S02E{ep:02d}.mkv" for ep in range(3, 7)}
    assert await rig.status(pack) == DONE
    assert (await rig.torrent(pack)).renamed_file_count == 4


async def test_a_name_taken_in_the_new_folder_is_a_conflict_and_nothing_is_overwritten(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2)
    await rig.tick()
    rig.put(f"{LIBRARY}/New Show/Season 1", "New Show S01E01.mkv")

    await rig.edit(card, official_title="New Show")
    await ticks(rig)

    found = rig.in_folder("New Show/Season 1")
    assert found["New Show S01E01.mkv"] == FOREIGN and found["New Show S01E02.mkv"] == "ep2"
    assert "ep1" in rig.disk().values()
    assert await rig.status(ids[1]) == ("conflict", "New Show S01E01.mkv", None)
    assert await rig.status(ids[2]) == DONE


async def test_a_move_refused_for_a_taken_name_is_a_conflict(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1)
    await rig.tick()
    rig.put(f"{LIBRARY}/New Show/Season 1", "Show S01E01.mkv")

    await rig.edit(card, official_title="New Show")
    await ticks(rig)

    assert rig.disk() == {"New Show/Season 1/Show S01E01.mkv": FOREIGN, "Show/Season 1/Show S01E01.mkv": "ep1"}
    assert await rig.status(ids[1]) == ("conflict", "Show S01E01.mkv", None)


async def test_a_torrent_that_does_not_move_is_an_error_that_is_tried_again(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1)
    await rig.tick()
    await rig.edit(card, official_title="New Show")
    rig.client.refused_folders = ("/downloads",)

    await rig.tick()
    assert await rig.status(ids[1]) == ("error", None, "move")

    rig.client.refused_folders = ()
    await rig.tick()
    assert await rig.status(ids[1]) == DONE
    assert rig.disk() == {"New Show/Season 1/New Show S01E01.mkv": "ep1"}


async def test_a_name_a_moving_file_brings_is_never_taken_before_it_lands(rig):
    """An offset shift while the show moves: episode 1 is there first and
    wants the name episode 2 still has on its way."""
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2)
    await rig.tick()
    async with rig.maker() as s:
        await s.execute(update(Torrent).where(Torrent.id == ids[1]).values(rename_status=RenameStatus.PENDING))
        await s.commit()
    first, second = [(await rig.torrent(ids[ep])).hash for ep in (1, 2)]
    folder = "Show (2024)/Season 1"
    await rig.edit(card, year="2024", offset=1)
    rig.client.torrents_set_location(f"{LIBRARY}/{folder}", [first])
    rig.client.slow_moves = True
    await rig.tick()
    assert rig.client.torrents[second].moving_to == f"{LIBRARY}/{folder}"

    rig.client.finish_moves()
    rig.client.slow_moves = False
    await ticks(rig)

    assert rig.in_folder(folder) == {"Show S01E02.mkv": "ep1", "Show S01E03.mkv": "ep2"}
    assert [await rig.status(i) for i in ids.values()] == [DONE, DONE]


async def test_a_torrent_still_downloading_moves_now_and_is_named_once_complete(rig):
    """Only completed torrents were moved; the rest landed in the old folder."""
    [card] = await rig.show()
    torrent = await rig.release(card, NAME.format(ep=1), progress=0.4, label="ep1")
    await rig.edit(card, official_title="New Show")
    await rig.tick()

    raw = f"{NAME.format(ep=1)}.mkv"
    assert rig.disk() == {f"New Show/Season 1/{raw}": "ep1"}
    assert await rig.status(torrent) == ("pending", None, None)
    assert (await rig.torrent(torrent)).pikpak_cloud_path == f"{LIBRARY}/New Show/Season 1"

    rig.client.torrents[(await rig.torrent(torrent)).hash].progress = 1.0
    await rig.tick()
    assert rig.disk() == {"New Show/Season 1/New Show S01E01.mkv": "ep1"}
    assert await rig.status(torrent) == DONE


async def test_a_torrent_qbittorrent_no_longer_has_is_told_once(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2)
    await rig.tick()
    first, second = [(await rig.torrent(ids[ep])).hash for ep in (1, 2)]
    for gone in (first, second):
        rig.client.torrents.pop(gone)
    rig.put(f"{LIBRARY}/New Show/Season 1", "New Show S01E02.mkv")

    await rig.edit(card, official_title="New Show")
    await rig.tick()

    assert await rig.status(ids[1]) == ("conflict", None, "not_held")
    assert await rig.status(ids[2]) == DONE
    assert "Show/Season 1/Show S01E01.mkv" in rig.disk()
    rig.downloader.fail_at(None)
    await rig.tick()
    assert "held" not in rig.downloader.calls


async def test_a_disable_that_deletes_the_files_waits_for_the_settles_move(rig):
    [card] = await rig.show()
    await rig.episodes(card, 1, 2)
    await rig.tick()
    await rig.edit(card, official_title="New Show")
    asked, answer = asyncio.Event(), asyncio.Event()

    async def slow():
        asked.set()
        await answer.wait()

    rig.downloader.meanwhile["move_torrent"] = slow
    settle = asyncio.create_task(rig.tick())
    await asyncio.wait_for(asked.wait(), 5)

    async def disable():
        async with rig.maker() as s:
            shown = Shown(cards={str(card): (await rig.card(card)).version})
            return await bangumi_rules.disable_rule(s, card, True, shown)

    disabling = asyncio.create_task(disable())
    await asyncio.sleep(0.1)
    assert not disabling.done()
    answer.set()
    await settle

    assert (await disabling).status_code == 200
    assert rig.disk() == {}


@pytest.mark.parametrize("end, error", [("mkv", "downloader"), ("sc.ass", "subtitle")])
async def test_a_refused_rename_is_an_error_that_is_tried_again(rig, monkeypatch, end, error):
    [card] = await rig.show()
    [torrent] = (await rig.episodes(card, 1, subtitles=True)).values()
    rename = rig.downloader.inner.torrents_rename_file

    async def refuse(info, old, new):
        return RenameOutcome.ERROR if old.endswith(end) else await rename(info, old, new)

    monkeypatch.setattr(rig.downloader.inner, "torrents_rename_file", refuse)
    await rig.tick()
    assert await rig.status(torrent) == ("error", None, error)
    assert (await rig.torrent(torrent)).renamed_at is None

    monkeypatch.undo()
    await rig.tick()
    assert await rig.status(torrent) == DONE
    assert rig.in_folder("Show/Season 1") == {"Show S01E01.mkv": "ep1", "Show S01E01.zh.ass": "ep1"}


async def test_a_torrent_without_a_video_says_so(rig):
    [card] = await rig.show()
    torrent = await rig.release(card, NAME.format(ep=1), ["readme.txt"])
    await rig.tick()
    assert await rig.status(torrent) == ("error", None, "no_media")


async def test_a_release_the_downloader_does_not_hold_yet_keeps_waiting(rig):
    [card] = await rig.show()
    torrent = await rig.release(card, NAME.format(ep=1), held=False, label="ep1")
    await ticks(rig)
    assert await rig.status(torrent) == ("pending", None, None)

    row = await rig.torrent(torrent)
    rig.client.hold(row.url, f"{LIBRARY}/Show/Season 1")
    await rig.tick()
    assert await rig.status(torrent) == DONE


async def test_one_hash_of_two_shows_is_settled_by_one_of_them(rig):
    [a] = await rig.show("Show")
    [b] = await rig.show("Other")
    first = await rig.release(a, NAME.format(ep=1), label="ep1")
    row = await rig.torrent(first)
    async with rig.maker() as s:
        s.add(Torrent(bangumi_id=b, name=row.name, hash=row.hash, url=row.url, downloaded=True))
        await s.commit()
    await ticks(rig, 3)

    assert rig.disk() == {"Show/Season 1/Show S01E01.mkv": "ep1"}
    assert await rig.status(first) == DONE
    assert await rig.status(first + 1) == ("conflict", None, "shared")

    async with rig.maker() as s:
        await s.delete(await s.get(Torrent, first))
        await s.commit()
    await ticks(rig)
    assert rig.disk() == {"Other/Season 1/Other S01E01.mkv": "ep1"}
    assert await rig.status(first + 1) == DONE


@pytest.mark.parametrize("answers", [True, False])
async def test_a_file_that_is_to_be_deleted_is_never_moved_or_named(rig, monkeypatch, answers):
    """Also while qBittorrent does not get to delete it."""
    if not answers:
        monkeypatch.setattr(rig.client, "torrents_delete", MagicMock(side_effect=TimeoutError()))
    [card] = await rig.show()
    torrent = await rig.release(card, NAME.format(ep=1), label="ep1")
    async with rig.maker() as s:
        s.add(DownloaderRemoval(info_hash=(await rig.torrent(torrent)).hash))
        await s.commit()
    await rig.tick()
    assert [call[0] for call in rig.client.calls] == (["delete"] if answers else [])


async def test_another_torrents_file_of_any_category_holds_its_name(rig):
    """Only AutoBangumi's own category was asked for the name."""
    [card] = await rig.show()
    url = "https://example.test/mine.torrent"
    rig.names[rig.client.serve(url, [("Show S01E01.mkv", b"x" * 900)])] = "mine"
    rig.client.hold(url, f"{LIBRARY}/Show/Season 1", category="movies", progress=0.2)
    ids = await rig.episodes(card, 1)
    await rig.tick()

    assert await rig.status(ids[1]) == ("conflict", "Show S01E01.mkv", None)
    assert rig.in_folder("Show/Season 1") == {f"{NAME.format(ep=1)}.mkv": "ep1", "Show S01E01.mkv": "mine"}


# Whatever is lost on the way


async def shifted_show(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1, 2, 3, subtitles=True)
    await rig.tick()
    answer = await rig.edit(card, year="2024", offset=1)
    assert answer.status_code == 200, answer.msg_en
    return ids


@pytest.mark.parametrize("kind", ["killed", "timed out after", "timed out before"])
@pytest.mark.parametrize("nth", range(1, 16))
async def test_two_ticks_settle_a_show_whatever_call_was_lost(rig, kind, nth):
    ids = await shifted_show(rig)
    rig.downloader.fail_at(nth, Died() if kind == "killed" else TimeoutError(), lost=kind == "timed out before")
    try:
        await rig.tick()
    except Died:
        pass
    assert sorted(rig.disk().values()) == ["ep1", "ep1", "ep2", "ep2", "ep3", "ep3"]
    for ep, torrent in ids.items():
        if (await rig.status(torrent))[0] == "done":
            assert rig.disk()[f"Show (2024)/Season 1/Show S01E{ep + 1:02d}.mkv"] == f"ep{ep}"

    rig.downloader.fail_at(None)
    await ticks(rig)

    assert rig.in_folder("Show (2024)/Season 1") == {
        f"Show S01E{ep + 1:02d}.{end}": f"ep{ep}" for ep in (1, 2, 3) for end in ("mkv", "zh.ass")}
    assert [await rig.status(i) for i in ids.values()] == [DONE] * 3


# Merge and undo


async def merge(rig, winner, loser):
    async with rig.maker() as s:
        done = await merge_and_commit(s, winner_id=winner, loser_id=loser, merge_reason="manual", merged_by="api")
        return done.id


async def undo(rig, history):
    async with rig.maker() as s:
        await undo_and_commit(s, history_id=history, undone_by="api")


async def test_a_merge_across_shows_moves_the_files_and_an_undo_moves_them_back(rig):
    """The torrents changed cards, their files stayed in the loser's folder
    under its title, and their episodes stayed in the loser's slots."""
    [winner] = await rig.show("Show")
    [loser] = await rig.show("Shou", 1, year=2024)
    kept = await rig.release(winner, NAME.format(ep=1), label="ep1")
    moved = await rig.release(loser, "[Group] Shou - 02 [1080P]", label="ep2")
    await rig.tick()
    show, shou = (await rig.card(winner)).series_id, (await rig.card(loser)).series_id

    history = await merge(rig, winner, loser)
    assert (await rig.status(moved))[0] == "pending"
    await rig.tick()
    assert rig.disk() == {"Show/Season 1/Show S01E01.mkv": "ep1", "Show/Season 1/Show S01E02.mkv": "ep2"}
    assert (await rig.slot(moved)).series_id == show
    assert await rig.status(kept) == await rig.status(moved) == DONE

    await undo(rig, history)
    await rig.tick()
    assert rig.disk() == {"Shou/Season 1/Shou S01E02.mkv": "ep2", "Show/Season 1/Show S01E01.mkv": "ep1"}
    assert (await rig.slot(moved)).series_id == shou
    assert (await rig.slot(kept)).series_id == show and await rig.status(moved) == DONE


async def test_an_episode_both_shows_have_waits_for_the_owner_after_a_merge(rig):
    """Two releases of one episode meet in one folder: neither is lost."""
    [winner] = await rig.show("Show")
    [loser] = await rig.show("Shou")
    ours = await rig.release(winner, NAME.format(ep=1), label="ours")
    theirs = await rig.release(loser, "[Other] Shou - 01 [1080P]", subgroup=2, label="theirs")
    await rig.tick()

    history = await merge(rig, winner, loser)
    await ticks(rig)
    assert rig.disk()["Show/Season 1/Show S01E01.mkv"] == "ours"
    assert sorted(rig.disk().values()) == ["ours", "theirs"]
    assert await rig.status(ours) == DONE and (await rig.status(theirs))[0] == "conflict"

    await undo(rig, history)
    await ticks(rig)
    assert rig.disk() == {"Shou/Season 1/Shou S01E01.mkv": "theirs", "Show/Season 1/Show S01E01.mkv": "ours"}
    assert await rig.status(theirs) == DONE


@pytest.mark.parametrize("which", ["winner", "loser"])
async def test_a_merge_waits_for_a_swap_that_already_changed_files(rig, which):
    cards = {"winner": (await rig.show("Show"))[0], "loser": (await rig.show("Shou"))[0]}
    torrent = await rig.release(cards[which], NAME.format(ep=1), label="ep1")
    await rig.tick()
    await swap_at(rig, torrent, SwapStep.STAGED)

    with pytest.raises(ValueError, match="swap in flight"):
        await merge(rig, cards["winner"], cards["loser"])
    assert (await rig.card(cards["loser"])).deleted is False


async def test_an_undo_waits_for_a_swap_that_already_changed_files(rig):
    [winner] = await rig.show("Show")
    [loser] = await rig.show("Shou")
    torrent = await rig.release(loser, NAME.format(ep=1), label="ep1")
    await rig.tick()
    history = await merge(rig, winner, loser)
    await rig.tick()
    await swap_at(rig, torrent, SwapStep.STAGED)

    with pytest.raises(ValueError, match="swap in flight"):
        await undo(rig, history)
    assert (await rig.torrent(torrent)).bangumi_id == winner


# What an edit refuses


async def refused(rig, card, **changes):
    before = [(await rig.card(card)).version, await rig.slots(), rig.disk()]
    answer = await rig.edit(card, **changes)
    assert [(await rig.card(card)).version, await rig.slots(), rig.disk()] == before
    return answer.status_code, answer.error_type


async def test_an_edit_without_the_versions_the_page_showed_is_refused(rig):
    [card] = await rig.show()
    for changes in ({"official_title": "New"}, {"season": 2}, {"year": "2024"}, {"offset": 3}):
        for missing in ("version", "series_version"):
            with pytest.raises(ServiceError) as refusal:
                await rig.edit(card, **changes, **{missing: None})
            assert (refusal.value.status_code, refusal.value.error_code) == (409, "stale_view")


async def test_a_folder_or_an_identity_of_another_show_is_refused(rig):
    [card] = await rig.show()
    await rig.show("Other")
    await rig.show("Renamed", root_path=f"{LIBRARY}/Taken", mikan_bangumi_id=7)
    assert await refused(rig, card, official_title="Other") == (409, "identity_taken")
    assert await refused(rig, card, official_title="Taken") == (409, "folder_taken")


async def test_an_offset_that_two_cards_share_a_slot_over_is_refused(rig):
    a, b = await rig.show("Show", 1, "A", "B")
    await rig.release(a, NAME.format(ep=5), label="a5")
    await rig.tick()
    await rig.release(b, "[Other] Show - 05 [1080P]", subgroup=2, minutes=9, label="b5")
    await rig.release(b, "[Other] Show - 06 [1080P]", subgroup=2, minutes=9, label="b6")
    await rig.tick()

    assert await refused(rig, a, offset=1) == (422, "offset_shared")


async def test_an_offset_moves_only_the_edited_cards_episodes(rig):
    a, b = await rig.show("Show", 1, "A", "B")
    first = await rig.release(a, NAME.format(ep=1), label="a1")
    other = await rig.release(b, "[Other] Show - 13 [1080P]", subgroup=2, label="b13")
    await rig.tick()

    assert await refused(rig, a, offset=12) == (422, "episode_key_collision")
    assert await refused(rig, a, offset=-1) == (422, "episode_below_one")
    assert (await rig.edit(a, offset=13)).status_code == 200
    await rig.tick()

    assert rig.in_folder("Show/Season 1") == {"Show S01E14.mkv": "a1", "Show S01E13.mkv": "b13"}
    assert [(await rig.slot(t)).episode_key for t in (first, other)] == ["E14", "E13"]


async def swap_at(rig, torrent, step):
    slot = await rig.slot(torrent)
    async with rig.maker() as s:
        s.add(VersionSwap(slot_id=slot.id, to_member_id=slot.active_member_id, trigger=SwapTrigger.MANUAL_SWITCH,
                          step=step))
        await s.commit()


async def test_a_season_edit_waits_for_a_swap_that_already_touched_files(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1)
    await rig.tick()
    await swap_at(rig, ids[1], SwapStep.STAGED)

    assert await refused(rig, card, season=2) == (409, "swap_in_flight")


async def test_a_requested_swap_waits_until_the_show_is_settled(rig):
    """The switch was asked for, then the season changed before it ran."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    v2 = await rig.release(card, "[Group] Show - 01v2 [1080P]", minutes=60, label="v2")
    async with rig.maker() as s:
        await renamer.RenamerService(s, switch_rules(settings, rig.downloader)).settle_due(rig.downloader)
    [swap] = await rig.swaps()
    assert swap.step is SwapStep.REQUESTED

    answer = await rig.edit(card, season=2)
    assert answer.status_code == 200, answer.msg_en
    rig.client.slow_moves = True
    await rig.tick()
    assert [s.step for s in await rig.swaps()] == [SwapStep.REQUESTED]
    assert sorted(rig.disk().values()) == ["v1", "v2"]

    rig.client.finish_moves()
    rig.client.slow_moves = False
    await ticks(rig)
    assert [s.step for s in await rig.swaps()] == [SwapStep.DONE]
    assert rig.disk() == {"Show/Season 2/Show S02E01.mkv": "v2"}
    assert await rig.status(v1) == await rig.status(v2) == DONE


async def test_an_upgrade_leaves_the_new_release_named_and_waits_while_it_downloads_again(rig):
    """Review: a rechecked v2 at 0% still reported its full size, and v1 was
    deleted; after a swap v2 was marked a conflict."""
    [card] = await rig.show()
    await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    v2 = await rig.release(card, "[Group] Show - 01v2 [1080P]", minutes=60, label="v2")
    async with rig.maker() as s:
        await renamer.RenamerService(s, switch_rules(settings, rig.downloader)).settle_due(rig.downloader)
        [swap] = await rig.swaps()
        await VersionSwapService(s, rig.downloader, version_policy(settings.bangumi_manage)).advance_swap_step(swap.id)
    torrent = rig.client.torrents[(await rig.torrent(v2)).hash]
    torrent.progress = 0.0

    await rig.tick()
    assert [s.step for s in await rig.swaps()] == [SwapStep.STAGED]
    assert sorted(rig.disk().values()) == ["v1", "v2"]

    torrent.progress = 1.0
    await rig.tick()
    assert [s.step for s in await rig.swaps()] == [SwapStep.DONE]
    assert rig.disk() == {"Show/Season 1/Show S01E01.mkv": "v2"} and await rig.status(v2) == DONE


async def test_a_newer_release_of_a_show_with_an_offset_reads_as_the_same_episode(rig):
    """The offset was added again to the number AutoBangumi had written
    into the name, so an edited show held its own files as a disagreement."""
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    assert (await rig.edit(card, offset=12)).status_code == 200
    await rig.tick()
    v2 = await rig.release(card, "[Group] Show - 01v2 [1080P]", minutes=60, label="v2")
    await rig.tick()

    assert [(s.step, s.error_code) for s in await rig.swaps()] == [(SwapStep.DONE, None)]
    assert rig.disk() == {"Show/Season 1/Show S01E13.mkv": "v2"}
    assert (await rig.member(v1)).hold_reason is None and await rig.status(v2) == DONE


async def test_an_own_folder_lasts_until_the_next_edit_of_the_folder(rig):
    [card] = await rig.show()
    async with rig.maker() as s:
        await s.execute(update(Bangumi).values(path_override="/mine/Show"))
        await s.commit()
    torrent = await rig.release(card, NAME.format(ep=1), label="ep1")
    await rig.tick()
    assert rig.disk() == {"/mine/Show/Show S01E01.mkv": "ep1"}

    await rig.edit(card, offset=1)
    await rig.tick()
    assert rig.disk() == {"/mine/Show/Show S01E02.mkv": "ep1"}
    assert (await rig.card(card)).path_override == "/mine/Show"

    await rig.edit(card, season=2)
    await rig.tick()
    assert rig.disk() == {"Show/Season 2/Show S02E02.mkv": "ep1"}
    assert (await rig.card(card)).path_override is None and await rig.status(torrent) == DONE


async def test_a_disabled_cards_named_files_follow_the_show(rig):
    a, b = await rig.show("Show", 1, "A", "B")
    named = await rig.release(b, "[Other] Show - 02 [1080P]", subgroup=2, label="b2")
    await rig.tick()
    late = await rig.release(b, "[Other] Show - 03 [1080P]", subgroup=2, label="b3")
    async with rig.maker() as s:
        await s.execute(update(Bangumi).where(Bangumi.id == b).values(deleted=True))
        await s.commit()

    answer = await rig.edit(a, official_title="New Show")
    await rig.tick()

    assert "1 " in answer.msg_en
    assert rig.disk() == {"New Show/Season 1/New Show S01E02.mkv": "b2",
                          "Show/Season 1/[Other] Show - 03 [1080P].mkv": "b3"}
    assert (await rig.status(named), (await rig.status(late))[0]) == (DONE, "pending")


async def test_renaming_again_marks_the_card_and_keeps_when_it_was_first_there(rig):
    [card] = await rig.show()
    ids = await rig.episodes(card, 1)
    await rig.tick()
    first_there = datetime(2026, 1, 1)
    async with rig.maker() as s:
        await s.execute(update(Torrent).values(renamed_at=first_there))
        await s.commit()
    held = rig.client.torrents[(await rig.torrent(ids[1])).hash]
    rig.client.disk[f"{held.folder}/by hand.mkv"] = rig.client.disk.pop(f"{held.folder}/{held.names[0]}")
    held.names = ["by hand.mkv"]
    rig.downloader.fail_at(None)

    async with rig.maker() as s:
        answer = await bangumi_rules.retrigger_rename(s, card)

    assert (answer.status_code, rig.downloader.calls) == (200, [])
    await rig.tick()
    assert rig.in_folder("Show/Season 1") == {"Show S01E01.mkv": "ep1"}
    assert await rig.status(ids[1]) == DONE and (await rig.torrent(ids[1])).renamed_at == first_there
