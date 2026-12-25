"""A pack in the version center: one card that says which episodes it holds,
how many files PikPak gave, what plays now and whether giving it up loses an
episode."""

from __future__ import annotations

import pytest

from module.services import ledger_center
from tests.inbox_helpers import ledger_session
from tests.ledger_ops_helpers import MKV
from tests.pack_helpers import SIZES, Packs, episode_file


@pytest.fixture
async def ow(tmp_path):
    async with ledger_session(tmp_path / "packs.db") as session:
        yield Packs(session)


async def _overview(ow, **kwargs):
    found = await ledger_center.overview(ow.session, inbox_path=None, **kwargs)
    await ow.session.commit()
    return found


async def _attention(ow):
    found = await ledger_center.attention(ow.session)
    await ow.session.commit()
    return found


async def test_one_hash_named_file_of_four_is_one_incomplete_pack_card(ow):
    await ow.old_season()
    torrent = await ow.pack()
    await ow.partial(torrent)

    pack = await ow.the_pack()
    assert (pack.status, pack.received, pack.promised) == ("incomplete", 1, 4)
    assert [(e.number, e.received, e.guessed) for e in pack.episodes] == [
        (1, False, False), (2, False, False), (3, True, True), (4, False, False)]
    assert [(e.current["name"], e.current["from_pack"]) for e in pack.episodes] == [(None, False)] * 4
    assert [(f.path, f.size) for f in pack.inbox] == [(torrent.hash, SIZES[3])]
    attention = await _attention(ow)
    assert attention["attempts"] == [] and attention["count"] == 1
    overview = await _overview(ow, waiting_only=True)
    assert overview["collections"] == [] and overview["waiting_count"] == 0


async def test_named_files_of_which_only_some_arrived_are_a_pack_card_too(ow):
    await ow.old_season()
    torrent = await ow.pack()
    await ow.partial(torrent, {episode_file(2): (SIZES[2], MKV)}, root_name=torrent.name)

    pack = await ow.the_pack()
    assert (pack.status, pack.received) == ("incomplete", 1)
    assert [(e.received, e.guessed) for e in pack.episodes] == [(n == 2, False) for n in (1, 2, 3, 4)]


async def test_a_complete_pack_is_one_card_and_its_waiting_releases_leave_the_episode_list(ow):
    await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)

    pack = await ow.the_pack()
    assert pack.status == "waiting"
    assert [e.state for e in pack.episodes] == ["waiting"] * 4
    assert [e.bind["name"] for e in pack.episodes] == [f"Show S01E0{n}.mkv" for n in (1, 2, 3, 4)]
    assert [e.pack["codec"] for e in pack.episodes] == ["HEVC 10-bit"] * 4
    overview = await _overview(ow)
    (show,) = overview["shows"]
    assert overview["waiting_count"] == 1
    assert all(m["in_pack"] for e in show["episodes"] for m in e["awaiting"])
    assert not any(e["has_new_version"] for e in show["episodes"])
    attention = await _attention(ow)
    assert attention["legacy_bindings"] == [] and attention["count"] == 0


async def test_a_pack_that_fills_missing_episodes_says_which_it_filled(ow):
    await ow.old_season((1, 2))
    torrent = await ow.pack()
    await ow.full(torrent)

    pack = await ow.the_pack()
    assert [(e.number, e.state) for e in pack.episodes] == [
        (1, "waiting"), (2, "waiting"), (3, "official"), (4, "official")]
    assert [e.current["from_pack"] for e in pack.episodes] == [False, False, True, True]


async def test_a_single_file_torrent_is_no_pack(ow):
    await ow.old_season()
    torrent = await ow.torrent("[A] Show - 05 [1080P].mkv", length=SIZES[1])
    await ow.complete(torrent, {"[A] Show - 05 [1080P].mkv": (SIZES[1], MKV)})

    assert await ow.packs() == []
