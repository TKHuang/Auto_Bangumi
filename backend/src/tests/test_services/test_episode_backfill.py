"""backfill_episode_slots against a small copy of the prod shapes it meets."""

from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from module.domain.episode_versions import HoldReason, VersionPolicy
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.repositories.episode_version import EpisodeVersionRepository
from module.services.episode_backfill import (
    backfill_episode_slots,
    backfill_on_first_start,
)

POLICY = VersionPolicy(True, True, "trash")
T0 = datetime(2026, 7, 1, 12, 0)
GRAND_BLUE = "[ANi] Grand Blue Dreaming /  GRAND BLUE 碧蓝之海 3 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
CLOCKWORK = "【喵萌奶茶屋】★剧场版★[Virgin Punk Clockwork Girl][BDRip][1080p][繁体]"
GEKOKUJOU = "[SweetSub&LoliHouse] 小书痴的下克上 领主的养女 / Honzuki no Gekokujou S04 - 01{v} [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]（第四季）"
YUKIONNA = "[桜都字幕组] 不擅交际的未亡人雪女与诅咒戒指 / Hitozukiai ga Nigate na Miboujin no Yukionna-san [01v2][1080P][繁体内嵌]"
LASTAME_FREESIA = "[弗里吉亚宫内厅字幕组&LoliHouse] 悲剧元凶的最强外道最终BOSS女王为民竭力 S2 / LasTame S2 - 01 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]"
LASTAME_LOLI = "[LoliHouse] 身为悲剧始作俑者的最强邪恶BOSS女王为民竭心尽力 Season 2 / LasTame Season2 - 01 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]"


async def _bangumi(session, title, season=1, group="G", **kwargs) -> Bangumi:
    series = Series(canonical_title=title, normalized_title=title, season=season, root_path=f"Bangumi/{title}")
    session.add(series)
    await session.flush()
    bangumi = Bangumi(series_id=series.id, group_name=group, **kwargs)
    session.add(bangumi)
    await session.flush()
    return bangumi


def _torrent(bangumi, name, status, *, minutes=0, renamed_minutes=None, **kwargs) -> Torrent:
    created = T0 + timedelta(minutes=minutes)
    renamed_at = None
    if status is RenameStatus.DONE:
        renamed_at = created + timedelta(minutes=renamed_minutes if renamed_minutes is not None else 5)
    return Torrent(
        bangumi_id=bangumi.id,
        name=name,
        hash=f"{abs(hash((name, minutes))):040x}"[:40],
        downloaded=True,
        rename_status=status,
        renamed_at=renamed_at,
        created_at=created,
        **kwargs,
    )


@pytest_asyncio.fixture
async def prod_like(db_session):
    s = db_session
    done, conflict = RenameStatus.DONE, RenameStatus.CONFLICT
    grand_blue = await _bangumi(s, "碧蓝之海 第三季", group="ANi")
    clockwork = await _bangumi(s, "纯洁庞克 发条少女", group="喵萌奶茶屋")
    gekokujou = await _bangumi(s, "小书痴的下克上", season=4, group="SweetSub&LoliHouse")
    yukionna = await _bangumi(s, "雪女", group="桜都字幕组")
    lastame = await _bangumi(s, "悲剧BOSS 第二季", season=2, group="LoliHouse")
    overridden = await _bangumi(s, "自订路径", path_override="Custom/Folder")
    rows = {
        "gb01": _torrent(grand_blue, GRAND_BLUE.format(ep="01"), done, minutes=0, mikan_subgroup_id=583),
        "gb03": _torrent(grand_blue, GRAND_BLUE.format(ep="03"), done, minutes=10, mikan_subgroup_id=583),
        "gb04": _torrent(grand_blue, GRAND_BLUE.format(ep="04"), conflict, minutes=20, mikan_subgroup_id=583),
        "gb05": _torrent(grand_blue, GRAND_BLUE.format(ep="05"), conflict, minutes=30, mikan_subgroup_id=583),
        "cw_v1": _torrent(clockwork, CLOCKWORK, done, minutes=0, mikan_subgroup_id=382),
        "cw_v2": _torrent(clockwork, CLOCKWORK + "[v2]", conflict, minutes=99, mikan_subgroup_id=382),
        "gk_v1": _torrent(gekokujou, GEKOKUJOU.format(v=""), done, minutes=0),
        "gk_v2": _torrent(gekokujou, GEKOKUJOU.format(v="v2"), done, minutes=60),
        "yk_v2": _torrent(yukionna, YUKIONNA, done, minutes=0),
        "lt_freesia": _torrent(lastame, LASTAME_FREESIA, done, minutes=0, renamed_minutes=6),
        "lt_loli": _torrent(lastame, LASTAME_LOLI, done, minutes=0, renamed_minutes=5),
        "batch": _torrent(grand_blue, "[ANi] 碧蓝之海 [01-12 合集][1080P]", done, minutes=500),
        "custom": _torrent(overridden, "[G] 自订路径 - 01 [1080p]", done),
        "excluded": _torrent(grand_blue, GRAND_BLUE.format(ep="02"), done, minutes=5, state=TorrentState.EXCLUDED),
        "pending": _torrent(grand_blue, GRAND_BLUE.format(ep="06"), RenameStatus.PENDING, minutes=40),
    }
    s.add_all(rows.values())
    await s.commit()
    return rows


async def _members(session) -> dict[int, tuple[SlotMember, EpisodeSlot]]:
    result = await session.execute(select(SlotMember, EpisodeSlot).join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id))
    return {member.torrent_id: (member, slot) for member, slot in result.all()}


@pytest.mark.integration
class TestBackfill:
    async def test_prod_shapes(self, db_session, prod_like):
        rows = prod_like
        report = await backfill_episode_slots(db_session, POLICY, rename_method="advance")
        await db_session.commit()
        members = await _members(db_session)

        assert report.skipped == {"batch": 1, "path_override": 1, "excluded": 1, "unplaced_conflict": 2}
        assert set(members) == {
            rows[k].id for k in ("gb01", "gb03", "cw_v1", "cw_v2", "gk_v1", "gk_v2", "yk_v2", "lt_freesia", "lt_loli")
        }
        assert all(member.file_state is MemberFileState.READY for member, _ in members.values())

        def slot_of(key):
            return members[rows[key].id][1]

        def member_of(key):
            return members[rows[key].id][0]

        for key, episode_key, name in (
            ("gb01", "E01", "碧蓝之海 第三季 S01E01"),
            ("gb03", "E03", "碧蓝之海 第三季 S01E03"),
            ("cw_v1", "MOVIE", "纯洁庞克 发条少女"),
            ("gk_v1", "E01", "小书痴的下克上 S04E01"),
            ("yk_v2", "E01", "雪女 S01E01"),
        ):
            slot = slot_of(key)
            assert (slot.episode_key, slot.official_name) == (episode_key, name)
            assert slot.active_member_id == slot.lineage_member_id == member_of(key).id

        assert report.unplaced_conflicts == [rows["gb04"].id, rows["gb05"].id]
        assert report.awaiting_place == []
        slot_keys = {slot.episode_key for _, slot in members.values()}
        assert "E04" not in slot_keys and "E05" not in slot_keys

        assert member_of("cw_v2").hold_reason is HoldReason.PRE_EXISTING
        assert member_of("gk_v2").hold_reason is HoldReason.PRE_EXISTING
        assert sorted(report.pre_existing) == sorted([rows["cw_v2"].id, rows["gk_v2"].id])
        assert report.legacy_version_names == [rows["yk_v2"].id]

        lastame = slot_of("lt_loli")
        assert lastame is slot_of("lt_freesia")
        assert lastame.active_member_id == member_of("lt_loli").id
        assert member_of("lt_freesia").hold_reason is HoldReason.OTHER_GROUP

    async def test_rerun_changes_nothing(self, db_session, prod_like):
        await backfill_episode_slots(db_session, POLICY, rename_method="advance")
        await db_session.commit()
        before = {tid: (m.hold_reason, s.active_member_id, m.version, s.version) for tid, (m, s) in (await _members(db_session)).items()}
        again = await backfill_episode_slots(db_session, POLICY, rename_method="advance")
        await db_session.commit()
        db_session.expire_all()
        after = {tid: (m.hold_reason, s.active_member_id, m.version, s.version) for tid, (m, s) in (await _members(db_session)).items()}
        assert (again.slots_created, again.members_created, again.placed) == (0, 0, 0)
        assert again.members_existing == len(before)
        assert after == before

    async def test_unnamed_methods_are_not_managed(self, db_session, prod_like):
        report = await backfill_episode_slots(db_session, POLICY, rename_method="none")
        assert report.skipped == {"rename_method": 1}
        assert await _members(db_session) == {}

    async def test_blocked_episodes_stay_in_rename_conflicts(self, db_session, prod_like):
        from module.services.version_center import not_renamed
        await backfill_episode_slots(db_session, POLICY, rename_method="advance")
        await db_session.commit()

        assert {row.id for row in await not_renamed(db_session)} == {prod_like[key].id for key in ("gb04", "gb05")}

    async def test_a_blocked_release_that_only_stands_by_waits_for_nobody(self, db_session, prod_like):
        from module.services.version_center import not_renamed

        older = _torrent(await db_session.get(Bangumi, prod_like["gb03"].bangumi_id), GRAND_BLUE.format(ep="03"),
                         RenameStatus.CONFLICT, minutes=5, mikan_subgroup_id=583)
        older.rename_conflict_target = "碧蓝之海 第三季 S01E03.mp4"
        db_session.add(older)
        await db_session.commit()

        report = await backfill_episode_slots(db_session, POLICY, rename_method="advance")
        await db_session.commit()
        await db_session.refresh(older)

        member, slot = (await _members(db_session))[older.id]
        assert sum(report.standby.values()) == 1 and member.hold_reason is None and slot.active_member_id != member.id
        assert (older.rename_status, older.rename_conflict_target) == (RenameStatus.STANDBY, None)
        assert older.id not in {row.id for row in await not_renamed(db_session)}


def _snapshot(members):
    return {tid: (m.id, m.hold_reason, s.active_member_id, m.version, s.version) for tid, (m, s) in members.items()}


@pytest.mark.integration
class TestBackfillOnFirstStart:
    async def test_fills_once_and_commits(self, db_session, prod_like):
        report = await backfill_on_first_start(db_session, POLICY, "advance")

        assert report is not None and report.slots_created > 0
        await db_session.rollback()
        assert len(await _members(db_session)) == report.members_created

    async def test_later_starts_keep_what_the_owner_decided(self, db_session, prod_like):
        freesia = prod_like["lt_freesia"].id
        await backfill_on_first_start(db_session, POLICY, "advance")
        dismissed, _ = (await _members(db_session))[freesia]
        await EpisodeVersionRepository(db_session).delete_members([dismissed.id])
        await db_session.commit()
        before = _snapshot(await _members(db_session))

        again = await backfill_on_first_start(db_session, POLICY, "advance")

        db_session.expire_all()
        assert again is None
        assert _snapshot(await _members(db_session)) == before
        assert freesia not in before

    async def test_runs_again_while_no_slot_exists(self, db_session):
        first = await backfill_on_first_start(db_session, POLICY, "advance")
        second = await backfill_on_first_start(db_session, POLICY, "advance")

        assert first is not None and first.slots_created == 0
        assert second is not None and second.slots_created == 0


class TestBackfillEdges:
    @pytest.mark.parametrize(
        "policy", [POLICY, VersionPolicy(False, False, "trash")], ids=["rules_on", "rules_off"]
    )
    async def test_v2_and_v3_beside_v1_are_each_offered_for_approval(self, db_session, policy):
        """Review: v1 + v2 + v3 froze the whole series as multi_candidates."""
        bangumi = await _bangumi(db_session, "小书痴的下克上", season=4, group="SweetSub&LoliHouse")
        rows = [
            _torrent(bangumi, GEKOKUJOU.format(v=""), RenameStatus.DONE, minutes=0),
            _torrent(bangumi, GEKOKUJOU.format(v="v2"), RenameStatus.CONFLICT, minutes=60),
            _torrent(bangumi, GEKOKUJOU.format(v="v3"), RenameStatus.CONFLICT, minutes=120),
        ]
        db_session.add_all(rows)
        await db_session.flush()

        report = await backfill_episode_slots(db_session, policy, "advance")

        assert dict(report.holds) == {HoldReason.PRE_EXISTING.value: 2}
        assert report.pre_existing == [rows[1].id, rows[2].id]
        assert await EpisodeVersionRepository(db_session).series_with_multi_candidates() == set()

    async def test_a_name_that_reads_as_no_episode_is_skipped_and_the_rest_fill(self, db_session):
        """Review: a torrent name ending in / crashed and rolled back the whole backfill."""
        bangumi = await _bangumi(db_session, "碧蓝之海 第三季", group="ANi")
        db_session.add_all([
            _torrent(bangumi, "[ANi] Show - 06/", RenameStatus.DONE, minutes=0),
            _torrent(bangumi, GRAND_BLUE.format(ep="01"), RenameStatus.DONE, minutes=10, mikan_subgroup_id=583),
        ])
        await db_session.flush()

        report = await backfill_on_first_start(db_session, POLICY, "advance")

        assert report.skipped["unreadable"] == 1 and report.placed == 1
        assert await EpisodeVersionRepository(db_session).has_slots()
