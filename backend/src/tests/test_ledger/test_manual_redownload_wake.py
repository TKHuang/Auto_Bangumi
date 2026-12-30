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
import logging
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from module.api.v1 import bangumi, program, rss
from module.api.v1 import ledger as ledger_api
from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.database.engine import set_sqlite_pragma
from module.domain.ledger_states import AttemptProblem, AttemptState
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent, TorrentState
from module.scheduler.engine import AsyncScheduler
from module.scheduler.jobs import rename, rss_refresh
from module.services import torrent_status
from module.services.attempt_note import WITHDRAWN, InventoryNote
from module.services.bangumi_rules import disable_rule
from module.services.downloader.interface import TorrentInfo
from module.services.inbox import TASK_GONE_PATIENCE, InboxService
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.test_ledger.test_u4_fix1 import refuse_next_submit
from tests.tidy_helpers import SEASON, Tidier

EP = "[Fixture] Show - 01.mkv"
VIDEO = (700, "video/x-matroska")


def task_info(torrent, state: str, *, progress: float = 0.0, task_id: str | None = None) -> TorrentInfo:
    """What the task list says of the task ``task_id``, or without one of a
    task from before the ledger, matched by its hash."""
    return TorrentInfo(hash=torrent.hash, name="", state=state, progress=progress, save_path="", size=0, files=[],
                       task_id=task_id)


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
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    async with ledger_session(tmp_path / "manual-wake.db") as seed:
        event.listen(seed.bind.sync_engine, "connect", set_sqlite_pragma)
        assert (await seed.execute(text("PRAGMA journal_mode=WAL"))).scalar_one() == "wal"
        await seed.commit()
        td = Tidier(seed)
        factory = async_sessionmaker(bind=seed.bind, expire_on_commit=False)

        def inbox_for(session, _config):
            return InboxService(session, td.drive, library_path=LIBRARY, fetcher=td.fetch, now_fn=td.clock)

        monkeypatch.setattr(rss_refresh, "AsyncSessionLocal", factory)
        monkeypatch.setattr(rename, "AsyncSessionLocal", factory)
        monkeypatch.setattr(program, "_scheduler", None)
        monkeypatch.setattr(rss_refresh, "inbox_service", inbox_for)
        monkeypatch.setattr(rss_refresh, "create_downloader", lambda _: MagicMock())
        no_tasks = MagicMock(torrents_info=AsyncMock(return_value=[]))
        monkeypatch.setattr(torrent_status, "create_downloader", lambda _: no_tasks)
        monkeypatch.setattr(rss_refresh, "open_mikan_resolver", MagicMock())
        fetch_feed = AsyncMock(side_effect=AssertionError("a re-download needs no feed"))
        monkeypatch.setattr(rss_refresh.RSSEngine, "parse_rss_feed", fetch_feed)

        app = FastAPI()
        app.include_router(bangumi.router, prefix="/api/v1")
        app.include_router(rss.router, prefix="/api/v1")
        app.include_router(ledger_api.router, prefix="/api/v1")
        monkeypatch.setattr(ledger_api, "_drive", lambda: td.drive)

        async def db():
            async with factory() as session:
                yield session

        app.dependency_overrides[bangumi.get_db_session] = db
        app.dependency_overrides[bangumi.get_current_user] = lambda: object()
        app.dependency_overrides[rss.get_current_user] = lambda: object()
        app.dependency_overrides[ledger_api.get_db_session] = db
        app.dependency_overrides[ledger_api.get_current_user] = lambda: object()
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


async def waiting_behind_its_attempt(td, torrent) -> None:
    """The row waits for the downloader again while its attempt is live (a
    crash after the submit, before the row was marked): the request now
    refuses that row (409), so only a dispatch can still meet it."""
    async with serialized(td.session):
        (await td.session.get(Torrent, torrent.id, populate_existing=True)).downloaded = False
        await td.session.commit()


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


class TestADownloadInProgressIsNeverQueuedAgain:
    """Prod 2026-12-13 (attempt 1041): a Batch Download of an episode whose
    attempt was still ``downloading`` answered 200 "queued", while the
    dispatch could start no attempt (``uq_attempt_live``) and quietly
    marked the row downloaded again. Now the request answers 409 and
    changes nothing; the dispatch that finds a live attempt says so."""

    async def test_a_download_of_a_row_with_a_live_attempt_answers_409_and_sends_nothing(self, world):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.DOWNLOADING
        td.drive.write_calls.clear()

        response = await redownload(client, torrent.id)
        await settled()

        assert response.status_code == 409
        body = response.json()
        assert f"is downloading (attempt {attempt.id})" in body["msg_en"]
        assert "shows under Needs you" in body["msg_en"] and "abandon it" in body["msg_en"]
        assert f"正在下载中（attempt {attempt.id}）" in body["msg_zh"] and "需要处理" in body["msg_zh"]
        assert sends(td) == []
        assert [a.id for a in await td.attempts()] == [attempt.id]
        assert (await td.torrent_row(torrent.id)).downloaded

    @pytest.mark.parametrize("state", [AttemptState.SUBMITTING, AttemptState.INVENTORYING])
    async def test_a_409_says_what_the_live_attempt_is_doing(self, world, state):
        """Only a downloading attempt may wait on a removed task: a
        submitting one cannot be abandoned, an inventorying one is sorting
        its files, and neither 409 sends the owner to Needs you."""
        td, client = world
        torrent = await td.torrent(EP, length=700)
        if state is AttemptState.SUBMITTING:
            td.drive._write_failures[:] = [None, None, "throttled"]
        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        if state is AttemptState.INVENTORYING:
            td.drive._add(attempt.inbox_folder_id, EP, file_id=attempt.root_file_id, is_folder=False, size=300)
            await td.call("advance", attempt.id)
        assert (await td.attempt(attempt.id)).state is state
        td.drive.write_calls.clear()

        response = await redownload(client, torrent.id)
        await settled()

        assert response.status_code == 409
        body = response.json()
        en, zh = {
            AttemptState.SUBMITTING: (f"is being sent to PikPak (attempt {attempt.id})", "正在送出下载"),
            AttemptState.INVENTORYING: (f"its files are being sorted (attempt {attempt.id})", "正在整理文件"),
        }[state]
        assert en in body["msg_en"] and "Wait for it to finish" in body["msg_en"]
        assert zh in body["msg_zh"] and f"attempt {attempt.id}" in body["msg_zh"]
        assert "Needs you" not in body["msg_en"] and "需要处理" not in body["msg_zh"]
        assert sends(td) == []

    async def test_once_the_gone_task_ends_the_attempt_the_download_is_sent(self, world):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        del td.drive.tasks[attempt.pikpak_task_id]
        await td.call("advance", attempt.id)
        td.clock.tick(seconds=TASK_GONE_PATIENCE.total_seconds() + 1)
        assert await td.call("advance", attempt.id) is AttemptState.FAILED
        assert (await listed_row(client, torrent))["status"] == "missing"

        await queue(client, torrent.id)
        await settled()

        old, new = await td.attempts()
        assert (old.id, old.problem) == (attempt.id, AttemptProblem.TASK_GONE)
        assert new.state is AttemptState.DOWNLOADING
        assert len(sends(td)) == 2

    async def test_a_partial_file_left_by_a_gone_task_is_abandoned_then_downloaded_again(self, world):
        """R1 (2026-12-13): the owner removed the task in PikPak and kept
        its partial root in the attempt's folder. The attempt stays
        ``downloading`` (the file is there), and 30 minutes on Needs you
        offers Abandon; once abandoned the row reads ``missing`` and a
        Download starts a new attempt. No cloud file is touched."""
        td, client = world
        torrent = await td.torrent(EP, length=700)
        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        td.drive._add(attempt.inbox_folder_id, EP, file_id=attempt.root_file_id, is_folder=False, size=300,
                      complete=False)
        assert await td.call("advance", attempt.id) is AttemptState.DOWNLOADING
        del td.drive.tasks[attempt.pikpak_task_id]
        assert await td.call("advance", attempt.id) is AttemptState.DOWNLOADING
        assert (await client.get("/api/v1/ledger/attention")).json()["attempts"] == []
        td.clock.tick(seconds=TASK_GONE_PATIENCE.total_seconds() + 1)

        assert await td.call("advance", attempt.id) is AttemptState.DOWNLOADING
        (item,) = (await client.get("/api/v1/ledger/attention")).json()["attempts"]
        assert (item["attempt_id"], item["state"], item["problem"], item["actions"]) == (
            attempt.id, "downloading", "task_gone", ["abandon"])
        assert (await redownload(client, torrent.id)).status_code == 409
        td.drive.write_calls.clear()

        with checked_entry("needs-you: abandon"):
            answer = await client.post(f"/api/v1/ledger/attempts/{attempt.id}/abandon")
        assert answer.status_code == 200, answer.json()
        old = (await td.attempts())[0]
        assert old.state is AttemptState.ABANDONED
        assert td.drive.write_calls == []
        assert td.drive.live(attempt.root_file_id)
        assert (await listed_row(client, torrent))["status"] == "missing"

        await queue(client, torrent.id)
        await settled()

        old, new = await td.attempts()
        assert (old.id, old.state) == (attempt.id, AttemptState.ABANDONED)
        assert new.state is AttemptState.DOWNLOADING
        assert len(sends(td)) == 1
        assert [name for name, _ in td.drive.write_calls if name in ("trash", "move", "forget_task")] == []
        assert td.drive.live(attempt.root_file_id)

    async def test_a_dispatch_that_finds_a_live_attempt_logs_it(self, world, caplog):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        await waiting_behind_its_attempt(td, torrent)

        with caplog.at_level(logging.INFO):
            await scheduled_refresh()

        assert f"attempt {attempt.id} (downloading) already holds it" in caplog.text
        assert len(sends(td)) == 1
        assert (await td.torrent_row(torrent.id)).downloaded


class TestTheTorrentsListSaysQueued:
    async def test_a_queued_row_reads_queued_not_its_old_task_until_it_is_sent(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        listing = [task_info(torrent, "error")]
        downloader = MagicMock(torrents_info=AsyncMock(return_value=listing))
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
        (attempt,) = await td.attempts()
        listing.append(task_info(torrent, "running", task_id=attempt.pikpak_task_id))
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

        assert (await redownload(client, torrent.id)).status_code == 409
        await waiting_behind_its_attempt(td, torrent)
        rss_refresh.wake_inbox_dispatch([torrent.id])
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

        assert (await redownload(client, torrent.id)).status_code == 409
        await waiting_behind_its_attempt(td, torrent)
        rss_refresh.wake_inbox_dispatch([torrent.id])
        await settled()
        await scheduled_refresh()

        assert len(sends(td)) == 1
        assert len(td.drive.tasks) == 1
        assert [a.id for a in await td.attempts()] == [attempt.id]


def stale_vendor_listing(monkeypatch, *torrents) -> None:
    """The task list still shows an old ``error`` task of each hash."""
    old = [task_info(t, "error") for t in torrents]
    downloader = MagicMock(torrents_info=AsyncMock(return_value=old))
    monkeypatch.setattr(torrent_status, "create_downloader", lambda _: downloader)


async def listed_row(client, torrent) -> dict:
    response = await client.get(f"/api/v1/bangumi/torrent/{torrent.bangumi_id}")
    assert response.status_code == 200
    (row,) = [row for row in response.json() if row["id"] == torrent.id]
    return row


class TestTheTorrentsListNeverSaysMissingWhileARedownloadRuns:
    """Re:Zero EP23 (2026-12-10): after Download the Torrents list read
    PikPak's task list before the task existed and the database after the
    send was recorded, so the row said ``missing``. From the click until the
    episode is done the database alone says where the row is: queued, then
    its live attempt, then done as the homepage card counts it."""

    async def test_a_send_that_lands_while_the_list_reads_the_task_list_never_reads_missing(self, world,
                                                                                           monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        entered, release = pause_first_inbox_submit(monkeypatch)
        await queue(client, torrent.id)
        await asyncio.wait_for(entered.wait(), timeout=5)

        async def sent_while_read(*_args, **_kwargs):
            release.set()
            await settled()
            return []

        downloader = MagicMock(torrents_info=sent_while_read)
        monkeypatch.setattr(torrent_status, "create_downloader", lambda _: downloader)

        assert (await listed_row(client, torrent))["status"] == "queued"
        assert (await td.torrent_row(torrent.id)).downloaded
        assert (await listed_row(client, torrent))["status"] == "downloading"

    async def test_a_sent_redownload_the_task_list_does_not_show_yet_reads_downloading(self, world):
        td, client = world
        torrent = await td.torrent(EP, length=700)

        await queue(client, torrent.id)
        await settled()

        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.DOWNLOADING
        row = await listed_row(client, torrent)
        assert (row["status"], row["downloaded"], row["progress"]) == ("downloading", True, 0)

    @pytest.mark.parametrize("old", ["missing", "error"])
    async def test_an_old_broken_task_of_the_hash_never_hides_a_running_redownload(self, world, monkeypatch, old):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        listing = MagicMock(torrents_info=AsyncMock(return_value=[task_info(torrent, old)]))
        monkeypatch.setattr(torrent_status, "create_downloader", lambda _: listing)

        await queue(client, torrent.id)
        await settled()

        assert (await listed_row(client, torrent))["status"] == "downloading"

    async def test_a_running_task_the_list_shows_reads_as_the_cloud_says(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        listing = MagicMock(torrents_info=AsyncMock(
            return_value=[task_info(torrent, "completed", progress=1.0, task_id=attempt.pikpak_task_id)]))
        monkeypatch.setattr(torrent_status, "create_downloader", lambda _: listing)

        row = await listed_row(client, torrent)
        assert (row["status"], row["progress"]) == ("completed", 1.0)

    async def test_a_send_still_waiting_to_go_out_reads_queued(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        stale_vendor_listing(monkeypatch, torrent)
        refuse_next_submit(td, "throttled")

        await queue(client, torrent.id)
        await settled()

        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.SUBMITTING
        row = await listed_row(client, torrent)
        assert (row["status"], row["downloaded"]) == ("queued", True)

    async def test_a_complete_download_not_tidied_yet_reads_archived(self, world):
        """The homepage card counts it from the moment the attempt is
        complete (``done_since``); the list says the same."""
        td, client = world
        torrent = await td.torrent(EP, length=700)
        await queue(client, torrent.id)
        await settled()
        (attempt,) = await td.attempts()
        td.drive.finish_task(attempt.pikpak_task_id, {EP: VIDEO})
        assert await td.call("advance", attempt.id) is AttemptState.COMPLETE

        assert (await td.torrent_row(torrent.id)).renamed_at is None
        row = await listed_row(client, torrent)
        assert (row["status"], row["progress"]) == ("archived", 1.0)


async def until(condition, timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


async def completed_count(client, torrent) -> int:
    response = await client.get("/api/v1/bangumi/get/all")
    assert response.status_code == 200
    (card,) = [card for card in response.json() if card["id"] == torrent.bangumi_id]
    return card["completed_count"]


class TestARedownloadWakesTheLedgerEarly:
    """Re:Zero EP23 (2026-12-10): PikPak finished the transfer at once, but
    the homepage card waited 4.5 minutes for the next ledger tick to mark the
    attempt complete. Once the owner's Download is sent the ledger tick runs
    at each of ``LEDGER_WAKE_DELAYS`` (30 s and 120 s in production)."""

    @pytest.fixture
    async def scheduler(self, monkeypatch):
        monkeypatch.setattr(rename, "LEDGER_WAKE_DELAYS", (0.3, 0.8))
        scheduler = AsyncScheduler()
        await scheduler.start()
        monkeypatch.setattr(program, "_scheduler", scheduler)
        yield scheduler
        await scheduler.stop()

    async def _ticks(self, scheduler, tick) -> list[float]:
        runs: list[float] = []
        loop = asyncio.get_running_loop()

        async def ledger_tick():
            started = loop.time()
            await tick()
            runs.append(started)

        await scheduler.add_schedule(ledger_tick, id="rename", seconds=3600)
        await until(lambda: len(runs) == 1)
        return runs

    async def test_a_burst_of_downloads_wakes_the_tick_once_per_delay(self, world, scheduler):
        td, client = world
        torrents = [await td.torrent(f"[Fixture] Show - {n:02}.mkv", length=700) for n in (1, 2, 3, 4)]
        runs = await self._ticks(scheduler, AsyncMock())
        clicked = asyncio.get_running_loop().time()

        for torrent in torrents:
            await queue(client, torrent.id)
        await until(lambda: len(runs) == 3)
        await asyncio.sleep(0.5)

        assert len(runs) == 3
        assert runs[1] - clicked >= 0.3
        assert runs[2] - runs[1] == pytest.approx(0.5, abs=0.15)
        assert [a.state for a in await td.attempts()] == [AttemptState.DOWNLOADING] * 4

    async def test_the_card_counts_an_instant_download_at_the_first_wake_and_the_second_is_skipped(
        self, world, scheduler
    ):
        td, client = world
        torrent = await td.torrent(EP, length=700)

        async def pikpak_finished_at_once():
            for attempt in await td.attempts():
                if attempt.state is AttemptState.DOWNLOADING:
                    td.drive.finish_task(attempt.pikpak_task_id, {EP: VIDEO})
                    assert await td.call("advance", attempt.id) is AttemptState.COMPLETE

        runs = await self._ticks(scheduler, pikpak_finished_at_once)
        await queue(client, torrent.id)
        await until(lambda: bool(td.drive.tasks))
        assert await completed_count(client, torrent) == 0

        await until(lambda: len(runs) == 2)
        assert await completed_count(client, torrent) == 1
        await asyncio.sleep(0.8)

        assert len(runs) == 2
        assert (await listed_row(client, torrent))["status"] == "archived"

    async def test_stop_cancels_the_pending_wakes(self, world, scheduler):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        runs = await self._ticks(scheduler, AsyncMock())
        await queue(client, torrent.id)
        await until(lambda: len(_pending_wakes()) == 2)

        async with asyncio.timeout(1):
            await scheduler.stop()

        assert _pending_wakes() == []
        await asyncio.sleep(1)
        assert len(runs) == 1

    async def test_program_stop_leaves_the_tick_to_its_schedule(self, world, scheduler):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        runs = await self._ticks(scheduler, AsyncMock())
        await queue(client, torrent.id)
        await until(lambda: len(_pending_wakes()) == 2)

        await scheduler.remove_schedule("rename")
        await until(lambda: not _pending_wakes(), timeout=2)

        assert len(runs) == 1

    async def test_the_refresh_wakes_nothing(self, world, scheduler):
        td, _client = world
        await td.torrent(EP, length=700)
        await self._ticks(scheduler, AsyncMock())

        await scheduled_refresh()

        assert len(td.drive.tasks) == 1
        assert _pending_wakes() == []

    @pytest.mark.parametrize("failure", ["rejected", "duplicate", "raises"])
    async def test_a_download_that_is_not_sent_wakes_nothing_while_another_runs(self, world, scheduler,
                                                                               monkeypatch, failure):
        td, client = world
        running = await td.torrent("[Fixture] Show - 02.mkv", length=700)
        await scheduled_refresh()
        assert [a.torrent_id for a in await td.attempts()] == [running.id]
        torrent = await td.torrent(EP, length=700)
        if failure == "raises":
            real_submit = InboxService.submit

            async def broken(self, torrent_id, *args, **kwargs):
                if torrent_id == torrent.id:
                    raise RuntimeError("folder listing failed")
                return await real_submit(self, torrent_id, *args, **kwargs)

            monkeypatch.setattr(InboxService, "submit", broken)
        else:
            refuse_next_submit(td, failure)
        runs = await self._ticks(scheduler, AsyncMock())

        await queue(client, torrent.id)
        await until(lambda: not rss_refresh._wake_tasks)
        await asyncio.sleep(1)

        assert not (await td.torrent_row(torrent.id)).downloaded
        assert [a.state for a in await td.attempts() if a.torrent_id == running.id] == [AttemptState.DOWNLOADING]
        assert len(runs) == 1

    async def test_the_first_of_a_batch_wakes_the_tick_while_a_later_send_is_held(self, world, scheduler,
                                                                                 monkeypatch):
        td, client = world
        first = await td.torrent(EP, length=700)
        second = await td.torrent("[Fixture] Show - 02.mkv", length=700)
        held, release = asyncio.Event(), asyncio.Event()
        real_submit = InboxService.submit

        async def hold_second(self, torrent_id, *args, **kwargs):
            if torrent_id == second.id:
                held.set()
                await release.wait()
            return await real_submit(self, torrent_id, *args, **kwargs)

        monkeypatch.setattr(InboxService, "submit", hold_second)

        async def pikpak_finished_at_once():
            for attempt in await td.attempts():
                if attempt.state is AttemptState.DOWNLOADING:
                    td.drive.finish_task(attempt.pikpak_task_id, {EP: VIDEO})
                    assert await td.call("advance", attempt.id) is AttemptState.COMPLETE

        runs = await self._ticks(scheduler, pikpak_finished_at_once)
        await queue(client, first.id)
        await queue(client, second.id)
        await asyncio.wait_for(held.wait(), timeout=5)

        await until(lambda: len(runs) == 2, timeout=2)
        assert not release.is_set()
        assert [(a.torrent_id, a.state) for a in await td.attempts()] == [(first.id, AttemptState.COMPLETE)]
        assert await completed_count(client, first) == 1

        release.set()
        await until(lambda: not rss_refresh._wake_tasks)
        assert sorted(a.torrent_id for a in await td.attempts()) == sorted([first.id, second.id])


def _pending_wakes() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if t.get_name().startswith("wake:") and not t.done()]


async def set_filter(client, torrent, pattern: str) -> None:
    response = await client.patch(f"/api/v1/bangumi/update/{torrent.bangumi_id}", json={"filter": pattern})
    assert response.status_code == 200, response.text


class TestARowTheDispatchSkipsIsNeverQueued:
    async def test_a_row_its_own_bangumis_filter_excludes_is_refused_and_never_reads_queued(self, world,
                                                                                         monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        stale_vendor_listing(monkeypatch, torrent)
        await set_filter(client, torrent, "Show - 01")

        response = await redownload(client, torrent.id)
        await settled()

        assert response.status_code == 400
        assert "filter" in response.json()["msg_en"]
        assert (await listed_row(client, torrent))["status"] == "error"
        await scheduled_refresh()
        assert (await listed_row(client, torrent))["status"] == "error"
        assert sends(td) == [] and await td.attempts() == []
        assert not (await td.torrent_row(torrent.id)).downloaded

    async def test_a_mixed_batch_queues_and_sends_only_the_rows_the_dispatch_sends(self, world, monkeypatch):
        td, client = world
        wanted = await td.torrent(EP, length=700)
        filtered = await td.torrent("[Fixture] Show - 02.mkv", length=700)
        disabled = await td.torrent("[Fixture] Show - 03.mkv", length=700)
        stale_vendor_listing(monkeypatch, wanted, filtered, disabled)
        await set_filter(client, filtered, "Show - 02")
        async with serialized(td.session):
            (await td.session.get(Bangumi, disabled.bangumi_id)).deleted = True
            await td.session.commit()

        answers = [(await redownload(client, t.id)).status_code for t in (wanted, filtered, disabled)]
        await settled()

        assert answers == [200, 400, 400]
        assert [a.torrent_id for a in await td.attempts()] == [wanted.id]
        assert len(sends(td)) == 1
        assert [(await listed_row(client, t))["status"] for t in (wanted, filtered, disabled)] == [
            "downloading", "error", "error"]
        assert (await listed_row(client, wanted))["downloaded"] is True


def slow_folder(td, monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the attempt's folder: the attempt exists, nothing is sent yet."""
    making, release = asyncio.Event(), asyncio.Event()
    ensure = td.drive.ensure_folder

    async def held(path):
        making.set()
        await release.wait()
        return await ensure(path)

    monkeypatch.setattr(td.drive, "ensure_folder", held)
    return making, release


async def owner_change(client, torrent, change: str) -> None:
    if change == "disable":
        response = await client.delete(f"/api/v1/bangumi/disable/{torrent.bangumi_id}", params={"file": "false"})
        assert response.status_code == 200, response.text
    else:
        await set_filter(client, torrent, "Show - 01")


class TestAChangeBeforeTheSendBeganWithdrawsIt:
    @pytest.mark.parametrize("change", ["disable", "filter"])
    async def test_a_change_saved_while_the_folder_is_made_sends_nothing(self, world, monkeypatch, change):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        making, release = slow_folder(td, monkeypatch)

        await queue(client, torrent.id)
        await asyncio.wait_for(making.wait(), timeout=5)
        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.SUBMITTING
        try:
            await asyncio.wait_for(owner_change(client, torrent, change), timeout=5)
        finally:
            release.set()
        await settled()

        assert sends(td) == []
        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.FAILED
        assert InventoryNote.read(attempt.problem_detail).message.startswith(WITHDRAWN)
        assert not (await td.torrent_row(torrent.id)).downloaded
        await td.call("recover_submitting")
        await scheduled_refresh()
        assert sends(td) == []

    async def test_the_row_made_sendable_again_goes_at_the_next_refresh(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        making, release = slow_folder(td, monkeypatch)
        await queue(client, torrent.id)
        await asyncio.wait_for(making.wait(), timeout=5)
        await set_filter(client, torrent, "Show - 01")
        release.set()
        await settled()
        assert (await listed_row(client, torrent))["status"] != "queued"

        await set_filter(client, torrent, "")
        assert (await listed_row(client, torrent))["status"] == "queued"
        await scheduled_refresh()

        assert len(sends(td)) == 1
        assert [a.state for a in await td.attempts()] == [AttemptState.FAILED, AttemptState.DOWNLOADING]

    async def test_a_change_after_the_send_began_lets_it_finish(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        at_cloud, release = asyncio.Event(), asyncio.Event()
        real_submit = td.drive.submit

        async def held(url, folder_id):
            at_cloud.set()
            await release.wait()
            return await real_submit(url, folder_id)

        monkeypatch.setattr(td.drive, "submit", held)
        await queue(client, torrent.id)
        await asyncio.wait_for(at_cloud.wait(), timeout=5)
        try:
            await asyncio.wait_for(owner_change(client, torrent, "disable"), timeout=5)
        finally:
            release.set()
        await settled()

        assert len(sends(td)) == 1
        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.DOWNLOADING


class TestAnOverlappingPassNeverResendsARefusal:
    async def _overlap(self, td, client, monkeypatch, answer: str, with_feed: bool) -> list:
        """One POST; its wake holds at the cloud while a scheduled refresh
        tick lists the same row and waits for the lane; then the cloud
        answers ``answer``."""
        wanted = await td.torrent(EP, length=700)
        at_cloud, release, refresh_waits = asyncio.Event(), asyncio.Event(), asyncio.Event()
        real_drive_submit, real_inbox_submit = td.drive.submit, InboxService.submit
        requests = []
        if with_feed:
            td.session.add(RSSItem(name="Synthetic RSS", url="http://feed.invalid/offline.xml"))
            await td.session.commit()
            monkeypatch.setattr(rss_refresh.RSSEngine, "parse_rss_feed", AsyncMock(return_value=[]))

        async def cloud(url, folder):
            requests.append(asyncio.current_task().get_name())
            if not at_cloud.is_set():
                at_cloud.set()
                await release.wait()
                if answer != "accepted":
                    td.drive.fail_next_write(answer)
            return await real_drive_submit(url, folder)

        async def observed(self, *args, **kwargs):
            if asyncio.current_task().get_name() == "schedule:rss_refresh":
                refresh_waits.set()
            return await real_inbox_submit(self, *args, **kwargs)

        monkeypatch.setattr(td.drive, "submit", cloud)
        monkeypatch.setattr(InboxService, "submit", observed)
        async with AsyncScheduler() as scheduler:
            await queue(client, wanted.id)
            await asyncio.wait_for(at_cloud.wait(), 5)
            schedule = await scheduler.add_schedule(rss_refresh.rss_refresh_job, id="rss_refresh", seconds=900)
            try:
                await asyncio.wait_for(refresh_waits.wait(), 5)
            finally:
                release.set()
            await scheduler.remove_schedule("rss_refresh")
            await asyncio.wait_for(schedule.task, 5)
        await settled()
        return requests

    @pytest.mark.parametrize("with_feed", [False, True], ids=["no-feed", "feed"])
    async def test_a_refusal_the_wake_got_is_not_sent_again_by_the_overlapping_tick(self, world, monkeypatch,
                                                                                   with_feed):
        td, client = world
        requests = await self._overlap(td, client, monkeypatch, "rejected", with_feed)
        (torrent_id,) = {a.torrent_id for a in await td.attempts()}
        torrent = await td.torrent_row(torrent_id)
        stale_vendor_listing(monkeypatch, torrent)

        assert requests == ["inbox wake"]
        (attempt,) = await td.attempts()
        assert attempt.state is AttemptState.FAILED
        row = await listed_row(client, torrent)
        assert (row["status"], row["downloaded"]) == ("refused", False)
        assert "rejected" in row["refusal"]

        await scheduled_refresh()
        assert len(sends(td)) == 2
        assert [a.state for a in await td.attempts()] == [AttemptState.FAILED, AttemptState.DOWNLOADING]

    @pytest.mark.parametrize("answer", ["accepted", "phantom", "throttled"])
    async def test_other_answers_keep_one_send(self, world, monkeypatch, answer):
        td, client = world
        requests = await self._overlap(td, client, monkeypatch, answer, False)

        assert requests == ["inbox wake"]
        assert len(td.drive.tasks) == (0 if answer == "throttled" else 1)
        assert len(await td.attempts()) == 1

    async def test_download_after_a_refusal_sends_it_again(self, world, monkeypatch):
        td, client = world
        torrent = await td.torrent(EP, length=700)
        stale_vendor_listing(monkeypatch, torrent)
        refuse_next_submit(td, "rejected")
        await queue(client, torrent.id)
        await settled()
        assert (await listed_row(client, torrent))["status"] == "refused"

        await queue(client, torrent.id)
        await settled()

        assert len(sends(td)) == 2
        assert [a.state for a in await td.attempts()] == [AttemptState.FAILED, AttemptState.DOWNLOADING]


class TestAnotherDispatchsRecordNeverStrandsTheRow:
    """The refresh's send is refused and, while it still fetches the
    manifest (out of the lane), the owner's Download starts the next attempt;
    the refresh then records the row downloaded because that attempt is
    live. The new attempt's send boundary asks only whether the owner turned
    the row off, and an attempt of it that ends before any task puts the
    row back to wait."""

    async def _refused_refresh_then_download(self, td, client, monkeypatch, second: str):
        torrent = await td.torrent(EP, length=700)
        stale_vendor_listing(monkeypatch, torrent)
        refuse_next_submit(td, "rejected")
        fetching, fetched = asyncio.Event(), asyncio.Event()
        real_manifest = InboxService._ensure_manifest

        async def held_manifest(self, *args, **kwargs):
            if not fetching.is_set():
                fetching.set()
                await fetched.wait()
            return await real_manifest(self, *args, **kwargs)

        monkeypatch.setattr(InboxService, "_ensure_manifest", held_manifest)
        refresh = asyncio.create_task(scheduled_refresh())
        await asyncio.wait_for(fetching.wait(), timeout=5)
        making, release = slow_folder(td, monkeypatch)
        if second == "rejected":
            refuse_next_submit(td, "rejected")
        await queue(client, torrent.id)
        await asyncio.wait_for(making.wait(), timeout=5)
        fetched.set()
        await asyncio.wait_for(refresh, timeout=5)
        assert (await td.torrent_row(torrent.id)).downloaded
        release.set()
        await settled()
        return torrent

    async def test_the_next_attempt_is_still_sent(self, world, monkeypatch):
        td, client = world
        torrent = await self._refused_refresh_then_download(td, client, monkeypatch, "accepted")

        assert len(sends(td)) == 2
        assert [a.state for a in await td.attempts()] == [AttemptState.FAILED, AttemptState.DOWNLOADING]
        assert (await td.torrent_row(torrent.id)).downloaded

    async def test_a_refusal_of_the_next_attempt_leaves_the_row_waiting(self, world, monkeypatch):
        td, client = world
        torrent = await self._refused_refresh_then_download(td, client, monkeypatch, "rejected")

        assert len(sends(td)) == 2
        assert [a.state for a in await td.attempts()] == [AttemptState.FAILED, AttemptState.FAILED]
        assert not (await td.torrent_row(torrent.id)).downloaded
        assert (await listed_row(client, torrent))["status"] == "refused"
        await scheduled_refresh()
        assert len(sends(td)) == 3
