"""A decision about an episode holds until it is carried out (qBittorrent).

An automatic switch that did not begin is only a plan: a question to the owner,
or a setting, ends it. One the owner asked for goes on. And a switch is over
once its video is in use; the other files of the release are then settled like
those of any other."""

import logging

import pytest
from sqlalchemy import select, update

from module.conf import settings
from module.domain.episode_versions import HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    WITHDRAWN,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
)
from module.domain.models.torrent import RenameStatus, Torrent
from module.repositories.episode_version import EpisodeVersionRepository
from module.services import bangumi_rules, version_center
from module.services.downloader.interface import RenameOutcome
from module.services.renamer import RenamerService
from module.services.show_edit import unpin_shows
from module.services.version_swap import VersionSwapService, switch_rules
from tests.show_rig import FOREIGN, LIBRARY, NAME, Died
from tests.test_services.test_show_numbers import (
    held,
    named_by_an_older_program,
    pin,
    ticks,
)

V1, V2, V3 = "[Group] Show - 06 [1080P]", "[Group] Show - 06v2 [1080P]", "[Group] Show - 06v3 [1080P]"
SEASON = "Show/Season 1"
CUTS = ["killed", "timed out", "timed out before"]


@pytest.fixture(autouse=True)
def _only_the_ticks_run(monkeypatch):
    monkeypatch.setattr(version_center, "_wake", lambda: None)


async def planned(rig) -> None:
    """The settle's half of a tick: a switch is asked for and does not begin."""
    async with rig.maker() as s:
        await RenamerService(s, switch_rules(settings, rig.downloader)).settle_due(rig.downloader)


async def switch_to(rig, torrent: int) -> None:
    async with rig.maker() as s:
        slot, member = await rig.slot(torrent), await rig.member(torrent)
        answer = await version_center.switch(s, slot.id, member.id, slot.version)
    assert answer.status_code == 202, answer.msg_en


async def ask_about(rig, torrent: int, reason=HoldReason.MULTI_CANDIDATES) -> None:
    async with rig.maker() as s:
        member = await rig.member(torrent)
        assert await EpisodeVersionRepository(s).hold_member(member.id, reason, "?", member.version)
        await s.commit()


async def answered(rig, torrent: int) -> None:
    async with rig.maker() as s:
        member = await rig.member(torrent)
        assert await EpisodeVersionRepository(s).clear_hold(member.id, member.version)
        await s.commit()


async def all_members(s) -> list[SlotMember]:
    return list((await s.execute(select(SlotMember))).scalars())


async def steps(rig) -> list[tuple[SwapStep, str | None]]:
    return [(swap.step, swap.error_code) for swap in await rig.swaps()]


async def cut_off(rig, cut: str, nth: int) -> None:
    """A tick whose ``nth`` call is cut off."""
    rig.downloader.fail_at(nth, Died() if cut == "killed" else TimeoutError(), lost=cut == "timed out before")
    try:
        await rig.tick()
    except Died:
        pass
    assert len(rig.downloader.calls) >= nth, "the tick makes fewer calls"
    rig.downloader.fail_at(None)


# An automatic switch that did not begin


async def waiting_when_the_question_opens(rig) -> int:
    """V3 of the special was to replace V2; then an edit found that V2 and the
    file the owner had pinned are of one episode, and asked."""
    card, _, _ = await named_by_an_older_program(rig)
    await rig.release(card, "[Group] Show - SP01 V2 [1080P]", minutes=90, label="newer")
    await rig.tick()
    await rig.release(card, "[Group] Show - SP01 V3 [1080P]", minutes=120, label="third")
    await planned(rig)
    assert await steps(rig) == [(SwapStep.REQUESTED, None)]
    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    return card


async def test_a_question_ends_the_automatic_switch_in_the_turn_it_opens(rig):
    """The page said that neither file is replaced; five ticks later V2 was deleted."""
    await waiting_when_the_question_opens(rig)
    assert await steps(rig) == [(SwapStep.CANCELLED, WITHDRAWN)] and await held(rig) == [HoldReason.PINNED_BEFORE]

    await ticks(rig, 5)

    assert sorted(rig.disk().values()) == ["first", "newer", "repost", "third"]
    assert rig.in_folder("New Show/Season 1")["New Show SP 01.mkv"] == "newer"
    assert await held(rig) == [HoldReason.PINNED_BEFORE] and len(await rig.swaps()) == 1


@pytest.mark.parametrize("nth", range(1, 9))
@pytest.mark.parametrize("cut", CUTS)
async def test_neither_file_goes_whatever_call_was_cut_off(rig, cut, nth):
    await waiting_when_the_question_opens(rig)

    await cut_off(rig, cut, nth)
    await ticks(rig, 4)

    assert sorted(rig.disk().values()) == ["first", "newer", "repost", "third"]
    assert rig.in_folder("New Show/Season 1")["New Show SP 01.mkv"] == "newer"


@pytest.mark.parametrize("answer, stay", [("keep_current", ["newer", "repost", "third"]),
                                          ("keep_both", ["first", "newer", "repost", "third"])])
async def test_the_owners_answer_is_carried_out_after_it(rig, answer, stay):
    await waiting_when_the_question_opens(rig)
    await ticks(rig)
    async with rig.maker() as s:
        [member] = [m for m in await all_members(s) if m.hold_reason == HoldReason.PINNED_BEFORE]
        said = await version_center.resolve_conflict(s, member.slot_id, answer, member.id)
    assert said.status_code < 300, said.msg_en
    await ticks(rig, 5)
    assert sorted(rig.disk().values()) == stay and await held(rig) == []


async def two_versions(rig) -> tuple[int, int, int]:
    """V2 of episode 6 is to replace V1; episode 1 is in place beside it."""
    [card] = await rig.show()
    other = await rig.release(card, NAME.format(ep=1), label="ep1")
    await rig.release(card, V1, label="v1")
    await rig.tick()
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    return card, other, v2


async def test_a_question_about_one_episode_stops_the_plans_for_the_show_until_it_is_answered(rig):
    _, other, _ = await two_versions(rig)
    await planned(rig)
    await ask_about(rig, other)
    assert await steps(rig) == [(SwapStep.CANCELLED, WITHDRAWN)]
    await ticks(rig)
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v1"

    await answered(rig, other)
    await ticks(rig)

    assert (await steps(rig))[-1] == (SwapStep.DONE, None)
    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "ep1", "Show S01E06.mkv": "v2"}


async def test_a_plan_the_settings_no_longer_ask_for_is_not_carried_out(rig, monkeypatch):
    await two_versions(rig)
    await planned(rig)
    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", False)
    await ticks(rig)
    assert await steps(rig) == [(SwapStep.CANCELLED, WITHDRAWN)]
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v1"

    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", True)
    await ticks(rig)
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v2"


@pytest.mark.parametrize("nth", range(1, 7))
async def test_a_setting_turned_off_while_the_switch_runs_keeps_the_file(rig, monkeypatch, nth):
    """The settings page said "saved"; the switch under way went by the
    settings it had begun with and deleted V1."""
    await two_versions(rig)
    await planned(rig)

    async def turned_off() -> None:
        monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", False)

    rig.downloader.fail_at(None)
    rig.downloader.after[nth] = turned_off
    await rig.tick()
    assert not rig.downloader.after, "the tick makes fewer calls"
    assert "retire_file" not in rig.downloader.calls[:nth], "the file went before the setting was turned off"
    await ticks(rig)

    assert await steps(rig) == [(SwapStep.CANCELLED, WITHDRAWN)]
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v1"


async def test_a_version_that_comes_meanwhile_does_not_stop_the_plan(rig):
    card, _, _ = await two_versions(rig)
    await planned(rig)
    await rig.release(card, V3, minutes=90, label="v3")
    await ticks(rig, 4)
    assert rig.in_folder(SEASON) == {"Show S01E01.mkv": "ep1", "Show S01E06.mkv": "v3"}
    assert {step for step, _ in await steps(rig)} == {SwapStep.DONE}


async def test_a_plan_the_owner_cancelled_is_not_made_again(rig):
    await two_versions(rig)
    await planned(rig)
    async with rig.maker() as s:
        assert (await version_center.cancel_swap(s, (await rig.swaps())[0].id)).status_code == 200
    await ticks(rig)
    assert await steps(rig) == [(SwapStep.CANCELLED, None)]
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v1"


async def test_a_switch_the_owner_asked_for_goes_on_beside_a_question(rig, monkeypatch):
    _, other, v2 = await two_versions(rig)
    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", False)
    await rig.tick()
    await switch_to(rig, v2)
    await ask_about(rig, other)
    assert await steps(rig) == [(SwapStep.REQUESTED, None)]
    await ticks(rig)
    assert await steps(rig) == [(SwapStep.DONE, None)]
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v2"


async def test_nor_does_an_edit_that_makes_two_episodes_one_end_it(rig):
    """The owner chose the repost over the first file. The other slot of that
    special has no file any more, so there is nothing to ask about."""
    card, first, repost = await named_by_an_older_program(rig)
    newer = await rig.release(card, "[Group] Show - SP01 V2 [1080P]", minutes=90, label="newer")
    await rig.tick()
    await rig.lose(newer)
    async with rig.maker() as s:
        await EpisodeVersionRepository(s).lose_file((await rig.member(newer)).id)
        await s.commit()
    await switch_to(rig, repost)

    assert (await rig.edit(card, official_title="New Show")).status_code == 200
    assert await held(rig) == []
    await ticks(rig)

    assert [(s.trigger, s.step) for s in await rig.swaps()] == [(SwapTrigger.MANUAL_SWITCH, SwapStep.DONE)]
    assert rig.disk() == {"New Show/Season 1/New Show SP 01.mkv": "repost"}
    assert (await rig.member(first)).file_state is MemberFileState.TRASHED


# A show whose numbers its rows cannot settle


async def pinned_with(rig, offset: int) -> tuple[int, int]:
    """An older program pinned the folder and wrote ``offset``; episode 6 is
    in the slot E06."""
    [card] = await rig.show()
    v1 = await rig.release(card, V1, label="v1")
    await rig.tick()
    await pin(rig, v1)
    async with rig.maker() as s:
        await s.execute(update(Bangumi).values(path_override=f"{LIBRARY}/{SEASON}", offset=offset))
        await s.commit()
    return card, v1


async def test_the_next_version_never_opens_a_second_slot_of_a_wrongly_numbered_episode(rig, caplog):
    """The start freed the show, V1 stayed in E06, and V2 took E07 beside it."""
    card, v1 = await pinned_with(rig, 1)

    with caplog.at_level(logging.INFO):
        async with rig.maker() as s:
            await unpin_shows(s, "advance")

    assert "keeps the folder it is pinned to" in caplog.text and "reads as E07 with the offset 1" in caplog.text
    assert (await rig.card(card)).path_override
    await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)
    assert [key for _, _, key, _ in await rig.slots()] == ["E06"]
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v1"
    assert (await rig.slot(v1)).pinned_member_id == (await rig.member(v1)).id


@pytest.mark.parametrize("change, episode", [
    ({"offset": 0}, "New Show S01E06"), ({}, "New Show S01E07"), ({"offset": 3}, "New Show S01E09")])
async def test_an_edit_puts_such_an_episode_where_its_offset_says(rig, change, episode):
    """The edit moved the wrong slot by the difference: back to offset 0,
    episode 6 became episode 5."""
    card, v1 = await pinned_with(rig, 1)
    async with rig.maker() as s:
        await unpin_shows(s, "advance")

    assert (await rig.edit(card, official_title="New Show", **change)).status_code == 200
    await ticks(rig)
    v2 = await rig.release(card, V2, minutes=60, label="v2")
    await ticks(rig)

    assert (await rig.card(card)).path_override is None
    assert [name for *_, name in await rig.slots()] == [episode]
    assert rig.in_folder("New Show/Season 1") == {f"{episode}.mkv": "v1", f"{V2}.mkv": "v2"}
    assert (await rig.slot(v2)).pinned_member_id == (await rig.member(v1)).id


async def test_a_release_whose_number_is_asked_about_does_not_keep_the_show_pinned(rig):
    """The page asks that already, and the answer settles it."""
    card, v1 = await pinned_with(rig, 1)
    await ask_about(rig, v1, HoldReason.PARSE_DISAGREE)
    async with rig.maker() as s:
        await unpin_shows(s, "advance")
    assert (await rig.card(card)).path_override is None


async def test_the_episode_the_owner_assigned_does_not_keep_the_show_pinned(rig):
    card, v1 = await pinned_with(rig, 1)
    async with rig.maker() as s:
        member = await rig.member(v1)
        repo = EpisodeVersionRepository(s)
        swap = await repo.create_swap(member.slot_id, member.id, SwapTrigger.MANUAL_ASSIGN)
        await s.flush()
        await repo.advance_swap(swap.id, SwapStep.REQUESTED, SwapStep.DONE)
        await s.commit()
        await unpin_shows(s, "advance")
    await ticks(rig)

    assert (await rig.card(card)).path_override is None
    assert [key for _, _, key, _ in await rig.slots()] == ["E06"]
    assert rig.disk() == {f"{SEASON}/Show S01E06.mkv": "v1"}


# The other files of the release switched to


async def with_subtitles(rig, *ends: str) -> int:
    [card] = await rig.show()
    await rig.release(card, V1, label="v1")
    await rig.tick()
    return await rig.release(card, V2, [f"{V2}.mkv", *(f"{V2}.{end}" for end in ends)], root="v2",
                             minutes=60, label="v2")


async def is_in_use(rig, torrent: int) -> None:
    assert (await rig.slot(torrent)).active_member_id == (await rig.member(torrent)).id
    assert rig.in_folder(SEASON)["Show S01E06.mkv"] == "v2"
    assert await steps(rig) == [(SwapStep.DONE, None)]


async def test_a_switch_says_which_subtitle_could_not_have_its_name(rig):
    """It was written to the log only, and the page said that all is done."""
    v2 = await with_subtitles(rig, "sc.ass")
    rig.put(f"{LIBRARY}/{SEASON}", "Show S01E06.zh.ass")

    await rig.tick()

    await is_in_use(rig, v2)
    assert rig.in_folder(SEASON) == {"Show S01E06.mkv": "v2", "Show S01E06.zh.ass": FOREIGN, f"{V2}.sc.ass": "v2"}
    assert await rig.status(v2) == ("conflict", "Show S01E06.zh.ass", "subtitle")
    assert (await rig.torrent(v2)).renamed_at is not None


async def test_subtitles_get_the_names_they_get_without_a_switch(rig):
    v2 = await with_subtitles(rig, "sc.ass", "tc.ass")
    await rig.tick()
    await is_in_use(rig, v2)
    assert set(rig.in_folder(SEASON)) == {"Show S01E06.mkv", "Show S01E06.zh.ass", "Show S01E06.zh-tw.ass"}
    assert await rig.status(v2) == ("done", None, None)


async def test_a_release_switched_to_takes_over_the_name_of_the_episode(rig, monkeypatch):
    """With ``pn`` the title is the release group's. The page said that the
    file gets the name of the episode; the settle then gave it its own."""
    monkeypatch.setattr(settings.bangumi_manage, "rename_method", "pn")
    monkeypatch.setattr(settings.bangumi_manage, "auto_upgrade_release", False)
    [card] = await rig.show()
    await rig.release(card, "[Group] Raw Title - 06 [1080P]", label="one")
    await rig.tick()
    other = "[Group] Another Title - 06 [1080P]"
    two = await rig.release(card, other, [f"{other}.mkv", f"{other}.sc.ass"], root="two", minutes=60, label="two")
    await rig.tick()

    await switch_to(rig, two)
    await ticks(rig)

    assert rig.in_folder(SEASON) == {"Raw Title S01E06.mkv": "two", "Raw Title S01E06.zh.ass": "two"}
    assert await rig.status(two) == ("done", None, None)

    assert (await rig.edit(card, season=2)).status_code == 200
    await ticks(rig)
    assert rig.in_folder("Show/Season 2") == {"Raw Title S02E06.mkv": "two", "Raw Title S02E06.zh.ass": "two"}


async def test_a_release_nothing_was_switched_to_has_the_title_of_its_group(rig, monkeypatch):
    """Also after the owner chose ``pn`` for files named by another method."""
    [card] = await rig.show()
    one = await rig.release(card, "[Group] Raw Title - 06 [1080P]", label="one")
    await rig.tick()
    assert set(rig.in_folder(SEASON)) == {"Show S01E06.mkv"}

    monkeypatch.setattr(settings.bangumi_manage, "rename_method", "pn")
    async with rig.maker() as s:
        assert (await bangumi_rules.retrigger_rename(s, card)).status_code == 200
    await ticks(rig)

    assert set(rig.in_folder(SEASON)) == {"Raw Title S01E06.mkv"}
    assert (await rig.slot(one)).official_name == "Raw Title S01E06"


@pytest.mark.parametrize("taken", [False, True])
@pytest.mark.parametrize("nth", range(1, 19))
@pytest.mark.parametrize("cut", CUTS)
async def test_the_subtitles_are_finished_whatever_call_was_cut_off(rig, cut, nth, taken):
    v2 = await with_subtitles(rig, "sc.ass")
    if taken:
        rig.put(f"{LIBRARY}/{SEASON}", "Show S01E06.zh.ass")

    await cut_off(rig, cut, min(nth, 16) if taken else nth)
    await ticks(rig)

    await is_in_use(rig, v2)
    assert rig.in_folder(SEASON)["Show S01E06.zh.ass"] == (FOREIGN if taken else "v2")
    assert await rig.status(v2) == (
        ("conflict", "Show S01E06.zh.ass", "subtitle") if taken else ("done", None, None))


async def test_a_refused_subtitle_is_said_and_tried_again_with_the_video_in_use(rig, monkeypatch):
    v2 = await with_subtitles(rig, "sc.ass")
    rename = rig.downloader.inner.torrents_rename_file

    async def refuse(info, old, new, put_in):
        return RenameOutcome.ERROR if old.endswith("ass") else await rename(info, old, new, put_in)

    with monkeypatch.context() as patched:
        patched.setattr(rig.downloader.inner, "torrents_rename_file", refuse)
        await rig.tick()
    await is_in_use(rig, v2)
    assert await rig.status(v2) == ("error", None, "subtitle")

    await rig.tick()
    assert await rig.status(v2) == ("done", None, None)
    assert rig.in_folder(SEASON) == {"Show S01E06.mkv": "v2", "Show S01E06.zh.ass": "v2"}


async def test_a_switch_an_older_program_left_at_its_last_step_gets_its_subtitles_named(rig, monkeypatch):
    v2 = await with_subtitles(rig, "sc.ass")

    async def killed(*_):
        raise Died

    with monkeypatch.context() as patched:
        patched.setattr(VersionSwapService, "_placed", killed)
        with pytest.raises(Died):
            await rig.tick()
    # The video is there to watch already. That program said "done" here.
    assert await steps(rig) == [(SwapStep.PLACED, None)]
    assert (await rig.slot(v2)).active_member_id == (await rig.member(v2)).id
    async with rig.maker() as s:
        await s.execute(update(Torrent).where(Torrent.id == v2).values(rename_status=RenameStatus.DONE))
        await s.commit()

    await rig.tick()

    await is_in_use(rig, v2)
    assert rig.in_folder(SEASON) == {"Show S01E06.mkv": "v2", "Show S01E06.zh.ass": "v2"}
    assert await rig.status(v2) == ("done", None, None)
