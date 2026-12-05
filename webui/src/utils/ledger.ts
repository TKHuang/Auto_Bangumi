import type {
  BatchItem,
  LedgerAction,
  LedgerEpisode,
  LedgerMember,
  LedgerResult,
  LedgerShow,
  LedgerStep,
  Placement,
  RejectedMember,
  WaitingOp,
} from '#/ledger';

export type MemberAction = Exclude<LedgerAction, 'keep'>;

export type BlockReason =
  | 'busy'
  | 'no_official'
  | 'legacy_official'
  | 'official_not_in_place'
  | 'no_file'
  | 'legacy_file';

export type OfficialNote =
  'none' | 'legacy' | 'old_swap' | 'not_in_place' | null;

/**
 * Why the current video of an idle episode cannot simply be swapped. The
 * API's `legacy_without_file_id` covers both a video from before the ledger
 * and one that is not under its official name now, so the two are told apart
 * by the file it sends.
 */
export function officialNote(
  episode: LedgerEpisode,
  oldSwapSlots: ReadonlySet<number> = new Set()
): OfficialNote {
  if (episode.busy) return null;
  if (oldSwapSlots.has(episode.slot_id)) return 'old_swap';
  if (!episode.active) return 'none';
  if (!episode.legacy_without_file_id) return null;
  const file = episode.active.file;
  return !file || file.account_key === 'legacy' ? 'legacy' : 'not_in_place';
}

export function blockReason(
  episode: LedgerEpisode,
  member: LedgerMember,
  action: MemberAction
): BlockReason | null {
  if (episode.busy) return 'busy';
  if (action === 'replace' || action === 'switch' || action === 'shelve') {
    const note = officialNote(episode);
    if (note === 'none') return 'no_official';
    if (note === 'legacy') return 'legacy_official';
    if (note === 'not_in_place') return 'official_not_in_place';
  }
  if (action !== 'take_back') {
    if (!member.file) return 'no_file';
    if (member.file.account_key === 'legacy') return 'legacy_file';
  }
  return null;
}

export type FillBlock =
  'busy' | 'other_video' | 'old_subtitle' | 'no_file' | 'legacy_file';

/**
 * Whether a waiting release may be put under the official name instead of an
 * old version that has no file ID: the last look at the Season folder found
 * no video under the official name. The server reads the folder again.
 */
export function fillOffered(episode: LedgerEpisode): boolean {
  const binding = episode.legacy_binding;
  return binding?.kind === 'no_file_id' && binding.audit?.reason === 'no_file';
}

/**
 * The subtitles of the official name the last look found in the Season
 * folder. A player would show them with the new video though they belong to
 * another version, so they block a fill; the system never moves them.
 */
export function fillSubtitles(episode: LedgerEpisode): string[] {
  return (episode.legacy_binding?.audit?.related ?? [])
    .filter((file) => file.why === 'subtitle')
    .map((file) => file.name);
}

/** Why this release cannot fill the official place now; null when it can. */
export function fillBlock(
  episode: LedgerEpisode,
  member: LedgerMember
): FillBlock | null {
  if (episode.busy) return 'busy';
  const related = episode.legacy_binding?.audit?.related ?? [];
  if (related.some((file) => file.why === 'other_name')) return 'other_video';
  if (fillSubtitles(episode).length > 0) return 'old_subtitle';
  if (!member.file) return 'no_file';
  if (member.file.account_key === 'legacy') return 'legacy_file';
  return null;
}

/**
 * What the owner picked for one episode, and the version they saw. `keepOver`
 * names the waiting releases the page showed when they chose to keep the
 * current video: only those are set aside; one that arrives later stays new.
 */
export interface EpisodePick {
  shown: number;
  keep: boolean;
  keepOver: number[];
  members: Record<number, MemberAction>;
}

export type Selection = Record<number, EpisodePick>;

/** An action that puts another video under the official name. */
function takesOfficial(action: MemberAction) {
  return action === 'replace' || action === 'switch';
}

function tidy(selection: Selection, slotId: number, pick: EpisodePick) {
  const next = { ...selection };
  if (!pick.keep && Object.keys(pick.members).length === 0) delete next[slotId];
  else next[slotId] = pick;
  return next;
}

function pickOf(selection: Selection, episode: LedgerEpisode): EpisodePick {
  const pick = selection[episode.slot_id];
  return pick
    ? { ...pick, keepOver: [...pick.keepOver], members: { ...pick.members } }
    : { shown: episode.slot_version, keep: false, keepOver: [], members: {} };
}

/**
 * Pick `action` for a version, or unpick it. An episode takes one new
 * official video at most, and none when the owner keeps the current one.
 */
export function toggleMember(
  selection: Selection,
  episode: LedgerEpisode,
  memberId: number,
  action: MemberAction
): Selection {
  const pick = pickOf(selection, episode);
  if (pick.members[memberId] === action) {
    delete pick.members[memberId];
  } else {
    if (takesOfficial(action)) {
      pick.keep = false;
      pick.keepOver = [];
      for (const [id, other] of Object.entries(pick.members)) {
        if (takesOfficial(other)) delete pick.members[Number(id)];
      }
    }
    pick.members[memberId] = action;
  }
  return tidy(selection, episode.slot_id, pick);
}

export function toggleKeep(
  selection: Selection,
  episode: LedgerEpisode
): Selection {
  const pick = pickOf(selection, episode);
  pick.keep = !pick.keep;
  pick.keepOver = pick.keep ? episode.awaiting.map((m) => m.member_id) : [];
  if (pick.keep) {
    for (const [id, action] of Object.entries(pick.members)) {
      if (takesOfficial(action)) delete pick.members[Number(id)];
    }
  }
  return tidy(selection, episode.slot_id, pick);
}

/** The waiting releases a keep pick sets aside: those it saw and nothing else picked. */
export function keptOver(
  episode: LedgerEpisode,
  pick: EpisodePick
): LedgerMember[] {
  if (!pick.keep) return [];
  return episode.awaiting.filter(
    (m) => pick.keepOver.includes(m.member_id) && !(m.member_id in pick.members)
  );
}

type Bucket = 'awaiting' | 'set_aside' | 'shelf' | 'rejected';

export function bucketOf(
  episode: LedgerEpisode,
  memberId: number
): Bucket | null {
  for (const bucket of [
    'awaiting',
    'set_aside',
    'shelf',
    'rejected',
  ] as const) {
    if (episode[bucket].some((m) => m.member_id === memberId)) return bucket;
  }
  return null;
}

const BUCKET_OF: Record<MemberAction, readonly Bucket[]> = {
  replace: ['awaiting', 'set_aside'],
  shelve: ['awaiting', 'set_aside'],
  switch: ['shelf'],
  reject: ['awaiting', 'set_aside', 'shelf'],
  take_back: ['rejected'],
};

function stillOffered(episode: LedgerEpisode, pick: EpisodePick) {
  if (episode.slot_version !== pick.shown) return false;
  if (pick.keep) {
    const waiting = new Set(episode.awaiting.map((m) => m.member_id));
    if (episode.busy || !pick.keepOver.every((id) => waiting.has(id))) {
      return false;
    }
  }
  return Object.entries(pick.members).every(([id, action]) => {
    const memberId = Number(id);
    const bucket = bucketOf(episode, memberId);
    if (!bucket || !BUCKET_OF[action].includes(bucket)) return false;
    const member = episode[bucket].find((m) => m.member_id === memberId)!;
    if (action === 'take_back' && !(member as RejectedMember).can_take_back) {
      return false;
    }
    return blockReason(episode, member, action) === null;
  });
}

/**
 * Drop the picks of episodes that changed since the owner picked them, so a
 * choice is never sent for versions they did not see.
 */
export function pruneSelection(
  selection: Selection,
  episodes: ReadonlyMap<number, LedgerEpisode>
): { selection: Selection; dropped: number } {
  const next: Selection = {};
  let dropped = 0;
  for (const [id, pick] of Object.entries(selection)) {
    const episode = episodes.get(Number(id));
    if (episode && stillOffered(episode, pick)) next[Number(id)] = pick;
    else dropped += 1;
  }
  return { selection: next, dropped };
}

export interface EpisodeEntry {
  show: LedgerShow;
  episode: LedgerEpisode;
}

export function indexEpisodes(shows: readonly LedgerShow[]) {
  const entries = new Map<number, EpisodeEntry>();
  for (const show of shows) {
    for (const episode of show.episodes) {
      entries.set(episode.slot_id, { show, episode });
    }
  }
  return entries;
}

export interface ChoiceLine {
  key: string;
  item: BatchItem;
  title: string;
  episode: string;
  /** The video that is official now, as the page showed it. */
  current: string | null;
  /** The version the choice is about (for a keep, the one set aside). */
  target: string | null;
  group: string | null;
  fromShelf: boolean;
}

export function memberFileName(member: LedgerMember | null): string | null {
  if (!member) return null;
  return member.file?.name || member.torrent_name || null;
}

/** Every pick as the line the owner confirms and the item that is sent. */
export function choiceLines(
  selection: Selection,
  entries: ReadonlyMap<number, EpisodeEntry>
): ChoiceLine[] {
  const lines: ChoiceLine[] = [];
  for (const [id, pick] of Object.entries(selection)) {
    const entry = entries.get(Number(id));
    if (!entry) continue;
    const { show, episode } = entry;
    const line = (member: LedgerMember, action: LedgerAction): ChoiceLine => ({
      key: `${episode.slot_id}:${action === 'keep' ? 'keep:' : ''}${member.member_id}`,
      item: {
        slot_id: episode.slot_id,
        member_id: member.member_id,
        action,
        shown_slot_version: pick.shown,
      },
      title: show.title,
      episode: episode.label,
      current: memberFileName(episode.active),
      target: memberFileName(member),
      group: member.group_name,
      fromShelf: bucketOf(episode, member.member_id) === 'shelf',
    });
    for (const member of keptOver(episode, pick)) {
      lines.push(line(member, 'keep'));
    }
    for (const [memberId, action] of Object.entries(pick.members)) {
      const bucket = bucketOf(episode, Number(memberId));
      if (!bucket) continue;
      const member = episode[bucket].find(
        (m) => m.member_id === Number(memberId)
      )!;
      lines.push(line(member, action));
    }
  }
  return lines;
}

export type ResultTone = 'ok' | 'info' | 'pending' | 'warn' | 'error';

/** A 202 is accepted, not finished; a rolled back swap changed nothing. */
export function resultTone(result: LedgerResult): ResultTone {
  switch (result) {
    case 'done':
      return 'ok';
    case 'kept':
      return 'info';
    case 'waiting':
      return 'pending';
    case 'needs_owner':
    case 'rolled_back':
      return 'warn';
    case 'conflict':
    case 'refused':
      return 'error';
    default: {
      const _exhaustive: never = result;
      return _exhaustive;
    }
  }
}

export interface OpenWrite {
  segment: string;
  target: string | null;
  source: string | null;
}

/** The write of a `sent` step that may still land, from its stored detail. */
export function openWrite(detail: string | null): OpenWrite | null {
  const found = /open=\??([^\s;()@]*)(?:@([^\s;()]*))?/.exec(detail ?? '');
  if (!found || !found[1] || found[1] === 'none') return null;
  const [segment, target] = found[1].split(':');
  return { segment, target: target || null, source: found[2] || null };
}

export type Observed =
  | { where: 'trash' | 'gone' | 'unreadable' | 'elsewhere' }
  | {
      where: 'source' | 'target' | 'season' | 'recorded';
      placement: Placement;
    }
  | { where: 'op_folder'; placement: 'prepared' | 'recovery' };

/** Which of the op's own folders, if any, has this ID. */
function opFolderOf(
  op: WaitingOp,
  folderId: string
): 'prepared' | 'recovery' | null {
  if (op.prepared_folder_id === folderId) return 'prepared';
  if (op.recovery_folder_id === folderId) return 'recovery';
  return null;
}

/**
 * A stopped write's last read that found no live file. The API leaves the
 * file's `seen` as it was before such a read (a restore's file still says
 * `live` while it reads trashed); only the op's `error_detail` has it.
 */
function lastDeadRead(op: WaitingOp, fileRef: number): Observed | null {
  const found =
    /^step (\d+):[\s\S]*it reads (trashed|not_visible|confirmed_gone)\b/.exec(
      op.error_detail ?? ''
    );
  if (!found) return null;
  const step = op.steps.find((s) => s.seq === Number(found[1]));
  if (step?.file.file_ref !== fileRef) return null;
  if (found[2] === 'trashed') return { where: 'trash' };
  return { where: found[2] === 'not_visible' ? 'unreadable' : 'gone' };
}

/**
 * Where the ledger's last read found a file of a stopped op, as far as the
 * answer tells: the trash, the folder its open write goes to, the folder it
 * was sent from, the folder the season's official videos sit in, one of the
 * op's own `prepared/` or `recovery/` folders, or, for a file with no step in
 * flight or failed, the place the ledger verified.
 */
export function observedPlace(
  op: WaitingOp,
  step: LedgerStep,
  seasonFolders: ReadonlySet<string> = new Set()
): Observed {
  const file = step.file;
  const dead = lastDeadRead(op, file.file_ref);
  if (dead) return dead;
  if (file.seen === 'trashed') return { where: 'trash' };
  if (file.seen === 'confirmed_gone') return { where: 'gone' };
  if (file.seen === 'not_visible' || !file.seen_parent_id) {
    return { where: 'unreadable' };
  }
  const sent = op.steps.find(
    (s) => s.state === 'sent' && s.file.file_ref === file.file_ref
  );
  const write = sent ? openWrite(sent.detail) : null;
  if (sent && write) {
    if (write.target === file.seen_parent_id) {
      if (write.segment === 'hop') {
        return { where: 'target', placement: 'prepared' };
      }
      if (write.segment === 'move') {
        return { where: 'target', placement: sent.to_placement };
      }
    }
    if (write.source === file.seen_parent_id) {
      return { where: 'source', placement: file.placement };
    }
  }
  if (seasonFolders.has(file.seen_parent_id)) {
    return { where: 'season', placement: 'official' };
  }
  const unsettled = op.steps.some(
    (s) =>
      s.file.file_ref === file.file_ref &&
      (s.state === 'sent' || s.state === 'failed')
  );
  const folder = opFolderOf(op, file.seen_parent_id);
  if (folder && (unsettled || folder !== file.placement)) {
    return { where: 'op_folder', placement: folder };
  }
  if (!unsettled && file.placement !== 'gone') {
    return { where: 'recorded', placement: file.placement };
  }
  return { where: 'elsewhere' };
}

/** The folders a season's other official videos were last read in. */
export function seasonFoldersOf(show: LedgerShow | undefined): Set<string> {
  const folders = new Set<string>();
  for (const episode of show?.episodes ?? []) {
    const file = episode.active?.file;
    if (!episode.busy && file?.placement === 'official') {
      if (file.seen_parent_id) folders.add(file.seen_parent_id);
    }
  }
  return folders;
}

export type Playable =
  | 'new_verified'
  | 'old_in_place'
  | 'old_restored'
  | 'old_unconfirmed'
  | 'new_unconfirmed'
  | 'vacant'
  | 'restore_unconfirmed'
  | 'not_placed'
  | 'unaffected'
  | 'unknown';

/**
 * What the ledger can say about a playable official video while an op is
 * unfinished. It is the ledger's record, not a live listing: whether the op
 * finished is a separate question.
 */
export function playableState(op: WaitingOp): Playable {
  if (op.kind === 'reject') return 'unaffected';
  if (op.kind === 'purge') return 'unknown';
  const videos = op.steps.filter((s) => s.file.kind === 'video');
  if (op.kind === 'restore') {
    const restore = videos.find((s) => s.compensates === null);
    if (restore?.state === 'verified') return 'new_verified';
    return restore?.state === 'sent' ? 'restore_unconfirmed' : 'vacant';
  }
  const back = videos.find(
    (s) => s.compensates !== null && s.to_placement === 'official'
  );
  if (back) {
    if (back.state === 'verified') return 'old_restored';
    return back.state === 'sent' ? 'old_unconfirmed' : 'vacant';
  }
  if (op.placed) return 'new_verified';
  const forward = videos.filter((s) => s.compensates === null);
  const retire = forward.find((s) => s.to_placement === 'recovery');
  const place = forward.find((s) => s.to_placement === 'official');
  if (!retire) {
    if (op.kind !== 'place') return 'unknown';
    if (place?.state === 'verified') return 'new_verified';
    return place?.state === 'sent' ? 'new_unconfirmed' : 'not_placed';
  }
  if (retire.state === 'sent') return 'old_unconfirmed';
  if (retire.state !== 'verified') return 'old_in_place';
  if (place?.state === 'sent') return 'new_unconfirmed';
  return place?.state === 'verified' ? 'new_verified' : 'vacant';
}

/** A write PikPak may still run: only a read is safe. */
export function isUnconfirmed(op: { error_code: string | null }) {
  return op.error_code === 'write_unconfirmed';
}

/** `rollback` and `restore` are one action: the old video back from recovery. */
export function canPutBack(op: WaitingOp) {
  return (
    !isUnconfirmed(op) &&
    (op.actions.includes('rollback') || op.actions.includes('restore'))
  );
}

export const KNOWN_CODES: ReadonlySet<string> = new Set([
  'already_official',
  'already_placed',
  'already_rolling_back',
  'awaiting_decision',
  'cannot_abandon',
  'cannot_reject_official',
  'cannot_roll_back',
  'cannot_take_back',
  'changed',
  'drive_error',
  'episode_gone',
  'episode_has_another_version',
  'extension_unknown',
  'file_lost',
  'fill_scope_missing',
  'fill_season_changed',
  'inbox_path_invalid',
  'invalid_episode',
  'ledger_disabled',
  'ledger_disagrees',
  'ledger_refused',
  'left_confirmed_season',
  'left_library',
  'legacy_unconfirmed',
  'legacy_without_file_id',
  'listing_changed',
  'listing_incomplete',
  'moved_elsewhere',
  'name_taken',
  'no_official_video',
  'no_versions_folder',
  'not_a_video',
  'not_ambiguous',
  'not_awaiting',
  'not_confirmable',
  'not_found',
  'not_in_inbox',
  'not_on_the_shelf',
  'not_rejectable',
  'not_rejected',
  'not_rolled_back',
  'nothing_to_check',
  'nothing_to_dismiss',
  'nothing_to_restore',
  'nothing_to_retry',
  'official_file_unknown',
  'official_name_taken',
  'old_subtitle_present',
  'op_in_flight',
  'op_not_found',
  'op_not_waiting',
  'replaced_version_gone',
  'retired_file_already_back',
  'retired_file_gone',
  'retired_file_in_trash',
  'retired_file_live_elsewhere',
  'retired_file_not_visible',
  'retired_file_parent_unknown',
  'retired_file_trashed_elsewhere',
  'season_folder_not_listed_in_full',
  'season_folder_not_visible',
  'season_folder_outside_library',
  'season_folder_unknown',
  'season_folders_disagree',
  'season_unreadable',
  'subtitle_failed',
  'superseded',
  'unsupported_action',
  'version_conflict',
  'video_of_another_episode',
  'waiting_for_files',
  'write_in_flight',
  'write_refused',
  'write_unconfirmed',
]);

/** Why a look at, or a confirm of, a video from before the ledger stopped. */
export const LEGACY_CODES: ReadonlySet<string> = new Set([
  'account_changed',
  'changed',
  'episode_has_another_official',
  'file_already_bound',
  'file_changed',
  'file_not_visible',
  'listing_changed',
  'listing_incomplete',
  'not_audited',
  'not_bindable',
  'not_legacy',
  'official_name_taken',
  'op_in_flight',
  'read_failed',
  'season_folder_moved',
  'season_folder_not_visible',
  'version_conflict',
]);

/** Why filling an empty official place with a new release stopped before any file moved. */
export const FILL_CODES: ReadonlySet<string> = new Set([
  'account_changed',
  'changed',
  'listing_changed',
  'listing_incomplete',
  'not_audited',
  'not_awaiting',
  'not_fillable',
  'not_in_inbox',
  'not_legacy',
  'official_name_taken',
  'old_subtitle_present',
  'old_swap_unfinished',
  'op_in_flight',
  'other_video_of_episode',
  'read_failed',
  'season_folder_missing',
  'season_folder_moved',
  'season_folder_not_visible',
  'season_folder_outside_library',
  'season_folder_unknown',
  'season_folders_disagree',
  'version_conflict',
]);

export const KNOWN_PROBLEMS: ReadonlySet<string> = new Set([
  'ambiguous_episode',
  'incomplete_listing',
  'manifest_missing',
  'no_extension',
  'no_files',
  'no_media',
  'task_error',
  'unmatched_files',
  'waiting_listing',
]);
