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
  | 'pinned_before'
  | 'pre_existing'
  | 'unmanaged_name';

/** What a hold asks: `parse` the episode may be misread (no choice removes a file). */
export type HoldKind = 'parse' | 'same_line' | 'other_line' | 'unmanaged';

export type MemberFileState = 'pending' | 'ready' | 'trashed' | 'missing';

export type SwapErrorCode =
  | 'source_dead'
  | 'source_lost'
  | 'in_use_not_held'
  | 'in_use_not_in_place'
  | 'timeout'
  | 'verify_mismatch'
  | 'same_file'
  | 'retire_refused'
  | 'name_taken'
  | 'downloader_error'
  | 'cannot_see_disk'
  | 'unsupported'
  | 'rule_disabled'
  /** Of a `cancelled` switch: AutoBangumi took it back itself. */
  | 'withdrawn';

export type ResolveAction =
  | 'reparse'
  | 'assign_episode'
  | 'dismiss'
  | 'keep_current'
  | 'use_this'
  | 'keep_both'
  | 'recheck';

export type ReplacedFileAction = 'trash' | 'delete';

/** What stops a switch: the rule's own folder, the rename method, a disabled rule, or a trash the downloader does not have. */
export type SwitchBlock =
  'own_folder' | 'naming_method' | 'rule_disabled' | 'retire_action';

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
  /** qBittorrent still has to delete its torrent and files. */
  removing: boolean;
  /** qBittorrent let its torrent go, and a file of it is still on the disk. */
  file_stayed: boolean;
  release_version: number;
  version_marked: boolean;
  is_active: boolean;
  is_pinned: boolean;
  is_lineage: boolean;
  hold_reason: HoldReason | null;
  hold_kind: HoldKind | null;
  hold_detail: string | null;
  can_switch: boolean;
  /** Why a version that would else be offered is not. */
  switch_block: SwitchBlock | null;
}

/** A held release, with the answers to it that something stops. */
export interface HeldMember extends SlotMember {
  blocked_actions: Partial<Record<ResolveAction, SwitchBlock>>;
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
  held: HeldMember[];
  actions: ResolveAction[];
}

/** A torrent qBittorrent let go whose files stayed on the disk. */
export interface LeftFiles {
  info_hash: string;
  name: string;
  /** Full paths on qBittorrent's machine. */
  files: string[];
  left_at: string | null;
}

/** A torrent whose files are not all in place under their names, and no held release of an episode. */
export interface RenameConflict {
  torrent_id: number;
  bangumi_id: number | null;
  bangumi_title: string;
  torrent_name: string;
  torrent_hash: string | null;
  conflict_target: string | null;
  /** `conflict`: waits for the owner; `error`: it failed and is retried every run. */
  status: 'conflict' | 'error';
  /**
   * Why (backend `RenameError`). A `conflict` has one only when no other file
   * has the name of its video: `not_held`, `owners`, `file_gone`, `shared`,
   * or `subtitle` (the video is in place).
   */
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
  /** follow-latest: what stops the switch to the newest version. */
  switch_block?: SwitchBlock;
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
    /**
     * keep_current: what became of the other release. `pending`: it is put
     * away and qBittorrent has not confirmed the delete; `absent`:
     * qBittorrent did not have it; `shared`: another card has it too, so it
     * stays; `stays`: something of it stays for another reason, which the
     * message tells.
     */
    removal?: 'done' | 'pending' | 'absent' | 'shared' | 'stays';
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
