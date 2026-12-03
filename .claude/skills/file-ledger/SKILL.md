---
name: file-ledger
description: Model-check (TLA+) one download attempt of the file ledger from its submit to a complete inventory (LedgerInventory), with a crash after any step, a drive that leaves files out of a listing it calls complete, a task list that lags, a manifest that may never be fetched, and the owner dropping files and downloads into the attempt's inbox folder. Use before and after changing services/inbox.py (submit, _send, _record_task, recover_submitting, _recover_in_folder, _check_download, _inventory, _settle, confirm_seen_files), services/torrent_manifest.py, domain/file_classify.py match_manifest, or repositories/ledger.py set_attempt_folder / finished_tasks_of_hash / record_file.
---

# File ledger: one attempt's inventory (TLA+)

An attempt downloads into its own inbox folder `a/<attempt id>`, and the ledger records only the files its hash-checked `.torrent` manifest names. The model checks every order of submit steps, crashes, late task listings, partial listings, owner files and owner downloads against the rules below. U4 and U5 add `LedgerSwap` and `LedgerReject` beside it.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `CompleteImpliesManifest` | A complete attempt has its manifest, and every required entry (video, unknown) is a ledger file that is really in the folder. | An episode counts as downloaded with a file missing (#5). |
| `ForeignNeverLedgered` | A file the owner put in the attempt's folder is never in the ledger. | A later tidy or reject moves or trashes the owner's file (#1, #7). |
| `PartialListingNeverCompletes` | However the drive leaves files out of a listing, the attempt completes only once every required file is really there and recorded. | Same as the first rule, from PikPak's listing (#5). |
| `OneAttemptOneTask` | The task an attempt records is one it sent, and a crash never makes it send a second. | The ledger follows another attempt's files (#4), or two tasks download into one folder. |
| `RecordsOnlyAfterSend` | Recovery takes a task only once the attempt tried a send of its own (`next_check_at` is set before every send). | Someone else's download is taken for the attempt's. |
| `NeverComplete`, `NeverRecovered`, `NeverOwnerProblem` | Witnesses: they fail when completion, a recovery and the owner problem are reachable. | A rule that passes only because nothing happens. |

## Run

```sh
scripts/formal/check.sh file-ledger
```

About 25 seconds. Configs in `model/`:

| Config | What it is | Expected |
|---|---|---|
| `Inventory.cfg` | `InboxService` as written: PikPak's lag and partial listings, crashes, owner files | every rule passes, witnesses fail |
| `OwnerTasks.cfg` | the same, and the owner may add a download into `a/<id>/` | `OneAttemptOneTask` fails (known finding 1) |
| `NoTriedCheck.cfg` | recovery without the "tried a send" check | `OneAttemptOneTask`, `RecordsOnlyAfterSend` fail |
| `NoCooldown.cfg` | a resend cooldown shorter than the task list's lag | `OneAttemptOneTask` fails |
| `OldListing.cfg` | the renamer before U3: one listing is the download | `CompleteImpliesManifest`, `ForeignNeverLedgered`, `PartialListingNeverCompletes` fail |
| `OldRecover.cfg` | a crashed submit found again by hash (`tasks.file_id_for`) | `OneAttemptOneTask`, `RecordsOnlyAfterSend` fail |

## Known findings (current code)

1. `OwnerTasks.cfg` `OneAttemptOneTask`: a send that raised (refused, or a timeout that may have made the task), then a download the owner adds into the attempt's own `a/<id>/` folder before recovery runs. The task list cannot tell that task from the attempt's own, so recovery records it. The other rules still pass in that config: nothing the manifest does not name is recorded, and the attempt completes only on its manifest, so the harm is an attempt following a download the owner started inside AutoBangumi's private inbox folder. Accepted for U3.

Fixed by the model: TLC's first `OneAttemptOneTask` trace was a crash after the folder was listed and before any send, then someone else's download in the folder; recovery took it. `_recover_in_folder` now leaves a task to the owner when the attempt has no `next_check_at` (no send tried). Regression: `test_inbox_recovery.py::test_a_task_in_the_folder_before_any_send_is_never_taken`.

## What the model covers

| Model action | Code (`backend/src/module/services/inbox.py`) |
|---|---|
| `MakeFolder` | `submit` / `_make_folder`: `ensure_folder(<inbox>/a)`, `create_child_folder(a, id)`, `set_attempt_folder` |
| `Send` / `SendRefused` | `_send`: `next_check_at = now + RESUBMIT_COOLDOWN` committed, then `drive.submit`; a refused hash forgets only `finished_tasks_of_hash` |
| `RecordReturned` | `_record_task` with the task the submit returned |
| `Crash` | any await: what the submit returned is lost |
| `Recover` | `recover_submitting` / `_recover_in_folder`: `tasks_in(folder)`; a task with no send tried, or two, -> `unmatched_files`; one -> recorded; none -> `_send` only into an empty folder listed in full once `next_check_at` passed |
| `StartInventory` | `_check_download` -> `inventorying` (the code waits for a live complete root file in the folder or a finished task; the model allows it at any time, a superset) |
| `Inventory` | `_inventory` + `_settle`: `walk`, `match_manifest`, `record_file` only for matched complete files under the folder; `complete` only on an exhaustive walk with every required entry recorded and a video |
| `Cooled` | `RESUBMIT_COOLDOWN` (10 minutes) passes only once every task the attempt made is listed (PikPak's task list lags 1–2 minutes, probe 2026-12-03) |
| `Fetch` | `_ensure_manifest` -> `fetch_manifest` + `save_fetched` |

Sync commit: `b5ce1c80` (2026-12-03).

## Does my change touch this?

```sh
git diff --stat b5ce1c80 -- backend/src/module/services/inbox.py backend/src/module/services/torrent_manifest.py \
  backend/src/module/domain/file_classify.py backend/src/module/repositories/ledger.py
```

If it lists files, reread the functions in the table and check each action still does what the model says.

## Keeping the model true

- A constant stands for each choice the code made (`OldListing`, `OldRecover`, `CooldownCoversLag`, `RecoverChecksTried`) or an environment it allows (`OwnerTasks`). If your change adds or drops one, add a constant and a config, then rerun.
- A rule that newly fails is a bug until shown otherwise. Replay the trace against the real code with `FakeDrive` (`tests/inbox_helpers.py`, `crash_after`, `omit`, `stale_tasks`); if the replay does not fail, fix the action, not the rule.
- Never weaken a rule to get a pass. Change an `.expected` line only when the code changed on purpose and you replayed the new result.

## Not covered

One attempt and one manifest; files never leave the folder (U4 moves them); the owner's "these are all" (`confirm_seen_files`), which writes an `owner_confirmed` manifest from a full listing; the empty-folder check (`check_empty_inbox_folder`, read-only); task errors and a root outside the folder (both fail the attempt, `test_inbox.py`).
