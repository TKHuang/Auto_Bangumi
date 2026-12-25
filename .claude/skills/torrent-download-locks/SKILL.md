---
name: torrent-download-locks
description: Model-check (TLA+) the race between the scheduled RSS refresh submitting torrents and the WebUI disabling, deleting with files, enabling, or undoing a merge of the same bangumi; and (model-inbox) the PikPak inbox dispatch that the refresh and a re-download's wake share. Use before and after changing scheduler/jobs/rss_refresh.py _trigger_downloads/_submit_one/_submit_to_inbox/_still_downloadable/wake_inbox_dispatch, services/inbox.py submit's still_wanted / listed / owner_wants and _send / _submit / _requeue / _hold_asked, recover_submitting / _recover / _recover_unsent / _owner_wants, services/torrent_status.py _waiting, services/bangumi_download.py _queue_for_inbox / wait_for_inbox, services/pack_actions.py _redownload, concurrency/mutation.py, services/bangumi_rules.py disable/delete, services/bangumi_merge.py merge/undo, api/v1/merge.py, repositories/torrent.py downloadable_with_owner / sendable_with_owner / wanted_with_owner / get_sendable / requeue_unsent / mark_downloaded_if_downloadable / owned rows, repositories/ledger.py newest_attempts, or anything that moves torrent rows between bangumi.
---

# Torrent download vs. disable, delete and undo (TLA+)

The refresh submits one torrent at a time, each in the downloader lane and its own queue turns (`docs/agents/locks.md`, "A loop of submits"; the model's per-bangumi lock is a weaker stand-in for the lane). This model checks every order of those steps against the WebUI requests that touch the same rows.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `NoTaskAfterDeleteWithFiles` | After you disable or delete a bangumi and its files, the downloader holds no task of that bangumi. | A deleted show keeps downloading into the cloud drive. |
| `TaskRecordedWhereItIs` | AutoBangumi knows where each task's files are: the folder it recorded (`pikpak_cloud_path`), or, for a row not recorded yet, the folder its bangumi submits to. | Rename, status, PikPak move and delete look in the wrong folder; PikPak delete then keeps the task as "elsewhere". |
| `SendsOnlyWhatIsWanted` (`model-inbox/`) | With PikPak, an attempt starts only while the torrent still waits for the downloader, and the send goes out only while its card is enabled and it is neither excluded nor filtered out, whichever dispatch (the refresh or a re-download's wake) sends it. A change the owner saves before the send begins (while the folder is made, too) stops it; once the request is in flight it finishes. | A second inbox download of an episode the other dispatch just sent and the ledger completed, or a download of a card the owner disabled or filtered. |
| `WithdrawsOnlyWhatTheOwnerTurnedOff` (`model-inbox/`) | A send is withdrawn at its boundary only because the owner turned the row off, never because another dispatch already recorded the row downloaded for this very attempt. | A wanted episode never sent and marked downloaded. |
| `NeverResendsARefusal` (`model-inbox/`) | When the cloud refuses one dispatch's send, a dispatch that listed the row before that refusal does not send it again; the next refresh, or the owner's Download, does. | The same refused send repeated within milliseconds by the overlapping tick. |
| `UnsentRowWaits` (`model-inbox/`) | A row whose newest attempt failed before any task (refused or withdrawn) waits for the next dispatch and the Torrents list says `refused` or `queued`, never downloaded. The one exception is the next rule's row. | A refused episode that no refresh ever sends again. |
| `RefusedPackWaitsForOwner` (`model-inbox/`) | Once PikPak refused a collection the owner asked to download (`TorrentState.QUEUED`, set by Download), no refresh or recovery sends it again (a throttle too); the owner's next Download does. The row stays `downloaded` and the list says `refused`. A collection the owner never asked for, and every single torrent, waits and is sent again. | A whole pack the owner asked for once is sent again and again with nobody looking. |
| `QueueStartsANewAttempt` (`model-inbox/`) | The owner's Download (one row or Batch Download) that answered "queued" (200) is kept by a new attempt: the row is marked downloaded again only by an attempt that started after the queue, never by the one already live. A row whose attempt is live is refused 409 and nothing changes. | The request says queued while the dispatch, refused by `uq_attempt_live`, only marks the row downloaded again: nothing is sent and nothing says so (prod 2026-12-13, attempt 1041). |

## Run

```sh
scripts/formal/check.sh torrent-download-locks
```

About 20 seconds (`model/` and `model-inbox/`). It runs TLC once per rule and config and compares with the `.expected` files. Exit 0 means every rule ended as expected, including the known findings below. The script downloads the pinned TLC jar (v1.7.4, checksum in the script) on first use and needs Java 11+.

Two configs in `model/`:

- `TorrentDownload.cfg`: refresh, disable/delete with files, disable keeping files, enable. Both rules hold. This is the config that catches a broken lock.
- `TorrentDownload_undo.cfg`: the same plus the merge undo. Both rules hold.

`model-inbox/` (`InboxDispatch`, item 22) checks one PikPak row sent by two dispatches, the refresh and a re-download's wake, while the owner queues it again, disables or enables its card, excludes it or filters it out, and the ledger completes the attempt or the cloud refuses the send. Queue, prepare and the real send are separate steps: `List` (the pass lists the row and its newest attempt), `Create` (the attempt's queue turn, in the lane), `Prepare` (the folder, slow and out of the queue), `Send` (the queue turn that writes `sending`), `Answer` (the cloud's answer, then the lane is free), `Record`. `PrepareFails` (the folder or its listing failed) and a throttled `Answer` leave the attempt `stuck`: live, nothing sent. `recover_submitting` then holds the lane through `RecoverPrepare` (the folder or listing, and the cooldown, slow and out of the queue), `RecoverSend` (the queue turn that writes `sending`) and `RecoverAnswer`. `NeverSent`, `NeverResent`, `NeverRetriedAfterRefusal`, `NeverWithdrawn` and `NeverRecoverySent` are witnesses: a send, a second send, a refused row sent again by a later listing (the next refresh's fallback), a withdrawn send, and recovery's send of a stuck attempt are reachable.

| Config | What it is | Expected |
|---|---|---|
| `InboxDispatch.cfg` | the code as written: `submit` compares the newest attempt with the one listed (`Listed`) and asks `still_wanted` where it creates the attempt; `_send` asks `owner_wants` where the send begins, for the dispatch and for `recover_submitting` alike; an unsent failure of either requeues its row; the owner's Download refuses a row whose attempt is live (`QueueRefusesLive`) | the five rules pass |
| `OldRecovery.cfg` | `a443df59`: the dispatch as written, `recover_submitting` asking nothing and requeuing nothing | `SendsOnlyWhatIsWanted` fails (List, Create, PrepareFails, RecoverPrepare, Disable, RecoverSend: a disable saved while recovery makes the folder is sent); `UnsentRowWaits` fails (List, Create, PrepareFails, Record, RecoverPrepare, RecoverSend, RecoverAnswer refused: the row stays downloaded with no task) |
| `NoRecoveryRead.cfg` | the fix without recovery's owner read | `SendsOnlyWhatIsWanted` fails on the stuck path |
| `NoRecoveryRequeue.cfg` | the fix without recovery's requeue | `UnsentRowWaits` fails on the stuck path |
| `OldQueue.cfg` | before 2026-12-13: the owner's Download queues a row whose attempt is still live | `QueueStartsANewAttempt` fails (List, Create, Prepare, Send, Answer live, Record, Queue, Complete: the old attempt marks the queued row downloaded and nothing new is sent; a dispatch that lists the row, finds the attempt live in `Create` and only records it ends the same way) |
| `AttemptTurnOnly.cfg` | `ccdc5db5`: `still_wanted` only where the attempt is created | `SendsOnlyWhatIsWanted` fails (List, Create, Disable, Prepare, Send); `NeverResendsARefusal` fails (the wake sends, the tick lists, the cloud refuses, the tick sends); `UnsentRowWaits` fails (below) |
| `NoReadAtSend.cfg` | the fix without the send-boundary read | `SendsOnlyWhatIsWanted` fails on the folder path |
| `NoListedMark.cfg` | the fix without `Listed`, no owner edit | `NeverResendsARefusal` fails on the overlap path |
| `SendReadsRow.cfg` | the send boundary asking `still_wanted` again, downloaded flag included (rejected while fixing item 22) | `WithdrawsOnlyWhatTheOwnerTurnedOff` fails: a refused dispatch fetches the manifest out of the lane, the owner's Download starts the next attempt, the refused dispatch records the row downloaded for that live attempt, the new attempt withdraws itself |
| `NoRequeue.cfg` | the fix without `requeue_unsent` | `UnsentRowWaits` fails: the same path, then the new attempt is refused or withdrawn and the row stays downloaded with no task |
| `PreReadOnly.cfg` | `49bc13f8`: the dispatch decided on its read before the lane only | `SendsOnlyWhatIsWanted` fails: the refresh reads, the owner disables the card, the refresh sends; `NeverResendsARefusal` and `UnsentRowWaits` fail too |
| `OneRefresh.cfg` | the same with the refresh as the only dispatch | `SendsOnlyWhatIsWanted` fails on the same path: the window was there before the wake; `UnsentRowWaits` fails after its duplicate send of a completed row is refused; `NeverResendsARefusal` fails beside `recover_submitting` (the same code then): the owner queues the row while its attempt is stuck, the refresh lists it, recovery's send is refused, the refresh sends it again |
| `PreReadOverlap.cfg` | the read before the lane, the wake beside the refresh, no owner edit | `SendsOnlyWhatIsWanted` fails: the refresh sends, the wake reads, the ledger completes, the wake sends again |
| `PackResend.cfg` | the code as written, the row a collection (`IsPack`, `HoldsRefusedPack`) | the rules pass; the witness `NeverRefusedAskedPack` and `NeverRetriedAfterRefusal` fail |
| `OldPackResend.cfg` | `327f8def`: a refused download-again of a collection waits like any row | `RefusedPackWaitsForOwner` fails: the next dispatch or recovery sends it again |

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

`model-inbox/` (`InboxDispatch.tla`), synced with the item 22 release fix (`fix(ledger): Decide a PikPak send where it begins and leave a refusal to the next refresh`):

| Model action | Code |
|---|---|
| `List(d)` (`ListedMark`) | `rss_refresh.py` `_submit_to_inbox`: `get_downloadable` (the wake, `_send_woken`, only the ids `wake_inbox_dispatch` was given) and `LedgerRepository.newest_attempts` as `Listed`, then `_still_downloadable` (`sendable_with_owner`: `downloadable_with_owner` and `excludes_by_filter`) in its own queue turn, before the lane |
| `Create(d)` (`ReadInAttemptTurn`, `ListedMark`) | `services/inbox.py` `submit`: in `downloader_lane()`, the `_turn()` that compares `newest_attempts` with `listed`, calls `still_wanted` and then `create_attempt` (`uq_attempt_live`: none while one is live) |
| `Prepare(d)` | `submit`: `_make_folder` and `_folder_is_empty`, cloud calls out of the queue, still in the lane |
| `Send(d)` (`ReadAtSend`, `RequeueUnsent`) | `_send`: the `_turn()` that calls `owner_wants` (`_owner_wants`: `wanted_with_owner`, the downloaded flag left out) and either fails the attempt `withdrawn_before_send` and `_requeue`s the row, or writes the note `sending`; then `drive.submit` |
| `Answer(d)` (`RequeueUnsent`, `HoldsRefusedPack`) | `_submit`: a task, or `rejected` / a `duplicate` with nothing to forget fails the attempt `not_sent` and, for a dispatch's send, `_requeue`s the row; a `throttled` or unknown send keeps it live (`file-ledger` models those). For a collection the owner asked for (`_hold_asked`: the row is `QUEUED` and its manifest makes it a pack) a refusal, a throttle too, fails the attempt and marks the row `downloaded` instead. The lane is free after `submit`; `_ensure_manifest` runs out of it |
| `PrepareFails(d)` | `submit`: `_make_folder` or `_folder_is_empty` raised or found no empty folder; the attempt stays `submitting` with nothing sent, `submit` returns its ID, the lane is free (a throttled `Answer(d)` leaves it the same, `not_sent`) |
| `Record(d)` | `_submit_to_inbox`: `live_attempt` -> `_record_submitted` (`mark_downloaded_if_downloadable`) |
| `RecoverPrepare` | `ledger_tick` -> `InboxService.run_once` -> `recover_submitting` -> `_recover`: in `downloader_lane()`, `_make_folder` and `_folder_is_empty` (no folder recorded), or `_recover_unsent`'s `tasks_in`, `walk` and cooldown (a folder recorded, no send begun or `not_sent`) |
| `RecoverSend` (`RecoveryReadsOwner`) | `_send` with `partial(self._owner_wants, torrent_id)` (`wanted_with_owner` of the card that owns the row now): the same turn as `Send(d)`. A send of unknown outcome (`_recover_sent`) never reaches it |
| `RecoverAnswer` (`RecoveryRequeues`, `HoldsRefusedPack`) | `_submit` with `requeue=True`: a task, a refusal that fails the attempt and `_requeue`s its row (or holds it, as `Answer`), or a throttle (`stuck` again, the same attempt and folder) |
| `Queue` | `services/bangumi_download.py` `_queue_for_inbox`: refuses (409) a row with a live attempt (`LedgerRepository.live_attempt`, `QueueRefusesLive`; the other configs, older code, queue it), refuses a row its card's filter excludes, then `downloaded=False` and `TorrentState.QUEUED` only while `sendable_with_owner` takes it (else rollback, 400; `wait_for_inbox`), then `wake_inbox_dispatch`; a collection's row can be asked for while it waits, too (`IsPack`); `_redownload_owners` refuses a disabled card or an excluded row. A pack's download-again (`services/pack_actions.py` `_redownload`) gives up the live attempts, lifts the exclusion and calls `wait_for_inbox` in one turn, so it never queues beside a live attempt |
| `Disable`, `Enable`, `Drop`, `Keep` (`OwnerEdits`) | `bangumi_rules.py` disable keeping files and enable; a row excluded (`TorrentState.EXCLUDED`) or its card's filter edited |
| `Complete` | `InboxService` inventory: `complete` and `mark_downloaded_by_attempt` in one transaction |

The Torrents list (`services/torrent_status.py` `_waiting`) reads the same rule: a row `get_sendable` lists is `queued`, or `refused` (with the cloud's words) while its newest attempt failed `not_sent`. Below that rule the list reads the row's newest attempt (read once, before PikPak's task list): `submitting` is `queued`; `downloading` or `inventorying` is `downloading` unless the task list shows a task that is not broken; with no live attempt and no task, `done_since` decides `archived` or `missing`. The model has no Torrents list beyond `UnsentRowWaits`; `test_manual_redownload_wake.py` `TestTheTorrentsListNeverSaysMissingWhileARedownloadRuns` covers the rest.

`model-inbox/`'s recovery actions were added by the item 22 follow-up (2026-12-05, `fix(ledger): Ask the owner before recovery sends a PikPak attempt and requeue its refusal`).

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

For `model-inbox/`:

```sh
git diff --stat "$(git log -1 --format=%h -- .claude/skills/torrent-download-locks/model-inbox)" -- \
  backend/src/module/scheduler/jobs/rss_refresh.py backend/src/module/services/inbox.py \
  backend/src/module/services/bangumi_download.py backend/src/module/repositories/torrent.py
```

Look first at where the dispatch reads the row again before `create_attempt` and in the turn that writes `sending`, whether `_submit_to_inbox` passes `still_wanted`, `listed` and `owner_wants`, and whether the request, the dispatch and the Torrents list still share `sendable_with_owner` / `get_sendable`.

## Keeping the model true

- A constant stands for each lock choice in the code. If your change adds, drops, or moves a lock, set the constant in both configs in `model/` and in `model/chart/`, then rerun. If the code now does something no constant covers, edit the action and keep its comment pointing at the code.
- A rule that newly fails is a bug until shown otherwise. Read the path with `/statechart`, then replay it against the real code: a test with two sessions and a downloader that pauses in `add_torrents`, one step per action. If the replay does not fail, the model is wrong; fix the action, not the rule.
- Never weaken a rule or delete it to get a pass. Change an `.expected` line only when the code changed on purpose and you replayed the new result.
- After you confirm that the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

One or two torrent rows; one refresh; one WebUI request at a time. Not modeled: moves by a title, season or year change (`update_rule`), `redownload_torrent`, the RSS recreate in `collector.subscribe`, shared hashes owned by two bangumi, PikPak's own retries, and qBittorrent (it ignores `tracked`, so the folder finding was PikPak only). Folders are one per bangumi; same-series bangumi share a folder in the real code.

`model-inbox/`: the two other ways a send ends with no task of its own (`_record_task`: the drive answers a task outside the folder, or another attempt's) hold a collection the same way (`test_pack_actions.py`); `asked` is the durable `TorrentState.QUEUED`; one row and one card; no move of the row to another card; the wake's coalescing and a lost wake (a wake only starts dispatches, which the model lets run at any time; `test_manual_redownload_wake.py` covers the burst and the refresh that catches up); the early ledger ticks each row a wake sends asks for (`rename.wake_ledger_soon`: ticks only, which `file-ledger` lets run at any time; `TestARedownloadWakesTheLedgerEarly`); `recover_submitting`'s reads of the folder (a task or file in it, a send of unknown outcome) and its patience: `file-ledger` models them; here recovery only sends a stuck attempt, and every send it begins asks the owner. The owner's change saved while a send is at the cloud lets it finish: `RecoverSend` and `Send(d)` read only in their own turn. A refused row is sent again by a dispatch that lists it after the refusal (`NeverRetriedAfterRefusal` fails by design): the next refresh, or the owner's Download.
