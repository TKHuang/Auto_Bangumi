import type { ApiSuccess } from '#/api';
import type { Shown } from '#/shown';
/**
 * Shapes of the /api/v1/mikan/* routes and of a bangumi's subscription
 * source (backend/src/module/services/subscription.py, mikan_account.py,
 * mikan_catalog.py).
 */

export type MikanAccountState =
  'logged_out' | 'logged_in' | 'auth_failed' | 'site_changed';

export interface MikanAccountStatus {
  state: MikanAccountState;
  username: string | null;
  site: string | null;
  /** The MyBangumi URL with its token masked: `token=••••3f2a`. */
  my_bangumi_rss_url_display: string | null;
  token_tail: string | null;
  last_verified_at: string | null;
  last_error: string | null;
  bound_rss: { rss_id: number; name: string; enabled: boolean } | null;
  open_commands: MikanOpenCommand[];
}

/** A subscribe or unsubscribe the owner asked for that is not finished yet. */
export interface MikanOpenCommand {
  id: number;
  mikan_bangumi_id: number;
  /** null: the whole show. */
  subgroup_id: number | null;
  title: string | null;
  wanted: 'subscribed' | 'unsubscribed';
  /** The cards it changes, once Mikan's side is known. */
  bangumi_ids: number[];
  /** False: its Mikan login is gone or does not work, so only the owner
   * ends it: with a next choice for the show, or by taking it off the list. */
  finishes_itself: boolean;
  /** Still open after half an hour, so the owner may take it off the list
   * although AutoBangumi goes on. */
  takes_long: boolean;
  /** Done here. An older opposite change may still reach Mikan, so Mikan is
   * checked once more after that. */
  in_force_here: boolean;
  /** Mikan did an older opposite change or may still do it: it is asked
   * again when it does not have this one after that. */
  asks_again: boolean;
}

export type SourceKind =
  'mikan_aggregate' | 'other_aggregate' | 'single_rss' | 'shared_rss' | 'none';

export interface AbRule {
  bangumi_id: number;
  subgroup_id: number | null;
  group_name: string;
  /** Not disabled and not pending review. */
  active: boolean;
  deleted: boolean;
  pending_review: boolean;
  /** Unsubscribed without keeping the card: hidden everywhere but here. */
  unsubscribed: boolean;
  source_type: SourceKind;
  rss_id: number | null;
}

export interface MikanCard {
  bangumi_id: number;
  title: string;
  poster_path: string | null;
  poster_url: string | null;
  update_date: string | null;
  mikan_subscribed: boolean;
  ab_rules: AbRule[];
}

export interface MikanDayGroup {
  /** 0 Sunday … 6 Saturday, 7 movies, 8 OVA. */
  day_of_week: number;
  label: string;
  cards: MikanCard[];
}

export interface MikanSeasonOption {
  year: number;
  season: string;
  label: string;
}

export interface MikanCatalog {
  year: number;
  season: string;
  seasons: MikanSeasonOption[];
  groups: MikanDayGroup[];
}

export interface MikanSearchResult {
  query: string;
  results: MikanCard[];
}

export interface MikanEpisode {
  title: string;
  size: string | null;
  published_at: string | null;
  magnet: string | null;
  torrent_url: string | null;
  episode_url: string | null;
  info_hash: string | null;
}

/** Mikan's subscription language: 0 all, 1 simplified, 2 traditional. */
export type MikanLanguage = 0 | 1 | 2;

export interface MikanSubgroup {
  subgroup_id: number;
  name: string;
  updated_at: string | null;
  mikan_subscribed: boolean;
  language: MikanLanguage | null;
  rss_url: string;
  see_more_url: string;
  episodes_truncated: boolean;
  episodes: MikanEpisode[];
  ab_bangumi_id: number | null;
  ab_source_type: SourceKind;
  ab_active: boolean;
  ab_unsubscribed: boolean;
  /** Downloads an unsubscribe of this subgroup that keeps no card takes away. */
  ab_owned_torrent_count: number;
  /** What an unsubscribe of this subgroup acts on, as this page shows it. */
  ab_shown: Shown;
}

export interface MikanDetail {
  bangumi_id: number;
  title: string | null;
  jp_title: string | null;
  poster_path: string | null;
  poster_url: string | null;
  air_day: string | null;
  start_date: string | null;
  official_url: string | null;
  bgm_url: string | null;
  mikan_url: string;
  rss_url: string;
  mikan_subscribed: boolean;
  ab_rules: AbRule[];
  subgroups: MikanSubgroup[];
}

export interface MikanEpisodePage {
  bangumi_id: number;
  subgroup_id: number;
  episodes: MikanEpisode[];
  episodes_truncated: boolean;
}

export interface MikanSubscribeResult {
  remote: 'subscribed';
  aggregate_rss_id: number | null;
  refresh_scheduled: boolean;
}

export interface MikanUnsubscribeResult {
  remote: 'unsubscribed';
  kept_bangumi_ids: number[];
  deleted_bangumi_ids: number[];
  /** Cards that follow another account's MyBangumi feed. */
  skipped_bangumi_ids?: number[];
  /** What of the deleted cards' files is still on its way out. */
  left?: ApiSuccess;
}

export interface BindRssResult {
  rss_id: number;
  created: boolean;
  enabled: true;
  account: MikanAccountStatus;
}

export interface SharedBangumi {
  id: number;
  /** The card in a string no other row shares (ids are reused). */
  key: string;
  official_title: string;
  deleted: boolean;
}

export interface SubscriptionSource {
  bangumi_id: number;
  official_title: string;
  kind: SourceKind;
  rss_id: number | null;
  rss_name: string | null;
  rss_url_display: string | null;
  rss_enabled: boolean | null;
  mikan_bangumi_id: number | null;
  mikan_subgroup_id: number | null;
  mikan_ids_from: 'db' | 'rss_link' | 'mikan_url' | 'torrent' | null;
  mikan_account_state: MikanAccountState;
  /** A Mikan aggregate card: its feed is the logged-in account's MyBangumi. */
  mikan_account_matches: boolean | null;
  shared_bangumis: SharedBangumi[];
  /** The card and feed as this answer shows them: send it with the unsubscribe. */
  shown: Shown;
  /** Downloads taken away with their files when the card is not kept. */
  owned_torrent_count: number;
  deleted: boolean;
  pending_review: boolean;
}

export interface UnsubscribeCardBody {
  keep_bangumi: boolean;
  shown: Shown;
  confirm_shared_rss?: boolean;
  /** The cards the owner saw the shared feed take along (their keys). */
  confirmed_bangumi_keys?: string[] | null;
  manual_mikan_url?: string | null;
}

export interface UnsubscribeCardResult {
  kind: SourceKind;
  remote: 'unsubscribed' | 'skipped';
  rss_deleted: boolean;
  kept_bangumi_ids: number[];
  deleted_bangumi_ids: number[];
  /** What of the deleted cards' files is still on its way out. */
  left?: ApiSuccess;
}

export type MikanErrorCode =
  | 'mikan_login_required'
  | 'mikan_auth_failed'
  | 'mikan_site_changed'
  | 'mikan_insecure_site'
  | 'mikan_account_mismatch'
  | 'local_changed'
  | 'superseded'
  | 'still_followed'
  | 'op_in_flight'
  | 'relocating'
  | 'stale_view'
  | 'mikan_unreachable'
  | 'mikan_unexpected'
  | 'mikan_rss_url_unknown'
  | 'bangumi_not_found'
  | 'mikan_bangumi_not_found'
  | 'shared_rss_confirm_required'
  | 'unsupported_source'
  | 'no_source'
  | 'mikan_ids_missing'
  | 'invalid_mikan_url'
  | 'merged_loser'
  | 'enabled_duplicate'
  | 'local_failed'
  | 'invalid_season'
  | 'invalid_query'
  | 'invalid_credentials_body'
  | 'invalid_poster_path';

/** A failed Mikan call as the WebUI keeps it. Never a 401: those are AB's own. */
export interface MikanApiError {
  status: number;
  error_code: MikanErrorCode | null;
  msg_en: string;
  msg_zh: string;
  shared_bangumis?: SharedBangumi[];
  bangumi_id?: number;
  /** Nobody knows whether a subscription change was made: Mikan never
   * confirmed it, or AutoBangumi's own answer was lost. */
  remote_state?: 'unknown';
  /** What Mikan did before the failure. */
  remote?: 'subscribed' | 'unsubscribed' | 'skipped';
  /** The cards that still wait for the change here. */
  pending_bangumi_ids?: number[];
}
