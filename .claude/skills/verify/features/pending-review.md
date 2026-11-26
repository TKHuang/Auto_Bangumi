# Pending review and backfill

Feeds that found bangumi needing review show a `{count} to review` badge in the top bar. The user opens it, picks which torrents to keep, and activates the bangumi. A saved bangumi can also backfill episodes from its own source feed.

## Sub-features

- `pending-count` `GET /api/v1/rss/{rss_id}/pending-count`, `GET /api/v1/rss/{rss_id}/pending`.
- `aggregate-pending` `GET /api/v1/rss/aggregate/pending/{rss_id}`, `GET /api/v1/rss/aggregate/pending/{rss_id}/{bangumi_id}/torrents`.
- `activate` `ab-ar-manage.vue` → `POST /api/v1/bangumi/{bangumi_id}/activate` with filter and kept/excluded hashes (`services/bangumi_download.py`, through `RSSEngine.download_bangumi`).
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
- Activate pending: not driven; it needs a feed whose analysis leaves a bangumi pending.

## Gotchas

- Activate and backfill download real files. Keep one episode.
- These paths take the bangumi lock, so a disable or delete with files started meanwhile waits for them.
