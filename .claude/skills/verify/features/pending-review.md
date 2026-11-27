# Pending review and backfill

Feeds that found bangumi needing review show a `{count} to review` badge in the top bar. The user opens it, picks which torrents to keep, and activates the bangumi. A saved bangumi can also backfill episodes from its own source feed.

## Sub-features

- `pending-count` `GET /api/v1/rss/{rss_id}/pending-count`, `GET /api/v1/rss/{rss_id}/pending`.
- `aggregate-pending` `GET /api/v1/rss/aggregate/pending/{rss_id}`, `GET /api/v1/rss/aggregate/pending/{rss_id}/{bangumi_id}/torrents`.
- `activate` `ab-ar-manage.vue` → `POST /api/v1/bangumi/{bangumi_id}/activate` with filter and kept/excluded hashes (`services/bangumi_download.py`, through `RSSEngine.download_bangumi`).
- `remove` `ab-ar-manage.vue` → `Remove` → confirm → `DELETE /api/v1/rss/aggregate/pending/{rss_id}` with the selected bangumi ids as the body (`remove_pending` in `services/rss_feeds.py`). Deletes only rows still pending in that feed, with their torrent rows and an orphan series; no downloader call. Proved 2026-11-27 (run `20261127-100030-pending-remove`): top bar `1 bangumi pending review` → tick the row (`Remove` stays disabled until then) → `Remove` → `Remove 1 bangumi from review?` → `Yes`. `DELETE /api/v1/rss/aggregate/pending/1` 200, log `[RSS] Removed 1 pending bangumi of RSS 1`, the dialog closes and the top-bar button disappears, bangumi and torrent counts 0, its series garbage-collected, no `Batch deleting`. A second `POST /api/v1/rss/refresh/<id>` creates the pending row again while the feed still lists the show (intended).
- `backfill-source` Edit Rule popup → `Backfill Source` → `POST /api/v1/bangumi/{bangumi_id}/backfill-source`.
- `redownload` `POST /api/v1/bangumi/torrent/download` re-adds one saved torrent. API only: its dialog `ab-rss-torrents.vue` is mounted nowhere. A re-download onto a bangumi that already has the hash returns 409.

## How to get to it (user POV)

- Top bar → pending-review button (named, `aria-expanded`) → a bangumi → keep/exclude → activate.
- `/#/bangumi` → card → `Edit Rule` → `Backfill Source`.

## Driving it with agent-browser

Preconditions:

- Pending review needs a feed whose analysis left a bangumi pending (an aggregate feed, or a feed added with review). Backfill needs a saved bangumi whose source feed has episodes it does not have yet: each one downloads to PikPak, so exclude all but one first.

- **Backfill (proved 2026-11-26).** Card → `Backfill Source`: `POST /api/v1/bangumi/<id>/backfill-source` 200. With every episode downloaded or excluded it adds nothing (torrent counts unchanged, no `Adding download to PikPak`).
- **Re-download a disabled bangumi (proved 2026-11-26, API).** `DELETE /api/v1/bangumi/disable/<id>?file=false`, then `POST /api/v1/bangumi/torrent/download?torrent_id=<id>` → 400 `... is disabled. Enable it before re-downloading its torrents.`, no PikPak call. Enable it again afterwards.
- **Activate pending (proved 2026-11-26).** A bangumi turns pending when an RSS refresh finds a new show whose torrents all match a global rule. Use a Mikan search feed whose titles all contain `简` (dev global filter has `简`), narrowed to one show so the refresh makes few Mikan calls, e.g. `https://mikanani.me/RSS/Search?searchstr=%E5%83%B5%E5%B0%B8%E6%90%9C%E5%AF%BB%E4%B8%AD+%E7%AE%80%E6%97%A5` (7 items). Add it as aggregate (`$S/api.sh "$RUN" POST /api/v1/rss/add '{"url":"<feed>","name":"verify-pending","aggregate":true,"parser":"mikan"}'`), then `/#/rss` row menu → `Refresh`. Log: `[pipeline] created pending review for globally filtered item`, no `Adding download`. The top bar shows `1 bangumi pending review`; click it, click the bangumi row (`Matched filters:简`). The preview loads the show's whole source feed (traditional-subtitle releases are kept): exclude all but one with `find text "<name>" click`, tick the bangumi's checkbox (`Apply & Activate` stays disabled until then), click `Apply & Activate`. `POST /api/v1/bangumi/<id>/activate` 200, `pending_review=0`, one `Download added` under `Bangumi-dev/<title>/Season 1`, the rest `excluded`.

## Gotchas

- Activate and backfill download real files. Keep one episode.
- These paths take the bangumi lock, so a disable or delete with files started meanwhile waits for them.
