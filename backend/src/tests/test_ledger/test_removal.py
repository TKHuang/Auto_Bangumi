"""Removing PikPak downloads with a card: the card's change and the removal
are one decision, and whatever dies after it, two ticks end with the files and
the rows agreeing (``services/download_removal.py``).

The real services run over ``FakeDrive``; a tick is what the rename job runs
for PikPak."""

from __future__ import annotations

from datetime import datetime
from typing import Optional
from unittest.mock import MagicMock

import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry, downloader_lane
from module.conf import settings
from module.domain.ledger_states import (
    AttemptState,
    MemberDisposition,
    OpKind,
    OpState,
    Placement,
    StepState,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.merge_history import BangumiMergeHistory
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.services import (
    bangumi_rules,
    download_removal,
    ledger_center,
    rss_feeds,
)
from module.services.bangumi_merge import merge_and_commit, undo_and_commit
from module.services.collector import RecreateRefused, SeasonCollectorService
from module.services.ledger_executor import LedgerExecutor
from module.services.shown import Shown, shown_now
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV, Owner
from tests.legacy_binding_helpers import Librarian
from tests.tidy_helpers import SEASON

EP3, EP4 = "[A] Show - 03 [1080p].mkv", "[A] Show - 04 [1080p].mkv"


@pytest.fixture
def use(monkeypatch):
    """Make production code work on ``owner``'s drive, without real sleeps."""
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    for module in (bangumi_rules, rss_feeds):
        monkeypatch.setattr(module, "create_downloader", lambda _config: MagicMock(), raising=False)

    def _use(owner: Owner) -> Owner:
        monkeypatch.setattr(download_removal, "ledger_drive", lambda _config: owner.drive)
        monkeypatch.setitem(LedgerExecutor.__init__.__kwdefaults__, "sleep", owner._sleep)
        return owner
    return _use


@pytest.fixture
async def ow(tmp_path, use):
    async with ledger_session(tmp_path / "removal.db") as session:
        yield use(Owner(session))


async def tick(ow) -> None:
    await ow.call("run_once")
    await ow.tidy_pass()


async def act(ow, name: str, card: Optional[int], files: bool = True):
    assert card is not None
    shown = await shown_now(ow.session, cards=[card])
    await ow.session.commit()
    with checked_entry(f"api: {name}"):
        return await getattr(bangumi_rules, name)(ow.session, card, files, shown)


async def enable(ow, card: Optional[int]):
    assert card is not None
    with checked_entry("api: enable"):
        return await bangumi_rules.enable_rule(ow.session, card)


async def feed_of(ow, card: Optional[int]) -> int:
    feed = RSSItem(url="https://mikan.invalid/RSS/Bangumi?bangumiId=1&subgroupid=2", name="Show")
    ow.session.add(feed)
    await ow.session.flush()
    await ow.session.execute(update(Bangumi).where(Bangumi.id == card).values(rss_id=feed.id))
    await ow.session.commit()
    return feed.id


async def purges(ow):
    return [op for op in await ow.ops() if op.kind is OpKind.PURGE]


async def file_row(ow, file_id: str) -> CloudFile:
    (row,) = await ow.rows(CloudFile, CloudFile.file_id == file_id)
    return row


def trashed(ow, file_id: str) -> bool:
    """Itself, or with a folder it is in."""
    return ow.drive._trashed(ow.drive.nodes[file_id])


async def two_episodes(ow) -> tuple[Torrent, Torrent, list[str]]:
    first, one = await ow.placed(EP3)
    second, two = await ow.later(first, EP4)
    await ow.tidy_attempt(two)
    return first, second, [f.file_id for a in (one, two) for f in await ow.ledger(a)]


async def same_hash(ow, torrent: Torrent) -> tuple[Torrent, str]:
    """Another card's own download of the same torrent, waiting in its inbox."""
    rule = Bangumi(series_id=ow._series, group_name="B")
    ow.session.add(rule)
    await ow.session.flush()
    row = Torrent(bangumi_id=rule.id, name=torrent.name, hash=torrent.hash, url=torrent.url)
    ow.session.add(row)
    await ow.session.commit()
    attempt = await ow.complete(row, {torrent.name: (700, MKV)})
    (file,) = await ow.ledger(attempt)
    return row, file.file_id


class TestAHashNamesNoFile:
    """C1: another card's row with the same hash neither lends its files to
    a delete nor keeps the deleted card's own."""

    async def test_a_delete_leaves_the_kept_copy_of_a_deselected_release(self, ow):
        torrent, attempt = await ow.placed()
        (mine,) = [f.file_id for f in await ow.ledger(attempt)]
        other, theirs = await same_hash(ow, torrent)
        other.state = TorrentState.EXCLUDED
        await ow.session.commit()

        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        await tick(ow)
        assert trashed(ow, mine) and not trashed(ow, theirs)
        assert (await file_row(ow, theirs)).placement in (Placement.INBOX, Placement.OFFICIAL)

    async def test_a_delete_takes_its_own_files_when_another_card_has_the_hash(self, ow):
        torrent, attempt = await ow.placed()
        (mine,) = [f.file_id for f in await ow.ledger(attempt)]
        _, theirs = await same_hash(ow, torrent)

        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        assert trashed(ow, mine) and not trashed(ow, theirs)


class TestTheAnswerIsTheDecision:
    """C2: what the page says is what was decided, however slow PikPak is."""

    @pytest.mark.parametrize("name", ["delete_rule", "disable_rule"])
    async def test_a_slow_trash_is_said_and_finished_by_a_tick(self, ow, name):
        torrent, _, (one, two) = await two_episodes(ow)
        ow.drive.blind(two, times=99)

        answer = await act(ow, name, torrent.bangumi_id)
        assert answer.status, answer
        assert "1 file is still on its way out" in answer.msg_en and "1 个文件" in answer.msg_zh
        assert trashed(ow, one) and not trashed(ow, two)
        card = await ow.session.get(Bangumi, torrent.bangumi_id, populate_existing=True)
        assert card is None if name == "delete_rule" else card.deleted

        ow.drive._blind.clear()
        await tick(ow)
        assert trashed(ow, two)
        assert [op.state for op in await purges(ow)] == [OpState.COMMITTED]

    async def test_a_finished_removal_says_nothing_is_left(self, ow):
        torrent, _, _ = await two_episodes(ow)
        answer = await act(ow, "delete_rule", torrent.bangumi_id)
        assert answer.status and "on its way" not in answer.msg_en and "on their way" not in answer.msg_en

    async def test_a_refused_trash_is_said_and_waits_under_needs_you(self, ow):
        torrent, _, _ = await two_episodes(ow)
        ow.drive.fail_next_write("refuse")
        answer = await act(ow, "delete_rule", torrent.bangumi_id)
        assert answer.status and "Needs you" in answer.msg_en and "需要处理" in answer.msg_zh
        assert await ow.session.get(Bangumi, torrent.bangumi_id) is None
        (op,) = await purges(ow)
        assert op.state is OpState.NEEDS_OWNER
        (shown,) = (await ledger_center.attention(ow.session))["ops"]
        assert {(s["state"], s["file"]["placement"]) for s in shown["steps"]} == {
            ("failed", "official"), ("pending", "official")}
        assert all(s["from_parent_id"] == s["file"]["seen_parent_id"] for s in shown["steps"])
        assert (await ow.op("retry", op.id)).op_state == "committed"

    @pytest.mark.parametrize("name", ["delete_rule", "disable_rule"])
    async def test_a_crash_after_any_call_ends_in_two_ticks(self, tmp_path, use, name):
        calls = 0
        while True:
            calls += 1
            async with ledger_session(tmp_path / f"{name}{calls}.db") as session:
                ow = use(Owner(session))
                torrent, _, files = await two_episodes(ow)
                before = len(ow.drive.calls)
                ow.drive.crash_after(calls)
                try:
                    await act(ow, name, torrent.bangumi_id)
                except Crash:
                    await session.rollback()
                crashed = ow.drive._crash_in is None
                ow.drive._crash_in = None
                await tick(ow)
                await tick(ow)
                assert all(trashed(ow, f) for f in files), calls
                card = await session.get(Bangumi, torrent.bangumi_id, populate_existing=True)
                assert card is None if name == "delete_rule" else card.deleted, calls
                assert [op.state for op in await purges(ow)] == [OpState.COMMITTED], calls
                assert {f.placement for f in await ow.rows(CloudFile)} == {Placement.TRASH}, calls
                assert len(ow.drive.calls) > before
            if not crashed:
                break
        assert calls > 4

    @pytest.mark.parametrize("mode", ["phantom", "unsent"])
    @pytest.mark.parametrize("which", [1, 2])
    async def test_an_unanswered_trash_ends_in_two_ticks(self, ow, mode, which):
        torrent, _, files = await two_episodes(ow)
        seen = []

        def fail_the_nth(call, args):
            if call == "trash":
                seen.append(args)
                if len(seen) == which:
                    ow.drive.fail_next_write(mode)
        ow.drive.on_call = fail_the_nth
        answer = await act(ow, "delete_rule", torrent.bangumi_id)
        assert answer.status and "kept" not in answer.msg_en
        await tick(ow)
        await tick(ow)
        assert all(trashed(ow, f) for f in files)
        assert [op.state for op in await purges(ow)] == [OpState.COMMITTED]

    async def test_a_trash_nobody_confirmed_asks_the_owner_and_never_brings_the_card_back(self, ow):
        torrent, _, _ = await two_episodes(ow)
        ow.drive.fail_next_write("lost")
        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        for _ in range(4):
            await tick(ow)
        assert await ow.session.get(Bangumi, torrent.bangumi_id) is None
        needs = await ow.run(ledger_center, "attention", ow.session)
        assert [(i["purpose"], i["error_code"]) for i in needs["ops"]] == [("purge", "write_unconfirmed")]

    async def test_several_cards_go_in_one_decision(self, ow):
        first, one = await ow.placed(EP3)
        second, two = await ow.placed("[B] Show - 05 [1080p].mkv", group="B")
        files = [f.file_id for a in (one, two) for f in await ow.ledger(a)]
        cards = [first.bangumi_id, second.bangumi_id]
        ow.drive.blind(files[1], times=99)
        shown = await shown_now(ow.session, cards=cards)
        await ow.session.commit()
        with checked_entry("api: disable rules"):
            answer = await bangumi_rules.disable_rules(ow.session, cards, True, shown)
        assert answer.status and "1 file is still on its way out" in answer.msg_en
        assert [b.deleted for b in await ow.rows(Bangumi)] == [True, True]
        ow.drive._blind.clear()
        await tick(ow)
        assert all(trashed(ow, f) for f in files)

    async def test_a_feed_goes_with_its_cards_and_says_what_is_left(self, ow):
        torrent, _, (_, two) = await two_episodes(ow)
        feed = await feed_of(ow, torrent.bangumi_id)
        ow.drive.blind(two, times=99)
        shown = await shown_now(ow.session, feeds=[feed])
        await ow.session.commit()
        with checked_entry("api: delete feed"):
            assert await rss_feeds.delete_feed(ow.session, feed, True, shown)
        assert not await ow.rows(RSSItem) and not await ow.rows(Bangumi)
        ow.drive._blind.clear()
        await tick(ow)
        assert trashed(ow, two)


class TestWhatTheOpMayTouchIsFrozen:
    async def test_an_old_video_the_owner_confirmed_goes_with_its_last_card(self, tmp_path, use):
        async with ledger_session(tmp_path / "old.db") as session:
            lib = use(Librarian(session))
            old = await lib.old_episode(3)
            await lib.audit(old.slot_id)
            assert (await lib.bind(old.slot_id, old.file_id)).result.value == "done"
            assert (await act(lib, "delete_rule", old.torrent.bangumi_id)).status
            assert not await lib.rows(Bangumi) and trashed(lib, old.file_id)

    async def test_an_old_video_whose_season_folder_moved_stays(self, tmp_path, use):
        async with ledger_session(tmp_path / "moved.db") as session:
            lib = use(Librarian(session))
            old = await lib.old_episode(3)
            await lib.audit(old.slot_id)
            assert (await lib.bind(old.slot_id, old.file_id)).result.value == "done"
            with checked_entry("owner"):
                async with downloader_lane():
                    await lib.drive.rename(lib.folder(SEASON), "Mine")
            assert (await act(lib, "delete_rule", old.torrent.bangumi_id)).status
            await tick(lib)
            assert not trashed(lib, old.file_id)
            (op,) = await purges(lib)
            assert op.state is OpState.COMMITTED

    async def test_a_file_the_owner_took_out_holds_no_episode_of_another_card(self, ow):
        torrent, attempt = await ow.placed()
        (video,) = await ow.ledger(attempt)
        other, _ = await ow.placed("[B] Show - 05 [1080p].mkv", group="B")
        with checked_entry("owner"):
            personal = await _folder(ow, "/Personal")
            async with downloader_lane():
                await ow.drive.move(video.file_id, personal)
        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        row = await file_row(ow, video.file_id)
        assert (row.placement, row.slot_id, trashed(ow, video.file_id)) == (Placement.GONE, None, False)
        _, again = await ow.later(other, "[B] Show - 03 [1080p].mkv")
        await ow.tidy_attempt(again)
        (new,) = await ow.ledger(again)
        assert new.placement is Placement.OFFICIAL


async def _folder(ow, path: str) -> str:
    async with downloader_lane():
        return await ow.drive.ensure_folder(path)


class TestADownloadStillRunning:
    """C3: a download nobody wants any more ends with its files gone."""

    @pytest.mark.parametrize("name", ["delete_rule", "disable_rule"])
    async def test_what_it_brings_goes_once_it_ends(self, ow, name):
        torrent = await ow.torrent(EP3, length=700)
        attempt_id = await ow.call("submit", torrent.id)
        task = (await ow.attempt(attempt_id)).pikpak_task_id
        ow.drive.start_task(task)
        answer = await act(ow, name, torrent.bangumi_id)
        assert answer.status and "1 download is still running" in answer.msg_en and "1 个下载" in answer.msg_zh
        await tick(ow)
        file_id = ow.drive.finish_task(task, {EP3: (700, MKV)})
        mine = ow.drive.put_file((await ow.attempt(attempt_id)).inbox_folder_id, "mine.mkv", size=5, mime_type=MKV)
        await tick(ow)
        await tick(ow)
        assert trashed(ow, file_id) and not trashed(ow, mine)
        assert (await file_row(ow, file_id)).placement is Placement.TRASH
        assert (await ow.attempt(attempt_id)).state is AttemptState.COMPLETE

    async def test_one_that_fails_takes_what_it_recorded(self, ow):
        files = {"a/[A] Show - 03 [1080p].mkv": 700, "a/[A] Show - 04 [1080p].mkv": 701}
        torrent = await ow.torrent("pack", files)
        attempt_id = await ow.call("submit", torrent.id)
        task = (await ow.attempt(attempt_id)).pikpak_task_id
        ow.drive.finish_task(task, {"a/[A] Show - 03 [1080p].mkv": (700, MKV)}, root_name="pack")
        await ow.call("advance", attempt_id)
        (kept,) = await ow.ledger(attempt_id)
        ow.drive.fail_task(task)
        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        ow.clock.tick(minutes=20)
        await tick(ow)
        await tick(ow)
        assert (await ow.attempt(attempt_id)).state is AttemptState.FAILED
        assert trashed(ow, kept.file_id)

    async def test_one_with_no_manifest_needs_no_owner(self, ow):
        ow.fail_fetch = True
        torrent = await ow.torrent(EP3, length=700)
        attempt_id = await ow.call("submit", torrent.id)
        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        file_id = ow.drive.finish_task((await ow.attempt(attempt_id)).pikpak_task_id, {EP3: (700, MKV)})
        for _ in range(4):
            await tick(ow)
            ow.clock.tick(minutes=16)
        assert trashed(ow, file_id)

    @pytest.mark.parametrize("files", [True, False])
    async def test_one_never_sent_ends(self, ow, files):
        torrent = await ow.torrent(EP3, length=700)
        ow.drive.fail_next_write("refuse")
        attempt_id = await ow.call("submit", torrent.id)
        assert (await ow.attempt(attempt_id)).state is AttemptState.SUBMITTING
        assert (await act(ow, "delete_rule", torrent.bangumi_id, files)).status
        await tick(ow)
        assert (await ow.attempt(attempt_id)).state is AttemptState.ABANDONED
        assert not ow.drive.tasks

    async def test_one_whose_send_was_never_answered(self, ow):
        torrent = await ow.torrent(EP3, length=700)

        def lose_the_answer(call, _args):
            if call == "submit":
                ow.drive.fail_next_write("phantom")
        ow.drive.on_call = lose_the_answer
        attempt_id = await ow.call("submit", torrent.id)
        ow.drive.on_call = None
        assert (await ow.attempt(attempt_id)).state is AttemptState.SUBMITTING
        assert (await act(ow, "disable_rule", torrent.bangumi_id)).status
        (task,) = ow.drive.tasks.values()
        file_id = ow.drive.finish_task(task.task_id, {EP3: (700, MKV)})
        await tick(ow)
        await tick(ow)
        assert trashed(ow, file_id)

    async def test_one_that_never_ends_waits_under_needs_you(self, ow):
        torrent = await ow.torrent(EP3, length=700)
        attempt_id = await ow.call("submit", torrent.id)
        assert (await act(ow, "delete_rule", torrent.bangumi_id)).status
        assert (await ow.run(ledger_center, "attention", ow.session))["attempts"] == []
        await ow.session.execute(update(DownloadAttempt).values(created_at=datetime(2026, 12, 1)))
        await ow.session.commit()
        (item,) = (await ow.run(ledger_center, "attention", ow.session))["attempts"]
        assert (item["attempt_id"], item["unwanted"]) == (attempt_id, True) and "abandon" in item["actions"]

    async def test_a_wanted_again_torrent_waits_for_the_old_download_then_gets_its_own(self, ow):
        torrent = await ow.torrent(EP3, length=700)
        torrent.downloaded = True
        await ow.session.commit()
        first = await ow.call("submit", torrent.id)
        assert (await act(ow, "disable_rule", torrent.bangumi_id)).status
        assert (await enable(ow, torrent.bangumi_id)).status
        row = await ow.torrent_row(torrent.id)
        assert (row.downloaded, row.renamed_at) == (False, None)
        assert await ow.call("submit", torrent.id) is None
        old = ow.drive.finish_task((await ow.attempt(first)).pikpak_task_id, {EP3: (700, MKV)})
        await tick(ow)
        assert trashed(ow, old) and (await ow.torrent_row(torrent.id)).downloaded is False

        second = await ow.complete(torrent, {EP3: (700, MKV)})
        await ow.tidy_attempt(second)
        (new,) = await ow.ledger(second)
        assert new.placement is Placement.OFFICIAL and not trashed(ow, new.file_id)


class TestAnOpInFlight:
    """C4: no card goes while an op still moves one of its files."""

    @pytest.fixture
    async def placing(self, ow):
        torrent, attempt = await ow.single(EP3)
        ow.drive.move_lag = 99
        await ow.tidy_attempt(attempt)
        (op,) = await ow.ops()
        assert op.kind is OpKind.PLACE and op.state in (OpState.RUNNING, OpState.PLACED)
        ow.drive.move_lag = 0
        return torrent, attempt

    async def test_every_change_that_takes_the_card_or_its_files_waits(self, ow, placing):
        torrent, attempt = placing
        card = torrent.bangumi_id
        single, _ = await ow.single("[B] Show - 05 [1080p].mkv", group="B")
        other = single.bangumi_id
        feed = await feed_of(ow, card)
        ow.session.add(BangumiMergeHistory(
            winner_bangumi_id=card, loser_bangumi_id=other, loser_snapshot="{}", moved_torrent_ids="[]",
            merge_reason="t", merged_by="owner", merged_at=datetime(2026, 12, 10), dropped_torrents="[]"))
        await ow.session.commit()
        (history,) = [h.id for h in await ow.rows(BangumiMergeHistory)]
        writes = len(ow.drive.write_calls)

        for name, files in (("delete_rule", False), ("delete_rule", True), ("disable_rule", True)):
            answer = await act(ow, name, card, files)
            assert (answer.status_code, answer.error_type) == (409, "op_in_flight"), (name, files)
        with checked_entry("api: bury"), pytest.raises(download_removal.CardsHeld) as kept:
            async with download_removal.removing(ow.session, [card]):
                await bangumi_rules.bury_cards(ow.session, [card])
        assert kept.value.answer.error_type == "op_in_flight"
        shown = await shown_now(ow.session, feeds=[feed])
        await ow.session.commit()
        with checked_entry("api: feeds"):
            for files in (False, True):
                for refused in (rss_feeds.delete_feed(ow.session, feed, files, shown),
                                rss_feeds.delete_feeds(ow.session, [feed], files, shown)):
                    with pytest.raises(download_removal.CardsHeld) as held:
                        await refused
                    assert held.value.answer.error_type == "op_in_flight"
            with pytest.raises(RecreateRefused) as caught:
                await _recreate(ow, feed)
            assert (caught.value.status_code, caught.value.error_type) == (409, "op_in_flight")
            with pytest.raises(ValueError, match="op_in_flight"):
                await merge_and_commit(ow.session, winner_id=other, loser_id=card, merge_reason="t",
                                       merged_by="owner")
            with pytest.raises(ValueError, match="op_in_flight"):
                await undo_and_commit(ow.session, history_id=history, undone_by="owner")
        await ow.session.rollback()
        assert len(ow.drive.write_calls) == writes
        assert (await ow.session.get(Bangumi, card, populate_existing=True)).deleted is False

        (video,) = await ow.ledger(attempt)
        ow.drive.land_now(video.file_id)
        await ow.settle()
        assert (await file_row(ow, video.file_id)).placement is Placement.OFFICIAL
        assert (await act(ow, "delete_rule", card)).status and trashed(ow, video.file_id)

    async def test_disabling_and_keeping_the_files_does_not_wait(self, ow, placing):
        torrent, _ = placing
        assert (await act(ow, "disable_rule", torrent.bangumi_id, False)).status


async def _recreate(ow, feed: int):
    from module.models import BangumiCandidate
    from module.services.collector import FeedChoice, SubscribeItem

    choice = FeedChoice(feed, None, await shown_now(ow.session, feeds=[feed], change="recreate"))
    await ow.session.commit()
    item = SubscribeItem(BangumiCandidate(official_title="Show", season=1, rss_link="https://mikan.invalid/x"), [], [])
    return await SeasonCollectorService.subscribe(
        ow.session, MagicMock(), feed, [item], delete_files=True, partial=False, expect=choice)


class TestDisabledWithFilesThenEnabled:
    """P4 with PikPak, and the rows that stay as the owner left them."""

    async def test_the_episode_downloads_and_plays_again(self, ow):
        torrent, attempt = await ow.placed()
        await ow.session.execute(update(Torrent).values(downloaded=True))
        await ow.session.commit()
        assert (await act(ow, "disable_rule", torrent.bangumi_id)).status
        assert (await enable(ow, torrent.bangumi_id)).status
        row = await ow.torrent_row(torrent.id)
        assert (row.downloaded, row.renamed_at, row.rename_status) == (False, None, RenameStatus.PENDING)

        again = await ow.complete(torrent, {EP3: (700, MKV)})
        await tick(ow)
        assert ow.names(SEASON) == ["Show S01E03.mkv"]
        (new,) = await ow.ledger(again)
        assert new.placement is Placement.OFFICIAL and again != attempt
        assert (await ow.torrent_row(torrent.id)).renamed_at is not None

    async def test_what_the_owner_refused_or_replaced_stays_refused(self, ow):
        torrent, _ = await ow.placed()
        rejected, r = await ow.later(torrent, "[A] Show - 03 [720p].mkv")
        held, h = await ow.later(torrent, "[A] Show - 03 [2160p].mkv", size=720)
        for attempt in (r, h):
            await ow.tidy_attempt(attempt)
        slot = await ow.slot()
        for method, row in (("reject", rejected), ("keep", held)):
            (member,) = await ow.members(SlotMember.torrent_id == row.id)
            await ow.op(method, slot.id, member.id, None)
        excluded, e = await ow.later(torrent, "[A] Show - 04 [1080p].mkv", size=730)
        await ow.tidy_attempt(e)
        await ow.session.execute(update(Torrent).values(downloaded=True))
        await ow.session.execute(update(Torrent).where(Torrent.id == excluded.id).values(state=TorrentState.EXCLUDED))
        await ow.session.commit()

        assert (await act(ow, "disable_rule", torrent.bangumi_id)).status
        rows = {t.id: t.downloaded for t in await ow.rows(Torrent)}
        assert rows == {torrent.id: False, rejected.id: True, held.id: True, excluded.id: True}
        (member,) = await ow.members(SlotMember.torrent_id == rejected.id)
        assert member.disposition is MemberDisposition.REJECTED

    async def test_a_file_skipped_because_the_owner_moved_it_is_not_counted_as_there(self, ow):
        torrent, attempt = await ow.placed()
        (video,) = await ow.ledger(attempt)
        with checked_entry("owner"):
            personal = await _folder(ow, "/Personal")
            async with downloader_lane():
                await ow.drive.move(video.file_id, personal)
        answer = await act(ow, "disable_rule", torrent.bangumi_id)
        assert answer.status and "removed." not in answer.msg_en
        assert "1 file stays, because you moved it." in answer.msg_en and "移动过" in answer.msg_zh
        (op,) = await purges(ow)
        (step,) = await ow.steps(op.id)
        assert step.state is StepState.SKIPPED
        assert (await file_row(ow, video.file_id)).placement is Placement.GONE
        assert (await ow.slot()).active_member_id is None
        again = await ow.complete(torrent, {EP3: (700, MKV)})
        await tick(ow)
        assert (await ow.ledger(again))[0].placement is Placement.OFFICIAL


async def test_a_write_between_the_page_and_the_delete_deletes_nothing(ow):
    torrent, attempt = await ow.placed()
    stale: Shown = await shown_now(ow.session, cards=[torrent.bangumi_id])
    await ow.session.execute(update(Bangumi).values(filter="720p", version=Bangumi.version + 1))
    await ow.session.commit()
    with checked_entry("api: delete rule"):
        with pytest.raises(Exception, match="changed meanwhile"):
            await bangumi_rules.delete_rule(ow.session, torrent.bangumi_id, True, stale)
    await ow.session.rollback()
    assert not await purges(ow) and (await ow.ledger(attempt))[0].placement is Placement.OFFICIAL
