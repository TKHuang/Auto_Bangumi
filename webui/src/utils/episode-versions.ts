import type {
  EpisodeSlot,
  ResolveAction,
  SwapErrorCode,
  SwapStep,
  VersionApiError,
  VersionSwap,
} from '#/episode-version';

const ZONE_SUFFIX = /(Z|[+-]\d{2}:?\d{2})$/i;
const FRACTION = /\.(\d{3})\d+/;

/** The API sends UTC without a zone; read it as UTC, not local time. */
export function parseUtcIso(value: string | null | undefined): Date | null {
  if (!value) return null;
  const trimmed = value.trim().replace(FRACTION, '.$1');
  const iso = ZONE_SUFFIX.test(trimmed) ? trimmed : `${trimmed}Z`;
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : date;
}

function pad(value: number) {
  return String(value).padStart(2, '0');
}

/** `11/09 10:23` in the browser's zone, with the year when it is not this year. */
export function formatLocalTime(
  value: string | null | undefined,
  now: Date = new Date()
): string {
  const date = parseUtcIso(value);
  if (!date) return '—';
  const day = `${pad(date.getMonth() + 1)}/${pad(date.getDate())}`;
  const time = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  const prefix =
    date.getFullYear() === now.getFullYear() ? '' : `${date.getFullYear()}/`;
  return `${prefix}${day} ${time}`;
}

export function formatFileSize(bytes: number | null | undefined): string {
  if (!bytes || bytes <= 0) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let size = bytes;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${unit === 0 ? size : size.toFixed(2)} ${units[unit]}`;
}

const FINISHED_STEPS: ReadonlySet<SwapStep> = new Set([
  'done',
  'failed',
  'cancelled',
]);
const CANCELLABLE_STEPS: ReadonlySet<SwapStep> = new Set([
  'requested',
  'fetching',
]);

export function isSwapFinished(step: SwapStep) {
  return FINISHED_STEPS.has(step);
}

export function isCancellableStep(step: SwapStep) {
  return CANCELLABLE_STEPS.has(step);
}

export function isSlotSwapping(slot: EpisodeSlot) {
  if (slot.state === 'auto_swapping' || slot.state === 'pinned_swapping') {
    return true;
  }
  return slot.swap !== null && !isSwapFinished(slot.swap.step);
}

export type SwapStage = 1 | 2 | 3;

/** Which of the three steps the WebUI shows (download, retire, rename) is running. */
export function swapStage(step: SwapStep): SwapStage {
  switch (step) {
    case 'requested':
    case 'fetching':
      return 1;
    case 'staged':
      return 2;
    case 'old_retired':
    case 'placed':
    case 'done':
    case 'failed':
    case 'cancelled':
      return 3;
    default: {
      const _exhaustive: never = step;
      return _exhaustive;
    }
  }
}

/** The failures that come once the old file is known to be gone. */
const AFTER_THE_DELETE: Partial<Record<SwapErrorCode, true>> = {
  name_taken: true,
  source_lost: true,
  downloader_error: true,
};

/**
 * The line that says what became of the old file of a failed switch. Its id
 * is written before the delete, so any other failure with an id cannot say
 * for sure that the file is gone.
 */
export function oldFileKey(swap: VersionSwap) {
  if (swap.error_code === 'cannot_see_disk') return 'versions.failed.safe';
  if (swap.retired_file_id === null) {
    return swap.error_code === 'source_lost' ||
      swap.error_code === 'downloader_error'
      ? 'versions.failed.none_deleted'
      : 'versions.failed.safe';
  }
  if (swap.retired_action === 'trash') return 'versions.failed.old_in_trash';
  return swap.error_code !== null && AFTER_THE_DELETE[swap.error_code]
    ? 'versions.failed.old_deleted'
    : 'versions.failed.old_maybe_deleted';
}

const ACTION_ORDER: readonly ResolveAction[] = [
  'reparse',
  'assign_episode',
  'dismiss',
  'keep_current',
  'use_this',
  'keep_both',
  'recheck',
];

/**
 * The actions the API offered, in the order the page shows them (the
 * recommended one first). Never adds an action the API did not send.
 */
export function orderedActions(actions: readonly ResolveAction[]) {
  return ACTION_ORDER.filter((action) => actions.includes(action));
}

const EPISODE_KEY = /^(?:(?:E|SP|OVA|OAD)\d+(?:\.\d+)?|MOVIE)$/;

/** `e4` → `E04`; null when it cannot be an episode key. */
export function normalizeEpisodeKey(input: string): string | null {
  const compact = input.trim().toUpperCase().replace(/\s+/g, '');
  if (/^\d+(\.\d+)?$/.test(compact)) {
    return normalizeEpisodeKey(`E${compact}`);
  }
  const match = /^(E|SP|OVA|OAD)(\d+)(\.\d+)?$/.exec(compact);
  if (match) {
    const [, prefix, whole, fraction = ''] = match;
    return `${prefix}${whole.padStart(2, '0')}${fraction}`;
  }
  return EPISODE_KEY.test(compact) ? compact : null;
}

function readString(source: object, key: string): string | null {
  if (!(key in source)) return null;
  const value: unknown = Reflect.get(source, key);
  return typeof value === 'string' ? value : null;
}

/** What a rejected version API call says, whatever shape axios rejected with. */
export function toVersionApiError(err: unknown): VersionApiError {
  if (typeof err !== 'object' || err === null) {
    return { errorType: null, msg_en: '', msg_zh: '' };
  }
  return {
    errorType: readString(err, 'error_type'),
    msg_en: readString(err, 'msg_en') ?? '',
    msg_zh: readString(err, 'msg_zh') ?? '',
  };
}

export const STALE_ERRORS: ReadonlySet<string> = new Set([
  'version_conflict',
  'swap_in_flight',
  'invalid_step',
]);
