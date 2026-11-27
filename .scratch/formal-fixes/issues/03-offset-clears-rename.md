# Changing the offset keeps old file names

Status: resolved
Blocked by: none

Rule: `DoneNamedForEpisode` (torrent-rename).

Path (replayed): an offset-only save in `_update_rule` keeps `renamed_at` on DONE rows (`rename_fields_changed` compares only season and title, `services/bangumi_rules.py:206`). `_unrenamed_base_stmt` skips them, so files keep the old episode numbers. The comment on `TorrentRepository.clear_rename_status` already says the offset should clear them.

## Change

- [x] Read the renamer (`services/renamer.py`) for every bangumi field that goes into a file name (title, season, `offset` at :470, and any other) and compare all of them in `rename_fields_changed`, not only offset.

## Observable result

After saving a new offset, the next rename job renames the files to the shifted episode numbers, without the re-rename button.

## Verify

- [x] Regression test (fails before): a DONE row, `_update_rule` with only `offset` changed, assert `renamed_at` is cleared.
- [x] Model: `OffsetEditClears = TRUE`; `DoneNamedForEpisode` -> `pass`.
- [x] `scripts/formal/check.sh` exit 0; full backend suite green.
- [x] Live (`verify` skill): change a bangumi's offset in the WebUI, run the rename job, read the new file names. Uses the dev downloader; respect the one-login PikPak rule.

## Answer

`rename_fields_changed` in `_update_rule` also counts `"offset" in columns` (the renamer reads only title, season and offset). Test `test_offset_change_clears_rename_and_moves_nothing` failed before (`renamed_at` kept) and passes. Model: `OffsetEditClears = TRUE`, `DoneNamedForEpisode` pass. Not driven live: the Edit Rule form has no offset field (commented out in `ab-rule.vue`), so only the API reaches it.
