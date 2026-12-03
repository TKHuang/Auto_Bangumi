---
name: file-ledger
description: Model-check (TLA+) one download attempt of the file ledger from its submit to a complete inventory (LedgerInventory), with a crash after any step, a send whose outcome is unknown, a drive that leaves files out of a listing it calls complete, a task list that lags, a manifest that may never be fetched, recorded files that leave the folder, and the owner dropping files (named like the torrent's) and downloads into the attempt's inbox folder. Use before and after changing services/inbox.py (submit, _send, _submit, _record_task, recover_submitting, _recover_unsent, _recover_sent, _check_download, _root, _inventory, _settle, confirm_seen_files), CloudDrive.submit / SubmitRefused, services/torrent_manifest.py, domain/file_classify.py match_manifest, or repositories/ledger.py set_attempt_folder / finished_tasks_of_hash / record_file / settle_file_kind.
---

# File ledger: one attempt's inventory (TLA+)

An attempt downloads into its own inbox folder `a/<attempt id>`, and the ledger records only the files its hash-checked `.torrent` manifest names. The model checks every order of submit steps, crashes, late task listings, partial listings, owner files and owner downloads against the rules below. U4 and U5 add `LedgerSwap` and `LedgerReject` beside it.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `CompleteImpliesManifest` | A complete attempt has its manifest, and every required entry (video, unknown) is a ledger file that was really in the folder when it completed. | An episode counts as downloaded with a file missing (#5), or one deleted since it was recorded. |
| `ForeignNeverLedgered` | A file the owner put in the attempt's folder is never in the ledger, even one named like a file the torrent promises. | A later tidy or reject moves or trashes the owner's file (#1, #7). |
| `PartialListingNeverCompletes` | However the drive leaves files out of a listing, and whatever left the folder since, the attempt completes only while every required file is really there and recorded. | Same as the first rule, from PikPak's listing (#5). |
| `OneAttemptOneTask` | The task an attempt records is one it sent, and neither a crash nor a send of unknown outcome makes it send a second. | The ledger follows another attempt's files (#4), or two tasks download into one folder. |
| `RecordsOnlyAfterSend` | Recovery takes a task only once the attempt began a send of its own (`next_check_at` is set before every send). | Someone else's download is taken for the attempt's. |
| `NeverComplete`, `NeverRecovered`, `NeverOwnerProblem`, `NeverFailed` | Witnesses: they fail when completion, a recovery, the owner problem and a failed attempt are reachable. | A rule that passes only because nothing happens. |

## Run

```sh
scripts/formal/check.sh file-ledger
```

About 50 seconds. Configs in `model/`:

| Config | What it is | Expected |
|---|---|---|
| `Inventory.cfg` | `InboxService` as written: unknown send outcomes, PikPak's lag and partial listings, crashes, files leaving, owner files named like the torrent's. No assumption that a sent task is listed before the cooldown ends | every rule passes, witnesses fail |
| `OwnerTasks.cfg` | the same, and the owner may add a download into `a/<id>/` | `OneAttemptOneTask` fails (known finding 1) |
| `NoTriedCheck.cfg` | recovery without the "began a send" check | `OneAttemptOneTask`, `RecordsOnlyAfterSend` fail |
| `OldResend.cfg` | U3 round 1: a send of unknown outcome sent again into its folder (at once after forgetting an old task, or after the cooldown) | `OneAttemptOneTask` fails |
| `OldEvidence.cfg` | U3 round 1: a recorded file counts though it left the folder | `CompleteImpliesManifest`, `PartialListingNeverCompletes` fail |
| `NoRootScope.cfg` | the whole folder matched against the manifest, not the task's root | `ForeignNeverLedgered` and both completion rules fail |
| `OldListing.cfg` | the renamer before U3: one listing is the download | `CompleteImpliesManifest`, `ForeignNeverLedgered`, `PartialListingNeverCompletes` fail |
| `OldRecover.cfg` | a crashed submit found again by hash (`tasks.file_id_for`) | `OneAttemptOneTask`, `RecordsOnlyAfterSend` fail |

## Known findings (current code)

1. `OwnerTasks.cfg` `OneAttemptOneTask`: a send began (the sentinel is committed; the call may never have run, or raised with the outcome unknown), then the owner adds a download into the attempt's own `a/<id>/` folder before recovery runs. The task list cannot tell that task from the attempt's own, so recovery records it. The other rules still pass in that config: nothing the manifest does not name is recorded, and the attempt completes only on its manifest, so the harm is an attempt following a download the owner started inside AutoBangumi's private inbox folder. Accepted for U3.

Fixed by the model:

- TLC's first `OneAttemptOneTask` trace was a crash after the folder was listed and before any send, then someone else's download in the folder; recovery took it. Recovery now leaves a task to the owner when the attempt began no send (`next_check_at` NULL) or the drive said it made none. Regression: `test_inbox_recovery.py::test_a_task_in_the_folder_before_any_send_is_never_taken`.
- U3 round 1 relied on `CooldownCoversLag` (a sent task is listed in its folder before the 10 minute cooldown ends). The review showed it false: a slow torrent's root file is not in the folder yet, and a phantom submit was sent again at once after forgetting an old task. A send of unknown outcome is now never repeated into its folder (`OldResend.cfg` shows the old trace); recovery fails the attempt after `SUBMIT_PATIENCE` instead. Regressions: `test_u3_review_round1.py::TestP1_01*`, `TestP1_02*`.
- U3 round 1 counted a recorded file that had left the folder (`OldEvidence.cfg`); the inventory now needs this run's walk or a `stat` under the root. Regression: `TestP1_05*`.
- A file named like a manifest entry outside the task's root was claimed (`NoRootScope.cfg`); the inventory now matches only the root's subtree. Regression: `TestP1_07*`.

## What the model covers

| Model action | Code (`backend/src/module/services/inbox.py`) |
|---|---|
| `MakeFolder` | `submit` / `_make_folder`: `ensure_folder(<inbox>/a)`, `create_child_folder(a, id)`, `set_attempt_folder` |
| `Send` | `_send`: `next_check_at = now + RESUBMIT_COOLDOWN` and `submit=sending` committed, then `drive.submit` returns a task |
| `SendUncertain` | `_submit`: `drive.submit` raised a `DriveError` that is not `SubmitRefused` (`submit=uncertain`), or a crash between the sentinel and the call |
| `SendRefused` | `_submit`: `SubmitRefused('throttled')` (`submit=not_sent`). `duplicate` forgets only `finished_tasks_of_hash` and sends once more; `rejected` fails the attempt (not modelled: neither sends twice into the folder) |
| `RecordReturned` | `_record_task` with the task the submit returned |
| `Crash` | any await: what the submit returned is lost |
| `Recover` | `recover_submitting`: `_recover_unsent` (no send begun or `not_sent`: a listed task or file -> `unmatched_files`; none -> `_send` into an empty folder once `next_check_at` passed) or `_recover_sent` (one task -> recorded; two, or none after `SUBMIT_PATIENCE` -> `failed`). The model fails it at any time, a superset of the patience |
| `StartInventory` | `_check_download` -> `inventorying` (the code waits for a live complete root file in the folder or a finished task; the model allows it at any time, a superset) |
| `Inventory` | `_inventory` + `_settle`: `walk`, `_root` (the task's root and its subtree), `match_manifest`, `record_file` only for matched complete files under the root; a recorded file counts from the walk or a `stat` under the root; `complete` only on an exhaustive walk with every required entry counted and a video |
| `Leave` | the owner or another program deletes, trashes or moves out a file that arrived |
| `Cooled` | `RESUBMIT_COOLDOWN` (10 minutes) passes, with no promise about the task list |
| `Fetch` | `_ensure_manifest` -> `fetch_manifest` + `save_fetched` |

Sync commit: `67aeb311` (2026-12-03).

## Does my change touch this?

```sh
git diff --stat 67aeb311 -- backend/src/module/services/inbox.py backend/src/module/services/torrent_manifest.py \
  backend/src/module/domain/file_classify.py backend/src/module/repositories/ledger.py
```

If it lists files, reread the functions in the table and check each action still does what the model says.

## Keeping the model true

- A constant stands for each choice the code made (`OldListing`, `OldRecover`, `ResendUncertain`, `OldEvidence`, `ScopeToRoot`, `RecoverChecksTried`) or an environment it allows (`OwnerTasks`). If your change adds or drops one, add a constant and a config, then rerun.
- A rule that newly fails is a bug until shown otherwise. Replay the trace against the real code with `FakeDrive` (`tests/inbox_helpers.py`, `crash_after`, `omit`, `stale_tasks`); if the replay does not fail, fix the action, not the rule.
- Never weaken a rule to get a pass. Change an `.expected` line only when the code changed on purpose and you replayed the new result.

## Not covered

One attempt and one manifest; files that U4 moves out on purpose; the owner's "these are all" (`confirm_seen_files`), which writes an `owner_confirmed` manifest from a full listing of the root (`test_u3_review_round1.py::TestP1_08*`); the empty-folder check (`check_empty_inbox_folder`, read-only); a folder moved out of `<inbox>/a`, task errors, a root outside the folder and a finished task's root gone (all fail the attempt, `TestP1_03*`, `TestP1_04*`, `TestP1_09*`); a running folder task held for its optional files and size (`TestP1_07*`).
