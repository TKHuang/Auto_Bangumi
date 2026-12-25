---
name: torrent-rename
description: Model-check (TLA+) a torrent's rename_status / renamed_at and its file name while the rename job runs and the user edits the rule, re-renames, or retries a conflict. Use before and after changing services/renamer.py, scheduler/jobs/rename.py, concurrency/rename_lock.py, services/bangumi_rules.py _update_rule / retrigger_rename, or repositories/torrent.py clear_rename_status / _unrenamed_base_stmt / rename conflict methods.
---

# Torrent rename status (TLA+)

A torrent marked renamed (`rename_status=DONE`, `renamed_at` set) is never renamed again. So a DONE row must name its file for the rule as it is now. This model checks that through every order of the rename job and the user's edits.

The model is the qBittorrent path. With PikPak the rename job runs the file ledger instead (`ledger_tick`, `docs/agents/episode-versions.md`): the renamer never runs and the adapter's `torrents_rename_file` refuses, and a torrent is marked DONE only in the turn that ends an op of its attempt, once no PLACE or REPLACE of the attempt is unfinished and no video of it is left in the inbox. The `file-ledger` skill's `LedgerPlace` (`DoneOnlyCommitted`) and `LedgerDone` models check that rule.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `DoneNamedForTitle` | A torrent marked renamed has its file named for the current title and season. | The media library shows files under an old name, and nothing renames them. |
| `DoneNamedForEpisode` | A torrent marked renamed has its file named with the current episode offset. | Files keep the wrong episode number after you fix the offset. |

## Run

```sh
scripts/formal/check.sh torrent-rename
```

About 3 seconds. Exit 0 means every rule ended as `model/TorrentRename.expected` says. Read every result with the `/statechart` skill: give it `model/TorrentRename.tla`, `model/chart/TorrentRename.cfg` and `model/view.mjs`.

## Known findings (current code)

None. The offset finding (`DoneNamedForEpisode`) was fixed: `_update_rule` now clears the rename status when the title, season or offset changes, and `OffsetEditClears = TRUE`.

## What the model covers

| Model action | Code |
|---|---|
| `JobStarts` | `scheduler/jobs/rename.py` `rename_job`: `try_acquire_rename_lock` (skip when held); `repositories/torrent.py` `_unrenamed_base_stmt` |
| `JobRenames` | `services/renamer.py` `_rename_torrent_files` -> `torrents_rename_file` -> `RenameOutcome` OK / CONFLICT / ERROR |
| `JobCommits` | `renamer.py` `_rename`: OK -> DONE + `renamed_at`; CONFLICT -> CONFLICT; any other failure -> ERROR + `rename_error` (still picked up by `_unrenamed_base_stmt`, so retried every tick) |
| (episode slots) | `renamer._plan_versions` -> `episode_slots.SlotPlanner`: a held release (`HOLD`) is written as CONFLICT, a standby, deferred or swap release (`STANDBY`, `DEFER`, `SWAP`) writes nothing; the swap marks its release DONE in `old_retired`, in the commit that records its file under the official name (`version_swap._old_retired`, under the rename lock). None of these marks a row DONE before its file holds the name, so the rules are unchanged; the swap itself is the `version-swap` model. |
| `EditSaves` (`EditTakesRenameLock`, `OffsetEditClears`) | `services/bangumi_rules.py` `_update_rule`, the qBittorrent branch: `rename_lock_guard` (409 when held), `rename_fields_changed`, `clear_rename_status` + commit. The file ledger's branch (`_save_ledger_rule`) takes no rename lock and renames nothing. |
| `UserReads/Renames/Commits/Releases` | `RenamerService.rename_bangumi` called from `_update_rule` (qBittorrent) under the rename lock |
| `Retrigger` | `bangumi_rules.py` `retrigger_rename` (`rename_bangumi(retrigger=True)` under the rename lock) |
| `RetryConflict` | `api/v1/bangumi.py` `retry_rename_conflict` -> `clear_rename_conflict` (a CONFLICT or ERROR row back to PENDING) |

Sync commit: `17c894dd460f03c69f7f359b89365792731db3c8` (2026-12-10).

## Does my change touch this?

```sh
git diff --stat 17c894dd460f03c69f7f359b89365792731db3c8 -- \
  backend/src/module/services/renamer.py backend/src/module/scheduler/jobs/rename.py \
  backend/src/module/concurrency/rename_lock.py backend/src/module/services/bangumi_rules.py \
  backend/src/module/api/v1/bangumi.py \
  backend/src/module/repositories/torrent.py
```

Look for writes of `rename_status` or `renamed_at`, which paths take the rename lock, and which field changes clear the rename status.

## Keeping the model true

- The title stands for title and season, because both name the file the same way. A new field that changes the file name (for example the year in the folder) needs its own variable and rule like `offset`.
- `OffsetEditClears = TRUE` mirrors `rename_fields_changed` including `"offset" in columns`. If that check ever drops the offset, set it to `FALSE` and expect `DoneNamedForEpisode` to fail.
- A rule that newly fails is a bug until shown otherwise: read the path with `/statechart`, then replay it with `update_rule` and a mocked downloader on a test database. Never weaken a rule.
- After you confirm the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

One torrent with one file; subtitles; the move into the season folder that `rename_bangumi` does first; inactive or deleted bangumi (the job skips them); qBittorrent vs. PikPak differences in `torrents_rename_file`.
