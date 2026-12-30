"""Item 22 follow-up: the first send ``recover_submitting`` begins asks the
owner, and a refusal of it puts the row back to wait.

A Download (or a refresh) whose folder or folder listing failed once leaves
its attempt ``submitting`` with nothing sent and the row marked downloaded
(the attempt is live). The rename job's ledger tick then sends it. These
tests drive the real routes and the real rename job, with every downloader
factory and the ledger's drive replaced: a disable or filter the owner saved
meanwhile withdraws that send, a refusal of it shows in the Torrents list
and leaves the row to the next refresh, and a send already at the cloud
(accepted, unknown, throttled) is only read and reconciled; a throttled one
asks the owner again when its cooldown ends.
"""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.domain.ledger_states import AttemptState
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import Torrent, TorrentState
from module.scheduler.jobs import rename, rss_refresh
from module.services import ledger_runtime
from module.services.attempt_note import (
    NOT_SENT,
    SENDING,
    UNCERTAIN,
    WITHDRAWN,
    InventoryNote,
)
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import InboxService
from tests.inbox_helpers import INBOX, LIBRARY
from tests.test_ledger.test_manual_redownload_wake import (
    EP,
    listed_row,
    pause_first_inbox_submit,
    redownload,
    scheduled_refresh,
    sends,
    settled,
    stale_vendor_listing,
    waiting_behind_its_attempt,
    world,  # noqa: F401
)
from tests.test_ledger.test_u4_fix1 import refuse_next_submit


@pytest.fixture
def scene(world):  # noqa: F811
    """``test_manual_redownload_wake``'s world: the real routes over a
    fresh ledger database, FakeDrive, and a fake clock."""
    return world


@pytest.fixture(autouse=True)
def offline_downloaders(scene, monkeypatch):
    """Every ``create_downloader`` and the ledger's drive are fakes; the
    rename job's ledger tick builds its inbox on the fixture's drive."""
    td, _client = scene
    adapter = MagicMock(torrents_info=AsyncMock(return_value=[]))
    for module in list(sys.modules.values()):
        if getattr(module, "__name__", "").startswith("module.") and hasattr(module, "create_downloader"):
            monkeypatch.setattr(module, "create_downloader", lambda *_a, **_k: adapter)
    monkeypatch.setattr(ledger_runtime, "ledger_drive", lambda _config: td.drive)
    monkeypatch.setattr(ledger_runtime, "inbox_service", lambda session, _config, drive: InboxService(
        session, drive, library_path=LIBRARY, inbox=INBOX, fetcher=td.fetch, now_fn=td.clock))
    monkeypatch.setattr(rename, "AsyncSessionLocal", async_sessionmaker(bind=td.session.bind,
                                                                        expire_on_commit=False))
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)


async def rename_tick() -> None:
    with checked_entry("job rename"):
        await rename.rename_job()


async def edit(client, torrent, change: str) -> None:
    if change == "disable":
        response = await client.delete(f"/api/v1/bangumi/disable/{torrent.bangumi_id}", params={"file": "false"})
    elif change == "enable":
        response = await client.patch(f"/api/v1/bangumi/enable/{torrent.bangumi_id}")
    else:
        response = await client.patch(f"/api/v1/bangumi/update/{torrent.bangumi_id}", json={"filter": change})
    assert response.status_code == 200, response.text


def fail_once(td, monkeypatch, operation: str) -> list:
    """The drive's ``ensure_folder`` or ``children`` fails once."""
    real = getattr(td.drive, operation)
    failed: list = []

    async def once(*args, **kwargs):
        if not failed:
            failed.append(args)
            raise DriveError(f"synthetic transient failure in {operation}")
        return await real(*args, **kwargs)

    monkeypatch.setattr(td.drive, operation, once)
    return failed


async def unsent_attempt(td, client, monkeypatch, origin: str, preparation: str, name: str = EP):
    """A Download (or a refresh) whose preparation failed once: the attempt
    waits ``submitting``, nothing sent, the row marked downloaded."""
    torrent = await td.torrent(name, length=700)
    failed = fail_once(td, monkeypatch, "ensure_folder" if preparation == "ensure" else "children")
    before = len(sends(td))
    if origin == "manual":
        assert (await redownload(client, torrent.id)).status_code == 200
        await settled()
    else:
        await scheduled_refresh()
    (attempt,) = [a for a in await td.attempts() if a.torrent_id == torrent.id]
    assert attempt.state is AttemptState.SUBMITTING
    assert (attempt.inbox_folder_id is None) == (preparation == "ensure")
    assert len(sends(td)) == before and len(failed) == 1
    assert (await td.torrent_row(torrent.id)).downloaded
    return torrent, attempt


def note(attempt) -> InventoryNote:
    return InventoryNote.read(attempt.problem_detail)


def answer_at_cloud(td, monkeypatch, answer: str) -> tuple[asyncio.Event, asyncio.Event]:
    """The next send waits at the cloud, then the cloud answers ``answer``."""
    at_cloud, release = asyncio.Event(), asyncio.Event()
    real_submit = td.drive.submit

    async def held(url, folder_id):
        if not at_cloud.is_set():
            at_cloud.set()
            await release.wait()
            if answer != "accepted":
                td.drive.fail_next_write(answer)
        return await real_submit(url, folder_id)

    monkeypatch.setattr(td.drive, "submit", held)
    return at_cloud, release


PREPARATIONS = [("manual", "ensure"), ("manual", "listing"), ("rss", "ensure"), ("rss", "listing")]
# A Download picks the row, and no filter drops a picked row.
WITHDRAWING = [(*p, "disable") for p in PREPARATIONS] + [
    (*p, "Show - 01") for p in PREPARATIONS if p[0] == "rss"]


class TestRecoveryAsksTheOwnerBeforeItsFirstSend:
    @pytest.mark.parametrize("origin,preparation,change", WITHDRAWING)
    async def test_a_change_saved_after_a_failed_preparation_sends_nothing(self, scene, monkeypatch, origin,
                                                                           preparation, change):
        td, client = scene
        torrent, attempt = await unsent_attempt(td, client, monkeypatch, origin, preparation)

        await edit(client, torrent, change)
        await rename_tick()

        assert sends(td) == [] and not td.drive.tasks
        (failed,) = await td.attempts()
        assert (failed.id, failed.state) == (attempt.id, AttemptState.FAILED)
        assert note(failed).message.startswith(WITHDRAWN)
        assert not (await td.torrent_row(torrent.id)).downloaded
        await rename_tick()
        await scheduled_refresh()
        assert sends(td) == [] and len(await td.attempts()) == 1

    @pytest.mark.parametrize("preparation", ["ensure", "listing"])
    async def test_a_filter_saved_after_a_download_does_not_drop_it(self, scene, monkeypatch, preparation):
        td, client = scene
        torrent, attempt = await unsent_attempt(td, client, monkeypatch, "manual", preparation)

        await edit(client, torrent, "Show - 01")
        await rename_tick()

        assert [(a.id, a.state) for a in await td.attempts()] == [(attempt.id, AttemptState.DOWNLOADING)]
        assert len(sends(td)) == len(td.drive.tasks) == 1

    @pytest.mark.parametrize("origin,preparation", PREPARATIONS)
    async def test_a_row_still_wanted_is_sent_by_the_same_attempt(self, scene, monkeypatch, origin, preparation):
        td, client = scene
        torrent, attempt = await unsent_attempt(td, client, monkeypatch, origin, preparation)

        await rename_tick()

        assert len(sends(td)) == len(td.drive.tasks) == 1
        (sent,) = await td.attempts()
        assert (sent.id, sent.state) == (attempt.id, AttemptState.DOWNLOADING)
        assert (await td.torrent_row(torrent.id)).downloaded
        await scheduled_refresh()
        assert len(sends(td)) == 1

    @pytest.mark.parametrize("preparation", ["ensure", "listing"])
    @pytest.mark.parametrize("change", ["disable", "filter", "excluded"])
    async def test_a_change_saved_while_recovery_prepares_sends_nothing(self, scene, monkeypatch, preparation,
                                                                        change):
        """The filter route answers 409 while the rename job runs, so a
        filter (or an exclusion) here is written in a queue turn of its own."""
        td, client = scene
        origin = "rss" if change == "filter" else "manual"  # a filter drops no picked row
        torrent, attempt = await unsent_attempt(td, client, monkeypatch, origin, preparation)
        operation = "ensure_folder" if preparation == "ensure" else "walk"
        real = getattr(td.drive, operation)
        preparing, release = asyncio.Event(), asyncio.Event()

        async def held(*args, **kwargs):
            preparing.set()
            await release.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(td.drive, operation, held)
        tick = asyncio.create_task(rename_tick())
        await asyncio.wait_for(preparing.wait(), timeout=5)
        try:
            if change == "disable":
                await asyncio.wait_for(edit(client, torrent, change), timeout=5)
            else:
                async with serialized(td.session):
                    if change == "excluded":
                        (await td.session.get(Torrent, torrent.id)).state = TorrentState.EXCLUDED
                    else:
                        (await td.session.get(Bangumi, torrent.bangumi_id)).filter = "Show - 01"
                    await td.session.commit()
        finally:
            release.set()
        await asyncio.wait_for(tick, timeout=10)

        assert sends(td) == []
        (failed,) = await td.attempts()
        assert (failed.id, failed.state) == (attempt.id, AttemptState.FAILED)
        assert note(failed).message.startswith(WITHDRAWN)
        assert not (await td.torrent_row(torrent.id)).downloaded


class TestARefusalOfRecoverysSendRequeuesTheRow:
    async def test_the_refusal_shows_and_the_next_refresh_sends_it(self, scene, monkeypatch):
        td, client = scene
        torrent, attempt = await unsent_attempt(td, client, monkeypatch, "manual", "ensure")
        stale_vendor_listing(monkeypatch, torrent)
        refuse_next_submit(td, "rejected")

        await rename_tick()

        (failed,) = await td.attempts()
        assert (failed.id, failed.state, note(failed).submit) == (attempt.id, AttemptState.FAILED, NOT_SENT)
        assert not td.drive.tasks
        row = await listed_row(client, torrent)
        assert (row["status"], row["downloaded"]) == ("refused", False)
        assert "rejected" in row["refusal"]

        await scheduled_refresh()
        assert len(sends(td)) == 2 and len(td.drive.tasks) == 1
        assert [a.state for a in await td.attempts()] == [AttemptState.FAILED, AttemptState.DOWNLOADING]
        assert (await td.torrent_row(torrent.id)).downloaded

    async def test_a_refresh_and_a_download_that_overlap_the_refused_send_never_resend_it(self, scene,
                                                                                          monkeypatch):
        """A wake and a refresh both list the row while recovery's send is
        at the cloud and wait for the lane; the cloud refuses it; neither
        sends it again. The next refresh does. The owner's Download of a
        row whose attempt is live answers 409 and queues nothing now
        (2026-12-13), so the wake here meets a row put back to wait behind
        its attempt (a crash after the submit)."""
        td, client = scene
        torrent, _attempt = await unsent_attempt(td, client, monkeypatch, "rss", "listing")
        stale_vendor_listing(monkeypatch, torrent)
        woken, release_wake = pause_first_inbox_submit(monkeypatch)
        assert (await redownload(client, torrent.id)).status_code == 409
        await waiting_behind_its_attempt(td, torrent)
        rss_refresh.wake_inbox_dispatch([torrent.id])
        await asyncio.wait_for(woken.wait(), timeout=5)
        at_cloud, release = answer_at_cloud(td, monkeypatch, "rejected")
        tick = asyncio.create_task(rename_tick())
        await asyncio.wait_for(at_cloud.wait(), timeout=5)
        try:
            refresh = asyncio.create_task(scheduled_refresh())
            await asyncio.sleep(0.1)
            assert not refresh.done()
        finally:
            release.set()
        await asyncio.wait_for(tick, timeout=10)
        release_wake.set()
        await asyncio.wait_for(refresh, timeout=10)
        await settled()

        assert len(sends(td)) == 1 and not td.drive.tasks
        assert [a.state for a in await td.attempts()] == [AttemptState.FAILED]
        row = await listed_row(client, torrent)
        assert (row["status"], row["downloaded"]) == ("refused", False)
        await scheduled_refresh()
        assert len(sends(td)) == 2 and len(td.drive.tasks) == 1

    async def test_another_rows_attempt_and_mark_stay(self, scene, monkeypatch):
        td, client = scene
        other = await td.torrent("[Fixture] Show - 02.mkv", length=700)
        await scheduled_refresh()
        (other_attempt,) = await td.attempts()
        torrent, attempt = await unsent_attempt(td, client, monkeypatch, "manual", "ensure")
        refuse_next_submit(td, "rejected")

        await rename_tick()

        attempts = {a.id: a for a in await td.attempts()}
        assert attempts[other_attempt.id].state is AttemptState.DOWNLOADING
        assert attempts[attempt.id].state is AttemptState.FAILED
        assert (await td.torrent_row(other.id)).downloaded
        assert not (await td.torrent_row(torrent.id)).downloaded


class TestASendAtTheCloudIsOnlyReconciled:
    """The owner disables the card while recovery's send is at the cloud."""

    async def _disabled_while_recovery_sends(self, td, client, monkeypatch, answer: str):
        torrent, attempt = await unsent_attempt(td, client, monkeypatch, "manual", "ensure")
        at_cloud, release = answer_at_cloud(td, monkeypatch, answer)
        tick = asyncio.create_task(rename_tick())
        await asyncio.wait_for(at_cloud.wait(), timeout=5)
        try:
            assert note((await td.attempts())[0]).submit == SENDING
            await asyncio.wait_for(edit(client, torrent, "disable"), timeout=5)
        finally:
            release.set()
        await asyncio.wait_for(tick, timeout=10)
        return torrent, attempt

    async def test_an_accepted_send_downloads(self, scene, monkeypatch):
        td, client = scene
        _torrent, attempt = await self._disabled_while_recovery_sends(td, client, monkeypatch, "accepted")

        (sent,) = await td.attempts()
        assert (sent.id, sent.state) == (attempt.id, AttemptState.DOWNLOADING)
        assert len(sends(td)) == len(td.drive.tasks) == 1

    async def test_an_unknown_outcome_is_read_and_never_sent_again(self, scene, monkeypatch):
        """The task's root file is not in the folder yet, so ``tasks_in``
        cannot show it: the attempt stays ``uncertain`` until it does."""
        td, client = scene
        _torrent, attempt = await self._disabled_while_recovery_sends(td, client, monkeypatch, "phantom")
        (waiting,) = await td.attempts()
        assert (waiting.state, note(waiting).submit) == (AttemptState.SUBMITTING, UNCERTAIN)

        await rename_tick()
        (still,) = await td.attempts()
        assert (still.id, still.state, note(still).submit) == (attempt.id, AttemptState.SUBMITTING, UNCERTAIN)
        (task,) = td.drive.tasks
        td.drive.finish_task(task, {EP: (700, "video/x-matroska")})
        await rename_tick()

        (found,) = await td.attempts()
        assert found.id == attempt.id and found.state is not AttemptState.SUBMITTING
        assert found.state is not AttemptState.FAILED
        assert len(sends(td)) == len(td.drive.tasks) == 1

    @pytest.mark.parametrize("enabled_again", [False, True], ids=["disabled", "enabled-again"])
    async def test_a_throttled_send_keeps_its_cooldown_and_asks_the_owner_again(self, scene, monkeypatch,
                                                                                enabled_again):
        td, client = scene
        torrent, attempt = await self._disabled_while_recovery_sends(td, client, monkeypatch, "throttled")
        (waiting,) = await td.attempts()
        assert (waiting.state, note(waiting).submit) == (AttemptState.SUBMITTING, NOT_SENT)
        if enabled_again:
            await edit(client, torrent, "enable")

        td.clock.tick(minutes=9, seconds=59)
        await rename_tick()
        assert len(sends(td)) == 1
        td.clock.tick(seconds=1)
        await rename_tick()

        (after,) = await td.attempts()
        assert after.id == attempt.id
        if enabled_again:
            assert after.state is AttemptState.DOWNLOADING
            assert len(sends(td)) == 2 and len(td.drive.tasks) == 1
            assert {parent for _, parent in sends(td)} == {waiting.inbox_folder_id}
        else:
            assert after.state is AttemptState.FAILED and note(after).message.startswith(WITHDRAWN)
            assert len(sends(td)) == 1 and not td.drive.tasks
            assert not (await td.torrent_row(torrent.id)).downloaded


class TestADispatchsSendAtTheCloud:
    """The verifier's ``issued-recovery`` probe: the owner disables the card
    while the Download's own send is at the cloud, then the rename job runs."""

    @pytest.mark.parametrize("answer", ["phantom", "lost", "throttled", "accepted"])
    async def test_only_a_throttled_send_asks_the_owner_again(self, scene, monkeypatch, answer):
        td, client = scene
        torrent = await td.torrent(EP, length=700)
        at_cloud, release = answer_at_cloud(td, monkeypatch, answer)
        assert (await redownload(client, torrent.id)).status_code == 200
        await asyncio.wait_for(at_cloud.wait(), timeout=5)
        try:
            (current,) = await td.attempts()
            assert note(current).submit == SENDING
            await asyncio.wait_for(edit(client, torrent, "disable"), timeout=5)
        finally:
            release.set()
        await settled()
        if answer == "throttled":
            td.clock.tick(minutes=9, seconds=59)
            await rename_tick()
            assert len(sends(td)) == 1
            td.clock.tick(seconds=1)
        elif answer == "lost":
            td.clock.tick(hours=1)
        await rename_tick()

        (after,) = await td.attempts()
        assert after.id == current.id and len(sends(td)) == 1
        assert len(td.drive.tasks) == (0 if answer in ("lost", "throttled") else 1)
        expected = {"lost": AttemptState.FAILED, "throttled": AttemptState.FAILED,
                    "phantom": AttemptState.SUBMITTING}.get(answer, AttemptState.DOWNLOADING)
        assert after.state is expected
        if answer == "throttled":
            assert note(after).message.startswith(WITHDRAWN)
            assert not (await td.torrent_row(torrent.id)).downloaded
