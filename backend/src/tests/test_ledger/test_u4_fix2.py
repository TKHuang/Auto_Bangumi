"""Direction A U4, review round 2: the three edges the reviewers closed on,
each against FakeDrive with ``AB_STRICT_MUTATIONS``.

1. Plan B: a subtitle in the folder of one cut, or deeper (``TV/Subs/``),
   is that cut's; only a subtitle every cut shares follows the official
   (uncensored) video.
2. An attempt's numbered folder ``<inbox>/a/<id>`` the owner moved out of
   ``<inbox>/a`` (to ``/Personal``) is never tidied out of the owner's
   folder, before or after its op was opened.
3. A subtitle move the drive never answered (``WriteOutcomeUnknown``) is
   waited for and verified once it lands; only a refusal the drive
   answered fails it ``write_refused``. ``PikPakDrive`` tells them apart.

And one scheduled refresh sends a PikPak download once, not once per
healthy feed and again after the feeds.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from module.concurrency.mutation import checked_entry, downloader_lane
from module.conf import settings
from module.domain.ledger_states import (
    AttemptState,
    FileKind,
    OpState,
    Placement,
    StepState,
)
from module.domain.models.rss import RSSItem
from module.domain.stop_record import (
    MOVED_ELSEWHERE,
    SUBTITLE_FAILED,
    WRITE_REFUSED,
    WRITE_UNCONFIRMED,
)
from module.scheduler.jobs import rss_refresh
from module.services.downloader.cloud_drive import (
    DriveError,
    WriteNotSent,
    WriteOutcomeUnknown,
    WriteUnauthorized,
)
from module.services.downloader.pikpak.drive import PikPakDrive
from module.services.ledger_executor import PASSES_FOR_OWNER
from tests.inbox_helpers import ledger_session
from tests.test_ledger.test_u4_fix1 import _scheduled_refresh
from tests.test_services.test_pikpak_drive import Session, Wire
from tests.tidy_helpers import SEASON, Tidier

EP1 = "[A] Show - 01 [1080p].mkv"
STEM = "[A] Show - 03"


@pytest.fixture
async def td(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    async with ledger_session(tmp_path / "fix2.db") as session:
        tidier = Tidier(session)
        monkeypatch.setattr(rss_refresh, "inbox_service", lambda _session, _config: tidier.service)
        yield tidier


async def owner_moves(td, file_id: str, parent_id: str) -> None:
    with checked_entry("fix2: the owner moves a folder in PikPak"):
        async with downloader_lane():
            await td.drive.move(file_id, parent_id)


# 1. Plan B subtitles in a cut's folder


@pytest.mark.parametrize(
    ("subtitles", "official"),
    [
        ({f"TV/Subs/{STEM}.tc.ass": 11}, {}),
        ({f"TV/Subs/{STEM}.tc.ass": 11, f"Uncensored/Subs/{STEM}.tc.ass": 13},
         {"Show S01E03.tc.ass": f"Uncensored/Subs/{STEM}.tc.ass"}),
        ({f"TV/Subs/{STEM}.tc.ass": 11, f"{STEM}.sc.ass": 7}, {"Show S01E03.sc.ass": f"{STEM}.sc.ass"}),
        ({f"Subs/TV/{STEM}.tc.ass": 11, f"Subs/{STEM}.sc.ass": 7}, {"Show S01E03.sc.ass": f"Subs/{STEM}.sc.ass"}),
    ],
    ids=["tv-subs-only", "both-subs", "tv-subs-and-common", "tv-marked-subs-folder"],
)
async def test_plan_b_subtitle_in_a_cuts_folder_is_that_cuts(td, subtitles, official):
    files = {f"TV/{STEM}.mkv": 800, f"Uncensored/{STEM}.mkv": 900, **subtitles}
    torrent = await td.torrent(STEM, files)
    attempt_id = await td.complete(torrent, files, root_name=STEM)
    await td.tidy_attempt(attempt_id)
    rows = {r.source_rel_path.split("/", 1)[1]: r for r in await td.ledger(attempt_id)}
    placed = {td.drive.path_of(r.file_id).rsplit("/", 1)[1]: path for path, r in rows.items()
              if r.kind is FileKind.SUBTITLE and r.placement is Placement.OFFICIAL}
    assert placed == official
    assert td.drive.path_of(rows[f"Uncensored/{STEM}.mkv"].file_id) == f"{SEASON}/Show S01E03.mkv"
    for path in subtitles:
        if "TV/" in path:
            assert rows[path].placement is Placement.INBOX
    assert (await td.ops())[0].state is OpState.COMMITTED


async def test_plan_b_subtitle_in_a_folder_of_several_cuts_stays_in_the_inbox(td):
    files = {f"TV/{STEM} [TV].mkv": 800, f"TV/{STEM} [Uncensored].mkv": 820,
             f"Uncensored/{STEM} [Uncensored] v2.mkv": 900, f"TV/Subs/{STEM}.tc.ass": 11}
    torrent = await td.torrent(STEM, files)
    attempt_id = await td.complete(torrent, files, root_name=STEM)
    await td.tidy_attempt(attempt_id)
    (subtitle,) = [r for r in await td.ledger(attempt_id) if r.kind is FileKind.SUBTITLE]
    assert subtitle.placement is Placement.INBOX
    assert "Show S01E03.tc.ass" not in td.names(SEASON)


# 2. The attempt's numbered folder moved out of <inbox>/a


@pytest.mark.parametrize("when", ["before-open", "after-open"])
async def test_an_attempt_folder_moved_out_of_the_inbox_is_never_tidied(td, when):
    torrent = await td.torrent(EP1, length=800)
    attempt_id = await td.complete(torrent, {EP1: 800})
    attempt = await td.attempt(attempt_id)
    (row,) = await td.ledger(attempt_id)
    assert row.seen_parent_id == attempt.inbox_folder_id
    if when == "after-open":
        async def stop(_op_id):
            raise DriveError("process stopped after the op was opened")

        run, td.executor.run = td.executor.run, stop
        with pytest.raises(DriveError):
            await td.tidy_attempt(attempt_id)
        td.executor.run = run
        (op,) = await td.ops()
        assert op.state is OpState.PLANNED
    await owner_moves(td, attempt.inbox_folder_id, td.drive.put_folder("", "Personal"))
    expected = f"/Personal/{attempt_id}/{EP1}"
    assert td.drive.path_of(row.file_id) == expected
    writes = len(td.drive.write_calls)
    for _ in range(2):
        await td.tidy_pass()
    assert td.drive.path_of(row.file_id) == expected
    assert not [args for _, args in td.drive.write_calls[writes:] if row.file_id in args]
    assert td.names(SEASON) == []
    (row,) = await td.ledger(attempt_id)
    if when == "after-open":
        (op,) = await td.ops()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, MOVED_ELSEWHERE)
    else:
        assert await td.ops() == []
        assert row.placement is Placement.GONE


async def test_an_attempt_folder_whose_place_a_read_cannot_tell_waits(td):
    torrent = await td.torrent(EP1, length=800)
    attempt_id = await td.complete(torrent, {EP1: 800})
    attempt = await td.attempt(attempt_id)
    td.drive.blind(attempt.inbox_folder_id, 1)
    assert await td.tidy_attempt(attempt_id) is None
    assert await td.ops() == []
    assert {r.placement for r in await td.ledger(attempt_id)} == {Placement.INBOX}
    await td.tidy_attempt(attempt_id)
    assert td.names(SEASON) == ["Show S01E01.mkv"]


# 3. A subtitle move with no answer


@pytest.mark.parametrize("landed", [True, False], ids=["lands-late", "never-sent"])
async def test_a_subtitle_move_with_no_answer_is_waited_for_and_verified(td, landed):
    files = {f"{STEM}.mkv": 800, f"{STEM}.tc.ass": 11}
    torrent = await td.torrent(STEM, files)
    attempt_id = await td.complete(torrent, files, root_name=STEM)
    sub = next(r for r in await td.ledger(attempt_id) if r.kind is FileKind.SUBTITLE)
    real_move = td.drive.move
    sends = []

    async def move(file_id, parent_id):
        if file_id != sub.file_id or parent_id != td.folder(SEASON):
            return await real_move(file_id, parent_id)
        sends.append(file_id)
        if landed:
            td.drive.move_lag = 5
            await real_move(file_id, parent_id)
            td.drive.move_lag = 0
        raise WriteOutcomeUnknown("PikPak POST files:batchMove: read timeout")

    with patch.object(td.drive, "move", move):
        await td.tidy_attempt(attempt_id)
        (op,) = await td.ops()
        (step,) = [s for s in await td.steps(op.id) if not s.required]
        assert (op.state, step.state) == (OpState.PLACED, StepState.SENT)
        assert f"open=move:{td.folder(SEASON)}" in step.detail
        for _ in range(1 if landed else PASSES_FOR_OWNER - 1):
            await td.tidy_pass()
    (op,) = await td.ops()
    assert len(sends) == 1, "a write that may still land is never sent again"
    if landed:
        assert op.state is OpState.COMMITTED
        assert all(s.state is StepState.VERIFIED for s in await td.steps(op.id))
        assert td.names(SEASON) == ["Show S01E03.mkv", "Show S01E03.tc.ass"]
        return
    assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, WRITE_UNCONFIRMED)
    assert td.names(SEASON) == ["Show S01E03.mkv"]
    (step,) = [s for s in await td.steps(op.id) if not s.required]
    assert step.state is StepState.SENT


async def test_a_subtitle_move_that_never_left_is_sent_again(td):
    files = {f"{STEM}.mkv": 800, f"{STEM}.tc.ass": 11}
    torrent = await td.torrent(STEM, files)
    attempt_id = await td.complete(torrent, files, root_name=STEM)
    sub = next(r for r in await td.ledger(attempt_id) if r.kind is FileKind.SUBTITLE)

    def unsent(name, args):
        if name == "move" and args == (sub.file_id, td.folder(SEASON)) and not sent:
            sent.append(args)
            td.drive.fail_next_write("unsent")

    sent = []
    td.drive.on_call = unsent
    await td.tidy_attempt(attempt_id)
    (op,) = await td.ops()
    assert op.state is OpState.PLACED
    await td.tidy_pass()
    (op,) = await td.ops()
    assert op.state is OpState.COMMITTED
    assert td.names(SEASON) == ["Show S01E03.mkv", "Show S01E03.tc.ass"]


async def test_a_subtitle_move_the_drive_refused_still_fails_alone(td):
    files = {f"{STEM}.mkv": 800, f"{STEM}.tc.ass": 11}
    torrent = await td.torrent(STEM, files)
    attempt_id = await td.complete(torrent, files, root_name=STEM)
    sub = next(r for r in await td.ledger(attempt_id) if r.kind is FileKind.SUBTITLE)

    def refuse(name, args):
        if name == "move" and args == (sub.file_id, td.folder(SEASON)):
            td.drive.fail_next_write("refuse")

    td.drive.on_call = refuse
    await td.tidy_attempt(attempt_id)
    for _ in range(2):
        await td.tidy_pass()
    (op,) = await td.ops()
    (step,) = [s for s in await td.steps(op.id) if not s.required]
    assert (op.state, step.state) == (OpState.COMMITTED, StepState.FAILED)
    assert step.detail.startswith(f"{SUBTITLE_FAILED}: {WRITE_REFUSED}")
    assert td.names(SEASON) == ["Show S01E03.mkv"]


class _NoSession(Session):
    async def ensure_valid_token(self):
        raise RuntimeError("login cooldown")


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ((400, {"error": "invalid_argument"}), DriveError),
        ((403, {"error": "permission_denied"}), DriveError),
        ((404, {"error": "file_not_found"}), DriveError),
        ((409, {"error": "file_name_duplicated"}), DriveError),
        ((200, {"error": "permission_denied"}), DriveError),
        ((401, {"error": "unauthenticated"}), WriteUnauthorized),
        ((408, {"error": "request_timeout"}), WriteOutcomeUnknown),
        ((429, {"error": "too_many_requests"}), WriteOutcomeUnknown),
        ((500, {"error": "internal"}), WriteOutcomeUnknown),
        ((503, {}), WriteOutcomeUnknown),
        (httpx.ReadTimeout("lost"), WriteOutcomeUnknown),
        (httpx.WriteError("cut off while sending"), WriteOutcomeUnknown),
        (httpx.RemoteProtocolError("closed mid answer"), WriteOutcomeUnknown),
        (httpx.ConnectError("down"), WriteNotSent),
        (httpx.ConnectTimeout("no connection"), WriteNotSent),
        (httpx.PoolTimeout("no free connection"), WriteNotSent),
        ("no session", WriteNotSent),
    ],
)
async def test_pikpak_tells_a_refused_write_from_one_with_no_answer(answer, kind):
    wire = Wire()
    drive = PikPakDrive((_NoSession if answer == "no session" else Session)(wire), account_key="pikpak:offline")
    if answer != "no session":
        wire.on("POST", "files:batchMove", answer)
    with checked_entry("fix2: one move"), pytest.raises(DriveError) as raised:
        async with downloader_lane():
            await drive.move("F1", "D1")
    assert type(raised.value) is kind
    assert len(wire.writes()) == (0 if answer == "no session" else 1)


# The scheduled refresh sends a PikPak download once


async def test_one_scheduled_refresh_sends_a_refused_download_once(td, monkeypatch):
    await td.torrent(EP1, length=800)
    td.session.add(RSSItem(name="Only feed", url="https://feed.invalid/rss.xml", enabled=True))
    await td.session.commit()

    async def read_feed(_url):
        return []

    monkeypatch.setattr(rss_refresh.RSSEngine, "parse_rss_feed", read_feed)

    def reject(name, _args):
        if name == "submit":
            td.drive.fail_next_write("rejected")

    td.drive.on_call = reject
    await _scheduled_refresh(td, MagicMock())
    assert [a.state for a in await td.attempts()] == [AttemptState.FAILED]
