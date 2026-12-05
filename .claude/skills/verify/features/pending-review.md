# Pending review and backfill

Feeds that found bangumi needing review show a `{count} to review` badge in the top bar. The user opens it, picks which torrents to keep, and activates the bangumi. A saved bangumi can also backfill episodes from its own source feed.

## Sub-features

- `pending-count` `GET /api/v1/rss/{rss_id}/pending-count`, `GET /api/v1/rss/{rss_id}/pending`.
- `aggregate-pending` `GET /api/v1/rss/aggregate/pending/{rss_id}`, `GET /api/v1/rss/aggregate/pending/{rss_id}/{bangumi_id}/torrents`.
- `activate` `ab-ar-manage.vue` → `POST /api/v1/bangumi/{bangumi_id}/activate` with filter and kept/excluded hashes (`services/bangumi_download.py`, through `RSSEngine.download_bangumi`).
- `remove` `ab-ar-manage.vue` → `Remove` → confirm → `DELETE /api/v1/rss/aggregate/pending/{rss_id}` with the selected bangumi ids as the body (`remove_pending` in `services/rss_feeds.py`). Deletes only rows still pending in that feed, with their torrent rows and an orphan series; no downloader call. Proved 2026-11-27 (run `20261127-100030-pending-remove`): top bar `1 bangumi pending review` → tick the row (`Remove` stays disabled until then) → `Remove` → `Remove 1 bangumi from review?` → `Yes`. `DELETE /api/v1/rss/aggregate/pending/1` 200, log `[RSS] Removed 1 pending bangumi of RSS 1`, the dialog closes and the top-bar button disappears, bangumi and torrent counts 0, its series garbage-collected, no `Batch deleting`. A second `POST /api/v1/rss/refresh/<id>` creates the pending row again while the feed still lists the show (intended).
- `backfill-source` Edit Rule popup → `Backfill Source` → `POST /api/v1/bangumi/{bangumi_id}/backfill-source`.
- `redownload` card → `Torrents` (`ab-bangumi-torrents.vue`): each row's `Download` (enabled for `missing`, `error`, `archived`) and, with rows ticked, `Batch Download`; both send `POST /api/v1/bangumi/torrent/download?torrent_id=<id>`, the batch one request per row. qBittorrent deletes the old task and adds it again. PikPak queues the row (`downloaded=0`) and wakes the refresh's own dispatch for it at once (`wake_inbox_dispatch`): `Queued <name>; sending it to PikPak now.`, then a new attempt in `Bangumi-dev-inbox/a/<attempt id>`. While a row waits it reads `queued` with its button turned off; a send PikPak refuses leaves it `queued` for the next refresh. The batch says `N of M accepted for download`, or `..., K failed: <first reason>`. A re-download onto a bangumi that already has the hash returns 409; of a disabled card, 400. The old dialog `ab-rss-torrents.vue` is mounted nowhere.

## How to get to it (user POV)

- Top bar → pending-review button (named, `aria-expanded`) → a bangumi → keep/exclude → activate.
- `/#/bangumi` → card → `Edit Rule` → `Backfill Source`.
- `/#/bangumi` → card → `Torrents` → a row's `Download`, or tick rows (the header box ticks all) → `Batch Download`.

## Driving it with agent-browser

Preconditions:

- Pending review needs a feed whose analysis left a bangumi pending (an aggregate feed, or a feed added with review). Backfill needs a saved bangumi whose source feed has episodes it does not have yet: each one downloads to PikPak, so exclude all but one first.

- **Backfill (proved 2026-11-26).** Card → `Backfill Source`: `POST /api/v1/bangumi/<id>/backfill-source` 200. With every episode downloaded or excluded it adds nothing (torrent counts unchanged, no `Adding download to PikPak`).
- **Re-download a disabled bangumi (proved 2026-11-26, API).** `DELETE /api/v1/bangumi/disable/<id>?file=false`, then `POST /api/v1/bangumi/torrent/download?torrent_id=<id>` → 400 `... is disabled. Enable it before re-downloading its torrents.`, no PikPak call. Enable it again afterwards.
- **Re-download from the Torrents list with PikPak (item 22, 2026-12-05; FakeDrive fixture, not the dev stack).** Not driven on the dev stack: the item forbade real PikPak. Proved instead on the real FastAPI routes and built WebUI over a fresh Alembic SQLite with FakeDrive and no scheduler (`/private/tmp/ab-modernize/arena-core/manual-redownload-wake/ui/run-server.sh`, `serve.py`), desktop 1280 and mobile 390. Four rows on old `error` tasks → header box → `Batch Download` → `4 of 4 accepted for download`; the first send reached the drive 1.1 s after the click (1.0 s of it the fixture's simulated PikPak latency), each row went `queued` → `running` in its own `a/<attempt id>`, a row the fixture made PikPak reject stayed `queued`, and a waiting row of another card was not sent. One row's `Download` → `Queued <name>; sending it to PikPak now.` A card disabled from another tab while its list was open → `0 of 1 accepted for download, 1 failed: <title> is disabled...`, and the row then reads `missing`. A batch that ticked a row already `running` sent it no second time. On the dev stack, check the same with one episode: `[inbox] attempt <n> of torrent <id>: submitting` within seconds of the click and no `[rss_refresh]` run before it.
- **Activate pending (proved 2026-11-26).** A bangumi turns pending when an RSS refresh finds a new show whose torrents all match a global rule. Use a Mikan search feed whose titles all contain `简` (dev global filter has `简`), narrowed to one show so the refresh makes few Mikan calls, e.g. `https://mikanani.me/RSS/Search?searchstr=%E5%83%B5%E5%B0%B8%E6%90%9C%E5%AF%BB%E4%B8%AD+%E7%AE%80%E6%97%A5` (7 items). Add it as aggregate (`$S/api.sh "$RUN" POST /api/v1/rss/add '{"url":"<feed>","name":"verify-pending","aggregate":true,"parser":"mikan"}'`), then `/#/rss` row menu → `Refresh`. Log: `[pipeline] created pending review for globally filtered item`, no `Adding download`. The top bar shows `1 bangumi pending review`; click it, click the bangumi row (`Matched filters:简`). The preview loads the show's whole source feed (traditional-subtitle releases are kept): exclude all but one with `find text "<name>" click`, tick the bangumi's checkbox (`Apply & Activate` stays disabled until then), click `Apply & Activate`. `POST /api/v1/bangumi/<id>/activate` 200, `pending_review=0`, one `Download added` under `Bangumi-dev/<title>/Season 1`, the rest `excluded`.

## Gotchas

- Activate and backfill download real files. Keep one episode.
- These paths take the bangumi lock, so a disable or delete with files started meanwhile waits for them.
