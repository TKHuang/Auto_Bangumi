"""Item 31: the file the owner kept over a discarded download is the
episode's official video.

Prod series 105 (转生就是剑 第二季, bangumi 111): ten downloads, E01 placed,
E02-E10 stopped ``name_taken`` (a file already held each official name),
and the owner's discard (Needs you: keep the existing file) trashed the
duplicates (ops 36-44). The kept files played, but the ledger held no
official video for E02-E10: ``active_member_id`` NULL, no ``official_target``,
and the card showed 1/10 for good.

* A discard now takes the kept file as the official video once a read of it
  by its ID proves it (``NameHolders.adopt``).
* The ledger tick takes the ones a discard from before this left
  (``NameHolders.run_once``), reads each once, and never again once taken
  or shown unfit (trashed, gone, moved, renamed).
* The card counts an episode whose official video is such a file
  (``OfficialFile``): 10/10."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.domain.ledger_states import (
    CloudOrigin,
    MemberBinding,
    MemberDisposition,
    OpState,
    Placement,
    Seen,
    TargetState,
)
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import CloudFile
from module.repositories.torrent import OfficialFile, TorrentRepository
from module.services import torrent_status
from module.services.ledger_runtime import ledger_tick
from module.services.name_holder import NameHolders, Outcome, holder_of
from tests.test_ledger import test_item27_version_center as item27
from tests.tidy_helpers import SEASON

lib = item27.lib
api = item27.api
answers = item27.answers
attention = item27.attention

KEPT = range(2, 11)


def episode(number: int) -> str:
    return f"[A] Show - {number:02d} [1080p].mkv"


def official(number: int) -> str:
    return f"Show S01E{number:02d}.mkv"


class _Downloader:
    async def get_hash_status_map(self, tracked) -> dict:
        return {}


@pytest.fixture
def counts(monkeypatch, lib):
    monkeypatch.setattr(torrent_status, "create_downloader", lambda _settings: _Downloader())

    async def completed() -> dict[int, int]:
        found = await torrent_status.completion_counts(lib.session)
        await lib.session.commit()
        return found

    return completed


async def tick(lib) -> None:
    with checked_entry("item31:tick"):
        await ledger_tick(lib.session, settings, drive=lib.drive)


async def holders_pass(lib) -> dict[Outcome, int]:
    holders = NameHolders(lib.session, lib.drive, library_path=lib.executor.library)
    with checked_entry("item31:holders"):
        return await holders.run_once()


def stats_of(lib, file_ids) -> list:
    wanted = set(file_ids)
    return [args for name, args in lib.drive.calls if name == "stat" and args[0] in wanted]


async def reincarnated(lib, api, monkeypatch):
    """Series 105 as prod left it: E01 placed; E02-E10 held by files the
    ledger did not know, each PLACE stopped ``name_taken`` and discarded by
    the owner with a build that never took the kept file."""
    first, attempt = await lib.single(episode(1))
    await lib.tidy_attempt(attempt)
    season = await lib.drive.ensure_folder(SEASON)
    theirs = {n: lib.drive.put_file(season, official(n), size=500 + n) for n in KEPT}
    for n in KEPT:
        _, attempt = await lib.later(first, episode(n))
        await lib.tidy_attempt(attempt)
    stopped = [op for op in await lib.ops() if op.state is OpState.NEEDS_OWNER]
    assert [(op.error_code) for op in stopped] == ["name_taken"] * len(KEPT)

    async def before_this_fix(self, slot_id):
        return Outcome.NONE

    with monkeypatch.context() as patched:
        patched.setattr(NameHolders, "adopt", before_this_fix)
        results = await answers(api, [{"kind": "op", "id": op.id, "action": "discard"} for op in stopped])
    assert [r["result"] for r in results] == ["done"] * len(KEPT)
    slots = await lib.slots()
    assert [k for k, s in sorted(slots.items()) if s.active_member_id is None] == [f"E{n:02d}" for n in KEPT]
    lib.drive.calls.clear()
    return first, theirs


class TestHolderOfAStop:
    def test_reads_the_prod_stop(self):
        detail = ("name_taken: '转生就是剑 第二季 S02E09.mp4' (VP7LqjgrPG1n2mL6K8dW4z5oo2) holds the name in "
                  "VP35k98arDtv30ftAvk3EAyeo2 (every_write_refused; open=none)")
        assert holder_of(detail) == ("转生就是剑 第二季 S02E09.mp4", "VP7LqjgrPG1n2mL6K8dW4z5oo2",
                                     "VP35k98arDtv30ftAvk3EAyeo2")

    def test_reads_a_quoted_name_and_nothing_else(self):
        assert holder_of("name_taken: \"It's S01E01.mkv\" (F1) holds the name in D1") == ("It's S01E01.mkv", "F1", "D1")
        assert holder_of("subtitle_failed: name_taken: 'a.ass' (F1) holds the name in D1") is None
        assert holder_of("write_refused: the move was refused") is None
        assert holder_of(None) is None


class TestDiscardTakesTheKeptFile:
    async def test_the_kept_file_becomes_the_official_video(self, lib, api):
        op, theirs, attempt = await item27.name_taken(lib)
        slot = await lib.slot()

        results = await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])

        assert [(r["result"], r["detail"]) for r in results] == [
            ("done", "the existing file is the episode's official video now")]
        slot = await lib.slot()
        rejected, kept = await lib.members(SlotMember.slot_id == slot.id)
        assert slot.active_member_id == kept.id and slot.lineage_member_id == kept.id
        assert (kept.torrent_id, kept.binding, kept.disposition, kept.file_state, kept.cloud_file_id) == (
            None, MemberBinding.VERIFIED, MemberDisposition.KEPT, MemberFileState.READY, theirs)
        assert rejected.disposition is MemberDisposition.REJECTED and rejected.file_ref != kept.file_ref
        (row,) = await lib.rows(CloudFile, CloudFile.id == kept.file_ref)
        assert (row.file_id, row.origin, row.placement, row.seen, row.slot_id, row.attempt_id, row.seen_name) == (
            theirs, CloudOrigin.LEGACY_KNOWN, Placement.OFFICIAL, Seen.LIVE, slot.id, None, item27.OFFICIAL)
        assert row.seen_parent_id == lib.folder(SEASON)
        (target,) = [t for t in await lib.targets() if t.slot_id == slot.id]
        assert (target.season_folder_id, target.state) == (lib.folder(SEASON), TargetState.CURRENT)
        assert lib.drive.live(theirs).name == item27.OFFICIAL
        assert all(args[0] != theirs for _, args in lib.drive.write_calls)

    async def test_the_version_center_shows_it_with_no_torrent(self, lib, api):
        op, theirs, _ = await item27.name_taken(lib)
        await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])

        shown = await lib.view((await lib.slot()).id)

        active = shown["active"]
        assert (active["torrent_id"], active["torrent_name"], active["bangumi_id"]) == (None, "", None)
        assert active["file"]["file_id"] == theirs and active["file"]["name"] == item27.OFFICIAL
        assert active["is_active"] is True and shown["legacy_binding"] is None
        assert [m["can_take_back"] for m in shown["rejected"]] == [True]
        assert (await attention(api))["count"] == 0

    async def test_the_next_release_waits_for_the_owner_instead_of_stopping(self, lib, api):
        op, theirs, attempt = await item27.name_taken(lib)
        await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])
        torrent = await lib.torrent_row((await lib.attempt(attempt)).torrent_id)

        _, later = await lib.later(torrent, item27.LATER)
        await lib.tidy_attempt(later)

        slot = await lib.slot()
        (waiting,) = await lib.awaiting(slot.id)
        assert [op.state for op in await lib.ops()][-1] is not OpState.NEEDS_OWNER
        assert (await attention(api))["count"] == 0
        assert lib.names(SEASON) == [item27.OFFICIAL] and lib.drive.live(theirs) is not None

    @pytest.mark.parametrize("change", ["trashed", "gone", "moved", "renamed"])
    async def test_a_kept_file_that_is_not_there_is_never_taken(self, lib, api, change):
        op, theirs, _ = await item27.name_taken(lib)
        node = lib.drive.nodes[theirs]
        if change == "trashed":
            node.trashed = True
        elif change == "gone":
            lib.drive.vanish(theirs)
        elif change == "moved":
            node.parent_id = await lib.drive.ensure_folder(f"{SEASON}/elsewhere")
        else:
            node.name = "Show S01E03 (mine).mkv"

        results = await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])

        assert [(r["result"], r["detail"]) for r in results] == [("done", "")]
        slot = await lib.slot()
        assert slot.active_member_id is None
        (member,) = await lib.members(SlotMember.slot_id == slot.id)
        assert member.disposition is MemberDisposition.REJECTED
        (row,) = await lib.rows(CloudFile, CloudFile.file_id == theirs)
        assert (row.placement, row.slot_id) == (Placement.GONE, None)
        assert row.seen is {"trashed": Seen.TRASHED, "gone": Seen.CONFIRMED_GONE}.get(change, Seen.LIVE)
        assert not [t for t in await lib.targets() if t.slot_id == slot.id]
        lib.drive.calls.clear()
        assert await holders_pass(lib) == {o: 0 for o in Outcome}
        assert stats_of(lib, [theirs]) == []

    async def test_a_read_that_cannot_tell_waits_and_a_later_tick_takes_it(self, lib, api):
        op, theirs, _ = await item27.name_taken(lib)
        lib.drive.blind(theirs)

        await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])

        assert (await lib.slot()).active_member_id is None
        assert await lib.rows(CloudFile, CloudFile.file_id == theirs) == []
        assert (await holders_pass(lib))[Outcome.ADOPTED] == 1
        assert (await lib.slot()).active_member_id is not None

    async def test_a_file_another_member_names_is_never_read(self, lib, api, monkeypatch):
        op, theirs, _ = await item27.name_taken(lib)

        async def elsewhere(self, slot_id):
            return Outcome.NONE

        with monkeypatch.context() as patched:
            patched.setattr(NameHolders, "adopt", elsewhere)
            await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])
        (member,) = await lib.members(SlotMember.slot_id == (await lib.slot()).id)
        await item27.write(lib, update(SlotMember).where(SlotMember.id == member.id).values(cloud_file_id=theirs))
        lib.drive.calls.clear()

        assert await holders_pass(lib) == {o: 0 for o in Outcome}

        assert stats_of(lib, [theirs]) == [] and (await lib.slot()).active_member_id is None

    async def test_an_episode_with_an_op_or_an_active_member_is_left_alone(self, lib, api):
        op, theirs, _ = await item27.name_taken(lib)
        slot = await lib.slot()
        await answers(api, [{"kind": "op", "id": op.id, "action": "retry"}])
        assert (await lib.slot()).op_id is not None
        lib.drive.calls.clear()

        assert await holders_pass(lib) == {o: 0 for o in Outcome}
        assert stats_of(lib, [theirs]) == [] and (await lib.slot()).id == slot.id


class TestSeries105:
    async def test_the_tick_takes_every_kept_file_and_the_card_shows_10_of_10(self, lib, api, monkeypatch, counts):
        first, theirs = await reincarnated(lib, api, monkeypatch)
        assert await counts() == {first.bangumi_id: 1}
        units = (await TorrentRepository(lib.session).get_visible_units_by_bangumi_ids([first.bangumi_id]))[
            first.bangumi_id]
        assert len(units) == 10 and sum(u is None for u in units) == 9

        await tick(lib)

        slots = await lib.slots()
        assert all(s.active_member_id is not None for s in slots.values())
        targets = {t.slot_id: t for t in await lib.targets()}
        for n in KEPT:
            slot = slots[f"E{n:02d}"]
            (member,) = await lib.members(SlotMember.id == slot.active_member_id)
            assert (member.torrent_id, member.cloud_file_id) == (None, theirs[n])
            (row,) = await lib.rows(CloudFile, CloudFile.id == member.file_ref)
            assert (row.placement, row.seen, row.slot_id) == (Placement.OFFICIAL, Seen.LIVE, slot.id)
            assert targets[slot.id].state is TargetState.CURRENT
        assert targets[slots["E01"].id].state is TargetState.CURRENT
        assert len(stats_of(lib, theirs.values())) == len(KEPT)
        assert await counts() == {first.bangumi_id: 10}
        visible = await TorrentRepository(lib.session).visible_counts_by_bangumi()
        assert visible[first.bangumi_id].episodes == 10 and visible[first.bangumi_id].torrents == 10
        units = (await TorrentRepository(lib.session).get_visible_units_by_bangumi_ids([first.bangumi_id]))[
            first.bangumi_id]
        assert sorted(type(u).__name__ for u in units) == ["OfficialFile"] * 9 + ["Torrent"]
        await lib.session.commit()

        lib.drive.calls.clear()
        await tick(lib)

        assert stats_of(lib, theirs.values()) == []
        assert await holders_pass(lib) == {o: 0 for o in Outcome}
        assert await counts() == {first.bangumi_id: 10}

    async def test_a_kept_file_deleted_since_is_never_taken_and_never_read_again(self, lib, api, monkeypatch,
                                                                                 counts):
        first, theirs = await reincarnated(lib, api, monkeypatch)
        lib.drive.nodes[theirs[5]].trashed = True
        lib.drive.vanish(theirs[6])

        await tick(lib)

        slots = await lib.slots()
        assert [k for k, s in sorted(slots.items()) if s.active_member_id is None] == ["E05", "E06"]
        for n, seen in ((5, Seen.TRASHED), (6, Seen.CONFIRMED_GONE)):
            (row,) = await lib.rows(CloudFile, CloudFile.file_id == theirs[n])
            assert (row.placement, row.slot_id, row.seen) == (Placement.GONE, None, seen)
            assert not [t for t in await lib.targets() if t.slot_id == slots[f"E{n:02d}"].id]
        assert await counts() == {first.bangumi_id: 8}

        lib.drive.calls.clear()
        await tick(lib)
        await tick(lib)

        assert stats_of(lib, theirs.values()) == []
        assert await counts() == {first.bangumi_id: 8}

    async def test_a_pass_reads_at_most_its_limit(self, lib, api, monkeypatch):
        await reincarnated(lib, api, monkeypatch)
        holders = NameHolders(lib.session, lib.drive, library_path=lib.executor.library)

        with checked_entry("item31:holders"):
            first = await holders.run_once(limit=4)
            second = await holders.run_once(limit=4)
            third = await holders.run_once(limit=4)

        assert [c[Outcome.ADOPTED] for c in (first, second, third)] == [4, 4, 1]


class TestTheCardCount:
    async def test_a_kept_file_no_longer_official_or_live_is_not_counted(self, lib, api, monkeypatch, counts):
        first, theirs = await reincarnated(lib, api, monkeypatch)
        await tick(lib)
        slot = (await lib.slots())["E02"]
        (member,) = await lib.members(SlotMember.id == slot.active_member_id)

        await item27.write(lib, update(CloudFile).where(CloudFile.id == member.file_ref)
                           .values(seen=Seen.CONFIRMED_GONE))

        assert await counts() == {first.bangumi_id: 9}
        units = (await TorrentRepository(lib.session).get_visible_units_by_bangumi_ids([first.bangumi_id]))[
            first.bangumi_id]
        assert OfficialFile(slot.id) not in units and None in units
        await lib.session.commit()
