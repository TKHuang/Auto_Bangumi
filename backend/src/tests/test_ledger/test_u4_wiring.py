"""U4 wiring: with PikPak every download goes to the inbox and the rename
job's tick is the ledger's; qBittorrent keeps its paths."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.domain.inbox_paths import InboxPathError
from module.domain.ledger_states import AttemptState, OpState, Placement
from module.domain.models.torrent import RenameStatus, TorrentState
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs import rss_refresh
from module.services import download_submit
from module.services.ledger_runtime import ledger_enabled, ledger_tick
from tests.inbox_helpers import LIBRARY, ledger_session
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

    async def test_a_row_on_its_way_to_qbittorrent_waits_for_pikpak_after_a_switch(self, td, pikpak):
        torrent = await td.torrent(EP, length=700)
        async with serialized(td.session):
            await TorrentRepository(td.session).mark_sending([torrent.id], "/downloads/Show/Season 1")
            await td.session.commit()
        await download_submit.confirm_sent(td.session, MagicMock())
        row = await td.torrent_row(torrent.id)
        assert (row.state, row.downloaded, row.pikpak_cloud_path) == (TorrentState.PENDING, False, None)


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
