"""Version swaps from before the file ledger (U5a): with PikPak the old
executor never resumes one (prod's ``version_swap.id=1`` included), the
owner sees them read-only, probes a leftover that still holds its retired
file, and puts that file back by one RESTORE op only when it is safe."""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select, text

from module.conf import settings
from module.domain.ledger_states import FileKind, Placement
from module.domain.models.episode_version import (
    EpisodeSlot,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.ledger import CloudFile
from module.services import ledger_center
from module.services.ledger_ops import Result
from module.services.legacy_swaps import RESTORED, LegacySwaps, list_swaps
from tests.inbox_helpers import LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV, Owner
from tests.tidy_helpers import SEASON


@pytest.fixture
async def ow(tmp_path):
    async with ledger_session(tmp_path / "legacy.db") as session:
        yield Owner(session)


async def attention(ow):
    found = await ow.run(ledger_center, "attention", ow.session)
    await ow.session.commit()
    return found


async def leftover_swap(ow):
    """prod's ``version_swap.id=1``: a swap from before the ledger trashed
    E03's official video, then failed ``name_taken``. E04, placed by the
    ledger, tells which folder is the Season folder."""
    await ow.placed("[A] Show - 04 [1080p].mkv")
    season = ow.folder(SEASON)
    (e04,) = (await ow.slots()).values()
    old = ow.drive.put_file(season, "Show S01E03.mkv", size=700, mime_type=MKV)
    ow.drive.nodes[old].trashed = True
    torrent = await ow.torrent("[A] Show - 03 [1080p].mkv", length=700)
    newer = await ow.torrent("[A] Show - 03v2 [1080p].mkv", length=710, salt="v2")
    slot = EpisodeSlot(series_id=e04.series_id, season=1, episode_key="E03", official_name="Show S01E03")
    ow.session.add(slot)
    await ow.session.flush()
    members = []
    for row, version in ((torrent, 1), (newer, 2)):
        member = SlotMember(slot_id=slot.id, torrent_id=row.id, file_path=row.name, release_version=version,
                            version_marked=version > 1, title_key="show", group_key="a", shape="single",
                            first_seen_at=datetime(2026, 1, version))
        ow.session.add(member)
        await ow.session.flush()
        members.append(member)
    slot.active_member_id = members[0].id
    swap = VersionSwap(slot_id=slot.id, from_member_id=members[0].id, to_member_id=members[1].id,
                       trigger=SwapTrigger.AUTO_UPGRADE, step=SwapStep.FAILED, error_code="name_taken",
                       retired_file_id=old, retired_action="trash")
    ow.session.add(swap)
    await ow.session.commit()
    return swap.id, slot.id, members[0].id, old


@pytest.fixture
def legacy(ow):
    return LegacySwaps(ow.session, ow.drive, library_path=LIBRARY, executor=ow.executor)


class TestLegacySwaps:
    async def test_a_leftover_is_listed_and_waits_for_the_owner(self, ow):
        swap_id, slot_id, _, old = await leftover_swap(ow)
        listed = await list_swaps(ow.session)
        await ow.session.commit()
        assert [(s["swap_id"], s["leftover"], s["actions"]) for s in listed] == [(swap_id, True, ["probe", "restore", "dismiss"])]
        (item,) = (await attention(ow))["legacy_swaps"]
        assert (item["swap_id"], item["retired_file_id"], item["slot_id"]) == (swap_id, old, slot_id)

    async def test_the_probe_reads_only_and_finds_the_name_taken(self, ow, legacy):
        swap_id, _, _, old = await leftover_swap(ow)
        theirs = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mkv", size=710, mime_type=MKV)
        before = len(ow.drive.write_calls)
        probe = await ow.run(legacy, "probe", swap_id)
        assert ow.drive.write_calls[before:] == []
        assert (probe.safe, probe.reason, probe.retired_seen) == (False, "official_name_taken", "trashed")
        assert probe.holders == [{"file_id": theirs, "name": "Show S01E03.mkv"}]
        assert probe.restore_name == "Show S01E03.mkv" and probe.season_folder_id == ow.folder(SEASON)
        decision, _ = await ow.run(legacy, "restore", swap_id)
        assert (decision.result, decision.code) == (Result.REFUSED, "official_name_taken")
        assert ow.drive.write_calls[before:] == []
        assert [op.kind.value for op in await ow.ops()] == ["place"]

    async def test_the_owner_restores_once_the_name_is_free(self, ow, legacy):
        swap_id, slot_id, member_id, old = await leftover_swap(ow)
        theirs = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mkv", size=710, mime_type=MKV)
        ow.drive.vanish(theirs)
        probe = await ow.run(legacy, "probe", swap_id)
        assert (probe.safe, probe.reason) == (True, "retired_file_in_trash")
        decision, _ = await ow.run(legacy, "restore", swap_id)
        assert (decision.result, decision.op_state) == (Result.DONE, "committed"), decision
        assert ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"
        op = (await ow.ops())[-1]
        assert (op.kind.value, op.legacy_swap_id) == ("restore", swap_id)
        (row,) = await ow.rows(CloudFile, CloudFile.file_id == old)
        assert (row.placement, row.kind, row.slot_id) == (Placement.OFFICIAL, FileKind.VIDEO, slot_id)
        slot = (await ow.slots())["E03"]
        (member,) = await ow.members(SlotMember.id == member_id)
        assert slot.active_member_id == member_id and member.file_ref == row.id
        swap = (await ow.rows(VersionSwap))[0]
        assert swap.error_code == RESTORED and swap.step is SwapStep.FAILED
        assert (await attention(ow))["legacy_swaps"] == []
        again, _ = await ow.run(legacy, "restore", swap_id)
        assert again.code == "nothing_to_restore"

    async def test_a_retired_file_gone_for_good_is_never_restored(self, ow, legacy):
        swap_id, _, _, old = await leftover_swap(ow)
        ow.drive.vanish(old)
        probe = await ow.run(legacy, "probe", swap_id)
        assert (probe.safe, probe.reason) == (False, "retired_file_gone")


class TestTheOldExecutorNeverRunsWithPikPak:
    async def test_no_swap_row_is_resumed_and_the_old_actions_answer_409(self, ow, monkeypatch):
        from module.scheduler.jobs import rename
        from module.services import version_center
        from module.services.version_swap import VersionSwapService, version_policy

        monkeypatch.setattr(settings.downloader, "type", "pikpak")
        swap_id, slot_id, member_id, old = await leftover_swap(ow)
        await ow.session.execute(
            VersionSwap.__table__.update().where(VersionSwap.id == swap_id).values(step=SwapStep.REQUESTED))
        await ow.session.commit()
        swaps = VersionSwapService(ow.session, None, version_policy(settings.bangumi_manage))
        assert await swaps.run_pending_swaps() == []
        assert await swaps.reconcile_slots() == []
        assert await swaps.drive(swap_id) is False
        assert await swaps.converge_legacy_names() == []
        rename._wake_pending = False
        rename.wake_version_swaps()
        assert rename._wake_pending is False
        slot = await ow.session.get(EpisodeSlot, slot_id, populate_existing=True)
        for answer in (
            await version_center.switch(ow.session, slot_id, member_id, slot.version),
            await version_center.follow_latest(ow.session, slot_id, slot.version),
            await version_center.retry_swap(ow.session, swap_id),
        ):
            assert (answer.status_code, answer.error_type) == (409, "ledger_owns_versions")
        swap = (await ow.rows(VersionSwap))[0]
        assert swap.step is SwapStep.REQUESTED and ow.drive.nodes[old].trashed
        assert not [name for name, _ in ow.drive.write_calls if name == "untrash"]
        assert len((await ow.session.execute(select(VersionSwap))).scalars().all()) == 1


class TestALegacyFileIDIsNeverReplaced:
    async def test_an_official_video_recorded_before_the_ledger_is_never_replaced(self, ow):
        first, _ = await ow.placed()
        (row,) = await ow.rows(CloudFile, CloudFile.placement == Placement.OFFICIAL)
        await ow.session.execute(text("UPDATE cloud_file SET account_key = 'legacy' WHERE id = :id"), {"id": row.id})
        await ow.session.commit()
        _, attempt = await ow.later(first, "[A] Show - 03v2 [1080p].mkv")
        result = await ow.tidy_attempt(attempt)
        assert result.upgrades == [] and result.op_id is None
        slot = (await ow.slots())["E03"]
        (member,) = await ow.awaiting(slot.id)
        decision = await ow.op("replace", slot.id, member.id, slot.version)
        assert (decision.result, decision.code) == (Result.REFUSED, "legacy_unconfirmed")
        assert ow.names(SEASON) == ["Show S01E03.mkv"]
