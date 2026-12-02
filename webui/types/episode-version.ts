/**
 * Episode versions, as `backend/src/module/services/version_center.py` sends them.
 * Every time is a UTC ISO string without a zone (`2026-11-09T02:23:00`).
 */

export const SLOT_STATES = [
  'empty',
  'auto',
  'auto_swapping',
  'pinned',
  'pinned_swapping',
  'pinned_unfinished',
] as const;
export type SlotState = (typeof SLOT_STATES)[number];

export const SWAP_STEPS = [
  'requested',
  'fetching',
  'staged',
  'old_retired',
  'placed',
  'done',
  'failed',
  'cancelled',
] as const;
export type SwapStep = (typeof SWAP_STEPS)[number];

export type SwapTrigger =
  | 'auto_upgrade'
  | 'manual_switch'
  | 'follow_latest'
  | 'conflict_resolve'
  | 'manual_assign';

export type SwapRule = 'release' | 'silent_repost' | 'manual' | 'follow_latest';

export type HoldReason =
  | 'multi_candidates'
  | 'parse_disagree'
  | 'token_mismatch'
  | 'other_group'
  | 'title_mismatch'
  | 'shape_mismatch'
  | 'size_anomaly'
  | 'pre_existing'
  | 'unmanaged_name';

/** What a hold asks: `parse` the episode may be misread (no choice removes a file). */
export type HoldKind = 'parse' | 'same_line' | 'other_line' | 'unmanaged';

export type MemberFileState = 'pending' | 'ready' | 'trashed' | 'missing';

export type SwapErrorCode =
  | 'source_dead'
  | 'timeout'
  | 'verify_mismatch'
  | 'retire_refused'
  | 'name_taken'
  | 'downloader_error'
  | 'unsupported'
  | 'rule_disabled';

export type ResolveAction =
  | 'reparse'
  | 'assign_episode'
  | 'dismiss'
  | 'keep_current'
  | 'use_this'
  | 'keep_both'
  | 'recheck';

export type ReplacedFileAction = 'trash' | 'delete';

export interface SlotSwapSummary {
  swap_id: number;
  step: SwapStep;
  trigger: SwapTrigger;
  error_code: SwapErrorCode | null;
  error_detail: string | null;
}

export interface EpisodeSlot {
  slot_id: number;
  slot_version: number;
  series_id: number;
  season: number;
  episode_key: string;
  label: string;
  official_name: string;
  state: SlotState;
  needs_attention: boolean;
  auto_paused: boolean;
  active: { member_id: number; label: string } | null;
  pinned_member_id: number | null;
  version_count: number;
  replaced_count: number;
  held_count: number;
  newer_available: boolean;
  swap: SlotSwapSummary | null;
}

export interface SlotMember {
  member_id: number;
  torrent_id: number;
  bangumi_id: number | null;
  label: string;
  group_name: string;
  torrent_name: string;
  first_seen_at: string | null;
  file_size: number | null;
  file_state: MemberFileState;
  release_version: number;
  version_marked: boolean;
  is_active: boolean;
  is_pinned: boolean;
  is_lineage: boolean;
  hold_reason: HoldReason | null;
  hold_kind: HoldKind | null;
  hold_detail: string | null;
  can_switch: boolean;
}

export interface VersionSwap {
  swap_id: number;
  slot_id: number;
  from_member_id: number | null;
  to_member_id: number;
  from_label: string | null;
  to_label: string | null;
  trigger: SwapTrigger;
  rule: SwapRule;
  step: SwapStep;
  error_code: SwapErrorCode | null;
  error_detail: string | null;
  retired_file_id: string | null;
  retired_action: ReplacedFileAction | null;
  created_at: string | null;
  updated_at: string | null;
  finished_at: string | null;
}

export interface VersionSwapRecord extends VersionSwap {
  bangumi_id: number | null;
  bangumi_title: string;
  episode_key: string | null;
  episode_label: string;
}

export interface EpisodeDetail {
  slot: EpisodeSlot;
  members: SlotMember[];
  swaps: VersionSwap[];
}

export interface VersionConflict {
  slot_id: number;
  slot_version: number;
  bangumi_id: number | null;
  bangumi_title: string;
  episode_key: string;
  episode_label: string;
  official_name: string;
  reason: HoldReason;
  hold_kind: HoldKind;
  detail: string | null;
  removes_files: boolean;
  active: SlotMember | null;
  held: SlotMember[];
  actions: ResolveAction[];
}

/** A torrent the renamer skipped because its official name was taken; no episode slot holds it. */
export interface RenameConflict {
  torrent_id: number;
  bangumi_id: number | null;
  bangumi_title: string;
  torrent_name: string;
  torrent_hash: string | null;
  conflict_target: string | null;
  /** `conflict`: skipped on a taken name; `error`: the rename failed and is retried every run. */
  status: 'conflict' | 'error';
  /** Why an `error` row failed: `no_media`, `unparsed`, `downloader` or `subtitle`. */
  error: string | null;
}

export interface ApiMessage {
  msg_en: string;
  msg_zh: string;
}

export interface SwitchResult {
  swap_id: number | null;
  slot_version: number;
  /** follow-latest: the newest version is not in the Season folder and the downloader cannot download it again. */
  cannot_stage?: boolean;
}

export interface ReparsedTorrent {
  torrent_id: number;
  torrent_name: string;
  episode_key: string | null;
}

export type ResolveRequest =
  | { action: 'reparse' | 'dismiss' }
  | { action: 'assign_episode'; member_id: number; episode_key: string }
  | {
      action: 'keep_current' | 'use_this' | 'keep_both' | 'recheck';
      member_id: number;
    };

export interface ResolveResult {
  msg_en: string;
  msg_zh: string;
  data?: {
    action?: ResolveAction;
    torrents?: ReparsedTorrent[];
    swap_id?: number;
    slot_id?: number;
  };
}

export interface WriteReply<T> {
  msg_en: string;
  msg_zh: string;
  data: T;
}

export interface VersionApiError {
  errorType: string | null;
  msg_en: string;
  msg_zh: string;
}
