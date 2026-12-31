"""Removing qBittorrent downloads with a card: the card's change and the
removal are one decision, and whatever dies after it, two ticks end with the
torrents, the files and the rows agreeing (``services/download_removal.py``).

The real services and the real adapter run over ``FakeClient``; a tick is the
rename job."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from qbittorrentapi.exceptions import APIConnectionError
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.domain.episode_versions import HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    VersionSwap,
)
from module.domain.models.owed import DownloaderAdd, DownloaderRemoval
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.models import BangumiCandidate
from module.repositories.downloader_removal import FETCH_GRACE
from module.scheduler.jobs import rename, rss_refresh
from module.services import (
    bangumi_download,
    bangumi_rules,
    download_removal,
    rss_feeds,
    version_center,
)
from module.services.collector import SeasonCollectorService
from module.services.downloader import qbittorrent
from module.services.downloader.qbittorrent import QBittorrentDownloader
from tests.fake_qbittorrent import FakeClient
from tests.shown_helpers import season_shown, shown_of

LIBRARY = "/downloads/Bangumi"
SEASON = f"{LIBRARY}/Show/Season 1"
FEED = "https://mikan.invalid/RSS/Bangumi?bangumiId=1&subgroupid=2"
LOST = APIConnectionError("Read timed out.")


class Died(BaseException):
    """The process ends here."""


class Desk:
    """AutoBangumi with one qBittorrent; every action has a session of its own."""

    def __init__(self, sessions, client: FakeClient, qb: QBittorrentDownloader):
        self.sessions, self.client, self.qb = sessions, client, qb

    async def show(self, *episodes: int, title: str = "Show", group: str = "G", feed: bool = False) -> int:
        """A card whose episodes are downloaded and renamed; its ID."""
        async with self.sessions() as session:
            series = Series(canonical_title=title, normalized_title=title.lower(), season=1,
                            root_path=f"{LIBRARY}/{title}")
            session.add(series)
            source = RSSItem(url=FEED, name=title) if feed else None
            if source is not None:
                session.add(source)
            await session.flush()
            card = Bangumi(series_id=series.id, group_name=group, filter="", rss_link=FEED if feed else "",
                           rss_id=source.id if source is not None else None)
            session.add(card)
            await session.flush()
            for number in episodes:
                session.add(self.row(card.id, number, title=title, group=group))
            await session.commit()
            card_id = card.id
        await self.download()
        return card_id

    def row(self, card: int, episode: int, *, title: str = "Show", group: str = "G", version: str = "") -> Torrent:
        name = f"[{group}] {title} - {episode:02}{version} [1080p].mkv"
        url = f"https://example.test/{group}-{title}-{episode}{version}.torrent"
        return Torrent(bangumi_id=card, name=name, url=url, hash=self.client.serve(url, [(name, name.encode())]))

    async def add(self, row: Torrent) -> int:
        async with self.sessions() as session, serialized(session):
            session.add(row)
            await session.commit()
            return row.id

    async def refresh(self) -> None:
        async with self.sessions() as session:
            with checked_entry("scheduled: refresh"):
                await rss_refresh._trigger_downloads(session, self.qb)

    async def tick(self) -> None:
        with checked_entry("scheduled: rename"):
            await rename.rename_job()

    async def download(self) -> None:
        """What waits is sent and renamed, and it was sent long ago."""
        await self.refresh()
        await self.tick()
        qbittorrent._last_rename = float("-inf")
        await self.age()

    async def age(self) -> None:
        """What was sent was sent long ago."""
        async with self.sessions() as session:
            await session.execute(update(DownloaderAdd).values(may_arrive_until=datetime(2026, 1, 1)))
            await session.commit()

    async def act(self, name: str, card: int, files: bool = True):
        async with self.sessions() as session:
            shown = await shown_of(session, cards=[card])
            with checked_entry(f"api: {name}"):
                return await getattr(bangumi_rules, name)(session, card, files, shown)

    async def enable(self, card: int):
        async with self.sessions() as session:
            with checked_entry("api: enable"):
                return await bangumi_rules.enable_rule(session, card)

    async def delete_feed(self, card: int, files: bool = True):
        async with self.sessions() as session:
            rss_id = (await session.get(Bangumi, card)).rss_id
            shown = await shown_of(session, feeds=[rss_id])
            with checked_entry("api: feed"):
                return await rss_feeds.delete_feed(session, rss_id, files, shown)

    async def recreate(self, card: int, files: bool = True):
        """The feed's card built again, with "delete the files"; the feed
        still lists the same torrents."""
        async with self.sessions() as session:
            rss_id = (await session.get(Bangumi, card)).rss_id
            listed = [SimpleNamespace(name=t.name, url=t.url, homepage="", hash=t.hash)
                      for t in await self.rows(Torrent, Torrent.bangumi_id == card)]
            data = BangumiCandidate(official_title="Show", title_raw="Show", season=1, group_name="G", filter="",
                                    rss_link=FEED, rss_id=rss_id)
            shown = await season_shown(session, data)
            with patch("module.services.rss_engine.RequestContent") as content, checked_entry("api: re-create"):
                content.return_value.__enter__.return_value.get_torrents.return_value = listed
                return await SeasonCollectorService.subscribe_season(
                    session, self.qb, data, delete_files=files, shown=shown)

    async def download_again(self, torrent_id: int):
        async with self.sessions() as session:
            with checked_entry("api: download"):
                return await bangumi_download.redownload_torrent(session, torrent_id)

    async def keep_current(self, slot: int, member: int):
        async with self.sessions() as session:
            with checked_entry("api: keep current"):
                return await version_center.resolve_conflict(session, slot, "keep_current", member)

    async def left_files(self) -> list[dict]:
        """The files the page shows that stayed on the disk."""
        async with self.sessions() as session:
            return await download_removal.left_files(session)

    async def dismiss(self, info_hash: str):
        async with self.sessions() as session:
            with checked_entry("api: dismiss"):
                return await download_removal.dismiss_left_files(session, info_hash)

    async def conflicts(self) -> list[dict]:
        async with self.sessions() as session:
            return (await version_center.list_conflicts(session, None)).data["conflicts"]

    async def rows(self, model, *where) -> list:
        async with self.sessions() as session:
            return list((await session.execute(select(model).where(*where))).scalars())

    async def one(self, model, *where):
        (row,) = await self.rows(model, *where)
        return row

    def files(self, folder: str = SEASON) -> list[str]:
        self.client.settle()
        return sorted(p.removeprefix(f"{folder}/") for p in self.client.disk if p.startswith(f"{folder}/"))

    async def agree(self) -> None:
        """What the rows call downloaded is what qBittorrent holds, and the
        disk has the files of those torrents and no other."""
        assert await self.rows(DownloaderRemoval) == []
        rows = {t.hash for t in await self.rows(Torrent, Torrent.downloaded.is_(True))}
        assert rows == set(self.client.torrents)
        self.client.settle()
        assert set(self.client.disk) == {f"{t.folder}/{n}" for t in self.client.torrents.values() for n in t.names}


@pytest.fixture
async def desk(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'removal.db'}")
    event.listen(engine.sync_engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    client = FakeClient("5.1.4")
    with patch("module.services.downloader.qbittorrent.Client", return_value=client):
        qb = QBittorrentDownloader("http://qb", "u", "p", False)
    monkeypatch.setattr(settings.downloader, "type", "qbittorrent")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    for module in tuple(sys.modules.values()):
        if getattr(module, "__name__", "").startswith("module.") and hasattr(module, "create_downloader"):
            monkeypatch.setattr(module, "create_downloader", lambda _config: qb)
    monkeypatch.setattr(rename, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(rename, "_legacy_names_converged", True)
    yield Desk(sessions, client, qb)
    await engine.dispose()


@pytest.fixture
def fails(desk, monkeypatch):
    """``fails(method, error, landed=)``: the next call of the client's
    ``method`` raises, after it took effect or before; ``after``: the next one
    once that other method was called."""
    def fail(method: str, error: BaseException, *, landed: bool = False, after: str = "", times: int = 1) -> None:
        original, left = getattr(desk.client, method), [times]
        seen = [not after]
        if after:
            earlier = getattr(desk.client, after)

            def note(*args, **kwargs):
                seen[0] = True
                return earlier(*args, **kwargs)
            monkeypatch.setattr(desk.client, after, note)

        def call(*args, **kwargs):
            if not seen[0] or not left[0]:
                return original(*args, **kwargs)
            left[0] -= 1
            if landed:
                original(*args, **kwargs)
            raise error
        monkeypatch.setattr(desk.client, method, call)
    return fail


@pytest.fixture
def starts_again(monkeypatch):
    """AutoBangumi starts: the adapter knows what it knows as a new process."""
    def start() -> None:
        spec = importlib.util.spec_from_file_location(f"{qbittorrent.__name__}_started", qbittorrent.__file__)
        new = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, new)
        spec.loader.exec_module(new)
        for name in ("_last_rename", "_last_delete", "_known"):
            monkeypatch.setattr(qbittorrent, name, getattr(new, name))
    return start


@pytest.fixture
def slow(desk, monkeypatch):
    """The next call of the client's ``method`` takes longer than a request waits."""
    def _slow(method: str) -> None:
        monkeypatch.setattr(download_removal, "FINISH_NOW", 0.2, raising=False)
        original, first = getattr(desk.client, method), [True]

        def call(*args, **kwargs):
            if first[0]:
                first[0] = False
                time.sleep(0.6)
            return original(*args, **kwargs)
        monkeypatch.setattr(desk.client, method, call)
    return _slow


@pytest.fixture
def between(monkeypatch):
    """Another write lands after the turn that decided and before its removal runs."""
    def _between(module, write) -> None:
        finish = download_removal.finish_removal

        async def finish_after(session, downloader, owed):
            await write()
            return await finish(session, downloader, owed)
        monkeypatch.setattr(module, "finish_removal", finish_after)
    return _between


MOMENTS = {
    "the list is read": dict(method="torrents_info"),
    "the delete is sent": dict(method="torrents_delete"),
    "the delete took effect": dict(method="torrents_delete", landed=True),
    "the delete is read back": dict(method="torrents_info", after="torrents_delete"),
}
ACTIONS = ("delete", "disable", "delete the feed", "re-create")


async def do(desk: Desk, action: str, card: int):
    if action == "delete the feed":
        return await desk.delete_feed(card)
    if action == "re-create":
        return await desk.recreate(card)
    return await desk.act(f"{action}_rule", card)


class TestADeleteNobodyFinished:
    """P3 and P13: the files went first and the rows stayed."""

    @pytest.mark.parametrize("action", ACTIONS)
    @pytest.mark.parametrize("moment", MOMENTS)
    async def test_a_process_that_dies_leaves_the_rest_to_the_ticks(self, desk, fails, action, moment):
        card = await desk.show(1, 2, feed=True)
        fails(error=Died(), **MOMENTS[moment])
        with pytest.raises(Died):
            await do(desk, action, card)

        await desk.tick()
        await desk.tick()
        await desk.agree()
        assert desk.files() == []
        cards = {c.id: c.deleted for c in await desk.rows(Bangumi)}
        if action == "disable":
            assert cards == {card: True}
            assert not any(t.downloaded or t.renamed_at for t in await desk.rows(Torrent))
        else:
            assert card not in cards and len(cards) == (action == "re-create")

    @pytest.mark.parametrize("action", ["delete", "disable"])
    async def test_a_lost_answer_is_no_kept_file(self, desk, fails, action):
        card = await desk.show(1)
        fails("torrents_delete", LOST, landed=True)
        answer = await desk.act(f"{action}_rule", card)
        assert answer.status and "kept" not in answer.msg_en
        assert "has not confirmed yet that 1 torrent" in answer.msg_en and "还没有确认 1 个种子" in answer.msg_zh
        cards = await desk.rows(Bangumi, Bangumi.deleted.is_(False))
        assert cards == []
        await desk.tick()
        await desk.agree()

    async def test_a_batch_whose_delete_times_out_turns_every_card_off(self, desk, slow):
        cards = [await desk.show(1), await desk.show(1, title="Other")]
        slow("torrents_delete")
        async with desk.sessions() as session:
            shown = await shown_of(session, cards=cards)
            with checked_entry("api: disable many"):
                answer = await bangumi_rules.disable_rules(session, cards, True, shown)
        assert answer.status and "2 torrents" in answer.msg_en
        assert all(c.deleted for c in await desk.rows(Bangumi))
        await asyncio.sleep(0.6)
        await desk.tick()
        await desk.agree()
        assert desk.client.torrents == {}

    async def test_a_feed_delete_that_times_out_is_a_done_delete(self, desk, slow):
        card = await desk.show(1, feed=True)
        slow("torrents_delete")
        left = await desk.delete_feed(card)
        assert left is not None and left.torrents == 1
        assert await desk.rows(Bangumi) == [] and await desk.rows(RSSItem) == []
        await asyncio.sleep(0.6)
        await desk.tick()
        await desk.agree()

    async def test_files_that_stay_on_the_disk_are_deleted_until_they_are_gone(self, desk, fails):
        card = await desk.show(1)
        fails("torrents_delete", LOST, times=3)
        assert (await desk.act("delete_rule", card)).status
        await desk.tick()
        assert len(await desk.rows(DownloaderRemoval)) == 1 and desk.files() != []
        await desk.tick()
        await desk.tick()
        await desk.agree()

    async def test_the_answer_of_a_finished_delete_says_so(self, desk):
        card = await desk.show(1, 2)
        answer = await desk.act("delete_rule", card)
        assert answer.msg_en == "Delete rule for Show. The downloads are removed."
        await desk.agree()


class TestWhatAnotherCardHas:
    async def test_a_torrent_two_cards_have_stays_until_the_last_goes(self, desk):
        first, second = await desk.show(1), await desk.show(title="Other")
        (mine,) = await desk.rows(Torrent)
        await desk.add(Torrent(bangumi_id=second, name=mine.name, url=mine.url, hash=mine.hash, downloaded=True))

        assert (await desk.act("delete_rule", first)).status
        assert set(desk.client.torrents) == {mine.hash} and desk.files() == ["Show S01E01.mkv"]
        assert await desk.rows(DownloaderRemoval) == []

        assert (await desk.act("delete_rule", second)).status
        await desk.agree()
        assert desk.client.torrents == {}

    async def waiting(self, desk, *, arrived: bool = True) -> tuple[int, int, Torrent]:
        """Two shows: the first card has a release, or sent it, and the other
        one waits to send the same."""
        second = await desk.show(title="Other")
        first = await desk.show(*([1] if arrived else []), feed=True)
        if not arrived:
            row = desk.row(first, 1)
            self.served = desk.client.served.pop(row.url)
            await desk.add(row)
            await desk.refresh()
        mine = await desk.one(Torrent)
        await desk.add(Torrent(bangumi_id=second, name=mine.name, url=mine.url, hash=mine.hash))
        return first, second, mine

    async def lands(self, desk, torrent: Torrent) -> None:
        desk.client.served[torrent.url] = self.served
        desk.client.hold(torrent.url, SEASON)

    @pytest.mark.parametrize("action", ["delete", "disable", "delete the feed"])
    async def test_a_card_that_only_waits_for_it_has_it_once_the_other_goes(self, desk, action):
        """Deleted before the refresh that would have found it held, it left
        the torrent to nobody."""
        first, second, mine = await self.waiting(desk)
        answer = await do(desk, action, first)
        words = answer.words()[0] if action == "delete the feed" else answer.msg_en
        assert "another card has it too" in words
        assert (await desk.one(Torrent, Torrent.bangumi_id == second)).downloaded
        assert set(desk.client.torrents) == {mine.hash}

        answer = await desk.act("delete_rule", second)
        assert answer.msg_en.endswith("The downloads are removed.")
        await desk.agree()
        assert desk.client.torrents == {} and desk.client.disk == {}

    async def test_it_goes_to_the_folder_of_the_card_that_has_it_now(self, desk):
        first, second, mine = await self.waiting(desk)
        assert (await desk.act("disable_rule", first)).status
        await desk.tick()
        await desk.tick()
        assert desk.files() == [] and desk.files(f"{LIBRARY}/Other/Season 1") == ["Show S01E01.mkv"]
        row = await desk.one(Torrent, Torrent.bangumi_id == second)
        assert (row.rename_status, row.pikpak_cloud_path) == (RenameStatus.DONE, f"{LIBRARY}/Other/Season 1")
        assert not (await desk.one(Torrent, Torrent.bangumi_id == first)).downloaded

    @pytest.mark.parametrize("action", ["delete", "delete, files kept", "disable", "leave out"])
    @pytest.mark.parametrize("then", ["the other goes too", "the other stays"])
    async def test_one_on_its_way_arrives_for_the_card_that_waits(self, desk, action, then):
        first, second, mine = await self.waiting(desk, arrived=False)
        if action == "leave out":
            async with desk.sessions() as session, serialized(session):
                await download_removal.leave_out(session, [mine.hash], first, rss_id=None)
                await session.commit()
        elif action == "delete, files kept":
            assert (await desk.act("delete_rule", first, files=False)).status
        else:
            assert (await do(desk, action, first)).status
        if then == "the other goes too":
            answer = await desk.act("delete_rule", second)
            assert "may still arrive" in answer.msg_en
        await self.lands(desk, mine)
        await desk.tick()
        await desk.tick()
        if then == "the other goes too":
            assert desk.client.torrents == {} and desk.client.disk == {}
        else:
            assert desk.files(f"{LIBRARY}/Other/Season 1") == ["Show S01E01.mkv"]
            assert (await desk.one(Torrent, Torrent.bangumi_id == second)).downloaded

    async def test_one_put_away_in_a_card_is_the_other_ones_alone(self, desk, monkeypatch):
        monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")
        first = await desk.show(1)
        await desk.add(desk.row(first, 1, group="Other"))
        await desk.refresh()
        qbittorrent._last_rename = float("-inf")
        await desk.tick()
        member = await desk.one(SlotMember, SlotMember.hold_reason == HoldReason.OTHER_GROUP)
        mine = await desk.one(Torrent, Torrent.id == member.torrent_id)
        second = await desk.show(title="Else")
        await desk.add(Torrent(bangumi_id=second, name=mine.name, url=mine.url, hash=mine.hash))

        assert (await desk.keep_current(member.slot_id, member.id)).data["removal"] == "shared"
        assert mine.hash in desk.client.torrents
        assert (await desk.act("delete_rule", second)).msg_en.endswith("The downloads are removed.")
        assert mine.hash not in desk.client.torrents and desk.files() == ["Show S01E01.mkv"]

    async def test_one_put_away_and_gone_is_not_handed_to_a_card_that_waits(self, desk, monkeypatch):
        """The first card's row says downloaded so that nothing sends it again."""
        monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")
        second = await desk.show(title="Else")
        first = await desk.show(1)
        await desk.add(desk.row(first, 1, group="Other"))
        await desk.refresh()
        qbittorrent._last_rename = float("-inf")
        await desk.tick()
        member = await desk.one(SlotMember, SlotMember.hold_reason == HoldReason.OTHER_GROUP)
        gone = await desk.one(Torrent, Torrent.id == member.torrent_id)
        assert (await desk.keep_current(member.slot_id, member.id)).data["removal"] == "done"
        await desk.add(Torrent(bangumi_id=second, name=gone.name, url=gone.url, hash=gone.hash))

        assert (await desk.act("delete_rule", first)).status
        assert not (await desk.one(Torrent)).downloaded
        await desk.refresh()
        assert (await desk.one(Torrent)).downloaded and set(desk.client.torrents) == {gone.hash}

    async def test_a_card_that_takes_the_torrent_before_the_removal_ran_downloads_it_again(self, desk, between):
        card, other = await desk.show(1), await desk.show(title="Other")
        (old,) = await desk.rows(Torrent)

        async def another_card_takes_it():
            await desk.add(Torrent(bangumi_id=other, name=old.name, url=old.url, hash=old.hash))
            await desk.refresh()
        between(bangumi_rules, another_card_takes_it)

        assert (await desk.act("delete_rule", card)).status
        await desk.tick()
        await desk.agree()
        assert len(desk.files(f"{LIBRARY}/Other/Season 1")) == 1 and desk.files() == []


    async def test_what_the_owner_takes_over_during_the_delete_keeps_a_file_it_shares(self, desk, monkeypatch):
        """Two torrents of the card name one file, and only one of them has
        it. The owner makes that one their own right before the delete: it
        stayed, and its file went with the other one."""
        card = await desk.show()
        empty, whole = desk.row(card, 1), desk.row(card, 2)
        whole.hash = desk.client.serve(whole.url, [(empty.name, b"theirs")])
        for row in (empty, whole):
            row.downloaded = True
            await desk.add(row)
        desk.client.hold(whole.url, "/elsewhere")
        desk.client.hold(empty.url, "/elsewhere", progress=0)
        delete = desk.qb.torrents_delete

        async def taken_over(*args):
            desk.client.torrents_set_category("Mine", whole.hash)
            return await delete(*args)

        monkeypatch.setattr(desk.qb, "torrents_delete", taken_over)
        assert (await desk.act("delete_rule", card)).status
        await desk.tick()
        assert list(desk.client.torrents) == [whole.hash] and desk.files("/elsewhere") == [empty.name]


class TestDisabledThenEnabled:
    """P4: the episodes counted as done and never came back."""

    async def test_the_show_downloads_again(self, desk):
        card = await desk.show(1, 2)
        assert (await desk.act("disable_rule", card)).status
        assert desk.files() == [] and desk.client.torrents == {}
        assert (await desk.enable(card)).status
        await desk.download()
        assert desk.files() == ["Show S01E01.mkv", "Show S01E02.mkv"]
        assert all(t.downloaded and t.renamed_at for t in await desk.rows(Torrent))
        await desk.agree()

    async def test_an_enable_before_the_removal_ran_keeps_the_new_download(self, desk, between):
        card = await desk.show(1)

        async def enabled_and_sent():
            assert (await desk.enable(card)).status
            await desk.refresh()
        between(bangumi_rules, enabled_and_sent)

        assert (await desk.act("disable_rule", card)).status
        await desk.tick()
        assert desk.files() == ["Show S01E01.mkv"]
        await desk.agree()

    async def test_a_removal_that_cannot_run_holds_the_new_download_back(self, desk, fails):
        card = await desk.show(1)
        fails("torrents_delete", LOST, times=2)
        assert (await desk.act("disable_rule", card)).status
        assert (await desk.enable(card)).status
        await desk.refresh()
        assert not (await desk.one(Torrent)).downloaded
        await desk.download()
        assert desk.files() == ["Show S01E01.mkv"]
        await desk.agree()

    async def test_a_disable_that_keeps_the_files_queues_nothing(self, desk):
        card = await desk.show(1)
        assert (await desk.act("disable_rule", card, files=False)).status
        row = await desk.one(Torrent)
        assert row.downloaded and row.renamed_at and desk.files() == ["Show S01E01.mkv"]

    async def test_only_the_release_in_use_comes_back(self, desk):
        card = await desk.show(1)
        in_use = await desk.one(Torrent)
        await desk.add(desk.row(card, 1, version="v2"))
        await desk.download()
        deselected = desk.row(card, 2)
        deselected.state = TorrentState.EXCLUDED
        deselected.downloaded = True
        await desk.add(deselected)
        assert len(await desk.rows(SlotMember)) == 2

        assert (await desk.act("disable_rule", card)).status
        assert desk.client.torrents == {}
        waiting = [t.id for t in await desk.rows(Torrent, Torrent.downloaded.is_(False))]
        assert waiting == [in_use.id]


class TestDownloadAgain:
    """P5: the old task went first, then the new one may not come."""

    async def test_a_refused_add_is_sent_again_by_the_refresh(self, desk, monkeypatch):
        await desk.show(1)
        torrent = await desk.one(Torrent)
        add = desk.client.torrents_add
        monkeypatch.setattr(desk.client, "torrents_add", lambda **_: "Fails.")
        answer = await desk.download_again(torrent.id)
        assert answer.status_code == 502 and "old files go" in answer.msg_en and "旧文件会被删除" in answer.msg_zh
        assert not (await desk.one(Torrent)).downloaded and desk.files() == []

        monkeypatch.setattr(desk.client, "torrents_add", add)
        await desk.download()
        assert desk.files() == ["Show S01E01.mkv"]
        await desk.agree()

    @pytest.mark.parametrize("moment", [
        *MOMENTS.values(),
        dict(method="torrents_add"),
        dict(method="torrents_add", landed=True),
    ], ids=[*MOMENTS, "the add is sent", "the add took effect"])
    async def test_a_process_that_dies_on_the_way_downloads_it_after_all(self, desk, fails, moment):
        await desk.show(1)
        torrent = await desk.one(Torrent)
        fails(error=Died(), **moment)
        with pytest.raises(Died):
            await desk.download_again(torrent.id)
        await desk.tick()
        await desk.age()  # a send that died before the add does not come any more
        await desk.download()
        assert desk.files() == ["Show S01E01.mkv"]
        await desk.agree()

    async def test_a_version_that_was_put_away_can_be_picked_again(self, desk):
        await desk.show(1)
        torrent = await desk.one(Torrent)
        async with desk.sessions() as session:
            await session.execute(update(Torrent).values(
                rename_status=RenameStatus.CONFLICT, rename_conflict_target="Show S01E01.mkv"))
            await session.execute(update(SlotMember).values(file_state=MemberFileState.TRASHED))
            await session.commit()
        assert (await desk.download_again(torrent.id)).status
        await desk.download()
        row, member = await desk.one(Torrent), await desk.one(SlotMember)
        assert row.rename_status is RenameStatus.DONE and row.renamed_at
        assert MemberFileState(member.file_state) is MemberFileState.READY


    @pytest.mark.parametrize("version", ["4.6.7", "5.1.4"])
    async def test_a_delete_from_before_a_restart_never_takes_the_new_download(
        self, desk, fails, starts_again, version
    ):
        """qBittorrent deletes the files a moment after it answers, and before
        5.0 it cannot show that they are still there."""
        desk.client.version = version
        card = await desk.show()
        row = desk.row(card, 1)
        await desk.add(row)
        await desk.refresh()
        fails("torrents_delete", Died(), landed=True)
        with pytest.raises(Died):
            await desk.download_again(row.id)
        starts_again()
        await desk.refresh()
        assert desk.files() == [row.name] and row.hash in desk.client.torrents


class TestRecreate:
    """P13: the old tasks went, then the cards could not be replaced."""

    async def test_the_new_card_downloads_what_the_old_one_had(self, desk):
        card = await desk.show(1, 2, feed=True)
        answer = await desk.recreate(card)
        assert answer.status, answer
        await desk.tick()
        assert (await desk.one(Bangumi)).id != card
        assert desk.files() == ["Show S01E01.mkv", "Show S01E02.mkv"]
        await desk.agree()

    async def test_a_delete_that_fails_never_brings_the_old_card_back(self, desk, fails):
        card = await desk.show(1, feed=True)
        fails("torrents_delete", LOST, times=2)
        answer = await desk.recreate(card)
        assert "has not confirmed yet" in answer.msg_en and "kept" not in answer.msg_en
        assert (await desk.one(Bangumi)).id != card
        await desk.tick()
        await desk.download()
        assert not await desk.rows(DownloaderRemoval)
        await desk.agree()


class TestAFetchThatEndsLate:
    """Up to 5.1 qBittorrent answers an add before it fetched the URL."""

    async def test_a_torrent_that_comes_after_its_delete_goes_too(self, desk):
        card = await desk.show(title="Show")
        row = desk.row(card, 1)
        url, served = row.url, desk.client.served.pop(row.url)
        await desk.add(row)
        await desk.refresh()
        sent = await desk.one(Torrent)
        assert (sent.downloaded, sent.state) == (False, TorrentState.DOWNLOADING) and desk.client.torrents == {}

        assert (await desk.act("delete_rule", card)).status
        assert len(await desk.rows(DownloaderRemoval)) == 1
        desk.client.served[url] = served
        desk.client.hold(url, SEASON)
        await desk.tick()
        await desk.agree()
        assert desk.client.torrents == {}

    async def test_one_that_comes_right_after_it_was_read_gone_goes_too(self, desk, monkeypatch):
        card = await desk.show(title="Show")
        row = desk.row(card, 1)
        url, served = row.url, desk.client.served.pop(row.url)
        await desk.add(row)
        await desk.refresh()
        look, now = desk.qb.held, download_removal.utc_now

        async def then_it_comes(*args, **kwargs):
            """The last moment a fetch may end passes before the answer is used."""
            there = await look(*args, **kwargs)
            if url not in desk.client.served:
                desk.client.served[url] = served
                desk.client.hold(url, SEASON)
            monkeypatch.setattr(download_removal, "utc_now", lambda: now() + FETCH_GRACE)
            return there

        monkeypatch.setattr(desk.qb, "held", then_it_comes)
        assert (await desk.act("delete_rule", card)).status
        await desk.tick()
        await desk.agree()
        assert desk.client.torrents == {}

    async def test_nothing_waits_for_a_fetch_that_can_no_longer_come(self, desk):
        card = await desk.show(1)
        desk.client.torrents.clear()
        desk.client.disk.clear()
        assert (await desk.act("delete_rule", card)).status
        assert await desk.rows(DownloaderRemoval) == []

    async def test_a_torrent_the_owner_adds_later_is_not_deleted(self, desk):
        card = await desk.show(1)
        torrent = await desk.one(Torrent)
        assert (await desk.act("delete_rule", card)).status
        desk.client.hold(torrent.url, "/downloads/mine")
        await desk.tick()
        assert set(desk.client.torrents) == {torrent.hash}


KEPT = "Show S01E01.mkv"
RIVAL = "[Other] Show - 01 [1080p].mkv"


class TestKeepCurrent:
    """P17: "keep the current one" deleted the file first. With the answer
    lost it said nothing was removed, and every later press was refused."""

    @pytest.fixture(autouse=True)
    def deletes(self, monkeypatch):
        monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")

    async def held(self, desk) -> tuple[int, SlotMember]:
        """An episode in use, and another group's release of it that waits
        for the owner; the card and that release."""
        card = await desk.show(1)
        await desk.add(desk.row(card, 1, group="Other"))
        await desk.refresh()
        qbittorrent._last_rename = float("-inf")
        await desk.tick()
        member = await desk.one(SlotMember, SlotMember.hold_reason == HoldReason.OTHER_GROUP)
        assert desk.files() == [KEPT, RIVAL]
        return card, member

    async def settled(self, desk, member: SlotMember) -> None:
        """Only the release put away is gone, nothing is owed, nothing waits."""
        assert desk.files() == [KEPT]
        assert await desk.rows(DownloaderRemoval) == [] and await desk.conflicts() == []
        now = await desk.one(SlotMember, SlotMember.id == member.id)
        assert now.hold_reason is None and now.file_gone
        slot = await desk.one(EpisodeSlot)
        assert slot.active_member_id not in (None, member.id)
        assert await desk.rows(VersionSwap) == []

    async def test_only_the_release_that_waited_goes(self, desk):
        _, member = await self.held(desk)
        answer = await desk.keep_current(member.slot_id, member.id)
        assert answer.status_code == 200 and answer.data["removal"] == "done"
        assert RIVAL in answer.msg_en and RIVAL in answer.msg_zh
        await self.settled(desk, member)

    async def test_a_lost_answer_is_finished_by_the_ticks(self, desk, fails):
        _, member = await self.held(desk)
        fails("torrents_delete", LOST, landed=True)
        answer = await desk.keep_current(member.slot_id, member.id)
        assert answer.status_code == 200 and answer.data["removal"] == "pending"
        assert "nothing was removed" not in answer.msg_en
        assert "has not confirmed yet" in answer.msg_en and "还没有确认" in answer.msg_zh
        assert await desk.conflicts() == []
        await desk.tick()
        await desk.tick()
        await self.settled(desk, member)

    async def test_an_answer_that_takes_too_long_is_finished_by_the_ticks(self, desk, slow):
        _, member = await self.held(desk)
        slow("torrents_delete")
        answer = await desk.keep_current(member.slot_id, member.id)
        assert answer.status_code == 200 and answer.data["removal"] == "pending"
        await asyncio.sleep(0.6)
        await desk.tick()
        await desk.tick()
        await self.settled(desk, member)

    @pytest.mark.parametrize("moment", [
        dict(method="torrents_delete"),
        dict(method="torrents_delete", landed=True),
        dict(method="torrents_info", after="torrents_delete"),
    ], ids=["the delete is sent", "the delete took effect", "the delete is read back"])
    async def test_a_process_that_dies_after_the_turn_is_finished_by_the_ticks(self, desk, fails, moment):
        _, member = await self.held(desk)
        fails(error=Died(), **moment)
        with pytest.raises(Died):
            await desk.keep_current(member.slot_id, member.id)
        await desk.tick()
        await desk.tick()
        await self.settled(desk, member)

    @pytest.mark.parametrize("error", [LOST, Died()], ids=["no answer", "dies"])
    async def test_before_the_turn_nothing_is_changed_and_it_can_be_pressed_again(self, desk, fails, error):
        _, member = await self.held(desk)
        fails("torrents_info", error)
        if isinstance(error, Died):
            with pytest.raises(Died):
                await desk.keep_current(member.slot_id, member.id)
        else:
            answer = await desk.keep_current(member.slot_id, member.id)
            assert answer.status_code == 502 and "nothing was changed" in answer.msg_en
        assert len(await desk.conflicts()) == 1 and desk.files() == [KEPT, RIVAL]
        assert await desk.rows(DownloaderRemoval) == []
        assert (await desk.keep_current(member.slot_id, member.id)).status_code == 200
        await self.settled(desk, member)

    async def test_pressing_it_again_is_harmless(self, desk, fails):
        _, member = await self.held(desk)
        fails("torrents_delete", LOST, landed=True)
        assert (await desk.keep_current(member.slot_id, member.id)).data["removal"] == "pending"
        again = await desk.keep_current(member.slot_id, member.id)
        assert again.status_code == 200 and again.data["removal"] == "done"
        await self.settled(desk, member)
        assert (await desk.keep_current(member.slot_id, member.id)).status_code == 200
        await self.settled(desk, member)

    async def test_a_file_an_older_press_already_deleted_no_longer_blocks_it(self, desk):
        """What P17 left behind: the file gone, the hold still there."""
        _, member = await self.held(desk)
        torrent = await desk.one(Torrent, Torrent.id == member.torrent_id)
        desk.client.torrents_delete(delete_files=True, torrent_hashes=[torrent.hash])
        desk.files()
        answer = await desk.keep_current(member.slot_id, member.id)
        assert answer.status_code == 200 and answer.data["removal"] == "absent"
        await self.settled(desk, member)

    async def test_what_another_card_has_too_is_not_deleted(self, desk):
        _, member = await self.held(desk)
        mine = await desk.one(Torrent, Torrent.id == member.torrent_id)
        other = await desk.show(title="Else")
        await desk.add(Torrent(bangumi_id=other, name=mine.name, url=mine.url, hash=mine.hash, downloaded=True,
                               rename_status=RenameStatus.CONFLICT, rename_error="shared"))
        answer = await desk.keep_current(member.slot_id, member.id)
        assert answer.status_code == 200 and answer.data["removal"] == "shared"
        assert "Another card" in answer.msg_en and "另一张卡片" in answer.msg_zh
        assert await desk.conflicts() == [] and await desk.rows(DownloaderRemoval) == []
        # It is that card's from now on: named and in the folder of its show.
        for _ in range(3):
            qbittorrent._last_rename = float("-inf")
            await desk.tick()
        assert desk.client.torrents[mine.hash].folder == "/downloads/Bangumi/Else/Season 1"
        assert (await desk.one(Torrent, Torrent.bangumi_id == other, Torrent.hash == mine.hash)
                ).rename_status is RenameStatus.DONE
        assert desk.files() == [KEPT] and await desk.conflicts() == []

    async def test_a_release_whose_file_is_the_episode_in_use_is_kept(self, desk):
        """Up to 5.1 a rename onto a taken name left two torrents with one
        file: deleting either takes the episode."""
        _, member = await self.held(desk)
        torrent = await desk.one(Torrent, Torrent.id == member.torrent_id)
        desk.client.torrents[torrent.hash].names = [KEPT]
        answer = await desk.keep_current(member.slot_id, member.id)
        assert answer.status_code == 409 and answer.error_type == "retire_refused"
        assert "nothing was changed" in answer.msg_en and "没有改动" in answer.msg_zh
        assert KEPT in desk.files() and len(await desk.conflicts()) == 1
        assert await desk.rows(DownloaderRemoval) == []

    async def test_a_download_with_other_episodes_in_it_is_kept(self, desk):
        _, member = await self.held(desk)
        torrent = await desk.one(Torrent, Torrent.id == member.torrent_id)
        held = desk.client.torrents[torrent.hash]
        held.names, held.sizes = [RIVAL, "[Other] Show - 02 [1080p].mkv"], [1, 1]
        answer = await desk.keep_current(member.slot_id, member.id)
        assert answer.status_code == 409 and answer.error_type == "retire_refused"
        assert torrent.hash in desk.client.torrents and len(await desk.conflicts()) == 1

    async def test_an_answer_given_meanwhile_wins(self, desk, monkeypatch):
        """Between the look at qBittorrent and the turn the owner kept both."""
        _, member = await self.held(desk)
        look = desk.qb.held

        async def and_keeps_both(hashes, put_in):
            found = await look(hashes, put_in)
            async with desk.sessions() as session:
                await version_center.resolve_conflict(session, member.slot_id, "keep_both", member.id)
            return found
        monkeypatch.setattr(desk.qb, "held", and_keeps_both)
        assert (await desk.keep_current(member.slot_id, member.id)).status_code == 422
        assert desk.files() == [KEPT, RIVAL] and await desk.rows(DownloaderRemoval) == []

    @pytest.mark.parametrize("status", [RenameStatus.PENDING, RenameStatus.ERROR, RenameStatus.CONFLICT])
    async def test_the_settle_and_a_swap_leave_what_is_on_its_way_out_alone(self, desk, fails, status):
        """The newest release of the line in use, put away while qBittorrent
        does not delete: nothing renames it or switches to it."""
        card = await desk.show(1)
        await desk.add(desk.row(card, 1, version="v2"))
        await desk.refresh()
        fails("torrents_delete", LOST, times=3)
        async with desk.sessions() as session, serialized(session):
            in_use = (await session.execute(select(SlotMember))).scalar_one()
            row = (await session.execute(select(Torrent).where(Torrent.id != in_use.torrent_id))).scalar_one()
            row.rename_status = status
            member = SlotMember(
                slot_id=in_use.slot_id, torrent_id=row.id, file_path="", release_version=2, version_marked=True,
                title_key=in_use.title_key, episode_token=in_use.episode_token, group_key=in_use.group_key,
                shape=in_use.shape, file_state=MemberFileState.READY, hold_reason=HoldReason.SIZE_ANOMALY,
                first_seen_at=datetime(2026, 1, 2))
            session.add(member)
            await session.commit()
        assert (await desk.keep_current(member.slot_id, member.id)).data["removal"] == "pending"
        await desk.tick()
        assert len(await desk.rows(DownloaderRemoval)) == 1
        assert desk.files() == [KEPT, "[G] Show - 01v2 [1080p].mkv"] and await desk.rows(VersionSwap) == []
        await desk.tick()
        await desk.tick()
        await self.settled(desk, member)
