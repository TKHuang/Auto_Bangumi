"""Regressions of the fifth U3 review round (2026-12-03): the full-walk
grace clock and the failure's own read taking a gone failure back, against
FakeDrive playing PikPak. The round's owner exits to forget a task were
removed on 2026-12-04 (only a task proven ours is ever forgotten). Every
inbox call runs as a checked entry under AB_STRICT_MUTATIONS. No test
reaches the network."""

from dataclasses import replace

import pytest

from module.domain.ledger_states import AttemptProblem, AttemptState, Placement, Seen
from module.services.downloader.cloud_drive import (
    CONFIRMED_GONE,
    NOT_VISIBLE,
)
from tests.inbox_helpers import Inbox, ledger_session
from tests.test_ledger.test_u3_review_round4 import (
    note_of,
    waiting_pack,
)


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "round5.db") as session:
        yield Inbox(session)


def partial_walks(ib, monkeypatch):
    """Walks that say they are not full while ``state['partial']``."""
    real = ib.drive.walk
    state = {"partial": True}

    async def walk(folder_id):
        listing = await real(folder_id)
        return replace(listing, exhaustive=False) if state["partial"] else listing

    monkeypatch.setattr(ib.drive, "walk", walk)
    return state


def script_reads(ib, monkeypatch, file_id, reads):
    """The next reads of ``file_id`` answer ``reads`` (``gone``, ``live``,
    ``not_visible``) in turn, then the drive answers; what each read gave
    is kept in the returned list."""
    real = ib.drive.stat
    queue = list(reads)
    seen = []

    async def stat(target):
        found = await real(target)
        if target == file_id and queue:
            kind = queue.pop(0)
            if kind == "gone":
                found = CONFIRMED_GONE
            elif kind == "not_visible":
                found = NOT_VISIBLE
        if target == file_id:
            seen.append(found.seen)
        return found

    monkeypatch.setattr(ib.drive, "stat", stat)
    return seen


async def row_of(ib, attempt_id, file_id):
    return next(f for f in await ib.files(attempt_id) if f.file_id == file_id)


class TestOnlyAFullWalkStartsTheGrace:
    """Verify R5 #1, sol R5 P2: a walk that was not full started a file's
    ten minutes, so the first full walk ten minutes later failed the
    attempt on its first 404."""

    async def test_a_partial_walk_and_a_404_start_no_clock(self, ib, monkeypatch):
        attempt, _, first, _, _ = await waiting_pack(ib)
        walks = partial_walks(ib, monkeypatch)
        ib.drive.omit(first)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {}
        ib.clock.tick(minutes=10)
        walks["partial"] = False
        ib.drive._gone_reads[first] = 3
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {first: ib.clock().isoformat()}
        assert ib.drive.live(first)
        ib.clock.tick(minutes=10)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED

    async def test_a_broken_root_listing_and_a_404_start_no_clock(self, ib):
        attempt, root, first, _, _ = await waiting_pack(ib)
        ib.drive.break_listing(root)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {}
        ib.clock.tick(minutes=11)
        ib.drive.mend_listing(root)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {first: ib.clock().isoformat()}

    async def test_a_partial_walk_keeps_the_clock_a_full_one_started(self, ib, monkeypatch):
        attempt, _, first, _, _ = await waiting_pack(ib)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        started = ib.clock().isoformat()
        walks = partial_walks(ib, monkeypatch)
        ib.clock.tick(minutes=11)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {first: started}
        walks["partial"] = False
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED

    async def test_a_partial_walk_that_sees_the_file_clears_its_clock(self, ib, monkeypatch):
        attempt, _, first, _, _ = await waiting_pack(ib)
        ib.drive.omit(first)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert first in note_of(await ib.attempt(attempt.id)).missing_files_since
        partial_walks(ib, monkeypatch)
        ib.clock.tick(minutes=5)
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {}


class TestTheLastReadDecidesTheGoneFailure:
    """Verify R5 #2, sol R5 P1-1, grok R5 P2: the failure's own read of the
    files (``_sightings``) found the trigger file live under the root and
    the attempt still failed, writing the file ``inbox/live``; a
    withdrawal left the file's row ``confirmed_gone``."""

    async def gone_once(self, ib):
        attempt, _, first, second, third = await waiting_pack(ib)
        ib.drive.omit(first)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        ib.clock.tick(minutes=11)
        ib.drive.live(third).mime_type = "video/x-matroska"
        return attempt, first, second

    async def test_live_in_the_failure_read_withdraws_it(self, ib, monkeypatch):
        attempt, first, _ = await self.gone_once(ib)
        reads = script_reads(ib, monkeypatch, first, ["gone", "gone"])
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert reads == [Seen.CONFIRMED_GONE, Seen.CONFIRMED_GONE, Seen.LIVE]
        row = await row_of(ib, attempt.id, first)
        assert (row.placement, row.seen) == (Placement.INBOX, Seen.LIVE)
        note = note_of(await ib.attempt(attempt.id))
        assert note.missing_files_since == {} and "withdrawn" in note.message
        ib.drive.unomit(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.COMPLETE

    async def test_live_in_the_first_read_again_writes_live(self, ib, monkeypatch):
        attempt, first, _ = await self.gone_once(ib)
        reads = script_reads(ib, monkeypatch, first, ["gone"])
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert reads == [Seen.CONFIRMED_GONE, Seen.LIVE]
        row = await row_of(ib, attempt.id, first)
        assert (row.placement, row.seen) == (Placement.INBOX, Seen.LIVE)
        assert row.seen_parent_id == ib.drive.live(first).parent_id

    async def test_not_visible_in_the_failure_read_withdraws_it(self, ib, monkeypatch):
        attempt, first, _ = await self.gone_once(ib)
        script_reads(ib, monkeypatch, first, ["gone", "gone", "not_visible"])
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        row = await row_of(ib, attempt.id, first)
        assert (row.placement, row.seen) == (Placement.INBOX, Seen.NOT_VISIBLE)
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {}

    async def test_gone_in_every_read_still_fails(self, ib, monkeypatch):
        attempt, first, _ = await self.gone_once(ib)
        ib.drive.vanish(first)
        assert await ib.call("reinventory", attempt.id) is AttemptState.FAILED
        row = await row_of(ib, attempt.id, first)
        assert (row.placement, row.seen) == (Placement.GONE, Seen.CONFIRMED_GONE)
        assert (await ib.attempt(attempt.id)).problem is AttemptProblem.NO_FILES

    async def test_one_trigger_back_keeps_the_others_clock(self, ib, monkeypatch):
        attempt, _, first, second, third = await waiting_pack(ib)
        ib.drive.vanish(second)
        ib.drive.omit(first)
        ib.drive._gone_reads[first] = 1
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        started = ib.clock().isoformat()
        ib.clock.tick(minutes=11)
        script_reads(ib, monkeypatch, first, ["gone", "gone"])
        assert await ib.call("reinventory", attempt.id) is AttemptState.INVENTORYING
        assert note_of(await ib.attempt(attempt.id)).missing_files_since == {second: started}
        rows = {f.file_id: (f.placement, f.seen) for f in await ib.files(attempt.id)}
        assert rows[first] == (Placement.INBOX, Seen.LIVE)
        assert rows[second] == (Placement.INBOX, Seen.CONFIRMED_GONE)

    @pytest.mark.parametrize("gone_reads", [1, 2, 3])
    async def test_a_failure_never_writes_its_trigger_live(self, ib, gone_reads):
        attempt, first, _ = await self.gone_once(ib)
        ib.drive._gone_reads[first] = gone_reads
        state = await ib.call("reinventory", attempt.id)
        row = await row_of(ib, attempt.id, first)
        if state is AttemptState.FAILED:
            assert (row.placement, row.seen) == (Placement.GONE, Seen.CONFIRMED_GONE)
        else:
            assert (row.placement, row.seen) == (Placement.INBOX, Seen.LIVE)
        assert (state is AttemptState.FAILED) is (gone_reads == 3)
