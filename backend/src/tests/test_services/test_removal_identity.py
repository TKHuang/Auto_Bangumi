"""Whose a torrent is and which files go: a removal takes what AutoBangumi put
there and the owner decided about, and says what each of it came to
(``services/download_removal.py``)."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

import pytest
from sqlalchemy import select, update

from module.concurrency.mutation import checked_entry, lane_held, serialized
from module.conf import settings
from module.domain.episode_versions import HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.owed import DownloaderRemoval
from module.domain.models.torrent import RenameStatus, Torrent
from module.scheduler.jobs import rename
from module.services import bangumi_rules, download_removal, version_center
from module.services.downloader import qbittorrent
from tests.test_services import test_downloader_removal as _desk
from tests.test_services.test_downloader_removal import LOST, SEASON

desk, fails, slow, between = _desk.desk, _desk.fails, _desk.slow, _desk.between

NAME = "Show S01E01.mkv"
MINE = "/downloads/mine"
REMOVED = "The downloads are removed."


@pytest.fixture(autouse=True)
def deletes(monkeypatch):
    monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")


async def delete_unanswered(desk, fails, card: int, action: str = "delete_rule"):
    """The delete took effect and its answer was lost."""
    fails("torrents_delete", LOST, landed=True)
    return await desk.act(action, card)


def gone_from_qbittorrent(desk) -> None:
    desk.client.settle()
    desk.client.torrents.clear()


class TestWhoseTheTorrentIs:
    """Item 1: a retry took the torrent the owner had added again."""

    async def test_what_the_owner_adds_again_for_themselves_is_never_deleted(self, desk, fails):
        card = await desk.show(1)
        torrent = await desk.one(Torrent)
        await delete_unanswered(desk, fails, card)
        desk.client.settle()
        desk.client.hold(torrent.url, MINE, category="movies")

        await desk.tick()
        await desk.tick()

        assert set(desk.client.torrents) == {torrent.hash} and len(desk.files(MINE)) == 1
        assert await desk.rows(DownloaderRemoval) == []

    async def test_what_the_owner_added_while_it_was_on_the_way_is_never_deleted(self, desk):
        card = await desk.show()
        row = desk.row(card, 1)
        served = desk.client.served.pop(row.url)
        await desk.add(row)
        await desk.refresh()
        assert (await desk.act("delete_rule", card)).status
        desk.client.served[row.url] = served
        desk.client.hold(row.url, MINE, category="movies")

        await desk.tick()

        assert len(desk.client.torrents) == 1 and len(desk.files(MINE)) == 1
        assert await desk.rows(DownloaderRemoval) == []

    async def test_a_torrent_the_owner_took_over_stays_and_the_answer_says_so(self, desk):
        card = await desk.show(1)
        (torrent,) = desk.client.torrents.values()
        desk.client.torrents_set_location(MINE, [torrent.hash])
        torrent.category = "movies"

        answer = await desk.act("delete_rule", card)

        assert answer.status and REMOVED not in answer.msg_en
        assert "stay" in answer.msg_en and "保留" in answer.msg_zh
        assert desk.files(MINE) == [NAME] and await desk.rows(DownloaderRemoval) == []

    @pytest.mark.parametrize("change", ["the folder", "the category"])
    async def test_one_still_in_the_category_or_in_the_folder_goes(self, desk, change):
        card = await desk.show(1)
        (torrent,) = desk.client.torrents.values()
        if change == "the folder":
            desk.client.torrents_set_location(MINE, [torrent.hash])
        else:
            torrent.category = "movies"

        assert REMOVED in (await desk.act("delete_rule", card)).msg_en
        assert desk.client.torrents == {} and desk.files() == desk.files(MINE) == []


class TestAFileAnotherTorrentHas:
    """Item 2: up to 5.1 a rename onto a taken name left two torrents with one file."""

    async def shared(self, desk, card: int, other: int) -> tuple[str, str]:
        (mine,) = await desk.rows(Torrent, Torrent.bangumi_id == card)
        (theirs,) = await desk.rows(Torrent, Torrent.bangumi_id == other)
        held = desk.client.torrents[theirs.hash]
        desk.files()
        for name in held.names:
            desk.client.disk.pop(f"{held.folder}/{name}")
        held.folder, held.names = SEASON, [NAME]
        return mine.hash, theirs.hash

    async def test_the_other_torrent_keeps_it(self, desk):
        card, other = await desk.show(1), await desk.show(1, title="Other")
        mine, theirs = await self.shared(desk, card, other)

        answer = await desk.act("delete_rule", card)

        assert set(desk.client.torrents) == {theirs} and desk.files() == [NAME]
        assert REMOVED not in answer.msg_en and "nother torrent" in answer.msg_en and "另一个种子" in answer.msg_zh
        assert await desk.rows(DownloaderRemoval) == []

    async def test_the_file_goes_with_the_last_of_them(self, desk):
        cards = [await desk.show(1), await desk.show(1, title="Other")]
        await self.shared(desk, *cards)
        async with desk.sessions() as session:
            shown = await _desk.shown_of(session, cards=cards)
            with checked_entry("api: delete many"):
                answer = await bangumi_rules.delete_rules(session, cards, True, shown)

        assert REMOVED in answer.msg_en
        assert desk.client.torrents == {} and desk.files() == []
        await desk.agree()


class TestAFileThatStays:
    """Item 3: the row went with the torrent while its file was still there."""

    async def test_the_owner_sees_the_file_until_it_is_gone(self, desk):
        card = await desk.show(1, 2)
        desk.client.stuck = {f"{SEASON}/{NAME}"}

        answer = await desk.act("delete_rule", card)

        assert REMOVED not in answer.msg_en and NAME in answer.msg_en and NAME in answer.msg_zh
        await desk.tick()
        assert desk.client.torrents == {} and desk.files() == [NAME]
        (left,) = await desk.left_files()
        assert left["files"] == [f"{SEASON}/{NAME}"]

        desk.client.disk.clear()
        await desk.tick()
        assert await desk.left_files() == [] and await desk.rows(DownloaderRemoval) == []

    async def test_the_page_lists_it_and_can_end_it(self, desk):
        """Through the routes the version center calls."""
        import httpx
        from fastapi import FastAPI

        from module.api.middleware.auth import get_current_user
        from module.api.v1.bangumi import router
        from module.database.engine import get_db_session

        card = await desk.show(1)
        desk.client.stuck = {f"{SEASON}/{NAME}"}
        await desk.act("disable_rule", card)
        member = await desk.one(SlotMember)

        async def session():
            async with desk.sessions() as opened:
                yield opened
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides |= {get_db_session: session, get_current_user: lambda: "owner"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as page:
            async def shown() -> tuple[bool, bool]:
                (row,) = (await page.get(f"/bangumi/episodes/{member.slot_id}")).json()["members"]
                return row["removing"], row["file_stayed"]

            (left,) = (await page.get("/bangumi/left-files")).json()["torrents"]
            assert left["files"] == [f"{SEASON}/{NAME}"] and await shown() == (False, True)
            path = f"/bangumi/left-files/{left['info_hash']}/dismiss"
            assert (await page.post(path)).status_code == 200
            assert (await page.get("/bangumi/left-files")).json() == {"torrents": []}
            assert (await page.post(path)).status_code == 404 and await shown() == (False, False)
        assert desk.files() == [NAME]

    async def test_the_owner_ends_it(self, desk):
        card = await desk.show(1)
        desk.client.stuck = {f"{SEASON}/{NAME}"}
        await desk.act("delete_rule", card)
        (left,) = await desk.left_files()

        assert (await desk.dismiss(left["info_hash"])).status
        assert await desk.left_files() == [] and await desk.rows(DownloaderRemoval) == []
        assert desk.files() == [NAME]

    async def test_a_lost_answer_does_not_hide_it(self, desk, fails):
        card = await desk.show(1)
        desk.client.stuck = {f"{SEASON}/{NAME}"}
        await delete_unanswered(desk, fails, card)

        await desk.tick()
        await desk.tick()

        assert [f for row in await desk.left_files() for f in row["files"]] == [f"{SEASON}/{NAME}"]

    async def test_a_file_that_stays_holds_no_new_download_back(self, desk):
        card = await desk.show(1)
        desk.client.stuck = {f"{SEASON}/{NAME}"}
        assert (await desk.act("disable_rule", card)).status
        desk.client.stuck = set()
        assert (await desk.enable(card)).status
        await desk.refresh()
        assert len(desk.client.torrents) == 1 and (await desk.one(Torrent)).downloaded

    async def test_a_rename_whose_answer_was_lost_still_cools_down(self, desk, fails, monkeypatch):
        """On 5.3 a delete right after a rename leaves the renamed file."""
        monkeypatch.setattr(qbittorrent, "RENAME_COOLS", 1.6)
        desk.client.version = "5.3.2"
        card = await desk.show()
        await desk.add(desk.row(card, 1))
        await desk.refresh()
        fails("torrents_rename_file", LOST, landed=True)
        await desk.tick()
        assert desk.files() == [NAME]

        await desk.act("delete_rule", card)
        assert desk.files() == [] and await desk.rows(DownloaderRemoval) == []


class TestADeleteThatTakesLong:
    """Item 4: the lane went on while the delete was still running."""

    async def test_it_never_takes_the_download_sent_after_it(self, desk, slow):
        card = await desk.show(1)
        slow("torrents_delete")
        assert (await desk.act("disable_rule", card)).status
        assert (await desk.enable(card)).status
        await desk.tick()
        await desk.refresh()
        await asyncio.sleep(0.8)
        await desk.download()

        assert desk.files() == [NAME] and len(desk.client.torrents) == 1
        await desk.agree()

    async def test_a_cancelled_change_keeps_the_lane_until_it_ended(self, desk, monkeypatch):
        """The request was cut off while the add ran."""
        from module.concurrency.mutation import downloader_lane

        ended: list[float] = []
        add = desk.client.torrents_add

        def slowly(**kwargs):
            time.sleep(0.4)
            ended.append(time.monotonic())
            return add(**kwargs)
        monkeypatch.setattr(desk.client, "torrents_add", slowly)

        async def sends():
            async with downloader_lane():
                await desk.qb.add_torrent("https://example.test/x.torrent", SEASON)

        sending = asyncio.create_task(sends())
        await asyncio.sleep(0.1)
        sending.cancel()
        async with downloader_lane():
            assert ended, "another change took the lane while the add still ran"
        with pytest.raises(asyncio.CancelledError):
            await sending


class TestTheEpisode:
    """Items 5 and 11: the slot still had the file that went."""

    async def test_no_version_of_a_disabled_card_counts_as_there(self, desk):
        card = await desk.show(1)
        await desk.add(desk.row(card, 1, group="Other"))
        await desk.refresh()
        await desk.tick()
        assert len(await desk.rows(SlotMember, SlotMember.hold_reason.is_not(None))) == 1

        assert (await desk.act("disable_rule", card)).status

        slot = await desk.one(EpisodeSlot)
        assert slot.active_member_id is None
        assert [m.file_gone for m in await desk.rows(SlotMember)] == [True, True]

    async def test_no_name_of_a_file_that_went_waits_for_the_owner(self, desk):
        card = await desk.show(1)
        waiting = await desk.add(desk.row(card, 1, group="Other"))
        await desk.refresh()
        await desk.tick()
        assert (await desk.one(Torrent, Torrent.id == waiting)).rename_status == RenameStatus.CONFLICT

        assert (await desk.act("disable_rule", card)).status

        async with desk.sessions() as session:
            assert await version_center.not_renamed(session) == []

    async def test_it_is_marked_in_the_turn_that_decides(self, desk, fails):
        card = await desk.show(1)
        fails("torrents_delete", LOST, times=5)
        assert (await desk.act("disable_rule", card)).status
        assert (await desk.one(EpisodeSlot)).active_member_id is None
        assert (await desk.one(SlotMember)).file_gone

    async def test_the_release_comes_back_into_use_once_the_card_is_on_again(self, desk):
        card = await desk.show(1)
        assert (await desk.act("disable_rule", card)).status
        assert (await desk.enable(card)).status
        await desk.download()
        slot, member = await desk.one(EpisodeSlot), await desk.one(SlotMember)
        assert slot.active_member_id == member.id and MemberFileState(member.file_state) is MemberFileState.READY
        assert desk.files() == [NAME]

    async def test_a_pinned_release_comes_back_too(self, desk):
        card = await desk.show(1)
        async with desk.sessions() as session, serialized(session):
            await session.execute(update(EpisodeSlot).values(pinned_member_id=EpisodeSlot.active_member_id))
            await session.commit()
        assert (await desk.act("disable_rule", card)).status
        assert (await desk.enable(card)).status
        await desk.download()
        slot = await desk.one(EpisodeSlot)
        assert slot.active_member_id is not None and slot.pinned_member_id == slot.active_member_id
        assert desk.files() == [NAME]

    @pytest.mark.parametrize("answers", [True, False], ids=["", "while the delete is not confirmed"])
    @pytest.mark.parametrize("pinned", [False, True], ids=["", "pinned"])
    async def test_a_release_of_another_card_takes_the_empty_episode(self, desk, fails, answers, pinned):
        card, other = await self.two_cards(desk)
        if pinned:
            async with desk.sessions() as session, serialized(session):
                await session.execute(update(EpisodeSlot).values(pinned_member_id=EpisodeSlot.active_member_id))
                await session.commit()
        if not answers:
            fails("torrents_delete", LOST, times=2)
        assert (await desk.act("disable_rule", card)).status
        for _ in range(3):
            await desk.tick()

        slot = await desk.one(EpisodeSlot)
        (theirs,) = await desk.rows(SlotMember, SlotMember.torrent_id.in_(
            select(Torrent.id).where(Torrent.bangumi_id == other)))
        assert slot.active_member_id == theirs.id
        assert desk.files() == [NAME]

    async def test_a_card_that_comes_back_never_takes_the_episode_over_by_itself(self, desk):
        card, other = await self.two_cards(desk)
        assert (await desk.act("disable_rule", card)).status
        for _ in range(3):
            await desk.tick()
        in_use = (await desk.one(EpisodeSlot)).active_member_id
        assert in_use is not None

        assert (await desk.enable(card)).status
        await desk.download()
        await desk.tick()
        assert (await desk.one(EpisodeSlot)).active_member_id == in_use
        assert await desk.rows(VersionSwap) == []

    async def test_the_owner_can_use_a_waiting_release_for_the_empty_episode(self, desk):
        card, other = await self.two_cards(desk, kept=False)
        assert (await desk.act("disable_rule", card)).status
        await desk.tick()
        assert (await desk.one(EpisodeSlot)).active_member_id is None
        (waiting,) = await desk.rows(SlotMember, SlotMember.hold_reason.is_not(None))

        async with desk.sessions() as session:
            with checked_entry("api: use this"):
                answer = await version_center.resolve_conflict(session, waiting.slot_id, "use_this", waiting.id)
        assert answer.status, answer
        await asyncio.gather(*rename._wake_tasks)

        assert (await desk.one(EpisodeSlot)).active_member_id == waiting.id
        assert desk.files() == [NAME]
        assert {t.bangumi_id for t in await desk.rows(Torrent, Torrent.renamed_at.is_not(None))} == {other}

    async def two_cards(self, desk, kept: bool = True) -> tuple[int, int]:
        """The episode in use of one card, and a release of another group's
        card of the same show that waits, or that the owner ``kept`` beside
        it."""
        card = await desk.show(1)
        async with desk.sessions() as session, serialized(session):
            other = Bangumi(series_id=(await session.get(Bangumi, card)).series_id, group_name="Other", filter="",
                            rss_link="", mikan_subgroup_id=9)
            session.add(other)
            await session.commit()
            other_id = other.id
        await desk.add(desk.row(other_id, 1, group="Other"))
        await desk.download()
        if not kept:
            return card, other_id
        async with desk.sessions() as session, serialized(session):
            (held,) = (await session.execute(
                select(SlotMember).where(SlotMember.hold_reason == HoldReason.OTHER_GROUP))).scalars()
            held.hold_reason = held.hold_detail = None
            await session.commit()
        return card, other_id

    async def test_what_is_downloaded_again_stays_the_release_in_use(self, desk, fails):
        await desk.show(1)
        torrent = await desk.one(Torrent)
        in_use = (await desk.one(EpisodeSlot)).active_member_id
        fails("torrents_add", LOST)
        await desk.download_again(torrent.id)
        assert MemberFileState((await desk.one(SlotMember)).file_state) is MemberFileState.PENDING
        assert (await desk.one(EpisodeSlot)).active_member_id == in_use
        await desk.age()
        await desk.download()
        await desk.tick()
        assert desk.files() == [NAME]
        assert MemberFileState((await desk.one(SlotMember)).file_state) is MemberFileState.READY


ENDS = ["delete", "delete without files", "disable", "delete the feed", "delete the feed without files", "re-create",
        "re-create without files", "download again"]


class TestASwitchThatRuns:
    """Items 6 and 9: the card went while a swap was between the old file and the new one."""

    async def two_versions(self, desk, step: SwapStep) -> int:
        card = await desk.show(1, feed=True)
        await desk.add(desk.row(card, 1, version="v2"))
        await desk.refresh()
        async with desk.sessions() as session, serialized(session):
            in_use = (await session.execute(select(SlotMember))).scalar_one()
            row = (await session.execute(select(Torrent).where(Torrent.id != in_use.torrent_id))).scalar_one()
            newer = SlotMember(
                slot_id=in_use.slot_id, torrent_id=row.id, file_path="", release_version=2, version_marked=True,
                title_key=in_use.title_key, episode_token=in_use.episode_token, group_key=in_use.group_key,
                shape=in_use.shape, file_state=MemberFileState.READY, first_seen_at=datetime(2026, 1, 2))
            session.add(newer)
            await session.flush()
            session.add(VersionSwap(slot_id=in_use.slot_id, from_member_id=in_use.id, to_member_id=newer.id,
                                    trigger=SwapTrigger.MANUAL_SWITCH, step=step))
            await session.commit()
        return card

    async def do(self, desk, action: str, card: int):
        files = "without files" not in action
        if action == "download again":
            in_use = await desk.one(Torrent, Torrent.renamed_at.is_not(None))
            return await desk.download_again(in_use.id)
        if action.startswith("delete the feed"):
            return await desk.delete_feed(card, files=files)
        if action.startswith("re-create"):
            return await desk.recreate(card, files=files)
        return await desk.act(f"{action.split()[0]}_rule", card, files=files)

    @pytest.mark.parametrize("action", ENDS)
    @pytest.mark.parametrize("step", [SwapStep.STAGED, SwapStep.OLD_RETIRED, SwapStep.PLACED])
    async def test_past_requested_nothing_goes(self, desk, action, step):
        card = await self.two_versions(desk, step)
        before = desk.files()
        try:
            answer = await self.do(desk, action, card)
        except download_removal.CardsHeld as held:
            answer = held.answer
        except Exception as refused:
            answer = refused.response()
        assert (answer.status_code, answer.error_type) == (409, "swap_in_flight")
        assert "switched" in answer.msg_en and "切换" in answer.msg_zh
        assert desk.files() == before and await desk.rows(DownloaderRemoval) == []
        assert [c.deleted for c in await desk.rows(Bangumi)] == [False]
        assert SwapStep((await desk.one(VersionSwap)).step) is step

    @pytest.mark.parametrize("action", ENDS)
    async def test_a_requested_one_ends_with_the_card(self, desk, action):
        card = await self.two_versions(desk, SwapStep.REQUESTED)
        await self.do(desk, action, card)
        assert await desk.rows(VersionSwap, VersionSwap.step == SwapStep.REQUESTED) == []

    @pytest.mark.parametrize("action", ["delete without files", "delete the feed without files",
                                        "re-create without files"])
    async def test_the_turn_that_takes_the_episode_away_waits_for_the_lane(self, desk, action, monkeypatch):
        card = await desk.show(1, feed=True)
        held: list[bool] = []
        look = download_removal.held_answer

        async def noted(*args, **kwargs):
            held.append(lane_held())
            return await look(*args, **kwargs)
        for module in ("bangumi_rules", "collector", "download_removal"):
            monkeypatch.setattr(f"module.services.{module}.held_answer", noted)
        await self.do(desk, action, card)
        assert held == [True]


class TestWhatTheAnswerSays:
    """Items 7 and 12: "removed" while a row was still owed."""

    async def test_one_that_may_still_arrive(self, desk):
        card = await desk.show()
        row = desk.row(card, 1)
        desk.client.served.pop(row.url)
        await desk.add(row)
        await desk.refresh()

        answer = await desk.act("delete_rule", card)

        assert REMOVED not in answer.msg_en and "may still arrive" in answer.msg_en
        assert "清除" not in answer.msg_zh and "到达" in answer.msg_zh
        assert len(await desk.rows(DownloaderRemoval)) == 1

    async def test_one_another_card_has(self, desk):
        card, other = await desk.show(1), await desk.show(title="Other")
        (mine,) = await desk.rows(Torrent)
        await desk.add(Torrent(bangumi_id=other, name=mine.name, url=mine.url, hash=mine.hash, downloaded=True))

        answer = await desk.act("delete_rule", card)

        assert REMOVED not in answer.msg_en and "nother card" in answer.msg_en and "另一张卡片" in answer.msg_zh

    @pytest.mark.parametrize("why", ["filter", "disabled", "in review"])
    async def test_one_another_card_lists_and_never_downloads_goes(self, desk, why):
        """Kept for that card, no page showed it and nothing took it away."""
        card, other = await desk.show(1), await desk.show(title="Other")
        (mine,) = await desk.rows(Torrent)
        await desk.add(Torrent(bangumi_id=other, name=mine.name, url=mine.url, hash=mine.hash))
        changed = {"filter": {"filter": "Show"}, "disabled": {"active": False}, "in review": {"pending_review": True}}
        async with desk.sessions() as session, serialized(session):
            await session.execute(update(Bangumi).where(Bangumi.id == other).values(**changed[why]))
            await session.commit()

        answer = await desk.act("delete_rule", card)

        assert REMOVED in answer.msg_en and "nother card" not in answer.msg_en
        assert desk.client.torrents == {} and desk.files() == []

    async def test_one_another_card_downloads_next_stays(self, desk):
        card, other = await desk.show(1), await desk.show(title="Other")
        (mine,) = await desk.rows(Torrent)
        theirs = await desk.add(Torrent(bangumi_id=other, name=mine.name, url=mine.url, hash=mine.hash))

        answer = await desk.act("delete_rule", card)
        assert "nother card" in answer.msg_en and set(desk.client.torrents) == {mine.hash}
        await desk.refresh()
        assert (await desk.one(Torrent, Torrent.id == theirs)).downloaded

    async def test_keep_current_of_one_that_may_still_arrive(self, desk):
        card = await desk.show(1)
        rival = desk.row(card, 1, group="Other")
        desk.client.served.pop(rival.url)
        rival_id = await desk.add(rival)
        await desk.refresh()
        async with desk.sessions() as session, serialized(session):
            in_use = (await session.execute(select(SlotMember))).scalar_one()
            held = SlotMember(
                slot_id=in_use.slot_id, torrent_id=rival_id, file_path="", release_version=1, version_marked=False,
                title_key=in_use.title_key, episode_token=in_use.episode_token, group_key="other",
                shape=in_use.shape, hold_reason=HoldReason.OTHER_GROUP, first_seen_at=datetime(2026, 1, 2))
            session.add(held)
            await session.commit()

        answer = await desk.keep_current(held.slot_id, held.id)

        assert answer.status_code == 200 and answer.data["removal"] == "pending"
        assert "no file was deleted" not in answer.msg_en and "may still arrive" in answer.msg_en

    async def test_keep_current_of_a_shared_torrent_ends_its_conflict(self, desk):
        card = await desk.show(1)
        rival = await desk.add(desk.row(card, 1, group="Other"))
        await desk.refresh()
        await desk.tick()
        (held,) = await desk.rows(SlotMember, SlotMember.hold_reason == HoldReason.OTHER_GROUP)
        row = await desk.one(Torrent, Torrent.id == rival)
        assert row.rename_status is RenameStatus.CONFLICT
        other = await desk.show(title="Else")
        await desk.add(Torrent(bangumi_id=other, name=row.name, url=row.url, hash=row.hash, downloaded=True,
                               rename_status=RenameStatus.CONFLICT, rename_error="shared"))

        answer = await desk.keep_current(held.slot_id, held.id)

        assert answer.data["removal"] == "shared"
        row = await desk.one(Torrent, Torrent.id == rival)
        assert (row.rename_status, row.rename_conflict_target) == (RenameStatus.DONE, None)


class TestWindowsAndRelativePaths:
    """Items 8 and 13: one folder read as two."""

    async def test_an_offset_shift_on_windows_ends_with_every_file_named(self, desk, monkeypatch):
        monkeypatch.setattr(settings.downloader, "path", "D:/Media/Bangumi")
        desk.client.windows, desk.client.default_folder = True, "/D:/Downloads"
        card = await self.show(desk, "D:/Media/Bangumi/Show", 1, 2, 3)
        await self.shift(desk, card)
        assert desk.files("/D:/Media/Bangumi/Show/Season 1") == [f"Show S01E0{n}.mkv" for n in (2, 3, 4)]
        assert {t.rename_status for t in await desk.rows(Torrent)} == {RenameStatus.DONE}

        answer = await desk.act("delete_rule", card)
        assert REMOVED in answer.msg_en and desk.client.disk == {}

    async def test_an_offset_shift_below_a_relative_folder_too(self, desk, monkeypatch):
        monkeypatch.setattr(settings.downloader, "path", "Bangumi")
        card = await self.show(desk, "Bangumi/Show", 1, 2, 3)
        await self.shift(desk, card)
        assert desk.files() == [f"Show S01E0{n}.mkv" for n in (2, 3, 4)]
        assert {t.rename_status for t in await desk.rows(Torrent)} == {RenameStatus.DONE}

        answer = await desk.act("delete_rule", card)
        assert REMOVED in answer.msg_en and desk.client.disk == {}

    async def test_a_name_the_owner_has_there_is_seen(self, desk, monkeypatch):
        """A stranger's file in the folder is only found by listing it."""
        monkeypatch.setattr(settings.downloader, "path", "Bangumi")
        desk.client.disk[f"{SEASON}/{NAME}"] = "the owner's"
        await self.show(desk, "Bangumi/Show", 1)
        await desk.tick()
        assert (await desk.one(Torrent)).rename_status is RenameStatus.CONFLICT
        assert desk.client.disk[f"{SEASON}/{NAME}"] == "the owner's"

    async def show(self, desk, root: str, *episodes: int) -> int:
        from module.domain.models.series import Series

        async with desk.sessions() as session, serialized(session):
            series = Series(canonical_title="Show", normalized_title="show", season=1, root_path=root)
            session.add(series)
            await session.flush()
            card = Bangumi(series_id=series.id, group_name="G", filter="", rss_link="")
            session.add(card)
            await session.flush()
            session.add_all([desk.row(card.id, number) for number in episodes])
            await session.commit()
            card_id = card.id
        await desk.download()
        return card_id

    async def shift(self, desk, card: int) -> None:
        async with desk.sessions() as session, serialized(session):
            await session.execute(update(Bangumi).where(Bangumi.id == card).values(offset=1))
            slots = list((await session.execute(
                select(EpisodeSlot).order_by(EpisodeSlot.id.desc()))).scalars())
            for slot in slots:
                number = int(slot.episode_key[1:]) + 1
                slot.episode_key, slot.official_name = f"E{number:02}", f"Show S01E{number:02}"
                await session.flush()
            await session.execute(update(Torrent).values(rename_status=RenameStatus.PENDING))
            await session.commit()
        for _ in range(3):
            await desk.tick()
