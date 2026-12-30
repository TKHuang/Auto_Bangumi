"""A download speaks only for itself (``.scratch/decide-then-do`` section C).

PikPak keeps the finished task of a torrent downloaded again, so two tasks
carry one hash. The real routes, services and PikPak adapter run here over a
``FakeDrive``: a task answers for the attempt that holds its ID, an attempt
writes on its torrent until the torrent is queued again, and an episode is
there while the official video the ledger holds is."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from module.domain.ledger_states import (
    AttemptState,
    FileKind,
    MemberDisposition,
    OpState,
    Placement,
)
from module.domain.models.torrent import RenameStatus
from module.domain.value_objects import TrackedTorrent
from module.models import BangumiCandidate
from module.models.bangumi import BangumiRead
from module.repositories.bangumi import BangumiRepository
from module.scheduler.jobs import cloud_status, rss_refresh
from module.services import card_status, torrent_status
from module.services.collector import SeasonCollectorService
from module.services.downloader.cloud_drive import DriveError
from module.services.downloader.pikpak import PikPakDownloader
from module.services.ledger_ops import Result
from module.services.tidy import TidyService
from tests.fake_drive import Crash, FakeDrive, Task
from tests.inbox_helpers import LIBRARY
from tests.test_ledger.test_manual_redownload_wake import (  # noqa: F401
    EP,
    VIDEO,
    completed_count,
    listed_row,
    queue,
    scheduled_refresh,
    settled,
    world,
)
from tests.test_ledger.test_u4_fix1 import refuse_next_submit
from tests.tidy_helpers import SEASON

PHASES = {"pending": "PHASE_TYPE_PENDING", "running": "PHASE_TYPE_RUNNING", "complete": "PHASE_TYPE_COMPLETE",
          "error": "PHASE_TYPE_ERROR"}


class Tasks:
    """The drive's tasks as PikPak's task list shows them."""

    def __init__(self, drive: FakeDrive):
        self.drive = drive
        self.down = False

    async def get_all(self) -> list[dict]:
        if self.down:
            raise DriveError("PikPak is unreachable")
        return [{"id": t.task_id, "phase": PHASES[t.phase], "progress": 100 if t.phase == "complete" or
                 t.error_detail == "task_file_deleted" else 40, "file_id": t.root_file_id, "file_url": t.url,
                 "name": EP, "file_name": EP, "file_size": 700, "params": {"error_detail": t.error_detail}}
                for t in self.drive.tasks.values()]


def adapter(drive: FakeDrive) -> PikPakDownloader:
    """The real adapter; a folder looked up by its path has nothing in it."""
    pikpak = object.__new__(PikPakDownloader)
    vars(pikpak).update(
        _drive=drive, _tasks=Tasks(drive),
        _fs=MagicMock(list_files_in_folder=AsyncMock(return_value=[]),
                      list_direct_files_in_folder=AsyncMock(return_value=[])))
    return pikpak


@pytest.fixture
def show(world, monkeypatch):  # noqa: F811
    td, client = world
    pikpak = adapter(td.drive)
    monkeypatch.setattr(torrent_status, "create_downloader", lambda _: pikpak)
    monkeypatch.setattr(cloud_status, "create_downloader", lambda _: pikpak)
    monkeypatch.setattr(cloud_status, "AsyncSessionLocal", rss_refresh.AsyncSessionLocal)
    return SimpleNamespace(td=td, client=client, pikpak=pikpak)


async def restart(td) -> None:
    """The process ends: nothing it held in memory is left."""
    await td.session.rollback()
    td.session.expunge_all()
    card_status.CLOUD_STATUS.snapshot = {}
    td.drive._crash_in = None
    td.tidy = TidyService(td.session, td.drive, library_path=LIBRARY)
    td.executor = td.tidy.executor
    td.executor.sleep = td._sleep


async def arrive(td, attempt) -> None:
    td.drive.finish_task(attempt.pikpak_task_id, {EP: VIDEO})
    assert await td.call("advance", attempt.id) is AttemptState.COMPLETE


async def downloaded(show, *, tidy: bool = True):
    """The episode, downloaded once and in the library."""
    torrent = await show.td.torrent(EP, length=700)
    await scheduled_refresh()
    (first,) = await show.td.attempts()
    await arrive(show.td, first)
    if tidy:
        await show.td.tidy_attempt(first.id)
        assert (await show.td.torrent_row(torrent.id)).rename_status is RenameStatus.DONE
    return torrent, first


async def again(show, torrent):
    """The owner downloads it again; the attempt of the new download."""
    await queue(show.client, torrent.id)
    await settled()
    return (await show.td.attempts())[-1]


async def status(show, torrent) -> tuple[str, float]:
    row = await listed_row(show.client, torrent)
    return row["status"], row["progress"]


async def official(td, torrent) -> list[str]:
    members = {m.file_ref for m in await td.members() if m.torrent_id == torrent.id}
    return [td.drive.path_of(f.file_id) for a in await td.attempts() for f in await td.ledger(a.id)
            if f.id in members and f.placement is Placement.OFFICIAL]


class TestARowIsItsNewestAttempt:
    async def test_the_finished_task_of_the_hash_never_speaks_for_the_new_download(self, show):
        torrent, first = await downloaded(show)
        assert await status(show, torrent) == ("completed", 1.0)

        second = await again(show, torrent)

        assert show.td.drive.tasks[first.pikpak_task_id].phase == "complete"
        show.td.drive.start_task(second.pikpak_task_id)
        assert await status(show, torrent) == ("downloading", 0.4)
        await restart(show.td)
        assert await status(show, torrent) == ("downloading", 0.4)
        del show.td.drive.tasks[second.pikpak_task_id]
        assert await status(show, torrent) == ("downloading", 0)

    async def test_a_failed_download_reads_error_beside_the_old_finished_task(self, show):
        torrent, _ = await downloaded(show, tidy=False)
        second = await again(show, torrent)
        show.td.drive.fail_task(second.pikpak_task_id)
        assert await show.td.call("advance", second.id) is AttemptState.FAILED

        assert await status(show, torrent) == ("error", 0)
        assert await completed_count(show.client, torrent) == 0

    async def test_a_download_whose_only_file_was_deleted_reads_missing(self, show):
        torrent, first = await downloaded(show)
        show.td.drive.fail_task(first.pikpak_task_id, "task_file_deleted")
        assert await status(show, torrent) == ("completed", 1.0), "PikPak's word alone, the file is there"

        show.td.drive.vanish(first.root_file_id)

        assert await status(show, torrent) == ("missing", 1.0)

    async def test_the_unreachable_list_is_said(self, show):
        torrent, _ = await downloaded(show)
        show.pikpak._tasks.down = True

        assert (await status(show, torrent))[0] == "downloader_unreachable"


async def stopped_place(show):
    """The first download is complete; its PLACE waits for the owner over a
    file that has the official name."""
    torrent, first = await downloaded(show, tidy=False)
    theirs = show.td.drive.put_file(await show.td.drive.ensure_folder(SEASON), "Show S01E01.mkv", size=5)
    await show.td.tidy_attempt(first.id)
    (op,) = await show.td.ops()
    assert op.state is OpState.NEEDS_OWNER
    return torrent, first, op.id, theirs


@pytest.fixture
def no_wake(monkeypatch):
    """The wake after the click is lost: only the next refresh sends."""
    monkeypatch.setattr(rss_refresh, "wake_inbox_dispatch", lambda _ids: None)


class TestAnOlderDownloadNeverWritesOnARowQueuedAgain:
    async def _untouched(self, show, torrent, *, sent: bool) -> None:
        row = await show.td.torrent_row(torrent.id)
        assert (row.downloaded, row.renamed_at, row.renamed_file_count, row.rename_status) == (
            sent, None, None, RenameStatus.PENDING)

    @pytest.mark.parametrize("sent", [False, True], ids=["before-the-new-attempt", "after-the-new-attempt"])
    @pytest.mark.parametrize("answer", ["retry", "discard"])
    async def test_its_stopped_place_ends_later(self, show, no_wake, sent, answer):
        torrent, first, op_id, theirs = await stopped_place(show)
        await queue(show.client, torrent.id)
        if sent:
            await scheduled_refresh()
        assert len(await show.td.attempts()) == 1 + sent
        await restart(show.td)

        if answer == "retry":
            show.td.drive.vanish(theirs)
        assert (await show.td.run(show.td.tidy.ops, answer, op_id)).result is Result.DONE

        await self._untouched(show, torrent, sent=sent)
        assert await official(show.td, torrent) == ([f"{SEASON}/Show S01E01.mkv"] if answer == "retry" else [])
        assert await completed_count(show.client, torrent) == 1, "placed, or the owner's own file kept as the video"
        assert (await status(show, torrent))[0] == ("stalledDL" if sent else "queued")

        await scheduled_refresh()
        second = (await show.td.attempts())[-1]
        assert second.id != first.id
        await arrive(show.td, second)
        assert (await show.td.torrent_row(torrent.id)).downloaded
        assert await completed_count(show.client, torrent) == 1

    @pytest.mark.parametrize("sent", [False, True], ids=["before-the-new-attempt", "after-the-new-attempt"])
    @pytest.mark.parametrize("calls", range(1, 12, 2))
    async def test_its_place_a_crash_cut_short_ends_after_the_restart(self, show, no_wake, sent, calls):
        torrent, first = await downloaded(show, tidy=False)
        show.td.drive.crash_after(calls)
        try:
            await show.td.tidy_attempt(first.id)
        except Crash:
            pass
        await restart(show.td)
        await queue(show.client, torrent.id)
        if sent:
            await scheduled_refresh()
        await restart(show.td)

        await show.td.settle()

        assert await official(show.td, torrent) == [f"{SEASON}/Show S01E01.mkv"]
        await self._untouched(show, torrent, sent=sent)
        assert await completed_count(show.client, torrent) == 1

    @pytest.mark.parametrize("sent", [False, True], ids=["before-the-new-attempt", "after-the-new-attempt"])
    @pytest.mark.parametrize("answer", ["replace", "reject"])
    async def test_its_waiting_video_is_answered_later(self, show, no_wake, sent, answer):
        td = show.td
        plays, _ = await downloaded(show)
        name = "[B] Show - 01 [1080p].mkv"
        torrent = await td.torrent(name, length=800, group="B")
        await scheduled_refresh()
        waiting = (await td.attempts())[-1]
        td.drive.finish_task(waiting.pikpak_task_id, {name: (800, VIDEO[1])})
        assert await td.call("advance", waiting.id) is AttemptState.COMPLETE
        await td.tidy_attempt(waiting.id)
        (member,) = [m for m in await td.members() if m.torrent_id == torrent.id]
        assert member.disposition is MemberDisposition.AWAITING_OWNER
        await queue(show.client, torrent.id)
        if sent:
            await scheduled_refresh()
        await restart(td)
        slot = (await td.slots())["E01"]

        assert (await td.run(td.tidy.ops, answer, slot.id, member.id, slot.version)).result is Result.DONE

        await self._untouched(show, torrent, sent=sent)
        assert await official(td, torrent) == ([f"{SEASON}/Show S01E01.mkv"] if answer == "replace" else [])
        assert (await status(show, torrent))[0] == ("stalledDL" if sent else "queued")
        assert await completed_count(show.client, plays) == 1

    async def test_a_download_that_ends_after_a_lost_receipt_still_marks_its_row(self, show):
        """The row waits and its newest attempt is live: only the record of
        the send was lost, nothing was queued again."""
        torrent = await show.td.torrent(EP, length=700)
        attempt_id = await show.td.call("submit", torrent.id)
        assert not (await show.td.torrent_row(torrent.id)).downloaded
        await restart(show.td)

        await arrive(show.td, await show.td.attempt(attempt_id))

        assert (await show.td.torrent_row(torrent.id)).downloaded


async def refused(show, torrent) -> str:
    refuse_next_submit(show.td, "rejected")
    await again(show, torrent)
    return "refused"


async def unanswered(show, torrent) -> str:
    refuse_next_submit(show.td, "phantom")
    await again(show, torrent)
    return "queued"


async def running(show, torrent) -> str:
    show.td.drive.start_task((await again(show, torrent)).pikpak_task_id)
    return "downloading"


async def failed(show, torrent) -> str:
    second = await again(show, torrent)
    show.td.drive.fail_task(second.pikpak_task_id)
    assert await show.td.call("advance", second.id) is AttemptState.FAILED
    return "error"


async def given_up(show, torrent) -> str:
    second = await again(show, torrent)
    async with show.td.service._turn():
        assert await show.td.repo.advance_attempt(second.id, AttemptState.DOWNLOADING, AttemptState.ABANDONED)
    return "archived"


async def from_a_folder(show):
    """The episode in the library from a download of two files: its task's
    root was the folder they arrived in, trashed once it is empty."""
    td = show.td
    torrent = await td.torrent("[Fixture] Show - 01", {EP: 700, "a.ass": 10})
    await scheduled_refresh()
    (first,) = await td.attempts()
    td.drive.finish_task(first.pikpak_task_id, {EP: VIDEO, "a.ass": (10, "text/x-ssa")}, root_name=torrent.name)
    assert await td.call("advance", first.id) is AttemptState.COMPLETE
    await td.tidy_attempt(first.id)
    (video,) = [f for f in await td.ledger(first.id) if f.kind is FileKind.VIDEO]
    td.drive.nodes[first.root_file_id].trashed = True
    td.drive.fail_task(first.pikpak_task_id, "task_file_deleted")
    return torrent, video


class TestTheOfficialVideoDecidesTheCard:
    @pytest.mark.parametrize("ends", [refused, unanswered, running, failed, given_up])
    async def test_a_download_of_it_never_takes_the_episode_away(self, show, ends):
        torrent, _ = await downloaded(show)
        await cloud_status.cloud_status_job()
        assert await completed_count(show.client, torrent) == 1

        reads = await ends(show, torrent)

        for _ in range(2):
            assert await completed_count(show.client, torrent) == 1
            await cloud_status.cloud_status_job()
            assert await completed_count(show.client, torrent) == 1
            assert (await status(show, torrent))[0] == reads
            await restart(show.td)

    async def test_a_scan_that_sees_the_video_gone_takes_it_away_whatever_downloads(self, show):
        torrent, first = await downloaded(show)
        await running(show, torrent)
        show.td.drive.fail_task(first.pikpak_task_id, "task_file_deleted")
        await cloud_status.cloud_status_job()
        assert await completed_count(show.client, torrent) == 1

        show.td.drive.vanish(first.root_file_id)
        await cloud_status.cloud_status_job()
        assert await completed_count(show.client, torrent) == 0

        show.pikpak._tasks.down = True
        await cloud_status.cloud_status_job()
        assert await completed_count(show.client, torrent) == 0, "no answer is not an empty one"

        show.pikpak._tasks.down = False
        second = (await show.td.attempts())[-1]
        await arrive(show.td, second)
        assert await completed_count(show.client, torrent) == 1

    async def test_a_video_from_a_folder_is_read_by_its_own_id(self, show):
        """PikPak's word on the task's root says nothing of the video."""
        td = show.td
        torrent, video = await from_a_folder(show)

        await cloud_status.cloud_status_job()
        assert await completed_count(show.client, torrent) == 1
        assert (await status(show, torrent))[0] == "archived"

        td.drive.omit(video.file_id)
        await cloud_status.cloud_status_job()
        assert await completed_count(show.client, torrent) == 1, "a listing may leave a file out"

        td.drive.vanish(video.file_id)
        td.drive.blind(video.file_id)
        await cloud_status.cloud_status_job()
        assert await completed_count(show.client, torrent) == 1, "a read that does not say publishes nothing"

        await cloud_status.cloud_status_job()
        assert await completed_count(show.client, torrent) == 0

    async def test_a_lost_season_folder_never_holds_up_the_scan(self, show):
        torrent, _ = await from_a_folder(show)
        show.td.drive.nodes[show.td.folder(SEASON)].trashed = True

        await cloud_status.cloud_status_job()

        assert card_status.CLOUD_STATUS.last_error is None
        assert await completed_count(show.client, torrent) == 0


class TestOnlyARowFromBeforeTheLedgerIsMatchedByItsHash:
    HASH = "a" * 40

    def _drive(self) -> FakeDrive:
        drive = FakeDrive()
        url = f"magnet:?xt=urn:btih:{self.HASH}"
        for task_id, phase in (("VOold", "complete"), ("VOnew", "running")):
            drive.tasks[task_id] = Task(task_id, url, "D1", phase=phase, root_file_id="F1")
        return drive

    async def test_each_torrent_is_answered_by_its_own_task(self):
        pikpak = adapter(self._drive())
        tracked = [TrackedTorrent(self.HASH, "", task_id="VOnew"), TrackedTorrent(self.HASH, "", task_id="VOold"),
                   TrackedTorrent(self.HASH, "", task_id="VOgone")]

        assert {i.key: i.state for i in await pikpak.torrents_info(tracked, status_filter="all")} == {
            "VOnew": "downloading", "VOold": "completed"}
        states = await pikpak.get_hash_status_map(tracked)
        assert {t.key: states.get(t.key) for t in tracked} == {
            "VOnew": "downloading", "VOold": "completed", "VOgone": None}

    async def test_a_task_an_attempt_holds_never_answers_for_the_hash(self):
        pikpak = adapter(self._drive())
        old = TrackedTorrent(self.HASH, "/Bangumi/Show", held_tasks=frozenset({"VOold"}))

        (info,) = await pikpak.torrents_info([old], status_filter="all")
        assert (info.key, info.state) == (self.HASH, "downloading")
        assert await pikpak.get_hash_status_map([old]) == {self.HASH: "downloading"}


async def test_a_season_collected_for_a_new_card_is_sent_although_another_card_has_a_task_of_the_hash(
        show, monkeypatch):
    """The other card's task says nothing of a row that was never sent."""
    td = show.td
    other, _ = await downloaded(show)
    card = (await td.torrent("[Fixture] Show - 02.mkv", length=700)).bangumi_id
    found = [SimpleNamespace(name=EP, url=other.url, homepage=None, hash=other.hash)]
    async with rss_refresh.AsyncSessionLocal() as session:
        saved = BangumiRead.from_row(await BangumiRepository(session).get_by_id(card))
        bangumi = BangumiCandidate.model_validate({**saved.model_dump(), "version": saved.version})
        with monkeypatch.context() as patched:
            patched.setattr(asyncio, "to_thread", AsyncMock(return_value=found))
            answer = await SeasonCollectorService.collect_season(session, show.pikpak, bangumi, link=None)
    assert answer.status, answer.msg_en
    assert "already in download client" not in answer.msg_en

    await scheduled_refresh()

    (row,) = [t for t in await td.rows(type(other)) if t.bangumi_id == card and t.hash == other.hash]
    assert [a.state for a in await td.attempts() if a.torrent_id == row.id] == [AttemptState.DOWNLOADING]
    assert (await status(show, row))[0] == "stalledDL"
