/**
 * @type `Bangumi` in backend/src/module/models/bangumi.py
 */
export interface BangumiRule {
  added: boolean;
  deleted: boolean;
  dpi: string;
  eps_collect: boolean;
  filter: string[];
  group_name: string;
  id: number;
  official_title: string;
  offset: number;
  poster_link: string | null;
  pending_review: boolean;
  rss_link: string[];
  rss_id: number | null;
  rule_name: string;
  save_path: string;
  season: number;
  season_raw: string;
  source: string | null;
  subtitle: string;
  title_raw: string;
  year: string | null;
  torrent_count: number;
  // Episodes, not torrents: releases of one episode (a retired v1, a held
  // duplicate) count once. The card shows completed_count/episode_count.
  episode_count: number;
  // /bangumi/get/all returns it with the list, from the database and the
  // last downloader scan (docs/agents/card-status.md). null = a disabled
  // card (or an older backend), which has no count; the card shows -/Y.
  completed_count: number | null;
  // Saved rows only. Sent back on update so a stale edit gets a 409.
  version?: number;
  series_version?: number;
  custom_save_path?: boolean;
  // With the file ledger: the op that moves the show's files to the Season
  // folder its new title, season, year or offset names (null: none).
  relocating?: RelocateProgress | null;
  // Its own feed was not read since it was subscribed or activated; an RSS
  // refresh reads it. Left out when nothing is owed.
  read_owed?: boolean;
}

/** One Season folder of a show, as a relocate names it. */
export interface RelocatePlace {
  title: string;
  season: number;
  year: number | null;
  offset: number;
  path: string;
}

/** `services/relocate.py` `progress`: a RELOCATE op of a card's show. */
export interface RelocateProgress {
  op_id: number;
  state: string;
  error_code: string | null;
  done: number;
  total: number;
  from: RelocatePlace;
  to: RelocatePlace;
  cleanup: string | null;
}

export interface BangumiAPI extends Omit<BangumiRule, 'filter' | 'rss_link'> {
  filter: string;
  rss_link: string;
}

export interface SearchResult {
  order: number;
  value: BangumiRule;
}

export type BangumiUpdate = Omit<BangumiAPI, 'id'>;

export const ruleTemplate: BangumiRule = {
  added: false,
  deleted: false,
  dpi: '',
  eps_collect: false,
  filter: [],
  group_name: '',
  id: 0,
  official_title: '',
  offset: 0,
  poster_link: '',
  pending_review: false,
  rss_link: [],
  rss_id: null,
  rule_name: '',
  save_path: '',
  season: 1,
  season_raw: '',
  source: null,
  subtitle: '',
  title_raw: '',
  year: null,
  torrent_count: 0,
  episode_count: 0,
  completed_count: 0,
};
