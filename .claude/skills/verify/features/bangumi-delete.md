# Delete or disable a bangumi, delete an RSS

With files, a delete trashes exactly the PikPak files the ledger recorded for that bangumi, by file ID. A download still running may have none recorded, and a file the ledger does not hold stays.

Entry points:

- `/#/bangumi` → card (it opens the `Edit Rule` popup directly) → `Delete` → `Delete Local File?` → `Yes` (`file=true`) or `No`.
- `/#/bangumi` → `Select` → cards → `Delete` / `Disable`.
- A grey (disabled) card → `Enable Rule` → `Yes`.
- `/#/rss` → row menu (`.i-mdi:dots-vertical`) → `Delete`, or tick rows → `Delete` → `Delete feeds + files` / `Delete feeds only`.

## Driving it with agent-browser

Precondition: a bangumi created by this run with one finished PikPak download (`rss-subscribe.md`, `rename.md`). Note its id and its files: `$S/db.sh "select id, file_id, attempt_id, placement from cloud_file"`.

- **Delete.** `agent-browser find text "<title>" click` (the card has no accessible name), then `Delete`, `Yes`. Through the API, send `shown` (see SKILL.md, Cleanup). The answer ends `Delete rule and torrents for <title>`; without that sentence AB found no torrents it owns and deleted nothing in PikPak.
- **Proof.** The log shows `[removal] purge of N torrents: done`. The same `cloud_file` query shows `trash` for this run's files and no change to any other row. The bangumi, torrent and rssitem rows are gone, and the series too when no other bangumi uses it.
- **Disable keeping files.** In the popup the arrow beside `Delete` is an unnamed `div`: click `.delete-wrap .selector-warn`, then `agent-browser find text "Disable" click` (a `div`, so `find role button` cannot reach it). That only relabels the left button; click it by name to get `Delete Local File?` → `No`. The request must be `/disable/`, not `/delete/`; the torrent rows stay and no `[removal] purge` runs.
- **Grey card, enable, 409.** The disabled card stays, grey (`[class*=grayscale]`) and without a count. Enable it. For the 409, a second card of the same show and subtitle group must exist: the toast names it and the DB does not change.
- **Batch disable with files** skips cards already disabled and leaves their files.
- **RSS delete.** The dialog lists the bangumi that go with the feed. The table row (`cell "<name>"`) is gone at once and after a reload. Count rows, not text: the closing dialog still holds the name for a moment.

## Gotchas

- If a delete touches a file or task this run did not create (possibly production's), stop and report. PikPak finds tasks by hash across the whole account, which production shares.
- Nothing trashes the emptied Season or show folder after a delete; only a card edit that moved the files cleans up its old folders.
- Delete the RSS separately when you deleted only the bangumi.
- PikPak's listing lags a trash by a few seconds. Read a folder again after about 10 s before calling a cleanup failed.
