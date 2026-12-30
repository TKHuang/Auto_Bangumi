import type {
  AnswerAction,
  LedgerDecision,
  AnswerItem,
  AnswerKind,
  BatchItem,
  LedgerAttention,
  LedgerAction,
  LedgerEpisode,
  LedgerMember,
  LedgerPack,
  LedgerResult,
  OpPurpose,
  PackAnswerItem,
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
  | 'has_official'
  | 'legacy_official'
  | 'official_not_in_place'
  | 'not_fillable'
  | 'other_video'
  | 'old_subtitle'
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
  if (action === 'fill') {
    if (!fillOffered(episode)) return 'not_fillable';
    return fillBlock(episode, member);
  }
  if (action === 'place' && episode.active) return 'has_official';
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
  return (
    action === 'replace' ||
    action === 'switch' ||
    action === 'fill' ||
    action === 'place'
  );
}

/**
 * The pick that puts a waiting release under the official name, by what the
 * episode holds now: `replace` an official video, `fill` the empty place of
 * an old version with no file, `place` an episode with no official video.
 */
export function useAction(
  episode: LedgerEpisode
): 'replace' | 'fill' | 'place' {
  if (fillOffered(episode)) return 'fill';
  return episode.active ? 'replace' : 'place';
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
  fill: ['awaiting', 'set_aside'],
  place: ['awaiting', 'set_aside'],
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

interface LineText {
  key: string;
  title: string;
  episode: string;
  /** The episode's official name, for a pick that puts a video there. */
  official: string | null;
  /** The video that is official now, as the page showed it. */
  current: string | null;
  /** The version the choice is about (for a keep, the one set aside). */
  target: string | null;
  group: string | null;
  fromShelf: boolean;
}

/** A pick on an episode, sent with `POST /ledger/decisions`. */
export interface ChoiceLine extends LineText {
  kind: 'decision';
  item: BatchItem;
}

/** An answer to what waits under Needs you, sent with `POST /ledger/answers`. */
export interface AnswerLine extends LineText {
  kind: 'answer';
  item: AnswerItem;
  /** What an answered op was opened for; null for any other item. */
  purpose: OpPurpose | null;
  /** Gives up a download the owner removed already: its files go too. */
  unwanted: boolean;
}

/**
 * Which words name a pick: its action, but an answer to a stopped op also
 * says what that op was for (moving a season back is no old video put back).
 */
export function wordsKey(line: BatchLine): string {
  const { action } = line.item;
  const purpose = line.kind === 'answer' ? line.purpose : null;
  if (action === 'rollback' && purpose === 'relocate') {
    return 'rollback_relocate';
  }
  if (
    action === 'discard' &&
    (purpose === 'take_back' ||
      purpose === 'legacy_restore' ||
      purpose === 'purge' ||
      purpose === 'reject')
  ) {
    return `discard_${purpose}`;
  }
  return action;
}

/** A pick on a pack, sent with `POST /ledger/answers`; one per pack. */
export interface PackLine extends LineText {
  kind: 'pack';
  item: PackAnswerItem;
  /** The pack as the page showed it, for the confirm and the result. */
  pack: LedgerPack;
}

/** Every line the one batch bar confirms and sends, whichever tab it is on. */
export type BatchLine = ChoiceLine | AnswerLine | PackLine;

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
    const binding = episode.legacy_binding;
    const line = (member: LedgerMember, action: LedgerAction): ChoiceLine => ({
      kind: 'decision',
      key: `${episode.slot_id}:${action === 'keep' ? 'keep:' : ''}${member.member_id}`,
      item: {
        slot_id: episode.slot_id,
        member_id: member.member_id,
        action,
        shown_slot_version: pick.shown,
        ...(action === 'fill' && binding?.audit
          ? {
              shown_active_member_id: binding.member_id,
              fingerprint: binding.audit.fingerprint,
            }
          : {}),
      },
      title: show.title,
      episode: episode.label,
      official: episode.official_name,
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

/** One answer picked for an item under Needs you. */
export type Answers = Record<string, AnswerItem>;

export function answerKey(kind: AnswerKind, id: number) {
  return `${kind}:${id}`;
}

/** Pick `action` for an item under Needs you, or unpick it. One per item. */
export function toggleAnswer(
  answers: Answers,
  kind: AnswerKind,
  id: number,
  action: AnswerAction
): Answers {
  const key = answerKey(kind, id);
  const next = { ...answers };
  if (next[key]?.action === action) delete next[key];
  else next[key] = { kind, id, action };
  return next;
}

/** The answers an item under Needs you offers now; none once it left the list. */
export function offeredAnswers(
  attention: LedgerAttention | null,
  kind: AnswerKind,
  id: number
): readonly AnswerAction[] {
  if (!attention) return [];
  if (kind === 'op') {
    const op = attention.ops.find((o) => o.op_id === id);
    if (!op) return [];
    return isUnconfirmed(op)
      ? op.actions.filter(
          (a) => a === 'retry' || (a === 'discard' && canGiveUp(op))
        )
      : op.actions;
  }
  if (kind === 'attempt') {
    const attempt = attention.attempts.find((a) => a.attempt_id === id);
    return (attempt?.actions ?? []).filter(
      (a): a is 'recheck' | 'abandon' => a === 'recheck' || a === 'abandon'
    );
  }
  const subtitles = attention.subtitles.find((s) => s.slot_id === id);
  return subtitles?.actions ?? [];
}

/** Drop the answers to items that left Needs you or no longer offer them. */
export function pruneAnswers(
  answers: Answers,
  attention: LedgerAttention | null
): { answers: Answers; dropped: number } {
  const next: Answers = {};
  let dropped = 0;
  for (const [key, item] of Object.entries(answers)) {
    if (offeredAnswers(attention, item.kind, item.id).includes(item.action)) {
      next[key] = item;
    } else {
      dropped += 1;
    }
  }
  return { answers: next, dropped };
}

/** Every answer picked under Needs you as the line the owner confirms. */
export function answerLines(
  answers: Answers,
  attention: LedgerAttention | null,
  entries: ReadonlyMap<number, EpisodeEntry>
): AnswerLine[] {
  return Object.entries(answers).map(([key, item]) => {
    const named = (slotId: number | undefined) => {
      const entry = slotId === undefined ? undefined : entries.get(slotId);
      return entry
        ? { title: entry.show.title, episode: entry.episode.label }
        : null;
    };
    let title = `#${item.id}`;
    let episode = '';
    let target: string | null = null;
    let purpose: OpPurpose | null = null;
    let unwanted = false;
    if (item.kind === 'op') {
      const op = attention?.ops.find((o) => o.op_id === item.id);
      purpose = op?.purpose ?? null;
      const file =
        op?.steps.find((s) => s.file.kind === 'video')?.file ??
        op?.steps[0]?.file;
      target = file?.source_rel_path?.split('/').pop() || file?.name || null;
      const where = named(op?.slots[0]);
      title = where?.title ?? target ?? title;
      episode = where?.episode ?? '';
    } else if (item.kind === 'attempt') {
      const attempt = attention?.attempts.find((a) => a.attempt_id === item.id);
      title = attempt?.torrent_name || title;
      target = attempt?.torrent_name ?? null;
      unwanted = item.action === 'abandon' && !!attempt?.unwanted;
    } else {
      const where = named(item.id);
      const subtitles = attention?.subtitles.find((s) => s.slot_id === item.id);
      title = where?.title ?? subtitles?.official_name ?? title;
      episode = where?.episode ?? subtitles?.episode_key ?? '';
      target = subtitles?.files.map((f) => f.name).join(', ') ?? null;
    }
    return {
      kind: 'answer' as const,
      key: `answer:${key}`,
      item,
      purpose,
      title,
      episode,
      official: null,
      current: null,
      target,
      group: null,
      fromShelf: false,
      unwanted,
    };
  });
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

/** An op that stopped because the database did not keep one of its writes. */
export function isWriteLost(op: { error_code: string | null }) {
  return op.error_code === 'ledger_write_lost';
}

/**
 * The step such an op stopped in after it read the file where the step puts
 * it: the file is in place, only the record of it is missing. None when the
 * lost write came with no read (the op's end, or a move never sent).
 */
export function unrecordedStep(op: WaitingOp): LedgerStep | null {
  if (!op.stop.read_in_place) return null;
  return op.steps.find((s) => s.seq === op.stop.step) ?? null;
}

/**
 * Whether such an op stopped with a step of the file sent and no read of the
 * file in place: the step may have moved it on its way (through `prepared/`)
 * since the last sighting the answer carries, so that place proves nothing.
 */
export function isUnlocated(op: WaitingOp, fileRef: number): boolean {
  return (
    isWriteLost(op) &&
    unrecordedStep(op)?.file.file_ref !== fileRef &&
    op.steps.some((s) => s.state === 'sent' && s.file.file_ref === fileRef)
  );
}

/**
 * Whether such an op has every step verified and lacks only its closing
 * record: a retry then writes that record and reads no file.
 */
export function onlyEndMissing(op: WaitingOp): boolean {
  return (
    isWriteLost(op) &&
    op.steps
      .filter((s) => (s.compensates !== null) === op.rolling_back)
      .every(
        (s) =>
          s.state === 'verified' ||
          s.state === 'skipped' ||
          (s.state === 'failed' && !s.required)
      )
  );
}

export type Observed =
  | { where: 'trash' | 'gone' | 'unreadable' | 'elsewhere' | 'unlocated' }
  | {
      where: 'source' | 'target' | 'season' | 'recorded' | 'arrived';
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
 * `live` while it reads trashed); only the op's `stop` has it.
 */
function lastDeadRead(op: WaitingOp, fileRef: number): Observed | null {
  const read = op.stop.dead_read;
  if (!read) return null;
  const step = op.steps.find((s) => s.seq === op.stop.step);
  if (step?.file.file_ref !== fileRef) return null;
  if (read === 'trashed') return { where: 'trash' };
  return { where: read === 'not_visible' ? 'unreadable' : 'gone' };
}

/**
 * Where the ledger's last read found a file of a stopped op, as far as the
 * answer tells: the trash, the folder its open write goes to, the folder it
 * was sent from, the folder the season's official videos sit in, one of the
 * op's own `prepared/` or `recovery/` folders, or, for a file with no step in
 * flight or failed, the place the ledger verified. A file `isUnlocated` has
 * none.
 */
export function observedPlace(
  op: WaitingOp,
  step: LedgerStep,
  seasonFolders: ReadonlySet<string> = new Set()
): Observed {
  const file = step.file;
  const arrived = unrecordedStep(op);
  if (arrived?.file.file_ref === file.file_ref) {
    return { where: 'arrived', placement: arrived.to_placement };
  }
  if (isUnlocated(op, file.file_ref)) return { where: 'unlocated' };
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
  const write = sent?.open_write;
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
  if (step.from_parent_id === file.seen_parent_id) {
    return { where: 'source', placement: file.placement };
  }
  return { where: 'elsewhere' };
}

/** The step a file of an op is on: in flight, else the first not done. */
export function currentStep(steps: LedgerStep[]): LedgerStep {
  return (
    steps.find((s) => s.state === 'sent') ??
    steps.find((s) => s.state === 'failed') ??
    steps.find((s) => s.state === 'pending') ??
    steps.at(-1)!
  );
}

/**
 * Whether the old video is in the holding folder: the ledger has it there
 * (`in_recovery`) and the last read did not find it anywhere else.
 */
export function oldIsHeld(
  op: WaitingOp,
  seasonFolders: ReadonlySet<string> = new Set()
): boolean {
  return op.in_recovery.some((ref) => {
    const steps = op.steps.filter((s) => s.file.file_ref === ref);
    if (steps.length === 0) return false;
    const seen = observedPlace(op, currentStep(steps), seasonFolders);
    return 'placement' in seen && seen.placement === 'recovery';
  });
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
  | 'unrecorded'
  | 'old_in_place'
  | 'old_restored'
  | 'old_unconfirmed'
  | 'new_unconfirmed'
  | 'vacant'
  | 'restore_unconfirmed'
  | 'not_placed'
  | 'unaffected'
  | 'relocating'
  | 'unlocated'
  | 'unknown';

/**
 * What the ledger can say about a playable official video while an op is
 * unfinished. It is the ledger's record, not a live listing: whether the op
 * finished is a separate question. With a video `isUnlocated`, only a state
 * that rests on another video, or on a move not sent yet, still holds.
 */
export function playableState(op: WaitingOp): Playable {
  const state = recordedPlayable(op);
  const unlocated = op.steps.filter(
    (s) => s.file.kind === 'video' && isUnlocated(op, s.file.file_ref)
  );
  if (unlocated.length === 0) return state;
  switch (state) {
    case 'new_verified':
      return unlocated.some((s) => s.to_placement === 'official')
        ? 'unlocated'
        : state;
    case 'old_unconfirmed':
    case 'new_unconfirmed':
    case 'restore_unconfirmed':
    case 'vacant':
      return 'unlocated';
    default:
      return state;
  }
}

function recordedPlayable(op: WaitingOp): Playable {
  if (op.purpose === 'reject' || op.purpose === 'take_back') {
    return 'unaffected';
  }
  if (op.purpose === 'relocate') return 'relocating';
  if (op.purpose === 'purge') return 'unknown';
  const arrived = unrecordedStep(op);
  const videos = op.steps
    .filter((s) => s.file.kind === 'video')
    .map((s) =>
      s.seq === arrived?.seq ? { ...s, state: 'verified' as const } : s
    );
  if (arrived?.file.kind === 'video' && arrived.to_placement === 'official') {
    return 'unrecorded';
  }
  if (op.purpose === 'legacy_restore') {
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
    if (op.purpose !== 'place') return 'unknown';
    if (place?.state === 'verified') return 'new_verified';
    return place?.state === 'sent' ? 'new_unconfirmed' : 'not_placed';
  }
  if (retire.state === 'sent') return 'old_unconfirmed';
  if (retire.state !== 'verified') return 'old_in_place';
  if (place?.state === 'sent') return 'new_unconfirmed';
  return place?.state === 'verified' ? 'new_verified' : 'vacant';
}

/**
 * Where the release of a stopped take-back was last read: all of its videos
 * (all of its files when it has none) still in the trash, all back in the
 * inbox, or neither for sure.
 */
export function takeBackPlace(op: WaitingOp): 'trash' | 'inbox' | 'unsure' {
  const videos = op.steps.filter((s) => s.file.kind === 'video');
  const places = (videos.length > 0 ? videos : op.steps).map((step) => {
    const seen = observedPlace(op, step);
    if (seen.where === 'trash') return 'trash';
    return 'placement' in seen && seen.placement === 'inbox'
      ? 'inbox'
      : 'unsure';
  });
  const [first = 'unsure'] = places;
  return places.every((place) => place === first) ? first : 'unsure';
}

/** A write PikPak may still run: only a read is safe. */
export function isUnconfirmed(op: { error_code: string | null }) {
  return op.error_code === 'write_unconfirmed';
}

/** An op that only puts files in the trash: a card's, or a rejected version's. */
export function isDeletion(op: WaitingOp) {
  return op.purpose === 'purge' || op.purpose === 'reject';
}

/**
 * Whether a stopped op can be given up now. A file deletion can even while a
 * request may still run: it asks for each file once and moves none again.
 */
export function canGiveUp(op: WaitingOp) {
  return (
    op.actions.includes('discard') && (!isUnconfirmed(op) || isDeletion(op))
  );
}

export function canPutBack(op: WaitingOp) {
  return !isUnconfirmed(op) && op.actions.includes('rollback');
}

export const KNOWN_CODES: ReadonlySet<string> = new Set([
  'already_official',
  'already_placed',
  'already_rolling_back',
  'awaiting_decision',
  'cannot_abandon',
  'cannot_discard',
  'cannot_reject_official',
  'cannot_roll_back',
  'cannot_take_back',
  'changed',
  'destination_moved',
  'download_folder_cleaned',
  'download_folder_gone',
  'drive_error',
  'episode_gone',
  'episode_has_official',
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
  'ledger_write_lost',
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
  'still_downloading',
  'subtitle_failed',
  'superseded',
  'task_unlisted',
  'torrent_gone',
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
  'task_gone',
  'unmatched_files',
  'waiting_listing',
]);

/**
 * How many files each thing happened to, in the order the owner needs them.
 * An answer may say several at once; its code names only the first.
 */
const TRASH_FACTS = [
  'stopped',
  'not_trashed',
  'uncounted',
  'folders_left',
  'trashed',
  'leaving',
] as const;

/** The codes that only name one of the facts. */
export const FACT_CODES: Readonly<Record<string, true>> = {
  trash_stopped: true,
  not_trashed: true,
  files_left: true,
};

/** What stops the trash of an inbox leftover, in words of its own. */
const LEFTOVER_CODES: Readonly<Record<string, true>> = {
  changed: true,
  file_unlisted: true,
  folder_untouchable: true,
  not_found: true,
  not_ours: true,
  op_in_flight: true,
  task_unlisted: true,
};

type Translate = (key: string, values?: Record<string, unknown>) => string;

/** Why a step or an op stopped, in plain words. */
export function codeText(t: Translate, code: string) {
  return KNOWN_CODES.has(code)
    ? t(`ledger.code.${code}`)
    : t('ledger.code.unknown', { code });
}

function problemText(t: Translate, code: string) {
  return KNOWN_PROBLEMS.has(code)
    ? t(`ledger.problem.${code}`)
    : t('ledger.problem.unknown', { code: code || '—' });
}

/** Every fact an answer that trashes files counts, one sentence each. */
export function trashFacts(reply: LedgerDecision, t: Translate): string[] {
  return TRASH_FACTS.filter((fact) => reply[fact]).map((fact) =>
    t(`ledger.trash.${fact}`, { n: reply[fact] })
  );
}

/**
 * What an answer did to the files it put in the trash: chosen inbox leftovers,
 * or what a download the owner removed already had brought.
 */
function explainTrash(reply: LedgerDecision, t: Translate): string {
  const code = reply.code ?? '';
  const why = LEFTOVER_CODES[code]
    ? [t(`ledger.leftover.code.${code}`)]
    : code && !FACT_CODES[code]
      ? [codeText(t, code)]
      : [];
  return (
    [...why, ...trashFacts(reply, t)].join(' ') ||
    t('ledger.leftover.done.left')
  );
}

/** The files a given-up deletion left to the owner, each with its place. */
export function leftLines(reply: LedgerDecision, t: Translate): string[] {
  return (reply.left ?? []).map((file) => {
    const place = !file.folder ? 'nowhere' : file.read ? 'read' : 'last_seen';
    const line = t(`ledger.left.${place}`, {
      name: file.name,
      folder: file.folder,
    });
    return file.may_go ? `${line} ${t('ledger.left.may_go')}` : line;
  });
}

/**
 * What one decision answered, in plain words: the same text whether it came
 * back to a card's own button or in the batch's results.
 */
export function explainDecision(
  reply: LedgerDecision,
  t: Translate,
  {
    heldInRecovery = false,
    purpose = null,
  }: { heldInRecovery?: boolean; purpose?: OpPurpose | null } = {}
): string {
  if (reply.action === 'trash' || TRASH_FACTS.some((fact) => reply[fact])) {
    return explainTrash(reply, t);
  }
  if (reply.result === 'done' && reply.left) {
    return t('ledger.left.title', { n: reply.left.length });
  }
  const fill = reply.action === 'legacy_fill' || reply.action === 'fill';
  if (reply.action === 'retry' && reply.code === 'write_unconfirmed') {
    return t('ledger.reply.still_unconfirmed');
  }
  if (reply.code === 'still_inventorying' || reply.code === 'attempt_failed') {
    const how = reply.action === 'recheck' ? 'recheck' : 'confirm';
    return t(`ledger.reply.${reply.code}_${how}`, {
      problem: problemText(t, reply.detail),
    });
  }
  if (reply.result === 'done' && reply.action === 'recheck') {
    return t('ledger.reply.rechecked');
  }
  if (reply.result === 'done' && reply.action === 'confirm_files') {
    return t('ledger.reply.confirmed');
  }
  if (
    fill &&
    reply.result !== 'needs_owner' &&
    FILL_CODES.has(reply.code ?? '')
  ) {
    return t(`ledger.fill.code.${reply.code}`);
  }
  if (fill && reply.result === 'done') {
    const others = reply.followups ?? [];
    const left = others.filter((f) => f.result !== 'done').length;
    if (left > 0) return t('ledger.fill.left_waiting', { count: left });
    return others.length > 0
      ? t('ledger.fill.done_shelved')
      : t('ledger.fill.done');
  }
  if (
    reply.action.startsWith('legacy_') &&
    LEGACY_CODES.has(reply.code ?? '')
  ) {
    return t(`ledger.legacy.code.${reply.code}`);
  }
  if (reply.code === 'left_confirmed_season' && heldInRecovery) {
    return t('ledger.code.left_confirmed_season_held');
  }
  if (reply.code) {
    return KNOWN_PROBLEMS.has(reply.code) && !KNOWN_CODES.has(reply.code)
      ? problemText(t, reply.code)
      : codeText(t, reply.code);
  }
  if (reply.result === 'rolled_back' && purpose === 'relocate') {
    return t('ledger.results.explain.relocate_rolled_back');
  }
  return t(`ledger.results.explain.${reply.result}`);
}
