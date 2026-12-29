---
name: torrent-rename
description: "Model-check (TLA+) a torrent's rename_status, renamed_at and file name while the qBittorrent rename job runs and the user edits the rule, re-renames or retries a conflict. Use before and after changing a file in its model/covers.txt, or any code that writes rename_status or renamed_at."
---

# Torrent rename status (TLA+)

This is the qBittorrent path. With PikPak the renamer never runs: the file ledger marks a torrent DONE, and the `file-ledger` skill's `LedgerPlace` (`DoneOnlyCommitted`) and `LedgerDone` models check that.

## Keeping the model true

- A new field that changes the file name (for example the year in the folder) needs its own variable and rule, like `offset`.
- After a change, check every write of `rename_status` or `renamed_at`, which paths take the rename lock, and which field changes clear the status.
- A rule that newly fails is a bug until shown otherwise: replay the path with `update_rule` and a mocked downloader on a test database.

## Not covered

- More than one torrent with one file.
- Episode slots (`HOLD`, `STANDBY`, `DEFER`, `SWAP`): none marks a row DONE before its file holds the name, so the rules are unchanged. The swap is the `version-swap` model.
- Subtitles.
- The move into the season folder that `rename_bangumi` does first.
- Inactive or deleted bangumi: the job skips them.
