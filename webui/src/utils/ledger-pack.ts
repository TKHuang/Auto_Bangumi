/**
 * What the owner picks for a pack (`collections` of the ledger overview),
 * and the numbers its card, the batch bar and the confirm show.
 */
import type {
  LedgerDecision,
  LedgerPack,
  PackAction,
  PackAnswerItem,
  PackEpisode,
  PackFile,
} from '#/ledger';
import { KNOWN_CODES, LEGACY_CODES, explainDecision } from '@/utils/ledger';

export interface PackChoice {
  /** Null: nothing picked (episodes may still be ticked). */
  action: PackAction | null;
  /** The files not used go to the trash. */
  trash: boolean;
  /** Ticked episodes (slot ids); none means all of them. */
  chosen: number[];
  /** The download the page showed. */
  shown: number;
}

export function defaultChoice(pack: LedgerPack): PackChoice {
  return { action: null, trash: true, chosen: [], shown: pack.attempt_id };
}

/** Looks that did find a video under the official name, though not one to bind. */
const FOUND: ReadonlySet<string> = new Set([
  'ambiguous',
  'blocked',
  'size_mismatch',
  'id_mismatch',
]);

/**
 * What is known of the video an episode plays now. Every promise that no
 * episode is lost rests on `found`.
 *
 * - `none`: the ledger has no official video.
 * - `lost`: the ledger has one, but the last look found no video under its
 *   name; it may be deleted, renamed or moved. The pack's file of it may be
 *   the only one, so no answer trashes it.
 * - `unsure`: nobody looked, or the folder could not be read.
 */
export type Standing = 'none' | 'lost' | 'unsure' | 'found';

export function standing(episode: PackEpisode): Standing {
  if (!episode.current) return 'none';
  if (episode.current.bound || episode.bind_skip === null) return 'found';
  if (episode.bind_skip === 'no_file') return 'lost';
  return FOUND.has(episode.bind_skip) ? 'found' : 'unsure';
}

export function standingAt(
  pack: LedgerPack,
  ...at: readonly Standing[]
): PackEpisode[] {
  return pack.episodes.filter((e) => at.includes(standing(e)));
}

/** Not-found episodes whose file of the pack the shelf can fill in later. */
export function fillableLater(pack: LedgerPack): PackEpisode[] {
  return standingAt(pack, 'lost').filter((e) => e.member_id !== null);
}

/**
 * Episodes the pack still holds a video for, waiting for a decision. One
 * whose old video is not found has nothing to replace: its file is kept.
 */
export function replaceable(pack: LedgerPack): PackEpisode[] {
  return pack.episodes.filter(
    (e) =>
      (e.state === 'waiting' || e.state === 'kept') &&
      e.member_id !== null &&
      e.slot_id !== null &&
      !e.busy &&
      standing(e) !== 'lost'
  );
}

/** The episodes a replace takes: the ticked ones, else every one. */
export function pickedEpisodes(
  pack: LedgerPack,
  chosen: readonly number[]
): PackEpisode[] {
  const all = replaceable(pack);
  return chosen.length > 0
    ? all.filter((e) => chosen.includes(e.slot_id!))
    : all;
}

/** An old video the ledger holds no file of, and why it cannot be bound. */
export function needsBind(episode: PackEpisode): boolean {
  const current = episode.current;
  return !!current && !current.bound && !current.from_pack;
}

export function canReplace(episode: PackEpisode): boolean {
  return !needsBind(episode) || episode.bind !== null;
}

export function offers(pack: LedgerPack, action: PackAction): boolean {
  if (action === 'pack_replace') {
    return pack.status === 'waiting' && replaceable(pack).length > 0;
  }
  if (action === 'pack_drop') {
    return ['incomplete', 'mismatched', 'waiting'].includes(pack.status);
  }
  return ['incomplete', 'mismatched', 'unwanted'].includes(pack.status);
}

/** How many episodes a replace changes and how many stay as they are. */
export function replaceCounts(pack: LedgerPack, chosen: readonly number[]) {
  const swapped = pickedEpisodes(pack, chosen).filter(canReplace).length;
  return { swapped, kept: replaceable(pack).length - swapped };
}

/**
 * The files an answer puts in the trash. The card and the confirm count this
 * list, and the answer sends it: nothing else is trashed. A file of an
 * episode whose old video is not found never is.
 */
export function trashFiles(
  pack: LedgerPack,
  action: PackAction,
  chosen: readonly number[]
): PackFile[] {
  const lost = new Set(standingAt(pack, 'lost').map((e) => e.slot_id));
  const inbox = pack.inbox.filter(
    (f) => f.slot_id === null || !lost.has(f.slot_id)
  );
  if (action === 'pack_drop') return inbox;
  const picked = new Set(pickedEpisodes(pack, chosen).map((e) => e.slot_id));
  return inbox.filter((f) => f.spare && !picked.has(f.slot_id));
}

export function tally(files: readonly PackFile[]) {
  return {
    files: files.length,
    size: files.reduce((sum, f) => sum + (f.size ?? 0), 0),
  };
}

type Translate = (
  key: string,
  named: Record<string, unknown>,
  plural?: number
) => string;

/**
 * `第 1、2、4～7 集`: a run of three or more reads as a range, a special by
 * its own label.
 */
export function episodeList(
  episodes: readonly PackEpisode[],
  t: Translate
): string {
  const numbers = episodes
    .filter((e) => !e.special)
    .map((e) => e.number)
    .sort((a, b) => a - b);
  const parts: string[] = [];
  let start = 0;
  for (let i = 1; i <= numbers.length; i += 1) {
    if (i < numbers.length && numbers[i] === numbers[i - 1] + 1) continue;
    const run = numbers.slice(start, i);
    parts.push(
      ...(run.length >= 3
        ? [`${run[0]}${t('ledger.pack.to', {})}${run[run.length - 1]}`]
        : run.map(String))
    );
    start = i;
  }
  const separator = t('ledger.batch.separator', {});
  return [
    ...(parts.length > 0
      ? [
          t(
            'ledger.pack.episodes',
            { list: parts.join(separator) },
            numbers.length
          ),
        ]
      : []),
    ...episodes.filter((e) => e.special).map((e) => e.label),
  ].join(separator);
}

/** The codes only a pack's answer or its episodes carry. */
const PACK_CODES: Readonly<Record<string, true>> = {
  still_downloading: true,
  trash_unconfirmed: true,
  file_unlisted: true,
  task_unlisted: true,
  files_left: true,
  not_trashed: true,
  partial: true,
  not_bound: true,
  nothing_picked: true,
  not_stopped: true,
  already_queued: true,
  filtered: true,
  unsendable: true,
};

/**
 * What a pack's answer did, and each episode that did not finish with why.
 */
export function explainPack(
  reply: LedgerDecision,
  pack: LedgerPack,
  t: Translate
): { text: string; problems: string[] } {
  const named = (slotId: number | null) =>
    pack.episodes.find((e) => e.slot_id === slotId)?.label ?? `#${slotId}`;
  const said = (one: LedgerDecision) => {
    const code = one.code ?? '';
    if (PACK_CODES[code]) return t(`ledger.pack.code.${code}`, {});
    // A bind inside a replace answers in the binding's words.
    if (LEGACY_CODES.has(code) && !KNOWN_CODES.has(code)) {
      return t(`ledger.legacy.code.${code}`, {});
    }
    return explainDecision(one, (key, values) => t(key, values ?? {}));
  };
  const problems = (reply.followups ?? [])
    .filter((f) => f.result !== 'done' && f.result !== 'kept')
    .map((f) => `${named(f.slot_id)}：${said(f)}`);
  const trashed = reply.trashed
    ? t('ledger.pack.done.trashed', { n: reply.trashed }, reply.trashed)
    : '';
  const later = fillableLater(pack);
  const kept =
    later.length > 0
      ? t('ledger.pack.say.lost_kept', { episodes: episodeList(later, t) })
      : '';
  if (reply.result !== 'done') {
    return { text: `${said(reply)}${trashed}`, problems };
  }
  if (reply.action === 'pack_redownload') {
    return {
      text: t(
        `ledger.pack.done.${reply.code === 'already_queued' ? 'queued' : 'again'}`,
        {}
      ),
      problems,
    };
  }
  if (reply.action === 'pack_replace') {
    const count = (reply.followups ?? []).filter(
      (f) => f.action !== 'reject' && f.action !== 'keep' && f.result === 'done'
    ).length;
    return {
      text: `${t('ledger.pack.done.replaced', { n: count }, count)}${trashed}${kept}`,
      problems,
    };
  }
  const playing = standingAt(pack, 'found').length;
  const untouched =
    standingAt(pack, 'lost', 'unsure').length > 0
      ? t('ledger.pack.done.untouched', {})
      : t('ledger.pack.done.dropped', { n: playing }, playing);
  return {
    text: `${untouched}${trashed}${kept}`,
    problems,
  };
}

/** The words for why an old video cannot be bound (`PackEpisode.bind_skip`). */
export function skipKey(reason: string | null): string {
  if (!reason) return 'other';
  if (
    reason === 'read_failed' ||
    reason === 'listing_incomplete' ||
    reason === 'season_folder_not_visible'
  ) {
    return 'unread';
  }
  if (reason.startsWith('season_folder')) return 'folder';
  return FOUND.has(reason) ? reason : 'other';
}

/** `[first, last]` when every episode is a regular one; else null. */
export function episodeRange(pack: LedgerPack): [number, number] | null {
  if (pack.episodes.length === 0 || pack.episodes.some((e) => e.special)) {
    return null;
  }
  const numbers = pack.episodes.map((e) => e.number);
  return [Math.min(...numbers), Math.max(...numbers)];
}

/** No episode is known to lack a video: such packs are given up together. */
export function lacksNone(pack: LedgerPack): boolean {
  return standingAt(pack, 'none', 'lost').length === 0;
}

export function filledByPack(pack: LedgerPack): PackEpisode[] {
  return pack.episodes.filter(
    (e) => e.current?.from_pack && standing(e) !== 'lost'
  );
}

/**
 * The episodes no video can be promised for, in words: `lost` ones (and that
 * their file is kept, when a release of them waits), then `unsure` ones.
 */
export function doubts(pack: LedgerPack, t: Translate): string[] {
  const lost = standingAt(pack, 'lost');
  const later = fillableLater(pack);
  const unsure = standingAt(pack, 'unsure');
  const said = (key: string, episodes: readonly PackEpisode[]) =>
    episodes.length > 0
      ? [t(`ledger.pack.say.${key}`, { episodes: episodeList(episodes, t) })]
      : [];
  return [
    ...said('lost', lost),
    ...said('lost_kept', later),
    ...said('unsure', unsure),
  ];
}

export function packAnswer(
  pack: LedgerPack,
  choice: PackChoice
): PackAnswerItem {
  const action = choice.action!;
  return {
    kind: 'pack',
    id: pack.torrent_id,
    action,
    attempt_id: choice.shown,
    files:
      choice.trash && action !== 'pack_redownload'
        ? trashFiles(pack, action, choice.chosen).map((f) => f.id)
        : null,
    episodes:
      action === 'pack_replace'
        ? pickedEpisodes(pack, choice.chosen).map((e) => ({
            slot_id: e.slot_id!,
            member_id: e.member_id!,
            shown_slot_version: e.slot_version!,
            ...(needsBind(e) && e.bind
              ? {
                  bind: {
                    member_id: e.bind.member_id,
                    file_id: e.bind.file_id,
                    fingerprint: e.bind.fingerprint,
                  },
                }
              : {}),
          }))
        : [],
  };
}

/**
 * Keep the picks the page still offers on the same download; a tick whose
 * episode no longer waits is let go. `dropped` counts lost actions.
 */
export function prunePacks(
  choices: Record<number, PackChoice>,
  packs: readonly LedgerPack[]
): { choices: Record<number, PackChoice>; dropped: number } {
  const next: Record<number, PackChoice> = {};
  let dropped = 0;
  for (const [id, choice] of Object.entries(choices)) {
    const pack = packs.find((p) => p.torrent_id === Number(id));
    const same = pack && pack.attempt_id === choice.shown;
    const open = same ? new Set(replaceable(pack).map((e) => e.slot_id)) : null;
    const chosen = open ? choice.chosen.filter((slot) => open.has(slot)) : [];
    const lost = choice.chosen.length > 0 && chosen.length === 0;
    if (
      same &&
      (!choice.action ||
        (offers(pack, choice.action) &&
          !(choice.action === 'pack_replace' && lost)))
    ) {
      next[Number(id)] = { ...choice, chosen };
    } else if (choice.action) {
      dropped += 1;
    }
  }
  return { choices: next, dropped };
}
