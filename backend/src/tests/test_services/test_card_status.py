"""The card exists to show PikPak errors at a glance, so the scan it reads
must keep what it saw: ``CloudStatus`` runs one scan at a time, publishes a
finished one for the hashes it read, keeps what earlier scans saw of every
other hash, and keeps the snapshot when a scan fails, times out or is
cancelled (``.claude/skills/card-status``: ``SwallowFailure.cfg``,
``DropUnscanned.cfg`` and ``TwoRunners.cfg`` are the bugs these tests keep
out)."""

import asyncio
from datetime import datetime, timedelta

import pytest

from module.domain.card_completion import CloudObservation
from module.domain.ledger_states import AttemptState
from module.domain.models.bangumi import Bangumi
from module.domain.models.ledger import DownloadAttempt
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.domain.value_objects import TrackedTorrent
from module.services import card_status
from module.services.card_status import CloudStatus

T1 = datetime(2026, 12, 1, 12, 0)
T2 = T1 + timedelta(minutes=10)


def _clock(*times: datetime):
    queue = list(times)
    return lambda: queue.pop(0)


def _answer(states: dict[str, str]):
    async def scan():
        return states
    return scan


def _fail(exc: Exception):
    async def scan():
        raise exc
    return scan


async def test_a_finished_scan_is_published_with_the_time_it_started():
    status = CloudStatus(clock=_clock(T1))

    assert await status.refresh(["abc"], _answer({"abc": "error"}))

    assert status.snapshot == {"abc": CloudObservation("error", T1)}
    assert status.last_error is None


async def test_a_failed_scan_keeps_the_last_one():
    status = CloudStatus(clock=_clock(T1, T2, T2))
    await status.refresh(["abc"], _answer({"abc": "error"}))
    kept = status.snapshot

    assert not await status.refresh(["abc"], _fail(RuntimeError("PikPak down")))

    assert status.snapshot is kept
    assert status.last_error == "RuntimeError: PikPak down"
    assert await status.refresh(["abc"], _answer({"abc": "completed"}))
    assert status.last_error is None
    assert status.snapshot == {"abc": CloudObservation("completed", T2)}


async def test_a_scan_that_hangs_times_out_and_keeps_the_last_one(monkeypatch):
    monkeypatch.setattr(card_status, "CLOUD_SCAN_TIMEOUT", 0.01)
    status = CloudStatus(clock=_clock(T1, T2))
    await status.refresh(["abc"], _answer({"abc": "missing"}))
    kept = status.snapshot
    never = asyncio.Event()

    async def hang():
        await never.wait()
        return {}

    assert not await status.refresh(["abc"], hang)

    assert status.snapshot is kept
    assert status.last_error.startswith("TimeoutError")


async def test_a_cancelled_scan_keeps_the_last_one_and_the_cancel_propagates():
    status = CloudStatus(clock=_clock(T1, T2, T2))
    await status.refresh(["abc"], _answer({"abc": "error"}))
    kept = status.snapshot
    reading = asyncio.Event()

    async def hang():
        reading.set()
        await asyncio.Event().wait()
        return {}

    task = asyncio.create_task(status.refresh(["abc"], hang))
    await reading.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert status.snapshot is kept
    assert await status.refresh(["abc"], _answer({})), "a cancelled scan must not block the next one"


async def test_two_scans_never_run_at_once():
    status = CloudStatus(clock=_clock(T1, T2))
    calls = 0
    release = asyncio.Event()

    async def slow():
        nonlocal calls
        calls += 1
        await release.wait()
        return {"abc": "error"}

    first = asyncio.create_task(status.refresh(["abc"], slow))
    await asyncio.sleep(0)
    second = await status.refresh(["abc"], slow)
    release.set()

    assert (await first, second, calls) == (True, False, 1)
    assert status.snapshot == {"abc": CloudObservation("error", T1)}


async def test_a_scan_of_some_hashes_keeps_what_earlier_scans_saw_of_the_others():
    """A card disabled for a while is not scanned: its known error and the
    time of the scan that saw it stay, so it is on the card again the
    moment the card is enabled."""
    status = CloudStatus(clock=_clock(T1, T2))
    await status.refresh(["abc", "def"], _answer({"abc": "error", "def": "completed"}))

    assert await status.refresh(["def"], _answer({"abc": "completed", "def": "missing"}))

    assert status.snapshot == {
        "abc": CloudObservation("error", T1),
        "def": CloudObservation("missing", T2),
    }


async def test_what_a_scan_asks_follows_the_database_not_the_last_scan(db_session, monkeypatch):
    """A done episode the last scan took away is scanned again, so it comes
    back once the cloud is fixed; a disabled card, an episode not done and
    a re-download are never scanned."""
    db_session.add_all([
        Series(id=1, canonical_title="Show", normalized_title="show", season=1, root_path="/dl/Show"),
        Bangumi(id=1, series_id=1, filter=""),
        Bangumi(id=2, series_id=1, filter="", deleted=True),
    ])
    await db_session.flush()
    db_session.add_all([
        Torrent(id=1, bangumi_id=1, hash="a" * 40, name="01", url="u1", downloaded=True, renamed_at=T1),
        Torrent(id=2, bangumi_id=1, hash="b" * 40, name="02", url="u2", downloaded=True),
        Torrent(id=3, bangumi_id=1, hash="c" * 40, name="03", url="u3", downloaded=False, renamed_at=None),
        Torrent(id=4, bangumi_id=1, hash="d" * 40, name="04", url="u4", downloaded=True),
        Torrent(id=5, bangumi_id=2, hash="e" * 40, name="05", url="u5", downloaded=True, renamed_at=T1),
    ])
    await db_session.flush()
    db_session.add(DownloadAttempt(torrent_id=2, info_hash="b" * 40, account_key="pikpak:a",
                                   state=AttemptState.COMPLETE, finished_at=T1, pikpak_task_id="VOb"))
    await db_session.commit()
    status = CloudStatus(clock=_clock(T2))
    await status.refresh(["a" * 40], _answer({"a" * 40: "error"}))
    monkeypatch.setattr(card_status, "CLOUD_STATUS", status)

    assert await card_status.done_downloads(db_session) == {
        "a" * 40: TrackedTorrent("a" * 40, ""),
        "VOb": TrackedTorrent("b" * 40, "", task_id="VOb"),
    }
