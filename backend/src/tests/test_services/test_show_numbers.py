"""Which episode a release is, once the owner edits the show (qBittorrent).

An offset counts the regular episodes of a season, so a special keeps its
number. A library an older program numbered otherwise stays as it is until the
owner edits the show, and that edit puts it right without losing a file, a pin
or an episode."""

import asyncio

import pytest
from sqlalchemy import select, update

from module.domain.episode_versions import EpisodeKey, HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapTrigger,
)
from module.domain.models.series import Series
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.scheduler.jobs import rename
from module.services import bangumi_rules, version_center
from tests.show_rig import NAME

DONE = ("done", None, None)
SPECIAL = "[Group] Show - SP{ep:02d} [1080P]"


async def ticks(rig, count=3):
    for _ in range(count):
        await rig.tick()


async def pin(rig, torrent: int) -> None:
    slot, member = await rig.slot(torrent), await rig.member(torrent)
    async with rig.maker() as s:
        assert await EpisodeVersionRepository(s).set_pinned(slot.id, member.id, slot.version)
        await s.commit()


async def held(rig) -> list[HoldReason]:
    async with rig.maker() as s:
        return [m.hold_reason for m in (await s.execute(select(SlotMember))).scalars() if m.hold_reason is not None]


# An offset and the specials


async def test_an_offset_edit_never_takes_the_pinned_version_of_a_special(rig):
    """The names were shifted and the episode slots were not, so the repost
    took the name of a slot without the pin and the pinned file was deleted."""
    [card] = await rig.show()
    first = await rig.release(card, SPECIAL.format(ep=1), label="first")
    await rig.tick()
    await pin(rig, first)
    await rig.release(card, SPECIAL.format(ep=1), minutes=60, label="repost")
    await ticks(rig)
    before = rig.disk()
    assert before["Show/Season 1/Show SP 01.mkv"] == "first" and sorted(before.values()) == ["first", "repost"]

    assert (await rig.edit(card, offset=1)).status_code == 200
    await ticks(rig)

    assert rig.disk() == before and await rig.swaps() == []
    slot = await rig.slot(first)
    assert (slot.episode_key, slot.pinned_member_id) == ("SP01", (await rig.member(first)).id)
    assert await rig.status(first) == DONE


async def test_an_offset_moves_the_regular_episodes_and_leaves_the_specials(rig):
    [card] = await rig.show()
    regular = await rig.release(card, NAME.format(ep=13), label="ep13")
    special = await rig.release(card, SPECIAL.format(ep=1), [f"{SPECIAL.format(ep=1)}.{end}" for end in ("mkv", "sc.ass")],
                                root="SP", label="sp1")
    await rig.tick()

    assert (await rig.edit(card, offset=-12)).status_code == 200
    await rig.tick()

    assert rig.in_folder("Show/Season 1") == {
        "Show S01E01.mkv": "ep13", "Show SP 01.mkv": "sp1", "Show SP 01.zh.ass": "sp1"}
    assert [(await rig.slot(t)).episode_key for t in (regular, special)] == ["E01", "SP01"]
    assert [await rig.status(t) for t in (regular, special)] == [DONE, DONE]


async def test_two_cards_that_share_only_a_special_may_change_their_offset(rig):
    """No file of the special is touched, so nothing of the other card is."""
    a, b = await rig.show("Show", 1, "A", "B")
    await rig.release(a, SPECIAL.format(ep=1), label="a-sp")
    regular = await rig.release(a, NAME.format(ep=1), label="a1")
    await rig.tick()
    await rig.release(b, "[Other] Show - SP01 [1080P]", subgroup=2, minutes=9, label="b-sp")
    await rig.tick()

    assert (await rig.edit(a, offset=12)).status_code == 200
    await rig.tick()

    assert (await rig.slot(regular)).episode_key == "E13"
    assert rig.in_folder("Show/Season 1")["Show SP 01.mkv"] == "a-sp"


async def named_by_an_older_program(rig) -> tuple[int, int, int]:
    """A special an older program named one further, by the card's offset 1,
    pinned, with a repost standing by."""
    [card] = await rig.show()
    first = await rig.release(card, SPECIAL.format(ep=1), label="first")
    await rig.tick()
    await pin(rig, first)
    repost = await rig.release(card, SPECIAL.format(ep=1), minutes=60, label="repost")
    await ticks(rig)
    torrent = rig.client.torrents[(await rig.torrent(first)).hash]
    rig.client.disk[f"{torrent.folder}/Show SP 02.mkv"] = rig.client.disk.pop(f"{torrent.folder}/{torrent.names[0]}")
    torrent.names = ["Show SP 02.mkv"]
    async with rig.maker() as s:
        await s.execute(update(EpisodeSlot).values(episode_key="SP02", official_name="Show SP 02"))
        await s.execute(update(Bangumi).values(offset=1))
        await s.commit()
    return card, first, repost


async def test_an_upgrade_renames_nothing_an_older_program_named(rig):
    _, first, _ = await named_by_an_older_program(rig)
    before = rig.disk()
    rig.client.calls.clear()

    await ticks(rig)

    assert (rig.disk(), rig.client.calls) == (before, [])
    assert (await rig.slot(first)).episode_key == "SP02" and await rig.swaps() == []


@pytest.mark.parametrize("change", [{"official_title": "New Show"}, {"offset": 0}, {"offset": 3}, {"season": 2}])
async def test_the_next_edit_puts_a_special_an_older_program_named_right(rig, change):
    card, first, repost = await named_by_an_older_program(rig)

    assert (await rig.edit(card, **change)).status_code == 200
    await ticks(rig)

    title = change.get("official_title", "Show")
    folder = f"{title}/Season {change.get('season', 1)}"
    assert rig.in_folder(folder) == {f"{title} SP 01.mkv": "first", f"{SPECIAL.format(ep=1)}.mkv": "repost"}
    slot = await rig.slot(first)
    assert (slot.episode_key, slot.pinned_member_id) == ("SP01", (await rig.member(first)).id)
    assert (await rig.slot(repost)).id == slot.id and await rig.swaps() == []


async def test_two_files_of_one_special_meet_in_one_episode_and_both_stay(rig):
    """After the upgrade a new version of the special came: it was named
    right beside the one an older program had named one further."""
    card, first, _ = await named_by_an_older_program(rig)
    newer = await rig.release(card, "[Group] Show - SP01 V2 [1080P]", minutes=90, label="newer")
    await rig.tick()
    assert rig.in_folder("Show/Season 1")["Show SP 01.mkv"] == "newer"

    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)

    assert sorted(rig.disk().values()) == ["first", "newer", "repost"] and await rig.swaps() == []
    assert (await rig.slot(first)).id == (await rig.slot(newer)).id
    assert rig.in_folder("New Show/Season 1")["New Show SP 01.mkv"] == "newer"


async def two_files_of_one_special(rig) -> tuple[int, int, int]:
    """The card, the special the owner pinned in what an older program called
    SP02, and the newer version of it named SP01 beside it; then an edit."""
    card, first, _ = await named_by_an_older_program(rig)
    newer = await rig.release(card, "[Group] Show - SP01 V2 [1080P]", minutes=90, label="newer")
    await rig.tick()
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)
    return card, first, newer


async def test_the_owner_is_asked_which_file_of_the_special_to_use(rig):
    """The pin went without a word, and the next version replaced files the
    owner had chosen between."""
    card, first, newer = await two_files_of_one_special(rig)

    async with rig.maker() as s:
        [conflict] = (await version_center.list_conflicts(s, card)).data["conflicts"]
    assert (conflict["reason"], conflict["episode_key"]) == ("pinned_before", "SP01")
    assert {"keep_current", "use_this", "keep_both"} == set(conflict["actions"])
    assert [m["torrent_id"] for m in conflict["held"]] == [first] and conflict["active"]["torrent_id"] == newer

    # Nothing replaces either file meanwhile, and the other episodes go on.
    await rig.release(card, "[Group] Show - SP01 V3 [1080P]", minutes=120, label="third")
    await rig.release(card, NAME.format(ep=1), label="ep1")
    await rig.tick()
    await rig.release(card, NAME.format(ep=1).replace(" [1080P]", " V2 [1080P]"), minutes=120, label="ep1-v2")
    await ticks(rig, 6)
    assert sorted(rig.disk().values()) == ["ep1-v2", "first", "newer", "repost", "third"]

    # A second edit leaves the question as it is.
    assert (await rig.edit(card, official_title="Newer Show")).status_code == 200
    await ticks(rig)
    assert await held(rig) == [HoldReason.PINNED_BEFORE]
    assert "first" in rig.disk().values() and rig.in_folder("Newer Show/Season 1")["Newer Show SP 01.mkv"] == "newer"


@pytest.mark.parametrize("answer, stay", [("use_this", ["first", "repost"]), ("keep_current", ["newer", "repost"]),
                                          ("keep_both", ["first", "newer", "repost"])])
async def test_the_owner_says_which_file_of_the_special_to_use(rig, answer, stay):
    card, first, newer = await two_files_of_one_special(rig)
    slot, member = await rig.slot(first), await rig.member(first)

    async with rig.maker() as s:
        said = await version_center.resolve_conflict(s, slot.id, answer, member.id)
    assert said.status_code < 300, said.msg_en
    await asyncio.gather(*rename._wake_tasks)
    await ticks(rig, 6)

    used = first if answer == "use_this" else newer
    assert sorted(rig.disk().values()) == stay and await held(rig) == []
    assert rig.in_folder("New Show/Season 1")["New Show SP 01.mkv"] == ("first" if answer == "use_this" else "newer")
    slot, member = await rig.slot(used), await rig.member(used)
    assert (slot.active_member_id, slot.pinned_member_id) == (member.id, member.id)


async def test_a_pinned_file_that_is_gone_asks_nothing(rig):
    card, first, _ = await named_by_an_older_program(rig)
    await rig.release(card, "[Group] Show - SP01 V2 [1080P]", minutes=90, label="newer")
    await rig.tick()
    async with rig.maker() as s:
        await EpisodeVersionRepository(s).set_file_state((await rig.member(first)).id, MemberFileState.MISSING)
        await s.commit()

    assert (await rig.edit(card, official_title="New Show")).status_code == 200

    assert await held(rig) == []


async def test_the_episode_the_owner_said_a_special_is_stays(rig):
    [card] = await rig.show()
    special = await rig.release(card, SPECIAL.format(ep=1), label="sp1")
    await rig.tick()
    async with rig.maker() as s:
        await s.execute(update(EpisodeSlot).values(episode_key="SP05", official_name="Show SP 05"))
        repo = EpisodeVersionRepository(s)
        [member] = await repo.members_of_torrent(special)
        await repo.create_swap(member.slot_id, member.id, SwapTrigger.MANUAL_ASSIGN)
        await s.commit()

    await rig.edit(card, offset=1)
    await ticks(rig)

    assert (await rig.slot(special)).episode_key == "SP05"
    assert rig.in_folder("Show/Season 1") == {"Show SP 05.mkv": "sp1"}


# What the edits of older programs left in the slots


async def beside(rig, torrent: int, key: str, *, hold=None, active=False) -> None:
    """The release has a member in the slot ``key`` too, as an offset edit of
    an older program left it."""
    async with rig.maker() as s:
        repo = EpisodeVersionRepository(s)
        [own] = await repo.members_of_torrent(torrent)
        of = await s.get(EpisodeSlot, own.slot_id)
        slot, _ = await repo.get_or_create_slot(EpisodeKey(of.series_id, of.season, key), f"Show S01{key}")
        member, _ = await repo.add_member(slot.id, torrent, "", release_facts(own), MemberFileState.READY)
        if hold is not None:
            await repo.hold_member(member.id, hold, "other token", member.version)
        if active:
            await repo.set_active(slot.id, member.id)
        await s.commit()


async def after_an_old_offset_edit(rig) -> tuple[int, dict[int, int]]:
    """P9: offset +1 over episodes 2 to 5. Only episode 5 got its new name;
    each other one is active in its old slot and held in the next."""
    [card] = await rig.show()
    ids = await rig.episodes(card, 2, 3, 4, 5)
    await rig.tick()
    await pin(rig, ids[2])
    await pin(rig, ids[5])
    for ep, torrent in ids.items():
        last = ep == 5
        await beside(rig, torrent, f"E{ep + 1:02d}", hold=None if last else HoldReason.TOKEN_MISMATCH, active=last)
    async with rig.maker() as s:
        await s.execute(update(Bangumi).values(offset=1))
        await s.commit()
    return card, ids


@pytest.mark.parametrize("change, shift", [({"official_title": "New Show"}, 1), ({"offset": 0}, 0), ({"offset": 3}, 3)])
async def test_an_edit_frees_the_episodes_an_old_offset_edit_left_held(rig, change, shift):
    """The newest membership won: the false hold in the next episode, while
    the slot with the file in use and its pin was deleted."""
    card, ids = await after_an_old_offset_edit(rig)

    answer = await rig.edit(card, **change)
    assert answer.status_code == 200, answer.msg_en
    await ticks(rig)

    title = change.get("official_title", "Show")
    assert rig.in_folder(f"{title}/Season 1") == {f"{title} S01E{ep + shift:02d}.mkv": f"ep{ep}" for ep in ids}
    assert await held(rig) == [] and await rig.swaps() == []
    for ep, torrent in ids.items():
        slot, member = await rig.slot(torrent), await rig.member(torrent)
        assert (slot.episode_key, slot.active_member_id) == (f"E{ep + shift:02d}", member.id)
        assert slot.pinned_member_id == (member.id if ep in (2, 5) else None)
        assert await rig.status(torrent) == DONE


async def gone_in_one(rig, torrent: int, other: str, state: MemberFileState) -> None:
    """The release is in the slot ``other`` too, where its file is gone."""
    await beside(rig, torrent, other)
    async with rig.maker() as s:
        repo = EpisodeVersionRepository(s)
        _, second = await repo.members_of_torrent(torrent)
        await repo.set_file_state(second.id, state)
        await s.commit()


@pytest.mark.parametrize("other", ["E01", "E03"])
@pytest.mark.parametrize("state", [MemberFileState.TRASHED, MemberFileState.MISSING])
async def test_a_release_an_older_program_saw_gone_in_one_of_two_episodes(rig, other, state):
    """The episode in use was emptied for a moment, went for that, and the
    release had nowhere to go: the edit answered 500, every time. The file was
    downloaded again since, which only the other episode says."""
    [card] = await rig.show()
    torrent = await rig.release(card, NAME.format(ep=2), label="ep2")
    await rig.tick()
    await gone_in_one(rig, torrent, other, state)

    answer = await rig.edit(card, official_title="New Show")

    assert answer.status_code == 200, answer.msg_en
    await ticks(rig)
    assert rig.disk() == {"New Show/Season 1/New Show S01E02.mkv": "ep2"}
    [(_, _, key, name)] = await rig.slots()
    slot, member = await rig.slot(torrent), await rig.member(torrent)
    assert (key, name, slot.active_member_id) == ("E02", "New Show S01E02", member.id)
    assert member.file_state is MemberFileState.READY and await rig.status(torrent) == DONE


async def test_a_release_that_is_gone_after_all_never_passes_for_the_one_in_use(rig):
    """Its file went when a newer version replaced it; the other episode an
    older program left it in still has it in use."""
    [card] = await rig.show()
    old = await rig.release(card, NAME.format(ep=2), label="old")
    await rig.tick()
    await beside(rig, old, "E01", active=True)
    info_hash = (await rig.torrent(old)).hash
    new = await rig.release(card, NAME.format(ep=2).replace(" [1080P]", " V2 [1080P]"), minutes=60, label="new")
    async with rig.maker() as s:
        repo = EpisodeVersionRepository(s)
        first, _ = await repo.members_of_torrent(old)
        placed, _ = await repo.add_member(first.slot_id, new, "", release_facts(first), MemberFileState.READY)
        await repo.set_active(first.slot_id, placed.id)
        await repo.set_file_state(first.id, MemberFileState.TRASHED)
        await s.commit()
    torrent = rig.client.torrents.pop(info_hash)
    rig.client.disk.pop(f"{torrent.folder}/{torrent.names[0]}")

    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)

    assert rig.disk() == {"New Show/Season 1/New Show S01E02.mkv": "new"} and len(await rig.slots()) == 1
    assert (await rig.slot(new)).active_member_id == (await rig.member(new)).id
    assert await rig.status(old) == ("conflict", None, "not_held")


async def test_a_release_whose_name_says_no_episode_keeps_the_one_in_use(rig):
    [card] = await rig.show()
    torrent = await rig.release(card, "[Group] Show Finale [1080P]", [f"{NAME.format(ep=5)}.mkv"], label="ep5")
    await rig.tick()
    await pin(rig, torrent)
    await beside(rig, torrent, "E06", hold=HoldReason.TOKEN_MISMATCH)

    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)

    slot, member = await rig.slot(torrent), await rig.member(torrent)
    assert (slot.episode_key, slot.active_member_id, slot.pinned_member_id) == ("E05", member.id, member.id)
    assert rig.disk() == {"New Show/Season 1/New Show S01E05.mkv": "ep5"} and await held(rig) == []


async def test_a_false_hold_that_is_all_a_release_has_left_is_lifted(rig):
    """What the last program made of it: the slot in use went, the hold stayed."""
    card, ids = await after_an_old_offset_edit(rig)
    async with rig.maker() as s:
        repo = EpisodeVersionRepository(s)
        for torrent in ids.values():
            first, *_ = await repo.members_of_torrent(torrent)
            await repo._take_out([first.id])
        await s.commit()
    assert len(await held(rig)) == 3

    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    await ticks(rig)

    assert rig.in_folder("New Show/Season 1") == {f"New Show S01E{ep + 1:02d}.mkv": f"ep{ep}" for ep in ids}
    assert await held(rig) == []


async def test_renaming_the_files_again_frees_the_held_episodes_too(rig):
    card, ids = await after_an_old_offset_edit(rig)

    async with rig.maker() as s:
        assert (await bangumi_rules.retrigger_rename(s, card)).status_code == 200
    await ticks(rig)

    assert rig.in_folder("Show/Season 1") == {f"Show S01E{ep + 1:02d}.mkv": f"ep{ep}" for ep in ids}
    assert await held(rig) == [] and await rig.swaps() == []


@pytest.mark.parametrize("nth", range(1, 12))
@pytest.mark.parametrize("lost", [False, True])
async def test_the_repair_of_an_old_edit_goes_on_whatever_call_was_lost(rig, nth, lost):
    card, ids = await after_an_old_offset_edit(rig)
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    rig.downloader.fail_at(nth, TimeoutError(), lost=lost)

    await ticks(rig, 4)

    assert rig.in_folder("New Show/Season 1") == {f"New Show S01E{ep + 1:02d}.mkv": f"ep{ep}" for ep in ids}
    assert await held(rig) == []
    assert [(await rig.slot(ids[ep])).pinned_member_id for ep in (2, 5)] == [
        (await rig.member(ids[ep])).id for ep in (2, 5)]


# An edit answers what the page showed


async def test_an_offset_from_a_page_of_the_season_before_is_refused(rig):
    a, b = await rig.show("Show", 1, "A", "B")
    first = await rig.release(a, NAME.format(ep=1), label="a1")
    await rig.tick()
    page = await rig.seen(a, offset=12)
    assert (await rig.edit(b, season=2)).status_code == 200
    await rig.tick()
    before = rig.disk()

    answer = await rig.send(a, page.model_copy(update={"season": 2}))

    assert (answer.status_code, answer.error_type) == (409, "version_conflict")
    await rig.tick()
    assert rig.disk() == before == {"Show/Season 2/Show S02E01.mkv": "a1"}
    assert (await rig.card(a)).offset == 0 and (await rig.slot(first)).episode_key == "E01"


async def test_a_title_from_a_page_that_showed_another_offset_is_refused(rig):
    [card] = await rig.show()
    await rig.episodes(card, 1)
    await rig.tick()
    page = await rig.seen(card, official_title="New Show")
    assert (await rig.edit(card, offset=12)).status_code == 200

    # The form of a client that sends only what it changes.
    answer = await rig.send(card, type(page)(
        **page.model_dump(include={"official_title", "version", "series_version"})))

    assert (answer.status_code, answer.error_type) == (409, "version_conflict")
    async with rig.maker() as s:
        assert (await s.execute(select(Series.canonical_title))).scalar_one() == "Show"
