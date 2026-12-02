/**
 * What a page showed before a destructive change (`services/shown.py`): the
 * version of every feed and card the change acts on. The server compares it
 * with what is saved now and answers 409 `stale_view` when anything moved.
 */
export interface Shown {
  feeds?: Record<string, number>;
  cards?: Record<string, number>;
}

export type FeedChange = 'delete' | 'recreate';

export interface FeedTargetCard {
  id: number;
  rss_id: number | null;
  official_title: string;
  group_name: string | null;
  deleted: boolean;
  version: number;
}

/** `GET /rss/targets`: what deleting or re-creating feeds touches. */
export interface FeedTargets {
  shown: Shown;
  bangumi: FeedTargetCard[];
}
