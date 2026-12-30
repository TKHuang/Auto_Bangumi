# Delete or disable a bangumi, delete an RSS

With files, a delete trashes exactly the PikPak files the ledger recorded for that bangumi, by file ID; a file the ledger does not hold stays. The card goes at once and its files follow, in the request or on the next ledger ticks. A download still running goes on without its card until PikPak finished it, and its files go then.

Entry points:

- `/#/bangumi` → card (it opens the `Edit Rule` popup directly) → `Delete` → `Delete Local File?` → `Yes` (`file=true`) or `No`.
- `/#/bangumi` → `Select` → cards → `Delete` / `Disable`.
- A grey (disabled) card → `Enable Rule` → `Yes`.
- `/#/rss` → row menu (`.i-mdi:dots-vertical`) → `Delete`, or tick rows → `Delete` → `Delete feeds + files` / `Delete feeds only`.

## Driving it with agent-browser

Precondition: a bangumi created by this run with one finished PikPak download (`rss-subscribe.md`, `rename.md`). Note its id and its files: `$S/db.sh "select id, file_id, attempt_id, placement from cloud_file"`.

- **Delete.** `agent-browser find text "<title>" click` (the card has no accessible name), then `Delete`, `Yes`. Through the API, send `shown` (see SKILL.md, Cleanup). The answer starts `Delete rule for <title>.` and goes on with `The downloads are removed.` or with what is still on its way out; with neither, AB found no downloads of it. While an unfinished op holds one of its files the answer is 409 `op_in_flight` and nothing changes.
- **Proof.** `$S/db.sh "select id, state from ledger_op where kind = 'purge'"` shows the newest one `committed`. The same `cloud_file` query shows `trash` for this run's files and no change to any other row. The bangumi, torrent and rssitem rows are gone, and the series too when no other bangumi uses it.
- **Disable keeping files.** In the popup the arrow beside `Delete` is an unnamed `div`: click `.delete-wrap .selector-warn`, then `agent-browser find text "Disable" click` (a `div`, so `find role button` cannot reach it). That only relabels the left button; click it by name to get `Delete Local File?` → `No`. The request must be `/disable/`, not `/delete/`; the torrent rows stay and no new purge op appears.
- **Grey card, enable, 409.** The disabled card stays, grey (`[class*=grayscale]`) and without a count. Enable it. For the 409, a second card of the same show and subtitle group must exist: the toast names it and the DB does not change.
- **Batch disable with files** skips cards already disabled and leaves their files. The torrent rows whose files went read `downloaded = 0`; enable the card and the next refresh sends them again.
- **RSS delete.** The dialog lists the bangumi that go with the feed. The table row (`cell "<name>"`) is gone at once and after a reload. Count rows, not text: the closing dialog still holds the name for a moment.

## Gotchas

- If a delete touches a file or task this run did not create (possibly production's), stop and report. PikPak finds tasks by hash across the whole account, which production shares.
- Nothing trashes the emptied Season or show folder after a delete; only a card edit that moved the files cleans up its old folders.
- Delete the RSS separately when you deleted only the bangumi.
- PikPak's listing lags a trash by a few seconds. Read a folder again after about 10 s before calling a cleanup failed.
