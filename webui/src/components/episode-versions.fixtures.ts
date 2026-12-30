import type {
  EpisodeDetail,
  EpisodeSlot,
  HeldMember,
  SlotMember,
  VersionConflict,
  VersionSwap,
} from '#/episode-version';

export function makeSlot(overrides: Partial<EpisodeSlot> = {}): EpisodeSlot {
  return {
    slot_id: 1,
    slot_version: 2,
    series_id: 1,
    season: 1,
    episode_key: 'E06',
    label: '第 6 集',
    official_name: '女友的朋友 S01E06',
    state: 'auto',
    needs_attention: false,
    auto_paused: false,
    active: { member_id: 2, label: '修正版 #2' },
    pinned_member_id: null,
    version_count: 2,
    replaced_count: 1,
    held_count: 0,
    newer_available: false,
    swap: null,
    ...overrides,
  };
}

export function makeMember(overrides: Partial<SlotMember> = {}): SlotMember {
  return {
    member_id: 1,
    torrent_id: 1256,
    bangumi_id: 1,
    label: '初版 #1',
    group_name: '今晚月色真美',
    torrent_name: '[今晚月色真美] 女友的朋友 - 06 [1080p]',
    first_seen_at: '2026-11-09T02:23:00',
    file_size: 129_793_802,
    file_state: 'pending',
    removing: false,
    file_stayed: false,
    release_version: 1,
    version_marked: false,
    is_active: false,
    is_pinned: false,
    is_lineage: true,
    hold_reason: null,
    hold_kind: null,
    hold_detail: null,
    can_switch: true,
    switch_block: null,
    ...overrides,
  };
}

export function makeHeld(overrides: Partial<HeldMember> = {}): HeldMember {
  return { ...makeMember(overrides), blocked_actions: {}, ...overrides };
}

export function makeSwap(overrides: Partial<VersionSwap> = {}): VersionSwap {
  return {
    swap_id: 5,
    slot_id: 1,
    from_member_id: 2,
    to_member_id: 1,
    from_label: '修正版 #2',
    to_label: '初版 #1',
    trigger: 'manual_switch',
    rule: 'manual',
    step: 'requested',
    error_code: null,
    error_detail: null,
    retired_file_id: null,
    retired_action: null,
    created_at: '2026-11-30T09:42:33.011896',
    updated_at: '2026-11-30T09:42:33.011896',
    finished_at: null,
    ...overrides,
  };
}

export function makeDetail(
  slot: EpisodeSlot = makeSlot(),
  swaps: VersionSwap[] = []
): EpisodeDetail {
  return {
    slot,
    members: [
      makeMember({
        member_id: 2,
        torrent_id: 1258,
        label: '修正版 #2',
        first_seen_at: '2026-11-09T12:08:00',
        file_state: 'ready',
        is_active: slot.active?.member_id === 2,
        is_lineage: false,
        can_switch: slot.active?.member_id !== 2,
      }),
      makeMember({
        is_active: slot.active?.member_id === 1,
        is_pinned: slot.pinned_member_id === 1,
        can_switch: slot.active?.member_id !== 1 && slot.swap === null,
      }),
    ],
    swaps,
  };
}

export function makeConflict(
  overrides: Partial<VersionConflict> = {}
): VersionConflict {
  return {
    slot_id: 3,
    slot_version: 4,
    bangumi_id: 7,
    bangumi_title: '碧藍之海 第三季',
    episode_key: 'E03',
    episode_label: '第 3 集',
    official_name: '碧藍之海 S03E03',
    reason: 'multi_candidates',
    hold_kind: 'parse',
    detail: 'multi_candidates',
    removes_files: false,
    active: makeMember({
      member_id: 10,
      label: '初版 #1',
      group_name: 'ANi',
      file_state: 'ready',
      is_active: true,
      can_switch: false,
    }),
    held: [
      makeHeld({
        member_id: 11,
        label: '修正版 #2',
        group_name: 'ANi',
        torrent_name: '[ANi] 碧藍之海 第三季 - 3 - 04',
        hold_reason: 'multi_candidates',
        hold_kind: 'parse',
        file_state: 'ready',
        can_switch: false,
      }),
      makeHeld({
        member_id: 12,
        label: '修正版 #3',
        group_name: 'ANi',
        torrent_name: '[ANi] 碧藍之海 第三季 - 3 - 05',
        hold_reason: 'multi_candidates',
        hold_kind: 'parse',
        file_state: 'ready',
        can_switch: false,
      }),
    ],
    actions: ['assign_episode', 'dismiss', 'reparse'],
    ...overrides,
  };
}

export function makeOtherLineConflict(
  overrides: Partial<VersionConflict> = {}
): VersionConflict {
  return makeConflict({
    slot_id: 8,
    bangumi_title: '悲劇 BOSS 第二季',
    episode_key: 'E01',
    episode_label: '第 1 集',
    official_name: '悲劇 BOSS S02E01',
    reason: 'other_group',
    hold_kind: 'other_line',
    removes_files: true,
    active: makeMember({
      member_id: 20,
      label: '初版 #1',
      group_name: 'LoliHouse',
      torrent_name: '[LoliHouse] LasTame Season2 - 01 [1080p]',
      file_state: 'ready',
      is_active: true,
      can_switch: false,
    }),
    held: [
      makeHeld({
        member_id: 21,
        label: '初版 #1',
        group_name: '弗里吉亚宫内厅字幕组&LoliHouse',
        torrent_name: '[弗里吉亚宫内厅字幕组&LoliHouse] LasTame S2 - 01',
        hold_reason: 'other_group',
        hold_kind: 'other_line',
        file_state: 'ready',
      }),
    ],
    actions: ['keep_both', 'keep_current', 'use_this'],
    ...overrides,
  });
}
