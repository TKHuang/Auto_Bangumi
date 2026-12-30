"""U4 wiring: with PikPak every download goes to the inbox and the rename
job's tick is the ledger's; qBittorrent keeps its paths."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.domain.inbox_paths import InboxPathError
from module.domain.ledger_states import AttemptState, OpState, Placement
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, TorrentState
from module.models import BangumiCandidate
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs import rss_refresh
from module.services import bangumi_download, download_submit
from module.services.collector import SeasonCollectorService, SubscribeItem
from module.services.ledger_runtime import ledger_enabled, ledger_tick
from tests.fake_drive import Crash
from tests.inbox_helpers import LIBRARY, ledger_session, torrent_bytes
from tests.shown_helpers import page_choice
from tests.test_services.test_downloader_removal import Died
from tests.test_services.test_submit_rows_first import listing
from tests.tidy_helpers import SEASON, Tidier

EP = "[A] Show - 05 [1080p].mkv"
CONFIG = SimpleNamespace(downloader=SimpleNamespace(type="pikpak", path=LIBRARY, inbox_path=None),
                         notification=SimpleNamespace(enable=False))


@pytest.fixture
async def td(tmp_path):
    async with ledger_session(tmp_path / "wiring.db") as session:
        yield Tidier(session)


@pytest.fixture
def pikpak(monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")


def test_only_pikpak_goes_through_the_ledger():
    assert ledger_enabled(CONFIG)
    assert not ledger_enabled(SimpleNamespace(downloader=SimpleNamespace(type="qbittorrent")))


class TestRefreshSubmitsToTheInbox:
    async def test_a_downloadable_torrent_goes_to_its_own_inbox_folder_once(self, td, pikpak, monkeypatch):
        monkeypatch.setattr(rss_refresh, "inbox_service", lambda session, config: td.service)
        torrent = await td.torrent(EP, length=700)
        downloader = MagicMock()
        with checked_entry("refresh"):
            await rss_refresh._trigger_downloads(td.session, downloader)
            await rss_refresh._trigger_downloads(td.session, downloader)
        (attempt,) = await td.attempts()
        assert attempt.torrent_id == torrent.id and attempt.state is AttemptState.DOWNLOADING
        assert td.drive.path_of(attempt.inbox_folder_id) == f"/Bangumi-dev-inbox/a/{attempt.id}"
        assert [name for name, _ in td.drive.write_calls].count("submit") == 1
        row = await td.torrent_row(torrent.id)
        assert row.downloaded and row.pikpak_cloud_path == "Bangumi-dev/Show/Season 1"
        assert downloader.method_calls == []

    async def test_a_torrent_whose_submit_crashed_before_its_row_was_marked_is_only_marked(
            self, td, pikpak, monkeypatch):
        monkeypatch.setattr(rss_refresh, "inbox_service", lambda session, config: td.service)
        torrent = await td.torrent(EP, length=700)
        await td.call("submit", torrent.id)
        with checked_entry("refresh"):
            await rss_refresh._trigger_downloads(td.session, MagicMock())
        assert len(await td.attempts()) == 1 and (await td.torrent_row(torrent.id)).downloaded

    async def test_an_inbox_inside_the_library_submits_nothing(self, td, pikpak, monkeypatch):
        def refuse(session, config):
            raise InboxPathError("the inbox /Bangumi-dev/x is the library or inside it")

        monkeypatch.setattr(rss_refresh, "inbox_service", refuse)
        torrent = await td.torrent(EP, length=700)
        with checked_entry("refresh"):
            await rss_refresh._trigger_downloads(td.session, MagicMock())
        assert await td.attempts() == [] and not (await td.torrent_row(torrent.id)).downloaded


class TestOtherSubmitsWaitForTheRefresh:
    async def test_pikpak_submit_sends_nothing_and_marks_nothing(self, td, pikpak):
        torrent = await td.torrent(EP, length=700)
        downloader = MagicMock()
        downloader.add_torrents = AsyncMock(return_value=True)
        result = await download_submit.send(td.session, downloader, [torrent.id])
        assert result.waiting == {torrent.id}
        downloader.add_torrents.assert_not_awaited()
        assert not (await td.torrent_row(torrent.id)).downloaded

    async def test_qbittorrent_submit_still_adds_torrents(self, td, monkeypatch):
        monkeypatch.setattr(settings.downloader, "type", "qbittorrent")
        torrent = await td.torrent(EP, length=700)
        downloader = MagicMock()
        downloader.add_torrents = AsyncMock(return_value=True)
        downloader.held_hashes = AsyncMock(return_value=set())
        result = await download_submit.send(td.session, downloader, [torrent.id])
        assert result.waiting == set()
        downloader.add_torrents.assert_awaited_once()

    @pytest.mark.parametrize("calls, state", [
        *((calls, AttemptState.DOWNLOADING) for calls in range(4)),
        # The send itself: the inbox never sends again what may have arrived.
        (4, AttemptState.FAILED),
    ])
    async def test_a_row_on_its_way_to_qbittorrent_goes_to_pikpak_after_a_switch(
            self, td, pikpak, monkeypatch, calls, state):
        """The refresh sends it; ``calls``: the process dies after that many
        calls of the cloud."""
        torrent = await td.torrent(EP, length=700)
        async with serialized(td.session):
            await TorrentRepository(td.session).mark_sending([torrent.id], "/downloads/Show/Season 1")
            await td.session.commit()
        monkeypatch.setattr(rss_refresh, "inbox_service", lambda session, config: td.service)

        async def refresh():
            with checked_entry("refresh"):
                await rss_refresh._trigger_downloads(td.session, MagicMock())

        if calls:
            td.drive.crash_after(calls)
            try:
                await refresh()
            except Crash:
                await td.session.rollback()
            td.drive._crash_in = None
        for _ in range(2):
            await refresh()
            with checked_entry("rename"):
                await ledger_tick(td.session, CONFIG, td.drive)

        row = await td.torrent_row(torrent.id)
        assert row.downloaded and row.state is not TorrentState.DOWNLOADING
        (attempt,) = await td.attempts()
        assert attempt.torrent_id == torrent.id and attempt.state is state


@pytest.mark.parametrize("ends", [Died(), TimeoutError()], ids=["dies", "times out"])
class TestAFirstReadCutShort:
    """With PikPak, a card saved while its own feed gave no answer: the
    refresh reads that feed, sends the episode once, and it plays."""

    async def _goes_on(self, td, monkeypatch, info_hash: str) -> None:
        monkeypatch.setattr(rss_refresh, "inbox_service", lambda session, config: td.service)
        feed = listing(SimpleNamespace(name=EP, url=f"https://mikan.invalid/Download/{info_hash}.torrent",
                                       homepage="", hash=info_hash))
        try:
            for _ in range(2):
                with checked_entry("refresh"):
                    await rss_refresh._finish_first_reads(td.session, MagicMock())
                    await rss_refresh._trigger_downloads(td.session, MagicMock())
        finally:
            feed.stop()
        (attempt,) = await td.attempts()
        td.drive.finish_task(attempt.pikpak_task_id, {EP: (700, "video/x-matroska")})
        with checked_entry("rename"):
            await ledger_tick(td.session, CONFIG, td.drive)
        assert td.names(SEASON) == ["Show S01E05.mkv"]
        card = (await td.session.execute(
            select(Bangumi).execution_options(populate_existing=True))).scalar_one()
        assert card.read_owed is None and card.eps_collect

    async def _cut(self, ends, request) -> object:
        feed = patch("module.services.rss_engine.RequestContent", side_effect=ends)
        feed.start()
        try:
            return await request
        except Died:
            return None
        finally:
            feed.stop()

    def _release(self, td) -> str:
        data, info_hash = torrent_bytes(EP, length=700)
        td.torrents[info_hash] = data
        return info_hash

    async def test_after_a_subscribe(self, td, pikpak, monkeypatch, ends):
        feed = RSSItem(url="https://mikan.invalid/x", name="Show")
        td.session.add(feed)
        td.session.add(Series(canonical_title="Show", normalized_title="show", season=1,
                              root_path=f"{LIBRARY}/Show"))
        await td.session.commit()
        choice = await page_choice(td.session, feed.id)
        item = SubscribeItem(BangumiCandidate(official_title="Show", season=1, rss_link=feed.url))
        with checked_entry("api: subscribe"):
            done = await self._cut(ends, SeasonCollectorService.subscribe(
                td.session, MagicMock(), choice.rss_id, [item], delete_files=False, partial=False, expect=choice))
        await td.session.rollback()
        assert done is None or done.outcomes[0].download.open == {"unread": 1}
        await self._goes_on(td, monkeypatch, self._release(td))

    async def test_after_an_activation(self, td, pikpak, monkeypatch, ends):
        series = Series(canonical_title="Show", normalized_title="show", season=1, root_path=f"{LIBRARY}/Show")
        td.session.add(series)
        await td.session.flush()
        card = Bangumi(series_id=series.id, group_name="A", filter="", pending_review=True,
                       rss_link="https://mikan.invalid/x")
        td.session.add(card)
        await td.session.commit()
        with checked_entry("api: activate"):
            answer = await self._cut(ends, bangumi_download.activate_pending(td.session, card.id, "", [], []))
        await td.session.rollback()
        assert answer is None or (answer.status_code, answer.data) == (200, {"unread": 1})
        await self._goes_on(td, monkeypatch, self._release(td))


class TestTheLedgerTick:
    async def test_one_tick_inventories_and_places_a_finished_download(self, td):
        torrent = await td.torrent(EP, length=700)
        attempt_id = await td.call("submit", torrent.id)
        attempt = await td.attempt(attempt_id)
        td.drive.finish_task(attempt.pikpak_task_id, {EP: (700, "video/x-matroska")})
        with checked_entry("rename"):
            await ledger_tick(td.session, CONFIG, td.drive)
        assert (await td.attempt(attempt_id)).state is AttemptState.COMPLETE
        assert td.names(SEASON) == ["Show S01E05.mkv"]
        (row,) = await td.ledger(attempt_id)
        assert row.placement is Placement.OFFICIAL
        assert [op.state for op in await td.ops()] == [OpState.COMMITTED]
        assert (await td.torrent_row(torrent.id)).rename_status is RenameStatus.DONE

    async def test_a_failing_part_does_not_stop_the_others(self, td, monkeypatch):
        from module.services.inbox import InboxService

        monkeypatch.setattr(InboxService, "run_once", AsyncMock(side_effect=RuntimeError("boom")))
        torrent = await td.torrent(EP, length=700)
        attempt_id = await td.call("submit", torrent.id)
        attempt = await td.attempt(attempt_id)
        td.drive.finish_task(attempt.pikpak_task_id, {EP: (700, "video/x-matroska")})
        await td.call("advance", attempt_id)
        with checked_entry("rename"):
            await ledger_tick(td.session, CONFIG, td.drive)
        assert td.names(SEASON) == ["Show S01E05.mkv"]


class TestRedownloadWaitsForTheRefresh:
    async def test_pikpak_redownload_deletes_nothing_and_queues_the_torrent(self, td, pikpak, monkeypatch):
        from module.services import bangumi_download

        factory = MagicMock()
        monkeypatch.setattr(bangumi_download, "create_downloader", factory)
        torrent = await td.torrent(EP, length=700)
        torrent.downloaded = True
        await td.session.commit()
        with checked_entry("redownload"):
            response = await bangumi_download.redownload_torrent(td.session, torrent.id)
        assert response.status_code == 200
        factory.assert_not_called()
        assert not (await td.torrent_row(torrent.id)).downloaded
