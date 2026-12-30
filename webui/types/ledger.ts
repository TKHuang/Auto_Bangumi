import type { RelocateProgress } from './bangumi';

/**
 * The file ledger's version center, as `backend/src/module/api/v1/ledger.py`
 * and `services/ledger_center.py` send it. Every time is a UTC ISO string
 * without a zone.
 */
import type { MemberFileState, SwapStep, SwapTrigger } from './episode-version';

export type LedgerAction =
  | 'replace'
  | 'switch'
  | 'reject'
  | 'keep'
  | 'take_back'
  | 'shelve'
  | 'fill'
  | 'place';

export type LedgerResult =
  | 'done'
  | 'kept'
  | 'waiting'
  | 'needs_owner'
  | 'rolled_back'
  | 'conflict'
  | 'refused';

export type Placement =
  'inbox' | 'prepared' | 'recovery' | 'official' | 'shelf' | 'trash' | 'gone';

export type Seen = 'live' | 'not_visible' | 'trashed' | 'confirmed_gone';

export type FileKind = 'video' | 'subtitle' | 'other' | 'unknown';

export type StepState = 'pending' | 'sent' | 'verified' | 'failed' | 'skipped';

/**
 * What an op was opened for. `take_back` brings a rejected release back to
 * the inbox; `legacy_restore` restores the old video of a swap from before
 * the ledger.
 */
export type OpPurpose =
  | 'place'
  | 'replace'
  | 'reject'
  | 'switch'
  | 'purge'
  | 'relocate'
  | 'take_back'
  | 'legacy_restore';

export type OpState =
  | 'planned'
  | 'running'
  | 'placed'
  | 'committed'
  | 'rolling_back'
  | 'rolled_back'
  | 'needs_owner';

export type EditionKind = 'uncensored' | 'tv' | 'other';

export interface LedgerFile {
  file_ref: number;
  file_id: string;
  account_key: string;
  name: string;
  source_rel_path: string | null;
  size: number | null;
  mime_type: string | null;
  kind: FileKind;
  placement: Placement;
  seen: Seen;
  seen_parent_id: string | null;
  attempt_id: number | null;
  op_id: number | null;
}

export interface LedgerMember {
  member_id: number;
  torrent_id: number | null;
  torrent_name: string;
  bangumi_id: number | null;
  group_name: string;
  label: string;
  release_version: number;
  version_marked: boolean;
  edition_kind: EditionKind | null;
  edition_label: string | null;
  disposition: 'kept' | 'awaiting_owner' | 'rejected' | 'retired';
  file_state: MemberFileState;
  is_active: boolean;
  first_seen_at: string | null;
  file_size: number | null;
  file: LedgerFile | null;
  /** When the owner kept the official video over this waiting release. */
  kept_current_at: string | null;
  /**
   * A waiting video of the very download whose other cut already plays as
   * the official video: an extra cut, not a new version of the episode.
   */
  extra_cut?: boolean;
  /** A waiting video a waiting pack's card decides, not the episode list. */
  in_pack?: boolean;
}

export interface RejectedMember extends LedgerMember {
  can_take_back: boolean;
  /** It came from the inbox, but its download folder is gone: not offered. */
  folder_gone: boolean;
}

export interface LedgerEpisode {
  slot_id: number;
  series_id: number;
  season: number;
  episode_key: string;
  label: string;
  official_name: string;
  slot_version: number;
  op_id: number | null;
  busy: boolean;
  active: LedgerMember | null;
  legacy_without_file_id: boolean;
  shelf: LedgerMember[];
  awaiting: LedgerMember[];
  /**
   * Waiting releases the owner kept the official video over: still in the
   * inbox, no longer counted as new, still replaceable and rejectable.
   */
  set_aside: LedgerMember[];
  rejected: RejectedMember[];
  has_new_version: boolean;
  legacy_binding: LegacyBinding | null;
  /**
   * Subtitles under the official name the confirmed audit of a bound old
   * video read and the ledger never took: shown only, never moved.
   */
  legacy_subtitles: LegacySubtitles | null;
}

export interface LegacySubtitles {
  /** The bound old video is still the official one. */
  official: boolean;
  season_path: string | null;
  audited_at: string;
  files: { file_id: string; name: string; size: number | null }[];
}

/** The file a subtitle's failed step found under its name. */
export interface SubtitleBlocker {
  name: string;
  file_id: string;
  in_ledger: boolean;
}

export interface LegacyCandidate {
  file_id: string;
  name: string;
  size: number | null;
  mime_type: string | null;
  /** Null when there is nothing on record to compare with. */
  size_match: boolean | null;
  id_match: boolean | null;
  /** Why this file cannot be bound; null when it can. */
  blocked: string | null;
}

export interface LegacyRelated {
  file_id: string;
  name: string;
  size: number | null;
  why: 'other_name' | 'subtitle';
}

/** One read-only look at the episode's Season folder. */
export interface LegacyAudit {
  account_key: string;
  reason: string;
  season_path: string | null;
  season_folder_id: string | null;
  /** Sent back with the confirm: a folder that changed since is refused. */
  fingerprint: string;
  candidates: LegacyCandidate[];
  related: LegacyRelated[];
  audited_at: string;
}

/** An official video from before the ledger, waiting for the owner to bind it. */
export interface LegacyBinding {
  member_id: number;
  kind: 'no_file_id' | 'legacy_account';
  recorded_file_id: string | null;
  recorded_size: number | null;
  audit: LegacyAudit | null;
}

export interface LedgerShow {
  series_id: number;
  season: number;
  title: string;
  bangumi_ids: number[];
  waiting_count: number;
  episodes: LedgerEpisode[];
}

export interface LedgerOverview {
  inbox_path: string | null;
  ledger_enabled: boolean;
  /** Episodes with a new release plus waiting packs. */
  waiting_count: number;
  shows: LedgerShow[];
  collections: LedgerPack[];
  leftovers: InboxLeftover[];
}

/**
 * A file still in the inbox whose download was given up, or whose card was
 * deleted, as the server last saw it (`services/inbox_leftovers.py`).
 */
export interface InboxLeftover {
  attempt_id: number;
  /** Null where only its path was ever noted. */
  file_id: string | null;
  name: string;
  size: number | null;
  folder: string;
  /** The show, or the release's own name once its card is gone. */
  show: string;
  season: number | null;
  release: string;
  /** The one episode its name in the torrent says. */
  episode: string | null;
  seen_at: string | null;
  /** It may be the only copy of its episode. */
  held: boolean;
  /** The owner's, never trashed from here: not proven part of the download, */
  yours: boolean;
  /** or its deletion was given up. */
  given_up: boolean;
  can_trash: boolean;
}

export type PackStatus =
  'incomplete' | 'mismatched' | 'downloading' | 'waiting' | 'unwanted';

/**
 * What is known of the video an episode of a pack plays now, as the server
 * decides it (`Standing` in `services/pack_view.py`). Only `found` promises
 * that no episode is lost; a file of a `lost` one is never trashed.
 */
export type Standing = 'none' | 'lost' | 'unsure' | 'found';

/** What plays now in one episode of a pack. */
export interface PackCurrent {
  name: string | null;
  size: number | null;
  codec: string | null;
  /** The pack's own video: it filled a missing episode. */
  from_pack: boolean;
  /** The ledger holds its file; false: a replace binds it first. */
  bound: boolean;
  group: string | null;
}

/** The one file of an old version a replace binds, as the audit showed it. */
export interface PackBind {
  member_id: number;
  file_id: string;
  name: string;
  size: number | null;
  fingerprint: string;
}

export interface PackEpisode {
  key: string;
  label: string;
  number: number;
  special: string | null;
  received: boolean;
  /** Counted as received by its size alone: shown, never placed by it. */
  guessed: boolean;
  state: 'waiting' | 'kept' | 'official' | 'shelf' | 'rejected' | 'none';
  slot_id: number | null;
  slot_version: number | null;
  busy: boolean;
  /** The pack's video a replace takes. */
  member_id: number | null;
  current: PackCurrent | null;
  bind: PackBind | null;
  /** Why the last look found no file to bind for an unbound old video
   * (`not_audited`: not read yet; `no_file`: none under the official name). */
  bind_skip: string | null;
  standing: Standing;
  /** The pack still holds a video for it that a replace may take. */
  replaceable: boolean;
  pack: { codec: string | null; size: number | null };
}

/** A file in the inbox an answer may trash, by the `id` it sends back. */
export interface PackFile {
  id: string;
  name: string;
  size: number | null;
  /** The episode it is of; null when it is told by nothing. */
  slot_id: number | null;
  /** A replace of its episode takes it to the library. */
  goes: boolean;
  /** A replace without its episode may trash it: this download brought it and
   * the owner has not kept it. */
  spare: boolean;
}

export interface PackDownload {
  number: number;
  attempt_id: number;
  state: string;
  sent_at: string | null;
  received: number;
  promised: number;
  /** PikPak refused to take this send, so it made no download. */
  refused: boolean;
}

/** A torrent holding several episodes, decided as one thing. */
export interface LedgerPack {
  torrent_id: number;
  torrent_name: string;
  bangumi_id: number;
  series_id: number;
  season: number;
  title: string;
  status: PackStatus;
  /** The answers it takes now. */
  answers: PackAction[];
  /** An unfinished operation holds a file or an episode of it: only a replace
   * of its other episodes can be answered. */
  busy: boolean;
  /** Queued to be sent again; its newest download is the one before. */
  queued: boolean;
  /** The newest download: sent back with every answer. */
  attempt_id: number;
  attempt_state: string;
  group_name: string | null;
  codec: string | null;
  received: number;
  promised: number;
  size: number;
  episodes: PackEpisode[];
  received_files: { name: string; size: number | null }[];
  manifest: { path: string; size: number }[];
  /** Every file a drop with the trash takes, of every download. */
  inbox: PackFile[];
  /** Files in the inbox that no answer trashes: shown as staying. */
  held: PackFile[];
  history: PackDownload[];
  hash: string;
  message: string;
  /** PikPak refused the newest send; who sends it again: the owner
   * (Download again) or the next refresh. */
  refused: 'owner' | 'auto' | null;
  next_check_at: string | null;
  can_recheck: boolean;
  excluded_at: string | null;
}

export interface LedgerOpSummary {
  op_id: number;
  purpose: OpPurpose;
  trigger: 'auto' | 'owner';
  state: OpState;
  attempt_id: number | null;
  shown_slot_version: number | null;
  error_code: string | null;
  error_detail: string | null;
  legacy_swap_id: number | null;
  created_at: string | null;
  finished_at: string | null;
}

/** The one write of a step's file that may still land. */
export interface OpenWrite {
  /** `hop`, `rename`, `move`, `trash`, `untrash`, or `*`: not known. */
  segment: string;
  /** The folder it goes to. */
  target: string | null;
  /** The folder the file read in when it was sent. */
  source: string | null;
}

/** What the stop of a waiting op recorded; `detail`s are only shown. */
export interface OpStop {
  /** The `seq` of the step it stopped in. */
  step: number | null;
  /** What the last read of that step's open write showed, when it found no
   * live file; the file's `seen` still says what it was before. */
  dead_read: Exclude<Seen, 'live'> | null;
  /** That step read its file where it puts it; only the record is missing. */
  read_in_place: boolean;
  /** Why no read could prove the stopped write even before the stop: it was
   * sent by an earlier build, or its proof was already lost. */
  unprovable: 'earlier_build' | 'proof_lost' | null;
}

export interface LedgerStep {
  seq: number;
  action: 'move' | 'rename' | 'trash' | 'untrash';
  state: StepState;
  required: boolean;
  detail: string | null;
  open_write: OpenWrite | null;
  /** The folder it takes the file from, when the op knows one. */
  from_parent_id: string | null;
  to_placement: Placement;
  compensates: number | null;
  file: LedgerFile;
}

export type OpAction = 'retry' | 'rollback' | 'discard';

export interface WaitingOp extends LedgerOpSummary {
  slots: number[];
  rolling_back: boolean;
  placed: boolean;
  in_recovery: number[];
  /** This op's own `ops/<op>/prepared/` and `recovery/` folders, once made. */
  prepared_folder_id: string | null;
  recovery_folder_id: string | null;
  steps: LedgerStep[];
  actions: OpAction[];
  stop: OpStop;
  /** The file a `name_taken` stop read under the name the op wanted. */
  name_taken?: string | null;
  /** A `relocate`: where the show moves from and to, and how far it got. */
  relocate?: RelocateProgress;
}

export type AttemptAction =
  'confirm_files' | 'recheck' | 'assign_episode' | 'abandon';

/** The files a download with no manifest offers to confirm, read twice the same. */
export interface AttemptCandidates {
  /** Sent back with the confirm: files that changed since are refused. */
  fingerprint: string;
  count: number;
  total_size: number;
  files: { path: string; size: number }[];
}

export interface WaitingAttempt {
  attempt_id: number;
  torrent_id: number | null;
  torrent_name: string;
  bangumi_id: number | null;
  state: string;
  /** The owner removed what it downloads; its files go to the trash. */
  unwanted: boolean;
  problem: string | null;
  message: string;
  /** PikPak calls the send a duplicate of a task the system cannot prove its own. */
  duplicate_unverified: boolean;
  missing: string[];
  foreign: string[];
  downloading: string[];
  lost: string[];
  confirmable: boolean;
  assigned_episode: string | null;
  /** Only while `confirm_files` is offered; null otherwise. */
  candidates: AttemptCandidates | null;
  next_check_at: string | null;
  created_at: string | null;
  files: LedgerFile[];
  actions: AttemptAction[];
  /** `unmatched_files` only: what the torrent's file list promises. */
  expected_files: { path: string; size: number; kind: string }[];
  /** `unmatched_files` only: what PikPak showed that no entry names. */
  seen_files: { path: string; size: number | null }[];
  /** `unmatched_files` only: no automatic check until the owner checks again. */
  checks_stopped: boolean;
}

export interface WaitingSubtitles {
  slot_id: number;
  episode_key: string | null;
  official_name: string | null;
  files: (LedgerFile & {
    /** Why it was not placed; null when the ledger's record does not say. */
    code: string | null;
    detail: string | null;
    blocked_by: SubtitleBlocker | null;
  })[];
  actions: 'retry_subtitles'[];
}

export interface LegacySwap {
  swap_id: number;
  slot_id: number;
  episode_key: string | null;
  official_name: string | null;
  from_member_id: number | null;
  to_member_id: number | null;
  trigger: SwapTrigger;
  step: SwapStep;
  error_code: string | null;
  error_detail: string | null;
  retired_file_id: string | null;
  retired_action: 'trash' | 'delete' | null;
  leftover: boolean;
  /** Why a failed swap no longer needs the owner (a later swap finished). */
  superseded_by?: string | null;
  created_at: string | null;
  finished_at: string | null;
  actions: ('probe' | 'restore' | 'dismiss')[];
}

export interface LedgerAttention {
  ledger_enabled: boolean;
  count: number;
  ops: WaitingOp[];
  attempts: WaitingAttempt[];
  subtitles: WaitingSubtitles[];
  legacy_swaps: LegacySwap[];
  /** Only the old episodes a new release waits for. */
  legacy_bindings: WaitingBinding[];
}

export interface WaitingBinding {
  slot_id: number;
  series_id: number;
  season: number;
  title: string;
  episode: LedgerEpisode;
}

export interface LegacyProbe {
  swap_id: number;
  safe: boolean;
  reason: string;
  retired_file_id: string | null;
  retired_seen: string | null;
  retired_parent_id: string | null;
  retired_name: string | null;
  season_folder_id: string | null;
  official_name: string | null;
  restore_name: string | null;
  holders: { file_id: string; name: string }[];
}

export interface LedgerDecision {
  status: boolean;
  action: string;
  result: LedgerResult;
  slot_id: number | null;
  member_id: number | null;
  op_id: number | null;
  op_state: OpState | null;
  code: string | null;
  detail: string;
  probe?: LegacyProbe;
  /** What the same request did next: a fill shelves the release's other cuts,
   * a pack's replace answers episode by episode. */
  followups?: LedgerDecision[];
  /** Of the files a pack's or a leftover's answer names: how many are in the
   * trash, */
  trashed?: number;
  /** how many are decided and still on their way there, */
  leaving?: number;
  /** how many PikPak did not trash, so their op waits under Needs you, */
  stopped?: number;
  /** and how many nothing takes away: they stay, or the owner has them. */
  not_trashed?: number;
  /** How many other files the pack's download folders hold: they stay. */
  uncounted?: number;
  /** How many of those folders were left alone whole: the owner's now, or
   * their task still writes. */
  folders_left?: number;
  /** The files a file deletion the owner gave up did not trash, once it
   * ended. */
  left?: LeftFile[];
}

export interface LeftFile {
  name: string;
  /** Null when no read shows it. */
  folder: string | null;
  /** Whether it was read there just now, or only last seen there. */
  read: boolean;
  /** PikPak may still put it in the trash: a request was not answered. */
  may_go: boolean;
}

export interface BatchItem {
  slot_id: number;
  member_id: number;
  action: LedgerAction;
  shown_slot_version: number;
  /** A fill's old version, as the page showed it. */
  shown_active_member_id?: number;
  /** A fill's audit of the Season folder, as the page showed it. */
  fingerprint?: string;
}

/** What waits under Needs you and the answers a batch sends for it. */
export type AnswerKind = 'op' | 'attempt' | 'subtitles';
export type AnswerAction = OpAction | 'recheck' | 'abandon' | 'retry_subtitles';

export interface AnswerItem {
  kind: AnswerKind;
  /** `op_id`, `attempt_id`, or the subtitles' `slot_id`. */
  id: number;
  action: AnswerAction;
}

export type PackAction = 'pack_drop' | 'pack_replace' | 'pack_redownload';

export interface PackPick {
  slot_id: number;
  member_id: number;
  shown_slot_version: number;
  bind?: { member_id: number; file_id: string; fingerprint: string };
}

/** One pack's answer, sent with `POST /ledger/answers` like the others. */
export interface PackAnswerItem {
  kind: 'pack';
  /** `torrent_id`. */
  id: number;
  action: PackAction;
  attempt_id: number;
  /** Each file the confirmation counted for the trash; null: keep them all. */
  files: string[] | null;
  episodes: PackPick[];
}

/** Leftovers of one download the owner puts in the trash. */
export interface LeftoverAnswerItem {
  kind: 'leftover';
  /** `attempt_id`. */
  id: number;
  action: 'trash';
  /** `file_id` of each. */
  files: string[];
}

export interface BatchReply {
  results: (LedgerDecision & { http_status: number })[];
  summary: Record<LedgerResult, number>;
}
