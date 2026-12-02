---
name: torrent-download-locks
description: Model-check (TLA+) the race between the scheduled RSS refresh submitting torrents and the WebUI disabling, deleting with files, enabling, or undoing a merge of the same bangumi. Use before and after changing scheduler/jobs/rss_refresh.py _trigger_downloads/_submit_one, concurrency/mutation.py, services/bangumi_rules.py disable/delete, services/bangumi_merge.py merge/undo, api/v1/merge.py, repositories/torrent.py downloadable_with_owner / mark_downloaded_if_downloadable / owned rows, or anything that moves torrent rows between bangumi.
---

# Torrent download vs. disable, delete and undo (TLA+)

The refresh submits one torrent at a time, each in the downloader lane and its own queue turns (`docs/agents/locks.md`, "A loop of submits"; the model's per-bangumi lock is a weaker stand-in for the lane). This model checks every order of those steps against the WebUI requests that touch the same rows.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `NoTaskAfterDeleteWithFiles` | After you disable or delete a bangumi and its files, the downloader holds no task of that bangumi. | A deleted show keeps downloading into the cloud drive. |
| `TaskRecordedWhereItIs` | AutoBangumi knows where each task's files are: the folder it recorded (`pikpak_cloud_path`), or, for a row not recorded yet, the folder its bangumi submits to. | Rename, status, PikPak move and delete look in the wrong folder; PikPak delete then keeps the task as "elsewhere". |

## Run

```sh
scripts/formal/check.sh torrent-download-locks
```

About 10 seconds. It runs TLC once per rule and config and compares with the `.expected` files. Exit 0 means every rule ended as expected, including the known findings below. The script downloads the pinned TLC jar (v1.7.4, checksum in the script) on first use and needs Java 11+.

Two configs in `model/`:

- `TorrentDownload.cfg`: refresh, disable/delete with files, disable keeping files, enable. Both rules hold. This is the config that catches a broken lock.
- `TorrentDownload_undo.cfg`: the same plus the merge undo. Both rules hold.

Read every result with the `/statechart` skill: give it `model/TorrentDownload.tla`, a config from `model/chart/`, and `model/view.mjs`. It prints the shortest path to each broken rule in the WebUI's words and draws the flow. Run it on `chart/TorrentDownload.cfg` (the normal flow, all rules hold) and `chart/TorrentDownload_undo.cfg` (bug paths).

## Known findings (current code)

None. Both earlier findings came from the merge undo and were replayed against the real code with a fake downloader that pauses inside `add_torrents`:

1. `NoTaskAfterDeleteWithFiles`: the undo took no lock, so it moved a row back to the loser while the refresh submitted it for the winner, and a delete with files on the loser missed the task. `undo_and_commit` now holds both bangumi's locks.
2. `TaskRecordedWhereItIs`: a refresh submit for the winner whose record write fails (`database is locked`), then an undo, left the row under the loser with no folder while its task sat in the winner's folder; the loser's next submit recorded the loser's folder. Two changes, each needed (the checker fails with either alone): the undo names the winner's folder on a moved row that is not downloaded and has no `pikpak_cloud_path` (`UndoRecordsWinnerFolder`), and the refresh asks `held_hashes` for a row that names another folder than its bangumi's: held -> record that folder without a submit; not held -> clear the folder in its own commit, then submit (`RefreshChecksHeld`, `_settle_other_folder`).

## What the model covers

| Model action | Code |
|---|---|
| `RefreshPicks` | `scheduler/jobs/rss_refresh.py` `_trigger_downloads`: `get_downloadable()` outside any lock |
| `RefreshLocks` (`RefreshHoldsLock`) | `rss_refresh.py` `async with downloader_lane(), serialized(session)` around `_submit_one` (round 4: the downloader lane, `concurrency/mutation.py`, held from the read through the record; the queue is handed back while the downloader answers; the model's per-bangumi lock is a weaker stand-in, so what holds for it holds for the lane) |
| `RefreshReads` | `repositories/torrent.py` `downloadable_with_owner` (owner, `_waits_for_downloader`, `_subscribable`) |
| `RefreshAdopts` / `RefreshClearsFolder` (`RefreshChecksHeld`) | `rss_refresh.py` `_settle_other_folder`: `held_hashes`; held -> `_record_submitted` with the named folder; not held -> `clear_location_if_downloadable` + commit |
| `RefreshSubmits` | `services/download_submit.py` `submit` -> `add_torrents` (a held hash keeps its task) |
| `RefreshRecords` | `rss_refresh.py` `_record_submitted` -> `mark_downloaded_if_downloadable` (id, hash and bangumi must match; the write may fail) |
| `DwfLocks/Reads/Deletes/Commits` (`DisableWithFilesTakesLock`) | `services/bangumi_rules.py` `disable_rule` / `_disable_rule` (and `delete_rule`): `serialized(session)` (every disable now; the model keeps the old choice of no lock for keep-files, a superset of what the code does), `owned_hashes` (every visible row), `torrents_delete`, `deleted=True` |
| `DisableKeepingFiles` | `_disable_rule` with `delete_files=False`, one commit (it waits in the queue too since wave 3 round 3; modeled without the lock, which allows more interleavings) |
| `Enable` | `bangumi_rules.py` `enable_rule` (refuses a merged loser) |
| `Undo` (`UndoTakesLocks`, `UndoInScope`, `UndoRecordsWinnerFolder`) | `services/bangumi_merge.py` `undo_and_commit` (one queue turn from its reads through its commit) -> `BangumiMergeService.undo` (moves rows back, names the winner's folder on unrecorded ones, restores the loser's flags from the snapshot), called by `api/v1/merge.py` `undo_merge` |

Sync commit: `51503c70719256dc3625bb997609326f8b3ca03c` (2026-11-27). The model describes the code listed above at that commit. Wave 3 round 3 (2026-12-02) replaced the per-bangumi locks with the one change queue (`mutation()`); the model's locks are a weaker version of it, so its passing rules still hold. Round 4 (2026-12-02) moved every downloader change into `downloader_lane()`: one lane from the read that decides through the record, the queue handed back for each downloader call, and the cards it works on marked busy so another change of them waits (`serialized(..., cards=)`). Torrent rows that stand for tasks move only inside the lane (merge, undo, rename, delete, submit), so the lane plays the model's lock; the per-bangumi lock is still the weaker stand-in. A recreate deletes the old tasks before it deletes the old rows, and keeps both when the downloader does not confirm (`RecreateRefused`, 502).

## Does my change touch this?

```sh
git diff --stat 51503c70719256dc3625bb997609326f8b3ca03c -- \
  backend/src/module/scheduler/jobs/rss_refresh.py backend/src/module/concurrency/mutation.py \
  backend/src/module/services/bangumi_rules.py backend/src/module/services/bangumi_merge.py \
  backend/src/module/api/v1/merge.py backend/src/module/repositories/torrent.py \
  backend/src/module/services/download_submit.py
```

If it lists files, reread the functions in the table and check that each action still does what the model says. Look first at which lock each path takes, what it rereads inside the lock, and what the record write matches on.

## Keeping the model true

- A constant stands for each lock choice in the code. If your change adds, drops, or moves a lock, set the constant in both configs in `model/` and in `model/chart/`, then rerun. If the code now does something no constant covers, edit the action and keep its comment pointing at the code.
- A rule that newly fails is a bug until shown otherwise. Read the path with `/statechart`, then replay it against the real code: a test with two sessions and a downloader that pauses in `add_torrents`, one step per action. If the replay does not fail, the model is wrong; fix the action, not the rule.
- Never weaken a rule or delete it to get a pass. Change an `.expected` line only when the code changed on purpose and you replayed the new result.
- After you confirm that the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

One or two torrent rows; one refresh; one WebUI request at a time. Not modeled: moves by a title, season or year change (`update_rule`), `redownload_torrent`, the RSS recreate in `collector.subscribe`, shared hashes owned by two bangumi, PikPak's own retries, and qBittorrent (it ignores `tracked`, so the folder finding was PikPak only). Folders are one per bangumi; same-series bangumi share a folder in the real code.
