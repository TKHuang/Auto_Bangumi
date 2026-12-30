"""The episode version decision against the prod conflicts (design §4.4, §4.5).

Facts are built from the real torrent and file names through the parser, so
the tests also pin how names become title keys, episode tokens and slots.
"""

import itertools
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from module.domain.episode_versions import (
    ConflictAction,
    Hold,
    HoldKind,
    HoldReason,
    Place,
    ReleaseFacts,
    Replace,
    SlotState,
    SlotView,
    Standby,
    StandbyReason,
    UpgradeRule,
    VersionPolicy,
    action_removes_files,
    allowed_actions_for_hold_reason,
    decide,
    derive_slot_display_state,
    desired_member,
    episode_slot_key,
    group_label,
    hold_kind,
    release_group_key,
    release_shape,
)
from module.domain.parser.analyser.bangumi_parser import BangumiParser
from module.domain.value_objects import EpisodeType

POLICY = VersionPolicy(auto_upgrade_release=True, auto_upgrade_silent_repost=True, retire_action="trash")
T0 = datetime(2026, 7, 1, 12, 0)

GRAND_BLUE = "[ANi] Grand Blue Dreaming /  GRAND BLUE 碧蓝之海 3 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
GRAND_BLUE_FILE = "[ANi] GRAND BLUE 碧藍之海 3 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"
YOUJO = "[ANi] Youjo Senki /  幼女战记 2 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
YOUJO_FILE = "[ANi] 幼女戰記 2 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"
CLOCKWORK = "【喵萌奶茶屋】★剧场版★[Virgin Punk Clockwork Girl][BDRip][1080p][繁体]"
KANOJO = "【今晚月色真美】[女友的朋友 / 彼女の友达 / Kanojo no Tomodachi][06][WebRip][1080P][AVC-8bit][AAC][繁日内嵌][无修正]"
LASTAME_FREESIA = "[弗里吉亚宫内厅字幕组&LoliHouse] 悲剧元凶的最强外道最终BOSS女王为民竭力 S2 / LasTame S2 - 01 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]"
LASTAME_LOLI = "[LoliHouse] 身为悲剧始作俑者的最强邪恶BOSS女王为民竭心尽力 Season 2 / LasTame Season2 - 01 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]"
REZERO_DHR = "【DHR动研&轻之国度&千夏&KNA&脸肿&茉语星梦】[Re：从零开始的异世界生活][03][繁体][720P][MP4]"
REZERO_ANI = "[ANi]  Re：从零开始的异世界生活 第四季 - 03 [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"

GRAND_BLUE_IDS = {4: 817, 5: 846, 6: 870, 7: 895, 8: 920, 9: 942, 10: 964, 11: 988, 12: 1008}
YOUJO_IDS = {3: 795, 4: 822, 5: 852, 6: 874, 7: 901, 8: 923, 9: 945, 10: 969, 11: 991, 12: 1022}

_parser = BangumiParser()


def facts(
    member_id: int,
    torrent_name: str,
    *,
    subgroup: int | None = None,
    file_name: str | None = None,
    first_seen_at: datetime = T0,
    file_size: int | None = 400_000_000,
) -> ReleaseFacts:
    torrent = _parser.parse(torrent_name)
    media = _parser.parse(file_name) if file_name else None
    return ReleaseFacts(
        member_id=member_id,
        group_key=release_group_key(subgroup, torrent.group, None, 1),
        title_key=torrent.title_key,
        episode_token=torrent.episode_token,
        shape=release_shape(torrent.episode, torrent.episode_end),
        release_version=torrent.version or 1,
        version_marked=torrent.version is not None,
        first_seen_at=first_seen_at,
        file_size=file_size,
        torrent_episode=torrent.episode,
        file_episode=media.episode if media else None,
    )


def slot_with(active: ReleaseFacts | None, **overrides) -> SlotView:
    view = SlotView(slot_id=1, active=active, lineage=active, pinned_member_id=None, swap_in_flight=False)
    return replace(view, **overrides)


def slot_key_of(name: str) -> str:
    parsed = _parser.parse(name)
    return episode_slot_key(parsed.episode, parsed.episode_type, parsed.is_movie)


class TestProdConflictsWithFixedParser:
    """§4.4, parser fixed: the 19 misread episodes each get their own empty slot."""

    @pytest.mark.parametrize(
        "member_id, episode, template, file_template",
        [
            *[(tid, ep, GRAND_BLUE, GRAND_BLUE_FILE) for ep, tid in GRAND_BLUE_IDS.items()],
            *[(tid, ep, YOUJO, YOUJO_FILE) for ep, tid in YOUJO_IDS.items()],
        ],
    )
    def test_each_goes_to_its_own_slot_and_is_placed(self, member_id, episode, template, file_template):
        name = template.format(ep=f"{episode:02d}")
        file_name = file_template.format(ep=f"{episode:02d}")
        assert slot_key_of(name) == slot_key_of(file_name) == f"E{episode:02d}"
        candidate = facts(member_id, name, subgroup=583, file_name=file_name)
        assert decide(slot_with(None), candidate, [], POLICY) == Place(member_id)

    @pytest.mark.parametrize(
        "member_id, name, key",
        [
            (729, GRAND_BLUE.format(ep="01"), "E01"),
            (756, GRAND_BLUE.format(ep="02"), "E02"),
            (789, GRAND_BLUE.format(ep="03"), "E03"),
            (741, YOUJO.format(ep="01"), "E01"),
            (760, YOUJO.format(ep="02"), "E02"),
        ],
    )
    def test_episodes_renamed_before_keep_their_slots(self, member_id, name, key):
        assert slot_key_of(name) == key

    def test_clockwork_girl_v2_replaces_v1(self):
        v1 = facts(125, CLOCKWORK, subgroup=382, first_seen_at=datetime(2026, 4, 23, 16, 33), file_size=977_617_895)
        v2 = facts(820, CLOCKWORK + "[v2]", subgroup=382, first_seen_at=datetime(2026, 7, 28, 13, 25), file_size=977_645_305)
        assert slot_key_of(CLOCKWORK) == slot_key_of(CLOCKWORK + "[v2]") == "MOVIE"
        assert decide(slot_with(v1), v2, [], POLICY) == Replace(125, 820, UpgradeRule.RELEASE)

    def test_kanojo_silent_repost_replaces_first_upload(self):
        first = facts(1256, KANOJO, subgroup=1258, first_seen_at=datetime(2026, 11, 8, 18, 23), file_size=129_900_996)
        repost = facts(
            1258,
            KANOJO,
            subgroup=1258,
            first_seen_at=datetime(2026, 11, 8, 18, 23) + timedelta(hours=9, minutes=45),
            file_size=129_875_082,
        )
        assert slot_key_of(KANOJO) == "E06"
        assert decide(slot_with(first), repost, [], POLICY) == Replace(1256, 1258, UpgradeRule.SILENT_REPOST)


class TestProdConflictsWithUnfixedParser:
    """§4.4, parser not fixed: every misread episode lands in E03 / E02 and is held."""

    @pytest.mark.parametrize(
        "template, occupant_id, occupant_ep, ids",
        [
            pytest.param(GRAND_BLUE, 789, 3, GRAND_BLUE_IDS, id="grand_blue_into_E03"),
            pytest.param(YOUJO, 760, 2, YOUJO_IDS, id="youjo_into_E02"),
        ],
    )
    def test_no_misread_episode_is_ever_replaced(self, template, occupant_id, occupant_ep, ids):
        occupant = facts(occupant_id, template.format(ep=f"{occupant_ep:02d}"), subgroup=583)
        slot = slot_with(occupant)
        pending: list[ReleaseFacts] = []
        decisions = []
        for offset, (episode, member_id) in enumerate(ids.items()):
            candidate = facts(
                member_id,
                template.format(ep=f"{episode:02d}"),
                subgroup=583,
                first_seen_at=T0 + timedelta(weeks=offset + 1),
            )
            decisions.append(decide(slot, candidate, pending, POLICY))
            pending.append(candidate)

        first, *rest = decisions
        assert isinstance(first, Hold) and first.reason is HoldReason.TOKEN_MISMATCH
        assert all(isinstance(d, Hold) and d.reason is HoldReason.MULTI_CANDIDATES for d in rest)
        assert decisions[-1].member_ids[0] == ids[12]
        assert len(decisions[-1].member_ids) == len(ids)
        assert not any(isinstance(d, Replace) for d in decisions)

    def test_unfixed_tokens_still_tell_the_episodes_apart(self):
        tokens = [facts(i, GRAND_BLUE.format(ep=f"{ep:02d}")).episode_token for i, ep in enumerate(range(3, 13))]
        assert tokens == [f"3 - {ep:02d}" for ep in range(3, 13)]


class TestAtRiskBangumi:
    """§4.5: six bangumi that have not lost files yet, but could have."""

    @pytest.mark.parametrize(
        "torrent_episode, file_episode, expected",
        [
            pytest.param(2, 30, HoldReason.PARSE_DISAGREE, id="yozakura_unfixed"),
            pytest.param(30, 30, None, id="yozakura_fixed"),
            pytest.param(2, 5, HoldReason.PARSE_DISAGREE, id="nonbiri_unfixed"),
            pytest.param(5, 5, None, id="nonbiri_fixed"),
        ],
    )
    def test_torrent_and_file_names_must_agree(self, torrent_episode, file_episode, expected):
        candidate = replace(
            facts(244, "[LoliHouse] Title - 30 [1080p]", subgroup=370),
            torrent_episode=torrent_episode,
            file_episode=file_episode,
        )
        decision = decide(slot_with(None), candidate, [], POLICY)
        if expected is None:
            assert decision == Place(244)
        else:
            assert isinstance(decision, Hold) and decision.reason is expected

    @pytest.mark.parametrize(
        "member_id, torrent_name, file_name",
        [
            pytest.param(
                294,
                "六四位元字幕组★最强的职业不是勇者也不是贤者好像是鉴定士（暂）的样子 Saikyou no Shokugyou wa Yuusha demo Kenja demo Naku Kanteishi (Kari) Rashii desu yo★04★1920x1080★AVC AAC MP4★繁体中文",
                "[64bit] Kanteishi (Kari) - 04 [1080p].mp4",
                id="kanteishi_star",
            ),
            pytest.param(
                1215,
                "【DBFC字幕组】【龙珠超 比鲁斯】【004】【中日双语字幕】【1080P】【MP4】",
                "[DBFC] Dragon Ball Super - 04 [1080p].mp4",
                id="dragon_ball_fullwidth",
            ),
        ],
    )
    def test_star_and_fullwidth_episodes_agree_with_file(self, member_id, torrent_name, file_name):
        candidate = facts(member_id, torrent_name, file_name=file_name)
        assert candidate.torrent_episode == candidate.file_episode == 4
        assert decide(slot_with(None), candidate, [], POLICY) == Place(member_id)

    @pytest.mark.parametrize("torrent_episode", [None, 4])
    def test_one_unreadable_name_is_not_a_disagreement(self, torrent_episode):
        candidate = replace(facts(294, "[G] Title - 04"), torrent_episode=torrent_episode, file_episode=4)
        assert decide(slot_with(None), candidate, [], POLICY) == Place(294)

    def test_lastame_other_group_is_held(self):
        current = facts(277, LASTAME_LOLI)
        other = facts(276, LASTAME_FREESIA)
        assert slot_key_of(LASTAME_LOLI) == slot_key_of(LASTAME_FREESIA) == "E01"
        decision = decide(slot_with(current), other, [], POLICY)
        assert isinstance(decision, Hold) and decision.reason is HoldReason.OTHER_GROUP

    def test_rezero_other_group_is_held(self):
        current = facts(175, REZERO_DHR)
        other = facts(242, REZERO_ANI, first_seen_at=T0 + timedelta(days=3))
        decision = decide(slot_with(current), other, [], POLICY)
        assert isinstance(decision, Hold) and decision.reason is HoldReason.OTHER_GROUP


class TestGates:
    def base(self, **overrides) -> ReleaseFacts:
        return replace(facts(1, KANOJO, subgroup=1258, first_seen_at=T0, file_size=100_000_000), **overrides)

    def test_pinned_slot_never_switches(self):
        current, v2 = self.base(), self.base(member_id=2, release_version=2, version_marked=True)
        decision = decide(slot_with(current, pinned_member_id=1), v2, [], POLICY)
        assert decision == Standby(2, StandbyReason.PINNED)

    def test_the_pinned_release_fills_an_episode_with_no_file_in_use(self):
        slot = SlotView(slot_id=1, active=None, lineage=None, pinned_member_id=2, swap_in_flight=False)
        assert decide(slot, self.base(member_id=2), [], POLICY) == Place(2)
        assert decide(slot, self.base(member_id=3), [], POLICY) == Standby(3, StandbyReason.PINNED)

    def test_older_release_stands_by(self):
        current = self.base(release_version=2, version_marked=True)
        older = self.base(member_id=2, first_seen_at=T0 - timedelta(hours=1))
        assert decide(slot_with(current), older, [], POLICY) == Standby(2, StandbyReason.NOT_NEWER)

    def test_unmarked_repost_after_a_marked_version_is_not_newer(self):
        current = self.base(release_version=2, version_marked=True)
        repost = self.base(member_id=2, release_version=2, version_marked=False, first_seen_at=T0 + timedelta(days=1))
        assert decide(slot_with(current), repost, [], POLICY) == Standby(2, StandbyReason.NOT_NEWER)

    @pytest.mark.parametrize(
        "policy, newer",
        [
            pytest.param(VersionPolicy(False, True, "trash"), {"release_version": 2, "version_marked": True}, id="release_off"),
            pytest.param(VersionPolicy(True, False, "trash"), {"first_seen_at": T0 + timedelta(hours=1)}, id="silent_off"),
            pytest.param(VersionPolicy(False, True, "trash"), {"first_seen_at": T0 + timedelta(hours=1)}, id="silent_needs_release_on"),
        ],
    )
    def test_disabled_rule_stands_by(self, policy, newer):
        decision = decide(slot_with(self.base()), self.base(member_id=2, **newer), [], policy)
        assert decision == Standby(2, StandbyReason.RULE_DISABLED)

    @pytest.mark.parametrize("size", [111_000_000, 89_000_000, None])
    def test_silent_repost_with_size_jump_is_held(self, size):
        repost = self.base(member_id=2, first_seen_at=T0 + timedelta(hours=1), file_size=size)
        decision = decide(slot_with(self.base()), repost, [], POLICY)
        assert isinstance(decision, Hold) and decision.reason is HoldReason.SIZE_ANOMALY

    def test_marked_version_is_not_size_checked(self):
        v2 = self.base(member_id=2, release_version=2, version_marked=True, file_size=300_000_000)
        assert decide(slot_with(self.base()), v2, [], POLICY) == Replace(1, 2, UpgradeRule.RELEASE)

    def test_shape_mismatch_is_held(self):
        batch = self.base(member_id=2, shape="batch:1-12", release_version=2, version_marked=True)
        decision = decide(slot_with(self.base()), batch, [], POLICY)
        assert isinstance(decision, Hold) and decision.reason is HoldReason.SHAPE_MISMATCH

    def test_title_mismatch_is_held(self):
        other = self.base(member_id=2, title_key="something else", release_version=2, version_marked=True)
        decision = decide(slot_with(self.base()), other, [], POLICY)
        assert isinstance(decision, Hold) and decision.reason is HoldReason.TITLE_MISMATCH

    def test_candidate_must_match_lineage_as_well_as_active(self):
        lineage = self.base()
        active = self.base(member_id=5, group_key="mikan:9|Other")
        v2 = self.base(member_id=2, group_key="mikan:9|Other", release_version=2, version_marked=True)
        decision = decide(slot_with(active, lineage=lineage), v2, [], POLICY)
        assert isinstance(decision, Hold) and decision.reason is HoldReason.OTHER_GROUP

    def test_swap_in_flight_waits(self):
        v2 = self.base(member_id=2, release_version=2, version_marked=True)
        assert decide(slot_with(self.base(), swap_in_flight=True), v2, [], POLICY) == Standby(2, StandbyReason.SWAP_IN_FLIGHT)

    def test_paused_bangumi_waits(self):
        v2 = self.base(member_id=2, release_version=2, version_marked=True)
        assert decide(slot_with(self.base(), auto_paused=True), v2, [], POLICY) == Standby(2, StandbyReason.PAUSED)

    @pytest.mark.parametrize("size", [300_000_000, 10, None])
    def test_size_anomaly_is_held_while_pinned(self, size):
        repost = self.base(member_id=2, first_seen_at=T0 + timedelta(hours=1), file_size=size)
        decision = decide(slot_with(self.base(), pinned_member_id=1), repost, [], POLICY)
        assert isinstance(decision, Hold) and decision.reason is HoldReason.SIZE_ANOMALY

    def test_size_anomaly_is_held_with_silent_reposts_off(self):
        repost = self.base(member_id=2, first_seen_at=T0 + timedelta(hours=1), file_size=300_000_000)
        decision = decide(slot_with(self.base()), repost, [], VersionPolicy(True, False, "trash"))
        assert isinstance(decision, Hold) and decision.reason is HoldReason.SIZE_ANOMALY

    def test_disagreeing_names_are_held_while_pinned(self):
        v2 = self.base(member_id=2, release_version=2, version_marked=True, torrent_episode=7, file_episode=6)
        decision = decide(slot_with(self.base(), pinned_member_id=1), v2, [], POLICY)
        assert isinstance(decision, Hold) and decision.reason is HoldReason.PARSE_DISAGREE

    def test_other_group_still_stands_by_while_pinned(self):
        other = self.base(member_id=2, group_key="mikan:9|Other|", release_version=2, version_marked=True)
        assert decide(slot_with(self.base(), pinned_member_id=1), other, [], POLICY) == Standby(2, StandbyReason.PINNED)

    def test_two_candidates_at_once_are_both_held(self):
        v2 = self.base(member_id=2, release_version=2, version_marked=True)
        v3 = self.base(member_id=3, release_version=3, version_marked=True)
        decision = decide(slot_with(self.base()), v3, [v2], POLICY)
        assert decision == Hold((3, 2), HoldReason.MULTI_CANDIDATES, decision.detail)


class TestDesiredMember:
    def line(self, member_id, **overrides) -> ReleaseFacts:
        return replace(facts(member_id, KANOJO, subgroup=1258, first_seen_at=T0), **overrides)

    def test_pin_wins(self):
        v1, v2 = self.line(1), self.line(2, release_version=2, version_marked=True)
        assert desired_member(slot_with(v2, lineage=v1, pinned_member_id=1), [v1, v2], POLICY) == 1

    def test_newest_of_the_line(self):
        v1 = self.line(1)
        v2 = self.line(2, release_version=2, version_marked=True, first_seen_at=T0 + timedelta(days=1))
        v3 = self.line(3, release_version=3, version_marked=True, first_seen_at=T0 + timedelta(days=2))
        assert desired_member(slot_with(v1), [v3, v1, v2], POLICY) == 3

    def test_follow_latest_after_a_pin_on_the_first_upload(self):
        first = self.line(1)
        repost = self.line(2, first_seen_at=T0 + timedelta(hours=9))
        assert desired_member(slot_with(first, lineage=first), [first, repost], POLICY) == 2

    def test_held_and_other_line_members_are_ignored(self):
        v1 = self.line(1)
        held = self.line(2, release_version=2, version_marked=True, hold_reason=HoldReason.SIZE_ANOMALY)
        other = self.line(3, group_key="mikan:9|Other", release_version=3, version_marked=True)
        assert desired_member(slot_with(v1), [v1, held, other], POLICY) == 1

    def test_a_disabled_rule_keeps_the_active_member(self):
        first = self.line(1)
        repost = self.line(2, first_seen_at=T0 + timedelta(hours=9))
        policy = VersionPolicy(True, False, "trash")
        assert desired_member(slot_with(first), [first, repost], policy) == 1

    @pytest.mark.parametrize(
        "policy",
        [
            pytest.param(VersionPolicy(False, True, "trash"), id="release_off"),
            pytest.param(VersionPolicy(False, False, "trash"), id="both_off"),
        ],
    )
    def test_turning_a_rule_off_never_steps_back(self, policy):
        v1 = self.line(1)
        v2 = self.line(2, release_version=2, version_marked=True, first_seen_at=T0 + timedelta(days=1))
        slot = slot_with(v2, lineage=v1)
        assert desired_member(slot, [v1, v2], policy) == 2
        assert desired_member(replace(slot, pinned_member_id=None), [v1, v2], policy) == 2

    def test_turning_silent_reposts_off_keeps_the_upgraded_repost(self):
        first = self.line(1)
        repost = self.line(2, first_seen_at=T0 + timedelta(hours=9))
        policy = VersionPolicy(True, False, "trash")
        assert desired_member(slot_with(repost, lineage=first), [first, repost], policy) == 2

    @pytest.mark.parametrize("size", [3 * 400_000_000, 10, None])
    def test_a_silent_repost_of_another_size_is_never_desired(self, size):
        first = self.line(1)
        repost = self.line(2, first_seen_at=T0 + timedelta(hours=9), file_size=size)
        assert desired_member(slot_with(first), [first, repost], POLICY) == 1

    def test_disagreeing_names_are_never_desired(self):
        v1 = self.line(1)
        v2 = self.line(2, release_version=2, version_marked=True, torrent_episode=7, file_episode=6)
        assert desired_member(slot_with(v1), [v1, v2], POLICY) == 1

    def test_an_active_member_off_the_line_follows_the_line(self):
        v1 = self.line(1)
        other = self.line(3, group_key="mikan:9|Other|")
        v2 = self.line(2, release_version=2, version_marked=True, first_seen_at=T0 + timedelta(days=1))
        assert desired_member(slot_with(other, lineage=v1), [v1, other, v2], POLICY) == 2

    def test_paused_keeps_the_active_member(self):
        v1, v2 = self.line(1), self.line(2, release_version=2, version_marked=True)
        assert desired_member(slot_with(v1, auto_paused=True), [v1, v2], POLICY) == 1

    def test_empty_slot_wants_nothing(self):
        assert desired_member(slot_with(None), [], POLICY) is None


class TestDisplayState:
    @pytest.mark.parametrize(
        "active_id, pinned, swapping, state",
        [
            (None, None, False, SlotState.EMPTY),
            (1, None, False, SlotState.AUTO),
            (1, None, True, SlotState.AUTO_SWAPPING),
            (None, None, True, SlotState.AUTO_SWAPPING),
            (1, 1, False, SlotState.PINNED),
            (1, 2, True, SlotState.PINNED_SWAPPING),
            (1, 2, False, SlotState.PINNED_UNFINISHED),
            (None, 2, False, SlotState.PINNED_UNFINISHED),
        ],
    )
    def test_state(self, active_id, pinned, swapping, state):
        active = facts(active_id, KANOJO) if active_id else None
        view = slot_with(active, pinned_member_id=pinned, swap_in_flight=swapping)
        assert derive_slot_display_state(view, []).state is state

    def test_needs_attention_when_any_member_is_held(self):
        member = replace(facts(2, KANOJO), hold_reason=HoldReason.OTHER_GROUP)
        view = slot_with(facts(1, KANOJO))
        assert derive_slot_display_state(view, [member]).needs_attention
        assert not derive_slot_display_state(view, [facts(3, KANOJO)]).needs_attention


class TestVersionCenterActions:
    @pytest.mark.parametrize(
        "reason", [HoldReason.MULTI_CANDIDATES, HoldReason.PARSE_DISAGREE, HoldReason.TOKEN_MISMATCH]
    )
    def test_misread_episodes_offer_nothing_that_removes_files(self, reason):
        actions = allowed_actions_for_hold_reason(reason)
        assert actions == {ConflictAction.REPARSE, ConflictAction.ASSIGN_EPISODE, ConflictAction.DISMISS}
        assert not any(action_removes_files(action) for action in actions)

    @pytest.mark.parametrize(
        "reason",
        [
            HoldReason.OTHER_GROUP,
            HoldReason.TITLE_MISMATCH,
            HoldReason.SHAPE_MISMATCH,
            HoldReason.SIZE_ANOMALY,
            HoldReason.PRE_EXISTING,
            HoldReason.PINNED_BEFORE,
        ],
    )
    def test_other_lines_offer_keep_use_or_both(self, reason):
        assert allowed_actions_for_hold_reason(reason) == {
            ConflictAction.KEEP_CURRENT,
            ConflictAction.USE_THIS,
            ConflictAction.KEEP_BOTH,
        }

    def test_unmanaged_name_only_rechecks(self):
        assert allowed_actions_for_hold_reason(HoldReason.UNMANAGED_NAME) == {ConflictAction.RECHECK}

    @pytest.mark.parametrize(
        "reason, kind",
        [
            (HoldReason.MULTI_CANDIDATES, HoldKind.PARSE),
            (HoldReason.PARSE_DISAGREE, HoldKind.PARSE),
            (HoldReason.TOKEN_MISMATCH, HoldKind.PARSE),
            (HoldReason.SIZE_ANOMALY, HoldKind.SAME_LINE),
            (HoldReason.PRE_EXISTING, HoldKind.SAME_LINE),
            (HoldReason.OTHER_GROUP, HoldKind.OTHER_LINE),
            (HoldReason.TITLE_MISMATCH, HoldKind.OTHER_LINE),
            (HoldReason.SHAPE_MISMATCH, HoldKind.OTHER_LINE),
            (HoldReason.UNMANAGED_NAME, HoldKind.UNMANAGED),
        ],
    )
    def test_hold_kind(self, reason, kind):
        assert hold_kind(reason) is kind

    def test_every_reason_has_actions(self):
        for reason in HoldReason:
            assert allowed_actions_for_hold_reason(reason)


class TestSlotKeys:
    @pytest.mark.parametrize(
        "episode, episode_type, is_movie, key",
        [
            (6, None, False, "E06"),
            (6.5, None, False, "E06.5"),
            (112, None, False, "E112"),
            (1, EpisodeType.SP, False, "SP01"),
            (2, EpisodeType.OVA, False, "OVA02"),
            (None, None, True, "MOVIE"),
            (None, None, False, "MOVIE"),
        ],
    )
    def test_slot_key(self, episode, episode_type, is_movie, key):
        assert episode_slot_key(episode, episode_type, is_movie) == key

    def test_shapes(self):
        assert release_shape(6, None) == "single"
        assert release_shape(1, 12) == "batch:1-12"


def _combinations():
    """Every pairing of an active release and a candidate over the facts the gates read."""
    active = facts(1, KANOJO, subgroup=1258, first_seen_at=T0, file_size=100_000_000)
    other_group = "mikan:9|Other"
    dimensions = itertools.product(
        [active.group_key, other_group],
        ["single", "batch:1-12"],
        [active.title_key, "other title"],
        [active.episode_token, "07", "3 - 06", None],
        [(1, False), (2, True), (3, True), (2, False)],
        [T0 - timedelta(hours=1), T0, T0 + timedelta(hours=1)],
        [100_000_000, 100_100_000, 150_000_000, None],
        [(None, None), (6, 6), (6, 7), (None, 7)],
        [None, 1, 2],
        [False, True],
        [[], ["pending"]],
        [(True, True), (True, False), (False, True)],
    )
    for group, shape, title, token, (version, marked), seen, size, (t_ep, f_ep), pinned, swapping, pending, (rel, silent) in dimensions:
        candidate = replace(
            active,
            member_id=2,
            group_key=group,
            shape=shape,
            title_key=title,
            episode_token=token,
            release_version=version,
            version_marked=marked,
            first_seen_at=seen,
            file_size=size,
            torrent_episode=t_ep,
            file_episode=f_ep,
        )
        others = [replace(active, member_id=3)] if pending else []
        slot = slot_with(active, pinned_member_id=pinned, swap_in_flight=swapping)
        yield slot, active, candidate, others, VersionPolicy(rel, silent, "trash")


class TestNeverReplaceUnsafely:
    def test_combinations(self):
        replaced = 0
        count = 0
        for slot, active, candidate, others, policy in _combinations():
            count += 1
            decision = decide(slot, candidate, others, policy)
            if not isinstance(decision, Replace):
                continue
            replaced += 1
            assert candidate.episode_token == active.episode_token
            assert slot.pinned_member_id is None
            assert candidate.group_key == active.group_key
            assert candidate.title_key == active.title_key
            assert candidate.shape == active.shape
            assert not others
            assert not slot.swap_in_flight
            assert not (
                candidate.torrent_episode is not None
                and candidate.file_episode is not None
                and candidate.torrent_episode != candidate.file_episode
            )
            assert (decision.from_member_id, decision.to_member_id) == (active.member_id, candidate.member_id)
        assert count > 50_000
        assert replaced > 0

    def test_every_hold_names_the_candidate(self):
        for slot, _active, candidate, others, policy in _combinations():
            decision = decide(slot, candidate, others, policy)
            if isinstance(decision, Hold):
                assert decision.member_ids[0] == candidate.member_id


class TestGroupKey:
    def test_rules_of_two_groups_are_two_lines_without_a_mikan_subgroup(self):
        parsed = _parser.parse("[1080p] Show - 06 [WEB-DL]")
        team_a = release_group_key(None, parsed.group, "Team A", 1)
        team_b = release_group_key(None, parsed.group, "Team B", 2)
        assert team_a != team_b
        assert (group_label(team_a), group_label(team_b)) == ("Team A", "Team B")

    def test_rules_naming_no_group_are_their_own_line(self):
        assert release_group_key(None, "1080p", None, 1) != release_group_key(None, "1080p", "", 2)

    @pytest.mark.parametrize("default", ["Unknown", "unknown", " UNKNOWN "])
    def test_the_default_unknown_group_names_no_group(self, default):
        assert release_group_key(None, "1080p", default, 1) != release_group_key(None, "1080p", default, 2)
        assert release_group_key(None, "1080p", default, 1) == release_group_key(None, "1080p", None, 1)

    def test_one_group_under_one_mikan_subgroup_is_one_line(self):
        assert release_group_key(583, "ANi", None, 1) == release_group_key(583, "ANi", None, 2)

    def test_label_falls_back_to_the_credited_group(self):
        assert group_label(release_group_key(583, "ANi", None, 1)) == "ANi"
        assert group_label("mikan:1|Group") == "Group"

    def test_label_is_the_group_each_name_credits_under_one_rule(self):
        rule = "弗里吉亚宫内厅字幕组&LoliHouse"
        loli = release_group_key(None, _parser.parse("[LoliHouse] LasTame - 01 [1080p]").group, rule, 1)
        joint = release_group_key(None, _parser.parse(f"[{rule}] LasTame - 01 [1080p]").group, rule, 1)
        assert (group_label(loli), group_label(joint)) == ("LoliHouse", rule)

    @pytest.mark.parametrize("tag", ["1080p", "1080P", "1920x1080", "4K", "WEB-DL", "HEVC"])
    def test_a_first_bracket_that_is_a_tag_falls_back_to_the_rule(self, tag):
        assert group_label(release_group_key(None, tag, "Team A", 1)) == "Team A"
        assert group_label(release_group_key(None, tag, None, 1)) == tag


class TestTagsAreNotVersions:
    def test_av1_silent_repost_replaces(self):
        first = facts(1, "[Group] Show - 06 [1080p][AV1]", file_size=100)
        repost = facts(2, "[Group] Show - 06 [1080p][AV1]", first_seen_at=T0 + timedelta(hours=1), file_size=101)
        assert (first.version_marked, first.release_version) == (False, 1)
        assert decide(slot_with(first), repost, [], POLICY) == Replace(1, 2, UpgradeRule.SILENT_REPOST)

    def test_lv2_title_v2_replaces(self):
        v1 = facts(1, "[Group] Lv2 Kara Cheat - 01 [1080p]")
        v2 = facts(2, "[Group] Lv2 Kara Cheat - 01v2 [1080p]", first_seen_at=T0 + timedelta(hours=1))
        assert (v1.version_marked, v2.version_marked, v2.release_version) == (False, True, 2)
        assert decide(slot_with(v1), v2, [], POLICY) == Replace(1, 2, UpgradeRule.RELEASE)
