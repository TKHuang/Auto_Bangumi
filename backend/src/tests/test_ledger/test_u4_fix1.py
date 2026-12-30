"""Direction A U4, review round 1: the six everyday faults the three
reviewers reproduced, each against FakeDrive with ``AB_STRICT_MUTATIONS``.

1. Plan B: the official video's subtitles are its own cut's; a TV
   subtitle never takes the official name beside the uncensored video.
2. ``SP 01`` is a special: its own slot and name, never ``E01``'s.
3. A subtitle whose move the drive refused fails alone; the video placed,
   the op commits and the torrent is done.
4. An episode a release before it holds (``needs_owner``) waits; the new
   release's other episodes are placed.
5. A refused submit leaves the torrent waiting for the next refresh; an
   attempt that completes marks its torrent downloaded (a crash may lose
   the refresh's record); the scheduled refresh sends queued PikPak
   downloads with no feed read.
6. A download folder the owner moved out of the inbox is never tidied out
   of the owner's folder, before or after its op was opened.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry, downloader_lane
from module.conf import settings
from module.domain.ledger_states import (
    AttemptState,
    FileKind,
    OpState,
    Placement,
    StepState,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import RenameStatus
from module.domain.stop_record import (
    MOVED_ELSEWHERE,
    SUBTITLE_FAILED,
    WRITE_REFUSED,
)
from module.scheduler.jobs import rss_refresh
from module.services.bangumi_download import redownload_torrent
from module.services.downloader.cloud_drive import DriveError
from tests.inbox_helpers import ledger_session
from tests.tidy_helpers import SEASON, Tidier

EP1 = "[A] Show - 01 [1080p].mkv"
EP2 = "[A] Show - 02 [1080p].mkv"


@pytest.fixture
async def td(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    async with ledger_session(tmp_path / "fix1.db") as session:
        tidier = Tidier(session)
        monkeypatch.setattr(rss_refresh, "inbox_service", lambda _session, _config: tidier.service)
        yield tidier


async def refresh(td) -> None:
    with checked_entry("fix1: refresh"):
        await rss_refresh._trigger_downloads(td.session, MagicMock())


def submits(td) -> int:
    return sum(1 for name, _ in td.drive.write_calls if name == "submit")


def refuse_next_submit(td, mode: str) -> None:
    def on_call(name, _args):
        if name == "submit":
            td.drive.on_call = None
            td.drive.fail_next_write(mode)

    td.drive.on_call = on_call


# 1. Plan B subtitles


@pytest.mark.parametrize("uncensored_subtitle", [True, False], ids=["both-cuts", "tv-only"])
async def test_plan_b_official_subtitle_is_the_uncensored_cuts_own(td, uncensored_subtitle):
    title = "[A] Show - 03"
    files = {f"{title} [TV].mkv": 800, f"{title} [TV].tc.ass": 11, f"{title} [Uncensored].mkv": 900}
    if uncensored_subtitle:
        files[f"{title} [Uncensored].tc.ass"] = 13
    torrent = await td.torrent(title, files)
    attempt_id = await td.complete(torrent, files, root_name=title)
    await td.tidy_attempt(attempt_id)
    subtitles = {r.source_rel_path.rsplit("/", 1)[-1]: r for r in await td.ledger(attempt_id)
                 if r.kind is FileKind.SUBTITLE}
    assert subtitles[f"{title} [TV].tc.ass"].placement is Placement.INBOX
    official = [name for name, r in subtitles.items() if r.placement is Placement.OFFICIAL]
    assert official == ([f"{title} [Uncensored].tc.ass"] if uncensored_subtitle else [])
    assert ("Show S01E03.tc.ass" in td.names(SEASON)) is uncensored_subtitle
    assert td.names(f"{SEASON}/.versions") == ["Show S01E03 - TV.mkv"]
    assert (await td.ops())[0].state is OpState.COMMITTED


async def test_plan_b_subtitle_of_no_cut_still_follows_the_official_video(td):
    title = "[A] Show - 03"
    files = {f"{title} [TV].mkv": 800, f"{title} [Uncensored].mkv": 900, f"{title}.sc.ass": 5}
    torrent = await td.torrent(title, files)
    attempt_id = await td.complete(torrent, files, root_name=title)
    await td.tidy_attempt(attempt_id)
    assert "Show S01E03.sc.ass" in td.names(SEASON)


# 2. Specials


async def test_a_special_never_takes_the_regular_episode_slot(td):
    special = "[A] Show SP 01 [1080p].mkv"
    first = await td.torrent(special, length=800, salt="special")
    await td.tidy_attempt(await td.complete(first, {special: 800}))
    regular = await td.torrent(EP1, length=700, salt="regular")
    result = await td.tidy_attempt(await td.complete(regular, {EP1: 700}))
    assert set(await td.slots()) == {"SP01", "E01"}
    assert result.waiting_slots == []
    assert td.names(SEASON) == ["Show S01E01.mkv", "Show SP 01.mkv"]


async def test_the_offset_counts_the_regular_episodes_and_no_special(td):
    for name, size in (("[A] Show - 13 [1080p].mkv", 700), ("[A] Show SP 01 [1080p].mkv", 800)):
        torrent = await td.torrent(name, length=size, salt=name)
        await td.session.execute(update(Bangumi).values(offset=-12))
        await td.session.commit()
        await td.tidy_attempt(await td.complete(torrent, {name: size}))
    assert set(await td.slots()) == {"E01", "SP01"}
    assert td.names(SEASON) == ["Show S01E01.mkv", "Show SP 01.mkv"]


# 3. A refused subtitle write


async def test_a_refused_subtitle_move_fails_alone_and_the_torrent_is_done(td):
    name = "[A] Show - 01"
    files = {EP1: 700, f"{name}.tc.ass": 15}
    torrent = await td.torrent(name, files)
    attempt_id = await td.complete(torrent, files, root_name=name)
    sub = next(r for r in await td.ledger(attempt_id) if r.kind is FileKind.SUBTITLE)
    real_move = td.drive.move

    async def refuse_subtitle(file_id, parent_id):
        if file_id == sub.file_id:
            raise DriveError("PikPak POST files:batchMove: 403 access denied")
        await real_move(file_id, parent_id)

    td.drive.move = refuse_subtitle
    await td.tidy_attempt(attempt_id)
    (op,) = await td.ops()
    (step,) = [s for s in await td.steps(op.id) if not s.required]
    assert (op.state, step.state) == (OpState.COMMITTED, StepState.FAILED)
    assert step.detail.startswith(f"{SUBTITLE_FAILED}: {WRITE_REFUSED}")
    assert (await td.torrent_row(torrent.id)).rename_status is RenameStatus.DONE
    assert td.names(SEASON) == ["Show S01E01.mkv"]


async def test_a_late_subtitle_move_the_drive_accepted_is_waited_for(td):
    name = "[A] Show - 01"
    files = {EP1: 700, f"{name}.tc.ass": 15}
    torrent = await td.torrent(name, files)
    await td.complete(torrent, files, root_name=name)
    td.drive.move_lag = 5
    for _ in range(10):
        await td.tidy_pass()
        (op,) = await td.ops() or (None,)
        if op is not None and op.state is OpState.COMMITTED:
            break
    assert op.state is OpState.COMMITTED
    assert all(s.state is StepState.VERIFIED for s in await td.steps(op.id))
    assert td.names(SEASON) == ["Show S01E01.mkv", "Show S01E01.tc.ass"]


# 4. A slot held by a release stopped for the owner


async def test_a_release_stopped_for_the_owner_holds_only_its_own_episode(td):
    first = await td.torrent(EP1, length=700, salt="first")
    first_attempt = await td.complete(first, {EP1: 700})
    season = await td.drive.ensure_folder(SEASON)
    theirs = td.drive.put_file(season, "Show S01E01.mp4", 1000)
    await td.tidy_attempt(first_attempt)
    (stopped,) = await td.ops()
    assert (stopped.state, stopped.error_code) == (OpState.NEEDS_OWNER, "name_taken")

    title = "[A] Show [01-02]"
    files = {EP1: 800, EP2: 750}
    batch = await td.torrent(title, files, salt="batch")
    batch_attempt = await td.complete(batch, files, root_name=title)
    for _ in range(2):
        await td.tidy_pass()
    rows = {r.source_rel_path.rsplit("/", 1)[-1]: r for r in await td.ledger(batch_attempt)}
    assert rows[EP1].placement is Placement.INBOX and rows[EP1].slot_id is None
    assert rows[EP2].placement is Placement.OFFICIAL
    assert "Show S01E02.mkv" in td.names(SEASON)
    assert td.drive.live(theirs).size == 1000
    assert (await td.torrent_row(batch.id)).rename_status is not RenameStatus.DONE
    assert [op.state for op in await td.ops()] == [OpState.NEEDS_OWNER, OpState.COMMITTED]


# 5. Submit, refusal, restart and the scheduled refresh


@pytest.mark.parametrize("refusal", ["duplicate", "rejected"])
async def test_a_refused_submit_leaves_the_torrent_for_the_next_refresh(td, refusal):
    torrent = await td.torrent(EP1, length=700)
    refuse_next_submit(td, refusal)
    await refresh(td)
    (failed,) = await td.attempts()
    assert failed.state is AttemptState.FAILED
    assert not (await td.torrent_row(torrent.id)).downloaded
    await refresh(td)
    assert [a.state for a in await td.attempts()] == [AttemptState.FAILED, AttemptState.DOWNLOADING]
    assert (await td.torrent_row(torrent.id)).downloaded
    assert submits(td) == 2


async def test_a_throttled_submit_is_still_taken_by_its_attempt(td):
    torrent = await td.torrent(EP1, length=700)
    refuse_next_submit(td, "throttled")
    await refresh(td)
    (attempt,) = await td.attempts()
    assert attempt.state is AttemptState.SUBMITTING
    assert (await td.torrent_row(torrent.id)).downloaded
    await refresh(td)
    assert submits(td) == 1


async def test_an_attempt_that_completes_marks_its_torrent_downloaded(td, monkeypatch):
    torrent = await td.torrent(EP1, length=700)

    async def lost(*_args):
        return None

    monkeypatch.setattr(rss_refresh, "_record_submitted", lost)
    await refresh(td)
    (attempt,) = await td.attempts()
    assert not (await td.torrent_row(torrent.id)).downloaded
    monkeypatch.undo()
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(rss_refresh, "inbox_service", lambda _session, _config: td.service)
    td.drive.finish_task(attempt.pikpak_task_id, {EP1: (700, "video/x-matroska")})
    assert await td.call("advance", attempt.id) is AttemptState.COMPLETE
    assert (await td.torrent_row(torrent.id)).downloaded
    await refresh(td)
    assert [a.state for a in await td.attempts()] == [AttemptState.COMPLETE]

    with checked_entry("fix1: redownload"):
        assert (await redownload_torrent(td.session, torrent.id)).status_code == 200
    await refresh(td)
    assert [a.state for a in await td.attempts()] == [AttemptState.COMPLETE, AttemptState.DOWNLOADING]


def _session_local(session):
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=context)


async def _scheduled_refresh(td, downloader) -> None:
    if rss_refresh._rss_refresh_lock.locked():
        rss_refresh._rss_refresh_lock.release()
    with (
        patch.object(rss_refresh, "AsyncSessionLocal", _session_local(td.session)),
        patch.object(rss_refresh, "create_downloader", return_value=downloader),
        patch.object(rss_refresh, "open_mikan_resolver"),
        checked_entry("fix1: scheduled refresh"),
    ):
        await rss_refresh.rss_refresh_job()


async def test_the_scheduled_refresh_sends_a_queued_inbox_download_with_no_feed(td):
    torrent = await td.torrent(EP1, length=700)
    await _scheduled_refresh(td, MagicMock())
    (attempt,) = await td.attempts()
    assert attempt.state is AttemptState.DOWNLOADING
    assert (await td.torrent_row(torrent.id)).downloaded


async def test_the_scheduled_refresh_with_no_feed_sends_nothing_to_qbittorrent(td, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "qbittorrent")
    torrent = await td.torrent(EP1, length=700)
    downloader = MagicMock()
    downloader.add_torrents = AsyncMock(return_value=True)
    await _scheduled_refresh(td, downloader)
    downloader.add_torrents.assert_not_called()
    assert not (await td.torrent_row(torrent.id)).downloaded
    assert await td.attempts() == []


# 6. A download folder the owner moved out of the inbox


@pytest.mark.parametrize("when", ["before-open", "after-open"])
async def test_a_folder_moved_out_of_the_inbox_is_never_tidied(td, when):
    title = "[A] Show [01-02]"
    files = {EP1: 700, EP2: 750}
    torrent = await td.torrent(title, files)
    attempt_id = await td.complete(torrent, files, root_name=title)
    attempt = await td.attempt(attempt_id)
    if when == "after-open":
        async def stop(_op_id):
            raise DriveError("process stopped after the op was opened")

        run, td.executor.run = td.executor.run, stop
        with pytest.raises(DriveError):
            await td.tidy_attempt(attempt_id)
        td.executor.run = run
        (op,) = await td.ops()
        assert op.state is OpState.PLANNED
    personal = td.drive.put_folder("", "Personal")
    with checked_entry("fix1: the owner moves the folder"):
        async with downloader_lane():
            await td.drive.move(attempt.root_file_id, personal)
    before = {r.id: td.drive.path_of(r.file_id) for r in await td.ledger(attempt_id)}
    assert all(path.startswith(f"/Personal/{title}/") for path in before.values())
    for _ in range(2):
        await td.tidy_pass()
    after = {r.id: td.drive.path_of(r.file_id) for r in await td.ledger(attempt_id)}
    assert after == before
    assert td.folder(SEASON) is None or td.names(SEASON) == []
    if when == "after-open":
        (op,) = await td.ops()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, MOVED_ELSEWHERE)
    else:
        assert await td.ops() == []
        assert {r.placement for r in await td.ledger(attempt_id)} == {Placement.GONE}
