import type {
  AbRule,
  MikanAccountState,
  MikanApiError,
  MikanCard,
  MikanDayGroup,
  MikanLanguage,
  MikanSubgroup,
} from '#/mikan';

/** Mikan's day groups in the order the page shows them: Monday first. */
export const DAY_ORDER = [1, 2, 3, 4, 5, 6, 0, 7, 8] as const;

export function sortDayGroups(groups: MikanDayGroup[]): MikanDayGroup[] {
  const rank = (day: number) => {
    const at = DAY_ORDER.indexOf(day as (typeof DAY_ORDER)[number]);
    return at < 0 ? DAY_ORDER.length : at;
  };
  return [...groups].sort((a, b) => rank(a.day_of_week) - rank(b.day_of_week));
}

/** i18n key of a subscription language. */
export function languageKey(language: MikanLanguage | null): string {
  return `mikan.lang.${language === 1 ? 'simplified' : language === 2 ? 'traditional' : 'all'}`;
}

/** What AutoBangumi does with a show or subgroup, most useful state first. */
export type AbState =
  'none' | 'active' | 'pending' | 'disabled' | 'unsubscribed';

export function abStateOf(rules: AbRule[]): AbState {
  if (rules.some((r) => r.active)) return 'active';
  if (rules.some((r) => r.pending_review && !r.deleted)) return 'pending';
  if (rules.some((r) => r.deleted && !r.unsubscribed)) return 'disabled';
  if (rules.some((r) => r.unsubscribed)) return 'unsubscribed';
  return 'none';
}

export function subgroupAbState(sub: MikanSubgroup): AbState {
  if (sub.ab_bangumi_id === null) return 'none';
  if (sub.ab_active) return 'active';
  if (sub.ab_unsubscribed) return 'unsubscribed';
  return 'disabled';
}

export interface CardState {
  mikan: boolean;
  ab: AbState;
  /** Active AutoBangumi rules on the show. */
  activeRules: number;
  /** Their subtitle groups, in rule order. */
  activeGroups: string[];
  /**
   * The two sides disagree: Mikan subscribes the show but AutoBangumi turned
   * it off, or an AutoBangumi rule fed by MyBangumi follows a show Mikan no
   * longer subscribes. Only a logged-in catalog page knows Mikan's side.
   */
  outOfSync: boolean;
}

export function cardState(card: MikanCard, mikanKnown: boolean): CardState {
  const ab = abStateOf(card.ab_rules);
  const active = card.ab_rules.filter((r) => r.active);
  const activeRules = active.length;
  const activeGroups = active.map((r) => r.group_name);
  const fedByMyBangumi = card.ab_rules.some(
    (r) => r.active && r.source_type === 'mikan_aggregate'
  );
  const outOfSync =
    mikanKnown &&
    ((card.mikan_subscribed && (ab === 'disabled' || ab === 'unsubscribed')) ||
      (!card.mikan_subscribed && fedByMyBangumi));
  return {
    mikan: card.mikan_subscribed,
    ab,
    activeRules,
    activeGroups,
    outOfSync,
  };
}

export interface CatalogFilter {
  /** A day of week from DAY_ORDER, or null for every day. */
  day: number | null;
  onlySubscribed: boolean;
}

/** Subscribed means Mikan subscribes it or AutoBangumi follows it. */
export function isFollowed(card: MikanCard): boolean {
  return card.mikan_subscribed || card.ab_rules.some((r) => r.active);
}

export function filterGroups(
  groups: MikanDayGroup[],
  filter: CatalogFilter
): MikanDayGroup[] {
  return sortDayGroups(groups)
    .filter((g) => filter.day === null || g.day_of_week === filter.day)
    .map((g) => ({
      ...g,
      cards: filter.onlySubscribed ? g.cards.filter(isFollowed) : g.cards,
    }))
    .filter((g) => g.cards.length > 0);
}

/** What the WebUI offers after a failed Mikan call. */
export type ErrorRemedy =
  'login' | 'retry' | 'confirm_shared' | 'manual_url' | 'open_enabled' | 'none';

export function remedyOf(err: MikanApiError): ErrorRemedy {
  switch (err.error_code) {
    case 'mikan_login_required':
    case 'mikan_auth_failed':
    case 'mikan_site_changed':
    case 'mikan_account_mismatch':
      return 'login';
    case 'shared_rss_confirm_required':
      return 'confirm_shared';
    case 'mikan_ids_missing':
    case 'invalid_mikan_url':
      return 'manual_url';
    case 'enabled_duplicate':
      return 'open_enabled';
    case 'mikan_unreachable':
    case 'mikan_unexpected':
      return 'retry';
    default:
      return err.status === 0 || err.status >= 500 ? 'retry' : 'none';
  }
}

/** Error codes with their own wording in the WebUI's languages. What is
 * known after a change Mikan did (`local_changed`, `local_failed`) differs
 * from case to case: the server words those. */
const WORDED = new Set([
  'mikan_login_required',
  'mikan_auth_failed',
  'mikan_site_changed',
  'mikan_insecure_site',
  'mikan_account_mismatch',
  'superseded',
  'mikan_unreachable',
  'mikan_unexpected',
  'mikan_rss_url_unknown',
  'mikan_ids_missing',
  'invalid_mikan_url',
  'merged_loser',
  'enabled_duplicate',
  'unsupported_source',
  'no_source',
]);

/**
 * The i18n key for an error, or null to show the server's own message. An
 * error without a code is not the route's answer: only what is not known can
 * be said about it.
 */
export function errorKey(err: MikanApiError): string | null {
  if (err.remote_state === 'unknown') {
    if (!err.error_code) return 'mikan.errors.no_answer_change';
    // The login is the owner's to fix; the server adds what is not known.
    return remedyOf(err) === 'login' ? null : 'mikan.errors.remote_unknown';
  }
  if (err.error_code && WORDED.has(err.error_code)) {
    return `mikan.errors.${err.error_code}`;
  }
  if (err.status === 0) return 'mikan.errors.no_answer';
  return null;
}

/** The saved login needs the owner: Mikan refused the password, or the
 * site in the settings is not the one the owner logged in to. */
export function needsRelogin(state: MikanAccountState | undefined): boolean {
  return state === 'auth_failed' || state === 'site_changed';
}

/** Subscribing and unsubscribing on Mikan need a working login. */
export function canWriteMikan(state: MikanAccountState | undefined): boolean {
  return state === 'logged_in';
}

/** A path for `/config` that opens the Mikan panel. */
export const MIKAN_SETTINGS_ROUTE = {
  path: '/config',
  query: { panel: 'mikan' },
};

/** Mikan writes the start date as `7/7/2026`; every other date it shows
 * reads `2026/07/07`. Anything else is shown as Mikan wrote it. */
export function mikanDate(text: string | null | undefined): string {
  const match = /^(\d{1,2})\/(\d{1,2})\/(\d{4})$/.exec(text?.trim() ?? '');
  if (!match) return text?.trim() || '—';
  const [, month, day, year] = match;
  return `${year}/${month.padStart(2, '0')}/${day.padStart(2, '0')}`;
}

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const area = document.createElement('textarea');
    area.value = text;
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    return ok;
  }
}
