# Manage RSS feeds

A user opens RSS Manager (`/#/rss`) and refreshes, edits, enables, disables or deletes feeds, one at a time or ticked in a batch. Pending-review counts show per feed.

## Sub-features

- `rss-list` lists feeds (`GET /api/v1/rss`). A reply sent before a delete never brings the deleted feed back (`store/rss.ts` `forgetDeleted`).
- `rss-refresh` row menu → `Refresh` (`POST /api/v1/rss/refresh/{id}`); `POST /api/v1/rss/refresh/all`.
- `rss-edit` row menu → `Edit` → `Edit RSS` → `Update` (`PATCH /api/v1/rss/update/{id}`).
- `rss-toggle` tick rows → `Enable` / `Disable` (`POST /api/v1/rss/enable/many`, `POST /api/v1/rss/disable/many`).
- `rss-delete` see `bangumi-delete.md` (`rss-delete`). A failed batch delete reads the list again silently: one error toast, not two.
- `rss-torrents` `GET /api/v1/rss/torrent`: saved rows joined with the downloader's live state; with the downloader unreachable each row is `downloader_unreachable` instead of a 500.

## How to get to it (user POV)

- Sidebar `RSS` → table. Row actions sit behind `.i-mdi:dots-vertical` (`Refresh`, `Recreate`, `Edit`, `Delete`). Ticking rows shows `Enable`, `Disable`, `Delete`.

## Driving it with agent-browser

Preconditions:

- A feed this run added (`rss-subscribe.md`). Source: `webui/src/pages/index/rss.vue`, `webui/src/store/rss.ts`, `backend/src/module/api/v1/rss.py`, `backend/src/module/services/rss_feeds.py`.

- **Refresh.** `agent-browser click '.i-mdi\:dots-vertical'` → `find text "Refresh" click`. Log `POST /api/v1/rss/refresh/<id>` 200. With every kept episode downloaded or excluded, no new `Adding download to PikPak` line.
- **Disable / enable.** Tick the row's checkbox (the one under `cell ""`, not the `columnheader` one) → `Disable`: `POST /api/v1/rss/disable/many` 200, `$S/db.sh "select id, enabled from rssitem"` shows `0`. The selection clears; tick again → `Enable` → `1`.
- **Edit.** Row menu → `Edit`, fill the `Optional` (Name) textbox, `Update`: `PATCH /api/v1/rss/update/<id>` 200, `rssitem.name` changes.
- Proved live 2026-11-26.

## Gotchas

- `Refresh` on a feed with new episodes downloads them to PikPak. Refresh only the feed this run created, after its bangumi keeps one episode.
