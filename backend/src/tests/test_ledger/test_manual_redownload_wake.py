"""Item 22: a PikPak re-download from the Torrents list is sent at once.

The WebUI's single and batch buttons each POST ``/bangumi/torrent/download``.
With PikPak the request only queues the row (``downloaded=False``). These
tests drive that real route and check that the dispatch the refresh uses
sends the queued rows right after the commit, only those rows, with the
eligibility read again in the queue turn that starts the attempt, and that
the scheduled refresh still sends whatever a lost wake left.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from module.api.v1 import bangumi, rss
from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.database.engine import set_sqlite_pragma
from module.domain.ledger_states import AttemptState
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import Torrent, TorrentState
from module.scheduler.jobs import rss_refresh
from module.services import torrent_status
from module.services.bangumi_rules import disable_rule
from module.services.inbox import InboxService, InventoryNote
from tests.inbox_helpers import LIBRARY, ledger_session
from tests.test_ledger.test_u4_fix1 import refuse_next_submit
from tests.tidy_helpers import SEASON, Tidier

EP = "[Fixture] Show - 01.mkv"
VIDEO = (700, "video/x-matroska")


def sends(td) -> list:
    return [args for name, args in td.drive.write_calls if name == "submit"]


def _others() -> list[asyncio.Task]:
    me = asyncio.current_task()
    return [t for t in asyncio.all_tasks() if t is not me and not t.done()]


async def settled() -> None:
    """Wait for every background task the requests started."""
    async with asyncio.timeout(30):
        while others := _others():
            await asyncio.wait(others)


@pytest.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.bangumi_manage, "eps_complete", False)
    async with ledger_session(tmp_path / "manual-wake.db") as seed:
        event.listen(seed.bind.sync_engine, "connect", set_sqlite_pragma)
        assert (await seed.execute(text("PRAGMA journal_mode=WAL"))).scalar_one() == "wal"
        await seed.commit()
        td = Tidier(seed)
        factory = async_sessionmaker(bind=seed.bind, expire_on_commit=False)

        def inbox_for(session, _config):
            return InboxService(session, td.drive, library_path=LIBRARY, fetcher=td.fetch, now_fn=td.clock)

        monkeypatch.setattr(rss_refresh, "AsyncSessionLocal", factory)
        monkeypatch.setattr(rss_refresh, "inbox_service", inbox_for)
        monkeypatch.setattr(rss_refresh, "create_downloader", lambda _: MagicMock())
        mikan = MagicMock()
        mikan.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        mikan.return_value.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(rss_refresh, "MikanClient", mikan)
        fetch_feed = AsyncMock(side_effect=AssertionError("a re-download needs no feed"))
        monkeypatch.setattr(rss_refresh.RSSEngine, "parse_rss_feed", fetch_feed)

        app = FastAPI()
        app.include_router(bangumi.router, prefix="/api/v1")
        app.include_router(rss.router, prefix="/api/v1")

        async def db():
            async with factory() as session:
                yield session

        app.dependency_overrides[bangumi.get_db_session] = db
        app.dependency_overrides[bangumi.get_current_user] = lambda: object()
        app.dependency_overrides[rss.get_current_user] = lambda: object()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://fixture.invalid") as client:
            yield td, client
        for task in _others():
            task.cancel()
        await asyncio.gather(*_others(), return_exceptions=True)
        fetch_feed.assert_not_awaited()


async def redownload(client, torrent_id) -> httpx.Response:
    with checked_entry("Torrents list: download"):
        return await client.post("/api/v1/bangumi/torrent/download", params={"torrent_id": torrent_id})


async def queue(client, torrent_id) -> None:
    response = await redownload(client, torrent_id)
    assert response.status_code == 200, response.json()


async def scheduled_refresh() -> None:
    with checked_entry("job rss_refresh"):
        await rss_refresh.rss_refresh_job()


def pause_first_inbox_submit(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the first ``InboxService.submit`` at its entry, before it takes
    the lane: a dispatch that has decided to send and waits for its turn."""
    entered, release = asyncio.Event(), asyncio.Event()
    real_submit = InboxService.submit

    async def held(self, *args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await real_submit(self, *args, **kwargs)

    monkeypatch.setattr(InboxService, "submit", held)
    return entered, release


class TestTheBatchIsSentNow:
    async def test_a_batch_goes_to_the_inbox_without_waiting_for_a_refresh(self, world):
        td, client = world
        placed = await td.torrent(EP, length=700)
        old = await td.complete(placed, {EP: VIDEO})
        await td.tidy_attempt(old)
        official = [f.file_id for f in await td.ledger(old)]
        others = [await td.torrent(f"[Fixture] Show - 0{n}.mkv", length=700) for n in (2, 3)]
        td.drive.write_calls.clear()

        for torrent in [placed, *others]:
            response = await redownload(client, torrent.id)
            assert response.status_code == 200
            assert "next refresh" not in response.json()["msg_en"]
        await settled()

        assert len(sends(td)) == 3
        assert not rss_refresh.is_refresh_in_progress()
        for torrent in [placed, *others]:
            assert (await td.torrent_row(torrent.id)).downloaded
        live = [a for a in await td.attempts() if a.id != old]
        assert sorted(a.torrent_id for a in live) == sorted(t.id for t in [placed, *others])
        assert all(a.state is AttemptState.DOWNLOADING for a in live)
        assert {parent for _, parent in sends(td)} == {
            td.folder(f"/Bangumi-dev-inbox/a/{a.id}") for a in live}
        assert td.names(SEASON) == ["Show S01E01.mkv"]
        assert [f.file_id for f in await td.ledger(old)] == official
        assert not any(name in {"forget_task", "rename", "move", "trash"} for name, _ in td.drive.write_calls)

    async def test_the_wake_sends_only_what_this_action_queued(self, world):
        td, client = world
        waiting = await td.torrent("[Fixture] Show - 04.mkv", length=700)
        asked = await td.torrent(EP, length=700)

        await queue(client, asked.id)
        await settled()

        assert [a.torrent_id for a in await td.attempts()] == [asked.id]
        assert len(sends(td)) == 1
        assert not (await td.torrent_row(waiting.id)).downloaded

    async def test_a_burst_of_requests_while_a_send_is_held_sends_each_once(self, world, monkeypatch):
        td, client = world
        torrents = [await td.torrent(f"[Fixture] Show - 0{n}.mkv", length=700) for n in (1, 2, 3)]
        entered, release = asyncio.Event(), asyncio.Event()
        real_submit = td.drive.submit

        async def hold_first(url, folder_id):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await real_submit(url, folder_id)

        monkeypatch.setattr(td.drive, "submit", hold_first)
        await queue(client, torrents[0].id)
        await asyncio.wait_for(entered.wait(), timeout=5)
        later = [asyncio.create_task(queue(client, t.id)) for t in torrents[1:]]
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(*later)
        await settled()

        assert len(sends(td)) == 3
        assert sorted(a.torrent_id for a in await td.attempts()) == sorted(t.id for t in torrents)


class TestFailuresStayVisible:
    async def test_a_refused_request_queues_nothing_and_the_rest_are_sent(self, world):
        td, client = world
        disabled = await td.torrent(EP, length=700)
        wanted = await td.torrent("[Fixture] Show - 02.mkv", length=700)
        async with serialized(td.session):
            (await td.session.get(Bangumi, disabled.bangumi_id)).deleted = True
            await td.session.commit()

        refused = await redownload(client, disabled.id)
        await queue(client, wanted.id)
        await settled()

        assert refused.status_code == 400
        assert [a.torrent_id for a in await td.attempts()] == [wanted.id]

    async def test_a_send_the_cloud_rejects_leaves_the_row_waiting_not_downloaded(self, world):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        refuse_next_submit(td, "rejected")

        await queue(client, torrent.id)
        await settled()

        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.FAILED
        assert "rejected" in InventoryNote.read(attempt.problem_detail).message
        assert not (await td.torrent_row(torrent.id)).downloaded
        await scheduled_refresh()
        assert len(sends(td)) == 2


class TestTheSendReadsTheRowAgain:
    @pytest.mark.parametrize("change", ["disabled", "excluded", "filtered"])
    async def test_a_change_after_the_queue_and_before_the_send_sends_nothing(self, world, monkeypatch, change):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        entered, release = pause_first_inbox_submit(monkeypatch)

        await queue(client, torrent.id)
        await asyncio.wait_for(entered.wait(), timeout=5)
        if change == "disabled":
            with checked_entry("disable keeping files"):
                assert (await disable_rule(td.session, torrent.bangumi_id, delete_files=False)).status_code == 200
        else:
            async with serialized(td.session):
                if change == "excluded":
                    (await td.session.get(Torrent, torrent.id)).state = TorrentState.EXCLUDED
                else:
                    (await td.session.get(Bangumi, torrent.bangumi_id)).filter = "Show - 01"
                await td.session.commit()
        release.set()
        await settled()

        assert sends(td) == []
        assert await td.attempts() == []

    @pytest.mark.parametrize("change", ["live", "completed"])
    async def test_a_scheduled_send_that_overlaps_the_wake_is_the_only_send(self, world, monkeypatch, change):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        entered, release = pause_first_inbox_submit(monkeypatch)

        await queue(client, torrent.id)
        await asyncio.wait_for(entered.wait(), timeout=5)
        await scheduled_refresh()
        assert len(sends(td)) == 1
        if change == "completed":
            (prior,) = await td.attempts()
            td.drive.finish_task(prior.pikpak_task_id, {EP: VIDEO})
            assert await td.call("advance", prior.id) is AttemptState.COMPLETE
        release.set()
        await settled()

        assert len(sends(td)) == 1
        assert len(await td.attempts()) == 1
        assert (await td.torrent_row(torrent.id)).downloaded


class TestTheRefreshStillCatchesUp:
    async def test_a_wake_stopped_before_its_send_leaves_the_row_to_the_next_refresh(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        entered, _release = pause_first_inbox_submit(monkeypatch)

        await queue(client, torrent.id)
        await asyncio.wait_for(entered.wait(), timeout=5)
        for task in _others():
            task.cancel()
        await settled()
        assert sends(td) == [] and not (await td.torrent_row(torrent.id)).downloaded

        await scheduled_refresh()

        assert len(sends(td)) == 1
        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.DOWNLOADING
        assert (await td.torrent_row(torrent.id)).downloaded


class TestTheTorrentsListSaysQueued:
    async def test_a_queued_row_reads_queued_not_its_old_task_until_it_is_sent(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        old_task = SimpleNamespace(hash=torrent.hash, state="error", progress=0.0)
        downloader = MagicMock(torrents_info=AsyncMock(return_value=[old_task]))
        monkeypatch.setattr(torrent_status, "create_downloader", lambda _: downloader)
        entered, release = pause_first_inbox_submit(monkeypatch)

        async def listed() -> dict:
            response = await client.get(f"/api/v1/bangumi/torrent/{torrent.bangumi_id}")
            assert response.status_code == 200
            (row,) = response.json()
            return row

        await queue(client, torrent.id)
        await asyncio.wait_for(entered.wait(), timeout=5)
        waiting = await listed()
        assert (waiting["status"], waiting["downloaded"]) == ("queued", False)

        release.set()
        await settled()
        old_task.state = "running"
        sent = await listed()
        assert (sent["status"], sent["downloaded"]) == ("running", True)

    async def test_a_row_of_a_disabled_card_is_not_called_queued(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        downloader = MagicMock(torrents_info=AsyncMock(return_value=[]))
        monkeypatch.setattr(torrent_status, "create_downloader", lambda _: downloader)
        async with serialized(td.session):
            (await td.session.get(Bangumi, torrent.bangumi_id)).deleted = True
            await td.session.commit()

        response = await client.get(f"/api/v1/bangumi/torrent/{torrent.bangumi_id}")

        assert [row["status"] for row in response.json()] == ["missing"]


class TestTheSendGuardsHold:
    async def test_a_throttled_send_waits_its_cooldown_whatever_wakes_it(self, world):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        refuse_next_submit(td, "throttled")

        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.SUBMITTING
        assert InventoryNote.read(attempt.problem_detail).submit == "not_sent"
        assert len(sends(td)) == 1

        await queue(client, torrent.id)
        await settled()
        await scheduled_refresh()
        td.clock.tick(minutes=9, seconds=59)
        await td.call("recover_submitting")
        assert len(sends(td)) == 1

        td.clock.tick(seconds=1)
        await td.call("recover_submitting")
        (recovered,) = await td.attempts()
        assert recovered.id == attempt.id and recovered.state is AttemptState.DOWNLOADING
        assert len(sends(td)) == 2
        assert {parent for _, parent in sends(td)} == {attempt.inbox_folder_id}
        assert len(td.drive.tasks) == 1

    async def test_a_send_of_unknown_outcome_is_never_sent_again_by_a_wake(self, world):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        refuse_next_submit(td, "phantom")

        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.SUBMITTING
        assert InventoryNote.read(attempt.problem_detail).submit == "uncertain"
        assert len(td.drive.tasks) == 1

        await queue(client, torrent.id)
        await settled()
        await scheduled_refresh()

        assert len(sends(td)) == 1
        assert len(td.drive.tasks) == 1
        assert [a.id for a in await td.attempts()] == [attempt.id]
