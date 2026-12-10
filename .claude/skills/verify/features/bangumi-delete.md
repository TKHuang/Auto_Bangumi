# Delete or disable a bangumi, delete an RSS

A user deletes or disables one or several bangumi, or deletes RSS feeds, and chooses whether to delete files. AB removes (or greys out) the bangumi, and with files deletes exactly the PikPak tasks and files that bangumi owns.

## Sub-features

- `delete-keep-files` removes the rule but keeps PikPak files (`file=false`). It takes no lock and never calls PikPak.
- `delete-with-files` also deletes the PikPak tasks and files (`file=true`). It waits for the bangumi lock first (at most one in-flight submit).
- `disable` sets `bangumi.deleted=1` and keeps the torrent rows. With `file=true` it still deletes the PikPak files and answers `Delete rule and torrents for <title>`. The card stays on `/#/bangumi`, grey and without the completion count (`get_listed`; only merge losers are hidden). Disabling a rule that is already disabled answers `<title> is already disabled` and touches nothing, even with `file=true`. A batch disable skips rows already disabled. `PATCH /api/v1/bangumi/update/{id}` ignores `deleted`.
- `enable` clicking a grey card opens `Enable Rule` / `Do you want to enable this rule?` → `Yes` (`PATCH /api/v1/bangumi/enable/{id}`, sets `deleted=0, active=1`). 409 with a toast when another enabled rule holds the same series and subgroup (`<title> is already subscribed by another enabled rule.`) or the row is a merge loser.
- `batch` `/#/bangumi` → `Select` → cards → `Delete` / `Disable` → `Delete {count} bangumi?` / `Disable {count} bangumi?` with `Delete local files?` (`DELETE /api/v1/bangumi/delete` and `/disable`, ids in the JSON body).
- `rss-delete` `/#/rss` → row menu (`.i-mdi:dots-vertical`) → `Delete`, or tick rows → batch delete → `Delete feeds + files` / `Delete feeds only` (`DELETE /api/v1/rss/delete/{id}?file=`, `POST /api/v1/rss/delete/many?file=`). Cascades RSS → bangumi → torrents → orphan series. A deleted RSS must not come back in the list.

## How to get to it (user POV)

- HomePage (`/#/bangumi`) → bangumi card. The card opens the `Edit Rule` popup directly; `Edit Rule` is its title, not a button. → `Delete` → `Delete Local File?` → `Yes` (`file=true`) or `No` (`file=false`).
- Disable from the same popup is two clicks: the arrow opens a menu, picking `Disable` only relabels the left button, then click that button to get `Delete Local File?`.
- API, as the WebUI calls it: `DELETE /api/v1/bangumi/delete/{id}?file=true`.

## Driving it with agent-browser

Preconditions:

- A bangumi created by this run with one PikPak task (from `rss-subscribe.md`). Note its id (`$S/db.sh "select id from bangumi"`) and the task id from the `Download added` log line.

- **Delete through WebUI (proved).** `agent-browser find text "<title>" click` (the card has no accessible name), `agent-browser find role button click --name Delete`, check `Delete Local File?` is shown, then `agent-browser find role button click --name Yes`. The card disappears and the log shows `DELETE /api/v1/bangumi/delete/<id>?file=true` 200.
- **Delete through API.** `$S/api.sh "$RUN" DELETE "/api/v1/bangumi/delete/<id>?file=true"`. Response 200 with `Delete rule for <title>. Delete rule and torrents for <title>`. Without the second sentence, AB found no torrents it owns and deleted nothing in PikPak.
- **Disable keep-files, then enable (proved 2026-11-26).** In the popup: `agent-browser click '.delete-wrap .multi-select-trigger, .delete-wrap [class*=arrow], .delete-wrap button + *'` (the arrow, a `selector-warn` div; this exact list was driven), `agent-browser find text "Disable" click`, then `agent-browser find role button click --name Disable`, `Delete Local File?` → `No`. The English UI sends `DELETE /api/v1/bangumi/disable/<id>?file=false` (not `/delete/`); `$S/db.sh "select id, deleted from bangumi"` shows `1`, torrent count unchanged, no `Batch deleting`. Enable with `$S/api.sh "$RUN" PATCH /api/v1/bangumi/enable/<id>` → `deleted=0`.
- **Grey card, enable, 409 (proved 2026-11-26).** After the keep-files disable the card stays and is grey (`agent-browser eval "document.querySelectorAll('[class*=grayscale]').length"` = 1), `GET /api/v1/bangumi/get/all` gives it `completed_count: null`. Click it (`agent-browser click '[class*=grayscale]'`), `Enable Rule`, `snapshot -i`, click `Yes` → `PATCH /api/v1/bangumi/enable/<id>` 200, `deleted=0 active=1`. For the 409: disable again, add the same feed and exclude every episode (no download), `Subscribe`; a second bangumi with the same `series_id` and `mikan_subgroup_id` exists. Click the grey card → `Yes` → `PATCH ... 409`, toast `... is already subscribed by another enabled rule.`, DB unchanged, no traceback.
- **Batch disable with files skips grey cards (proved 2026-11-26).** `Select` → `All` → `Disable` → `Disable 2 bangumi?` / `Delete local files?` → `Yes`. `DELETE /api/v1/bangumi/disable?file=true` 200 and no `Batch deleting` for the grey card's task.
- **RSS delete (proved 2026-11-26, `Delete feeds only`).** `agent-browser click '.i-mdi\:dots-vertical'`, `find text "Delete" click`, then `Delete feeds + files` or `Delete feeds only`. Log `DELETE /api/v1/rss/delete/<rss_id>?file=...` 200; the table row (`cell "<name>"`) is gone at once and after a reload. Count rows, not text: the closing confirm dialog still holds the name for a moment.
- **Proof.** The log shows `Batch deleting 1 offline tasks (delete_files=True)` and the DEBUG line `Delete tasks request: ... params={'task_ids': '<task id>', 'delete_files': 'true'}` with the id the subscribe created, then possibly `Deleted lingering cloud entry...` or `Deleted entire save_path for torrent <hash>: Bangumi-dev/...`. No `Batch task deletion failed`, `Delete tasks returned status`, or `Failed to delete torrent files for RSS`. `$S/db.sh "select (select count(*) from bangumi) b, (select count(*) from torrent) t, (select count(*) from series) s, (select count(*) from rssitem) r"`. The series the run created is gone too when no other bangumi uses it.

- **No empty folder left (proved 2026-11-26, run `20261126-231429-empty-folder-cleanup`).** After a WebUI delete with files the log shows `[PikPak] Trashed empty folder: /Bangumi-dev/<title>/Season 1` and then `.../<title>`. List `Bangumi-dev` read-only (see SKILL.md, "check folders in Bangumi-dev without AB") before and after: only the run's own Season and series folders are gone. A folder still holding anything, a download in progress included, is kept with `[PikPak] Keeping folder that is not empty`. The base `Bangumi-dev` itself is never trashed.

## Gotchas

- The task id in `Delete tasks request` must match the id this run created. Any other id means AB is about to delete a task it does not own (possibly production). Stop and report. On 2026-11-26 a delete also removed an older dev task of the same hash in another folder and trashed its file (PikPak matches tasks by hash across the account, which production shares). Since `3baec2e4` such a task is kept and the log says `Keeping task <id> of <hash>: its file is outside the tracked folder` (proved 2026-11-26, run `20261126-175558-scoped-delete`: a second task of the subscribed hash was added into `/Bangumi-dev/verify-other-copy` with pikpakapi `offline_download` and the saved dev token, never a login; the WebUI delete removed only the subscribed task and its file, the other file stayed untrashed; then that task and folder were removed by hand). A file PikPak cannot find answers `PikpakException('File or folder is not found')`; a throttled read is retried and any other read error keeps the task.
- The route returns 200 even when PikPak deletion fails. Only the log shows `Batch task deletion failed`, or the warning `Delete tasks returned status <code>` (non-200, not raised).
- `Disable` in the popup menu is a `.multi-select-item` `div` behind the unnamed arrow button, so `find role button` cannot reach it; click it by text.
- Delete the RSS separately when you deleted only the bangumi: `DELETE /api/v1/rss/delete/<rss_id>?file=false`.
- PikPak's listing lags a trash by a few seconds (2026-11-26: two of seven trashed folders were still listed right after). Read the folder list again after about 10 s before calling a cleanup failed.
