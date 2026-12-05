---
name: file-ledger
description: Model-check (TLA+) one download attempt of the file ledger from its submit to a complete inventory (LedgerInventory), with a crash after any step, a send whose outcome is unknown, a drive that leaves files out of a listing it calls complete, a task list that lags, a manifest that may never be fetched, recorded files that leave the folder, the owner dropping files (named like the torrent's) and downloads into the attempt's inbox folder, a task that runs, completes or fails and that one read of the task list may not show, an optional subtitle that arrives last, and a finished task's root or folder lost while inventorying. Use before and after changing services/inbox.py (submit, _send, _submit, _record_task, _forget_finished_tasks, recover_submitting, _recover_unsent, _recover_sent, _check_download, _fail, _root, _task_phase, _inventory, _settle, confirm_seen_files), CloudDrive.submit / SubmitRefused, PikPakDrive.submit, services/torrent_manifest.py, domain/file_classify.py match_manifest, domain/ledger_states.py ATTEMPT_NEXT, or repositories/ledger.py set_attempt_folder / finished_attempts_of_hash / record_file / settle_file_kind. Also model-checks one PLACE op (LedgerPlace: moves that land late, a name taken after the check, the owner moving a file away, a crash after any call); use it before and after changing services/ledger_executor.py (run, _step, _check_name, _send, _stop, _verify, _bind_member, _commit, _project_torrent, recover_running_ops), services/tidy.py, or repositories/ledger.py verify_step / advance / open_op / reserve_official_target / settle_official_target. Also model-checks one owner decision (LedgerSwap: REPLACE and SWITCH through prepared/ and recovery/ with the automatic compensation, REJECT, the slot version the page showed, a crash after any call); use it before and after changing services/ledger_ops.py, services/legacy_swaps.py, api/v1/ledger.py, or the executor's _guard_official, _roll_back_after, _compensate, rollback, retry, _member_follows. Also model-checks the owner's legacy-fill (LedgerFill: the approved Season folder renamed, moved or its rule changed, a twin video or an old subtitle dropped, a refused write and the owner's retry); use it before and after changing services/legacy_binding.py fill, domain/legacy_binding.py FillScope / fill_blocks, or the executor's _start, _fill_of, _fill_check and _fill_held.
---

# File ledger: one attempt's inventory (TLA+)

An attempt downloads into its own inbox folder `a/<attempt id>`, and the ledger records only the files its hash-checked `.torrent` manifest names. The model checks every order of submit steps, crashes, late task listings, partial listings, owner files and owner downloads against the rules below. `model-place/` (`LedgerPlace`, U4) checks one PLACE op of the executor; `model-swap/` (`LedgerSwap`, U5a) checks one owner decision: REPLACE, SWITCH or REJECT; `model-fill/` (`LedgerFill`, Item 20) checks one owner's `legacy-fill` and its retries.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `CompleteImpliesManifest` | A complete attempt has its manifest, and every required entry (video, unknown) is a ledger file that was really in the folder when it completed. | An episode counts as downloaded with a file missing (#5), or one deleted since it was recorded. |
| `ForeignNeverLedgered` | A file the owner put in the attempt's folder outside the task's root is never in the ledger, even one named like a file the torrent promises. The model's `Drop` puts owner files beside the root only; one put inside the task's root with the right name and size is taken for the download (accepted, sol R2 P2). | A later tidy or reject moves or trashes the owner's file (#1, #7). |
| `PartialListingNeverCompletes` | However the drive leaves files out of a listing, and whatever left the folder since, the attempt completes only while every required file is really there and recorded. | Same as the first rule, from PikPak's listing (#5). |
| `OneAttemptOneTask` | The task an attempt records is one it sent, and neither a crash nor a send of unknown outcome makes it send a second. | The ledger follows another attempt's files (#4), or two tasks download into one folder. |
| `RecordsOnlyAfterSend` | Recovery takes a task only once the attempt began a send of its own (`next_check_at` is set before every send). | Someone else's download is taken for the attempt's. |
| `OptionalNeverLost` | While the task runs, or a read of the task list fails or leaves it out, an attempt completes only with every entry, the optional subtitles too, in the folder. | A subtitle that lands after the video is never recorded (U3 round 2, R2-03). |
| `InventoryEnds` | An inventory that reads the task in `error`, or complete with its root or folder lost, fails the attempt instead of waiting. | The attempt holds the torrent's one live slot (`uq_attempt_live`) for good; the owner cannot retry (R2-03, R2-05). |
| `NeverComplete`, `NeverRecovered`, `NeverOwnerProblem`, `NeverFailed`, `NeverCompleteUnread`, `NeverFailedInInventory` | Witnesses: they fail when completion, a recovery, the owner problem, a failed attempt, a completion while the task list lags (every entry here), and an inventory that fails the attempt are reachable. | A rule that passes only because nothing happens. |

## Run

```sh
scripts/formal/check.sh file-ledger
```

About two minutes; it runs `model/`, `model-place/`, `model-swap/` and `model-fill/`. Configs in `model/`:

| Config | What it is | Expected |
|---|---|---|
| `Inventory.cfg` | `InboxService` as written: unknown send outcomes, PikPak's lag and partial listings, crashes, files leaving, owner files named like the torrent's, a task that runs, completes or fails and a read of it that may fail, a root lost after the task completes. No assumption that a sent task is listed before the cooldown ends | every rule passes, witnesses fail |
| `OldTaskRead.cfg` | U3 round 2: a failed or empty read of the task let optional entries stay missing | `OptionalNeverLost` fails |
| `OldInventoryEnds.cfg` | U3 round 2: once inventorying, a task error or a lost root kept the attempt waiting | `InventoryEnds` fails |
| `OwnerTasks.cfg` | the same, and the owner may add a download into `a/<id>/` | `OneAttemptOneTask` fails (known finding 1) |
| `NoTriedCheck.cfg` | recovery without the "began a send" check | `OneAttemptOneTask`, `RecordsOnlyAfterSend` fail |
| `OldResend.cfg` | U3 round 1: a send of unknown outcome sent again into its folder (at once after forgetting an old task, or after the cooldown) | `OneAttemptOneTask` fails |
| `OldEvidence.cfg` | U3 round 1: a recorded file counts though it left the folder | `CompleteImpliesManifest`, `PartialListingNeverCompletes`, `OptionalNeverLost` fail |
| `NoRootScope.cfg` | the whole folder matched against the manifest, not the task's root | `ForeignNeverLedgered`, both completion rules and `OptionalNeverLost` fail |
| `OldListing.cfg` | the renamer before U3: one listing is the download | `CompleteImpliesManifest`, `ForeignNeverLedgered`, `PartialListingNeverCompletes`, `OptionalNeverLost` fail |
| `OldRecover.cfg` | a crashed submit found again by hash (`tasks.file_id_for`) | `OneAttemptOneTask`, `RecordsOnlyAfterSend` fail |

## Known findings (current code)

1. `OwnerTasks.cfg` `OneAttemptOneTask`: a send began (the sentinel is committed; the call may never have run, or raised with the outcome unknown), then the owner adds a download into the attempt's own `a/<id>/` folder before recovery runs. The task list cannot tell that task from the attempt's own, so recovery records it. The other rules still pass in that config: nothing the manifest does not name is recorded, and the attempt completes only on its manifest, so the harm is an attempt following a download the owner started inside AutoBangumi's private inbox folder. Accepted for U3.

Fixed by the model:

- TLC's first `OneAttemptOneTask` trace was a crash after the folder was listed and before any send, then someone else's download in the folder; recovery took it. Recovery now leaves a task to the owner when the attempt began no send (`next_check_at` NULL) or the drive said it made none. Regression: `test_inbox_recovery.py::test_a_task_in_the_folder_before_any_send_is_never_taken`.
- U3 round 1 relied on `CooldownCoversLag` (a sent task is listed in its folder before the 10 minute cooldown ends). The review showed it false: a slow torrent's root file is not in the folder yet, and a phantom submit was sent again at once after forgetting an old task. A send of unknown outcome is now never repeated into its folder (`OldResend.cfg` shows the old trace); recovery fails the attempt after `SUBMIT_PATIENCE` instead. Regressions: `test_u3_review_round1.py::TestP1_01*`, `TestP1_02*`.
- U3 round 1 counted a recorded file that had left the folder (`OldEvidence.cfg`); the inventory now needs this run's walk or a `stat` under the root. Regression: `TestP1_05*`.
- A file named like a manifest entry outside the task's root was claimed (`NoRootScope.cfg`); the inventory now matches only the root's subtree. Regression: `TestP1_07*`.
- U3 round 2: a read of the task list that failed or left the task out let a running folder complete without its subtitle (`OldTaskRead.cfg`); only a task read `complete` lets optional entries stay missing now. A task in `error` or a finished task's lost root kept an inventorying attempt waiting for good (`OldInventoryEnds.cfg`); `inventorying -> failed` is an edge now and the inventory reads the task first. Regressions: `test_u3_review_round2.py::TestP1_03*`, `TestP1_05*`.

## What the model covers

| Model action | Code (`backend/src/module/services/inbox.py`) |
|---|---|
| `MakeFolder` | `submit` / `_make_folder`: `ensure_folder(<inbox>/a)`, `create_child_folder(a, id)`, `set_attempt_folder` |
| `Send` | `_send`: `next_check_at = now + RESUBMIT_COOLDOWN` and `submit=sending` committed, then `drive.submit` returns a task |
| `SendUncertain` | `_submit`: `drive.submit` raised a `DriveError` that is not `SubmitRefused` (`submit=uncertain`), or a crash between the sentinel and the call |
| `SendRefused` | `_submit`: `SubmitRefused('throttled')` of a first call (`submit=not_sent`). `duplicate` forgets only the tasks `_forgettable` accepts and sends once more; that resend refused again (`throttled_after_retry` too) or `rejected` fails the attempt (not modelled: neither sends twice into the folder) |
| `RecordReturned` | `_record_task` with the task the submit returned |
| `Crash` | any await: what the submit returned is lost |
| `Recover` | `recover_submitting`: `_recover_unsent` (no send begun or `not_sent`: a listed task or file -> `unmatched_files`; none -> `_send` into an empty folder once `next_check_at` passed) or `_recover_sent` (one task -> recorded; two, or none after `SUBMIT_PATIENCE` -> `failed`). The model fails it at any time, a superset of the patience |
| `StartInventory` | `_check_download` -> `inventorying` (the code waits for a live complete root file in the folder or a finished task; the model allows it at any time, a superset) |
| `Inventory` | `_inventory` + `_settle`: `_task_phase` before the walk (`complete`, `error`, `running`, or `unavailable` for a failed or empty read); `error`, or `complete` with the root trashed, gone (after `ROOT_GONE_GRACE`, collapsed in the model) or moved out, or the folder out of `<inbox>/a`, fails it; else `walk`, `_root` (the task's root and its subtree), `match_manifest`, `record_file` only for matched complete files under the root; a recorded file counts from the walk or a `stat` under the root; `complete` only on an exhaustive walk with every required entry counted and a video, and every entry unless the task read `complete` |
| `TaskComplete`, `TaskError` | PikPak finishing the task once it wrote every entry, or failing it |
| `LoseRoot` | the owner trashing or deleting a finished task's root or its folder |
| `Leave` | the owner or another program deletes, trashes or moves out a file that arrived |
| `Cooled` | `RESUBMIT_COOLDOWN` (10 minutes) passes, with no promise about the task list |
| `Fetch` | `_ensure_manifest` -> `fetch_manifest` + `save_fetched` |

Sync commit: the U3 round-3 commit `docs(formal): ...` on `TKHuang/feat-file-ledger` (2026-12-03), a comment only; `git log -1 --format=%h -- .claude/skills/file-ledger/model` names it. The round-3 code changes (`_forgettable`, the lost required file exit, `settle_file_kind` to `other`, `release_inbox_file`) and the round-4 ones (no task-list snapshot before a send, so no `task_born_here`; `missing_files_since` by file ID; `_sightings` releasing a gone file only with proof; MIME essence; the one `confirmed` reader) and the round-5 ones (only a full walk starts a file's gone clock; the failure's own read of the files takes a gone failure back) and the cleanup of 2026-12-04 (no owner exit forgets a task: a duplicate of a task not proven ours only tells the owner to remove it in PikPak, `DUPLICATE_HINT`) are outside the model, listed below. None changes an action of the table: `Send`, `RecordReturned` and `Inventory` never read the task list as proof, and the model's `Leave` still keeps an attempt waiting.

U6 (legacy binding, `services/legacy_binding.py`) is outside the three models: its audit and confirm write nothing to the cloud and open no op. Its `fill` (the owner puts one waiting release under the official name of an old version with no file ID whose Season folder, read again, shows nothing under that name) opens one PLACE of that one video (`plan_fill`: `prepared/`, then the Season folder) that keeps the Season folder it approved (`ledger_op.season_scope`); the executor reads that folder again before each write of the op (`_fill_held`). `LedgerFill` (`model-fill/`, below) checks that path; `LedgerPlace` with no `.versions/` video and no subtitle still covers the shared read-back. Its tests are `test_legacy_fill.py`. Its changes to modelled files leave every action as it was: `services/tidy.py` audits after the PLACE ran and refuses an automatic upgrade over an `owner_confirmed` video, `api/v1/ledger.py` only adds routes, and `legacy_swaps.py` and `ledger_executor.py` only share two helpers. The season-scope guard (`services/legacy_scope.py`; `ledger_ops._out_of_scope`, the executor's `_guard_scope`, `_left_scope` and `_season_held`) only reads and then stops or skips before a write, and only in an op that holds an `owner_confirmed` file, which no model has; a `left_confirmed_season` stop never rolls the op back by itself, and the same check holds the op's compensating writes and the owner's `rollback` (refused before it starts): the PLACE, REPLACE, SWITCH and REJECT the models check run as before. Its tests are `test_u6_legacy_binding*.py`, `test_u6_fix1_season_scope.py`, `test_u6_fix2_resume_scope.py` and `test_u6_fix3_rollback_scope.py`.

## Does my change touch this?

```sh
git diff --stat "$(git log -1 --format=%h -- .claude/skills/file-ledger/model)" -- backend/src/module/services/inbox.py backend/src/module/services/torrent_manifest.py \
  backend/src/module/domain/file_classify.py backend/src/module/repositories/ledger.py
```

If it lists files, reread the functions in the table and check each action still does what the model says.

## Keeping the model true

- A constant stands for each choice the code made (`OldListing`, `OldRecover`, `ResendUncertain`, `OldEvidence`, `ScopeToRoot`, `RecoverChecksTried`, `OldTaskRead`, `OldInventoryEnds`) or an environment it allows (`OwnerTasks`). If your change adds or drops one, add a constant and a config, then rerun.
- A rule that newly fails is a bug until shown otherwise. Replay the trace against the real code with `FakeDrive` (`tests/inbox_helpers.py`, `crash_after`, `omit`, `stale_tasks`); if the replay does not fail, fix the action, not the rule.
- Never weaken a rule to get a pass. Change an `.expected` line only when the code changed on purpose and you replayed the new result.

## Not covered

One attempt and one manifest; files that U4 moves out on purpose; the owner's "these are all" (`confirm_seen_files`), which keeps the confirmed listing in this attempt's note, never the hash's manifest, takes only the files the page listed (the `fingerprint` of `InventoryNote.listed`, `offered_files`; `test_u5b_fix1.py`) and refuses a folder out of `<inbox>/a` (`test_u3_review_round2.py::TestP1_06*`); the empty-folder check (`check_empty_inbox_folder`, read-only, also refuses a folder out of `<inbox>/a`); which task a retry may forget (`_forgettable`: only a `complete` attempt's, or one whose root was read in its folder, `root_verified`, whatever the problem; the task list, which lags and names no folder, never proves a task ours; `TestP1_02*`, round 3 `TestProvenTasksAreForgotten`, `TestOwnTasksThatFailEarly`, round 4 `TestTheTaskListNeverProvesATaskOurs`); a duplicate of a task not proven ours, a dropped one or one a send of unknown outcome may have made, never forgotten and answered with `DUPLICATE_HINT`, a submit after the owner removed it in PikPak downloading (round 4 `TestOnlyAProvenOwnTaskIsEverForgotten`); each recorded required file's own gone clock and the failure taken back when it reads live again (round 4 `TestTheGoneGraceIsPerFile`); only a full walk starting that clock, and the failure taken back when its own read of the files shows the file live or not visible, written on the file's row (round 5 `TestOnlyAFullWalkStartsTheGrace`, `TestTheLastReadDecidesTheGoneFailure`); a failure keeping a file that read gone once (round 4 `TestAFailureKeepsALiveSibling`); a manifest video recorded `unknown` until a `video/*` type (round 4 `TestAManifestVideoWaitsForAVideoType`); a malformed `confirmed` (round 4 `TestAConfirmedManifestIsReadOneWay`); a task in `error` whose root reads `not_visible` (it waits); a recorded required file lost from a complete task's live root (round 3 `TestLostRequiredFiles`: the model's `Leave` keeps such an attempt waiting, the code fails it so the torrent can be sent again, neither completes); files that left the inbox on a failure (`placement='gone'`); `PikPakDrive` sending a submit twice itself (it never does: `test_pikpak_drive_guards.py::TestASubmitSaysWhetherItMadeATask`); a required file whose MIME type is weak (`TestP1_04*`); a folder moved out while downloading, task errors while downloading, a root outside the folder (`TestP1_03*`, `TestP1_04*`, `TestP1_09*` of round 1, `TestP1_05*` of round 2); the task's size while it runs (`TestP1_07*`); the window between the walk and the commit of one inventory (the model's `Inventory` is one atomic step).

# One PLACE op (LedgerPlace, `model-place/`)

`LedgerExecutor.run` moves the official video V, another version S (to `.versions/`) and a subtitle T, each by file ID into a shared folder, and believes only `stat` of each file. The cloud lands a move later, and a move onto a taken name lands as `(1)`; the owner may drop a file under a step's name at any time before the step's file lands (between the check and the move too) and move a file away before it is sent; the executor may crash after any action.

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `VerifiedIsThere` | A verified step's file is in the target folder under the step's name. | A `(1)` copy or a foreign file under the name counts as placed (#3). |
| `CommittedHasEveryVideo` | The op is committed only once every required video, the one for `.versions/` too, is verified. | The release is done with a version still in the inbox (#12). |
| `DoneOnlyCommitted` | The torrent is marked renamed only from a committed op. | Same, from the torrent's side (#12). |
| `SlotPlaysVerified` | The slot's active member is a verified official video. | The episode points at a file that is not there. |
| `OnlyVideosStopTheOp` | Only a video's step stops the op for the owner, or a write of any file that may still land (its step still `sent`); a subtitle that fails only fails itself. | A subtitle stops the episode (#13). |
| `OneWriteInFlight` | At most one write of a file is in flight or under way. | A second write of the file lands after a later step, by file ID. |
| `NeverCommitted`, `NeverNeedsOwner`, `NeverCommittedWithoutSubtitle`, `NeverSuffixed`, `NeverWaitsForLanding` | Witnesses: a commit, an op for the owner, a commit with a failed subtitle, a `(1)` landing and a stop for a write that never landed are reachable. | A rule that passes only because nothing happens. |

| Config | What it is | Expected |
|---|---|---|
| `Place.cfg` | `LedgerExecutor` as written | every rule passes, witnesses fail (`NeverWaitsForLanding`: a write that never lands stops the op for the owner) |
| `TrustName.cfg` | a file read in the target folder is verified whatever its name | `VerifiedIsThere` fails |
| `DoneAtPlaced.cfg` | the torrent is done once the episode plays | `DoneOnlyCommitted` fails |
| `SubtitleRequired.cfg` | a subtitle is a required step | `OnlyVideosStopTheOp` fails |

| Model action | Code (`backend/src/module/services/ledger_executor.py`) |
|---|---|
| `Send` | `_step` with the file where the step found it: `_check_name` (full `children` listing; the name or, for an official video, a video of the same `stem_key` taken stops it `name_taken`), then `_send` (step `sent` committed before the call) |
| `Call`, `Land` | `drive.move`; PikPak's `batchMove` lands 1–2 s later, by file ID wherever the file is, `(1)` on a taken name (FakeDrive `move_lag`, `move_name_policy="auto_suffix"`) |
| `Unconfirmed` | `_unlanded`: the step's open write (`_Writes.open`, set by `_send` before the call) has not landed after `PASSES_FOR_OWNER` passes; the op `needs_owner` (`write_unconfirmed`), the step still `sent`. While the write is open `Send` sends nothing of the file and `Read` judges only a read of it landed (`_open_write`) |
| `Read` | the `stat` that opens each pass of `_step`: at the target under the step's name, `_verify` (`verify_step` + `_bind_member`, the op `placed` at the official video); elsewhere or under another name, `_stop` |
| `Stop` | `_stop`: a required step fails and the op goes `needs_owner`; a subtitle fails `subtitle_failed` |
| `Commit` | `_commit` + `_project_torrent` |
| `Crash` | any await: the call `_send` was about to make is lost; the next pass reads the file first |

Outside the model, covered by `test_rc01_rc13_u4.py`: the hop through `ops/<op>/prepared/` for a file that needs another name, the settle delays and the next pass that reads an open write again and never sends a second, a listing that is not full (waits), a file read trashed or gone, the tidy's choice of episodes and slots, and the database's own guards (`uq_one_official_video`, `official_target`).

`LedgerPlace` is a safety subset. It orders the steps shelf, official, subtitle, while the code places the official video before the other version; its cloud lands every call late but never refuses one; one run never ends a pass early. It proves no `(1)` or foreign file is taken as placed and that only videos stop the op, not that every op ends. Outside it, covered by `test_u4_fix1.py`: a refused subtitle write fails `subtitle_failed: write_refused` and the op commits (a late landing only waits); a file whose folder the owner moved out of the inbox stops `moved_elsewhere` (`is_under` before the first move from the inbox); only a `PLACE` commit marks the torrent; an attempt that turns `complete` marks its torrent downloaded; a refused submit leaves the torrent for the next refresh; plan B subtitles follow their own cut; `SP 01` takes its own slot; an episode another op holds waits while the release's other episodes are placed. Covered by `test_u4_fix2.py`: only a write the drive answered with a refusal fails a subtitle `write_refused`, one with no answer (`WriteOutcomeUnknown`: a timeout, HTTP 408, 429 or 5xx) waits `sent` and is verified where it lands; the attempt's numbered folder moved out of `<inbox>/a` (`inbox.folder_place`, read before the first move from the inbox) lets go of its files before the op and stops the op `moved_elsewhere` after it; a plan B subtitle in one cut's folder (`TV/Subs/`) is that cut's, never the episode's.

# One owner decision (LedgerSwap, `model-swap/`)

The owner replaces an episode's official video with a release waiting in the inbox (REPLACE), switches to a version on the shelf (SWITCH), or trashes a release (REJECT), from a page that showed the slot at some version. REPLACE and SWITCH prepare the new video into `ops/<op>/prepared/`, set the old one aside into `ops/<op>/recovery/`, place the new one under the official name, and shelve the old one into `.versions/`; a compensation takes the new video back (`unplace`) before the old one returns (`back`). The cloud lands each accepted write later, by file ID wherever the file is then, in any order with any other write, `(1)` on a taken name; nothing assumes PikPak lands one account's writes in order, merges a write sent twice, or drops one whose file left the folder it was sent from (U2 never observed any of that). It may refuse a call outright (HTTP 403); a call goes on the wire once and may never leave (`WriteNotSent`) or be answered 401 (`WriteUnauthorized`); a crash may cut a call off before it reaches the drive. The owner may save another video under the official name at any time, move the new video away while no write of it is in flight, and, once the op stopped for them with a write of it open, put it where that write goes (`OwnerMimicsLanding`); the executor may crash after any action. The executor keeps one write per file open (`open`, `_Writes.open`): recorded before the call, closed only by a refusal, a write that never left or got a 401, or a read that shows it landed while that read is proof (`proof`, `_spent`); while it is open nothing of the file is sent, judged or compensated, and a write that never lands stops the op for the owner (`Unconfirmed`), who may retry (read again) but never roll back. That stop takes the proof away for good: a later read of the file where the write goes may be the owner's move.

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `OldNeverTrashed` | The old official video is never in the trash: it waits in `recovery/` and ends on the shelf. | The episode's only good copy is lost when the new one cannot go in (#9, decision 1). |
| `SlotPlaysVerified` | The slot plays the new video only while it is in the Season folder under the official name, ever after: no write that lands later takes it away. | The episode points at a file that is not there; a late hop took the committed video back into `prepared/` (U5a round 4, Sol R4, Verify R4). |
| `EndsPlaying` | A REPLACE or SWITCH that ends by itself (committed or rolled back) leaves the slot's video under the official name, for good. | An empty episode with nothing for the owner to do. |
| `EndsWithOneVideo` | An op that ended by itself leaves one of its two videos in the Season folder, for good. | A rolled back release lands beside the old video under its seed name (U5a round 4, Sol R4). |
| `NothingLandsAfterTheEnd` | No write of an op that ended may still land. | Any of the two above, later, with `/ledger/attention` empty. |
| `OneWriteInFlight` | At most one write of a file is in flight or under way. | Two writes of one file land in either order, by file ID. |
| `NoSilentGap` | The episode is left with no video under the name only when the owner's file holds it, the drive refused a move, a write has not landed, or the owner took the new video away while it went back; then the old video waits in `recovery/` (or never moved). | The automatic compensation (#9) is missing. |
| `NoStrandedRefusal` | The op never stays running with nothing it may do: a refused step rolls back (the official move) or stops `needs_owner`, and a write that does not land stops `needs_owner` (`Unconfirmed`, `write_unconfirmed`). | The old video sits in `recovery/` with the op `running`, and `/ledger/attention` never shows it (U5a review, Sol R1 #3; round 3, Verify R3 P1-E). |
| `NoRollbackWhileEarlierPlacePending` | The op never compensates while a write of the new video's official move may still land, whatever the file reads now: by itself only when the drive refused every write of that step and none is open, and the owner's `rollback` never while a step is `sent` (`writes_may_land`). | The old video comes back under the official name and the new one lands beside it (U5a review round 2, Sol R2 #4; round 4, Sol R4). |
| `CommittedKeepsOld` | A committed REPLACE or SWITCH plays the new video and keeps the old one on the shelf. | The old version cannot be switched back to. |
| `OneOfficial` | Never two videos under the official name. | Jellyfin shows two copies of the episode (#10). |
| `NoStaleAct` | A decision from a page that showed an older slot version never runs (`version_conflict`). | A stale tab replaces or rejects a version the owner never saw (stale-view). |
| `RejectNeverDone` | A rejected release's torrent is never marked renamed. | The renamer counts a trashed release as the episode (#14). |
| `NeverCommitted`, `NeverRejected`, `NeverRolledBack`, `NeverNeedsOwner`, `NeverConflict`, `NeverWaitsForLanding`, `NeverOwnerRollsBack`, `NeverCommitsAfterAStop` | Witnesses: each end is reachable, the stop for the owner while a write may land (`Unconfirmed`) too, the owner's rollback of an op stopped at its official move, and a commit after the owner's retry. | A rule that passes only because nothing happens. |

| Config | What it is | Expected |
|---|---|---|
| `Swap.cfg` | `LedgerOps` and `LedgerExecutor` as written | every rule passes, witnesses fail |
| `TrashOld.cfg` | the old official video goes to the trash once the new one is placed (`version_swap.py` before the ledger) | `OldNeverTrashed`, `CommittedKeepsOld` fail |
| `NoCompensate.cfg` | a new video that cannot go in stops the op with the old one in `recovery/` | `NoSilentGap` fails |
| `IgnoreShown.cfg` | a decision runs whatever version its page showed | `NoStaleAct` fails |
| `DoneOnReject.cfg` | committing a REJECT marks the torrent renamed | `RejectNeverDone` fails |
| `RefusedWaits.cfg` | a required step the drive refused waits `sent` (the executor before `_refused_for_good`) | `NoStrandedRefusal` fails |
| `ResendsWhileOpen.cfg` | a pass that reads the file still where it was sends its write again while the earlier one may land (the executor before round 4) | `OneWriteInFlight`, `NothingLandsAfterTheEnd`, `SlotPlaysVerified`, `EndsPlaying`, `EndsWithOneVideo`, `CommittedKeepsOld`, `NoSilentGap`, `NoRollbackWhileEarlierPlacePending` fail |
| `UnlandedWaits.cfg` | a write that never lands leaves the op `running`, nothing to send | `NoStrandedRefusal` fails |
| `BlindRollback.cfg` | the owner's `rollback` ignores a write that may still land | `NoRollbackWhileEarlierPlacePending` fails |
| `ProvesAfterStop.cfg` | a read where the write goes closes it after the op stopped for the owner, who may have put the file there (round 4, `resume_landed` and the fix4 docs' manual move; Sol R5, Verify R5) | `SlotPlaysVerified`, `EndsPlaying`, `EndsWithOneVideo`, `NothingLandsAfterTheEnd`, `OneWriteInFlight`, `NoSilentGap`, `NoRollbackWhileEarlierPlacePending` fail |
| `TransportResends.cfg` | `PikPakDrive._write` sends an answered write again after a new login, and that attempt never connecting closes it as never sent (round 4; Sol R5, Verify R5) | `SlotPlaysVerified`, `EndsPlaying`, `EndsWithOneVideo`, `NothingLandsAfterTheEnd`, `OneWriteInFlight`, `NoSilentGap`, `CommittedKeepsOld`, `NoRollbackWhileEarlierPlacePending` fail |

| Model action | Code |
|---|---|
| `Decide` | `LedgerOps.replace` / `switch` / `reject` (`_slot`: `shown_slot_version` against `slot.version`, `version_conflict`), then `open_op_in_turn` |
| `Interfere` | any other change of the slot first (a refresh, another tab, an auto upgrade) bumping `episode_slot.version` |
| `Send` | `_step`: `_guard_official` before the first step and before the move into `recovery/` (another video of the official stem stops it `name_taken`, the old video unmoved), `_check_name` before the official move, then `_send` |
| `Call`, `Land` | `drive.move` / `drive.trash` accepted (answered, or the answer lost: `WriteOutcomeUnknown`); each lands later by file ID, any order (FakeDrive keeps every `move_lag` landing; `test_u5a_fix4.Moves` lands with or without a source check) |
| `Refuse`, `Unsent`, `GiveUp` | `_send` answered with a refusal (`DriveError`), `WriteNotSent` (PikPakDrive: no session, or the one request's `httpx.ConnectError` / `ConnectTimeout` / `PoolTimeout`) or `WriteUnauthorized` (HTTP 401, the session repaired apart): `_close` drops `open`. `PikPakDrive._write` puts each call on the wire once (`_once`), never again after a new login (`AnsweredThenUnsent` is the old resend, `TRANSPORT_RESENDS` only). A refusal fails the step at once (`GiveUp`, `_stop` `write_refused`; the official move: `_roll_back_after` when `every_write_refused`); a write that never left is sent again on the next pass. The step's hop and rename into `prepared/` follow the same rule per write; the model's step is its last move |
| `Read` | the `stat` that opens each pass, then `_open_write`: a write the read proves spent (`_spent`: the file gone, or, while the write is not unproven, `_lands`: in its folder under any name, renamed, trashed, live) is closed for good; while one is open and not spent nothing is judged. The official move's verified branch is `verify_step` + `_bind_member` (the slot follows); the tail's is `_commit` + `_member_follows` + `_project_torrent` (REJECT never marks the torrent) |
| `Unconfirmed` | `_unlanded`: `PASSES_FOR_OWNER` passes in a row ended with the open write not landed; the op `needs_owner` (`write_unconfirmed`) with the step still `sent` and its write unproven (`open=?...`; `proof` false) |
| `CannotPlace` | `_stop` -> `_roll_back_after`: the official step was never sent, every write of it was refused or its file is lost, nothing open, `recovery/` verified, no other step `sent`: `add_compensation` and `rolling_back`; else `needs_owner` |
| `unplace`, `back` | `_compensate`: the new video back where the op found it first, then the old video from `recovery/` to its old name; a taken name stops it `needs_owner` with the old video in `recovery/` |
| `OwnerRetry` | `LedgerExecutor.retry`: a failed required step goes back to `sent`, an op stopped `write_unconfirmed` simply runs again; each reads its file first. The tick's `resume_spent` is the same retry, taken only once each open write is spent (`_spent`; after the stop, the file gone for good) |
| `OwnerRollback` | `LedgerExecutor.rollback` of an op stopped at its official move (`stoppedAt`), the old video in `recovery/`: refused `write_in_flight` while a step is `sent` (`mayLand`, `open`) |
| `StrangerTakes`, `StealNew` | the owner saving a video under the official name, moving the release out of the inbox or `prepared/` while no write of it is in flight |
| `OwnerMimicsLanding` | the owner, after a `write_unconfirmed` stop, moving the release in PikPak where its open write goes (`test_u5a_fix5.py`) |
| `Crash` | any await: the call under way may never reach the drive; the step stays `sent` with its write open; `recover_running_ops` resumes `running`, `placed` and `rolling_back` ops |

Left out of the model, covered by `test_u5a_fix5.py`: a read that catches the file where neither its open write nor the folder it was sent from puts it (`_strays`) takes the proof away as the stop does; a step from before writes were kept open (no `open=`, `*`) or before each went out once (no `@`) is unproven from the start; the file gone for good closes an unproven write. The one assumption the model makes and the code cannot check: before the op stops, nobody moves the file to exactly where its open write goes (an op's own `prepared/`, `recovery/` or the official name); such a move is taken for the landing. After the stop no exit exists without proof that PikPak will never run the write (no `task_id` terminal state was probed in U2) but the file gone for good: the op waits `write_unconfirmed` with the file where it reads.

Outside the model, covered by `test_rc01_rc14_u5a.py` (a REPLACE crashed after each of its 29 cloud calls, crash points 1 to 40, each rerun to one official video and one `.versions/` copy; SWITCH, REJECT, PURGE, take back and the compensations by scenario), `test_u5a_legacy_swaps.py` and `test_u5a_api.py`: subtitles and the plan B shelf copy (`required=0`), PURGE, take back from the trash, the owner's `retry` and `rollback`, a `legacy` or ID-less official video (refused), the probe and restore of a swap from before the ledger, and the API's answers. `test_u5a_fix1.py` covers the first U5a review round: a PURGE that skips a video moved out of the library (alone or with its Season folder) and never takes its new place for a source, a PURGE that waits on a refused subtitle, a refused official move that rolls back, a SWITCH that moves each cut's own subtitles, a legacy restore from a season only migration 0020 carried over and its guards, and the restore noted by whichever run commits it. `test_u5a_fix3.py` covers the third: `retry-subtitles` judged by the official video now (no other cut's subtitle installed, the official cut's own never shelved, one left in an earlier op's `prepared/` finished, `needs_owner` while one is left), and a refused move after a read-back hop and rename stopping `needs_owner` in `placed` and `rolling_back`. `test_u5a_fix4.py` covers the fourth: the official move and the hop into `prepared/`, each accepted and landing in every order (first, late with a source check, late by file ID only), sent once; a rollback after the `(1)` landing that leaves nothing to land; an accepted write and a lost answer waited for and never sent again; a crash after the send read back; a crash at the send boundary stopping `write_unconfirmed` for a retry only, which the owner's own move no longer closes; a write that never left sent again; the scheduler path through `rename_job`. `test_u5a_fix5.py` covers the fifth: each write one request through the real `PikPakDrive` transport (500 / 503 `unauthenticated`, 408, 401, 403, read timeout, no connection), a read still logging in again; a 500 that took the official move kept open, landing before and after the stop; a 401 sent again on the next pass; the owner's move after the stop and a file caught astray, neither closing the write; a gone file closing it; pre-round-4 and round-4 `sent` steps never closed by a read; another episode going on while one waits.

# One owner's fill (LedgerFill, `model-fill/`)

The owner's `legacy-fill` first makes the op's own `prepared/` folder (folder), then puts the one picked video V of a release from its inbox folder through it (hop) into the Season folder A the fill approved (place). The op may start resumed: its folder made, V maybe already in `prepared/`. The other cut S and the old version's record R stay. Before V lands the owner or PikPak may rename A, move it whole or change the season's rule (`scopeOK`), make A unreadable, and drop or remove a video of the official stem (`twin`) or a subtitle of the official name that belongs to another version (`sub`). The drive may refuse a write, and the owner may retry.

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `InApprovedScope` | V lands only while A is at the approved path, with the account and the rule agreeing. | A retry puts the video into a renamed or moved Season folder (Item 20 review #1). |
| `NoKnownConflictAtLanding` | V never lands beside a twin or an old subtitle that the last check could see. | A player shows another version's subtitle with the new video, or two videos of the episode sit side by side. |
| `OnlyThePickedVideoMoves` | S stays in the inbox and R stays on record. | The release's other cut or the old version's history is lost. In the model no action touches S or R, so this rule cannot fail. `test_legacy_fill.py` proves it on the code. |
| `SlotPlaysThePlacedVideo` | The slot switches only to a V that has landed. | The episode points at a file that is not there. |
| `EveryWriteChecked` | Every new cloud write of the fill, the empty `prepared/` folder included, is sent only while the op keeps an approved scope, A reads in it and no known conflict is there. | A planned fill writes after A changed (Item 20 final review #1), or a fill with no scope moves V at all (#2). |
| `NeverRetriedToCommit`, `NeverStopsForScope`, `NeverStopsForConflict`, `NeverStopsBeforeTheFolder`, `NeverStopsForNoScope` | Witnesses: a refused write that is retried and commits in the same season, a stop for scope, a stop for a conflict, a stop before the folder is made and a stop for a missing scope are all reachable. | A rule that passes only because nothing happens. |

| Config | What it is | Expected |
|---|---|---|
| `Fill.cfg` | the fill as written: scope and known conflicts read before every write, the folder included | every rule passes, witnesses fail |
| `NoScope.cfg` | a fill of 9c184671 (no `season_scope`) or with an unreadable scope, as written now | every rule passes; it only stops `fill_scope_missing` |
| `OldNoScopeRecheck.cfg` | 9c184671: the executor never reads A's scope, so a retry goes on into a renamed A | `InApprovedScope` and `EveryWriteChecked` fail |
| `OldNoSubtitle.cfg` | 9c184671: a subtitle of the official name never blocks | `NoKnownConflictAtLanding` and `EveryWriteChecked` fail |
| `OldStartBeforeCheck.cfg` | 7271fc3c: a planned fill made its folder before any read | `EveryWriteChecked` fails |
| `OldNoScope.cfg` | 7271fc3c on a fill of 9c184671: no scope, so it ran as a plain PLACE | `InApprovedScope` and `EveryWriteChecked` fail |
| `LastMoment.cfg` | the known limit: the world changes after the last check and before the move lands | `InApprovedScope` and `NoKnownConflictAtLanding` fail. This window is not closed. Nothing is overwritten or deleted in it (`test_a_video_dropped_after_the_last_check_is_neither_overwritten_nor_deleted`). |

| Model action | Code |
|---|---|
| `Init` | `LegacyBinding.fill`: `_read_season`, `_planned` (`fill_blocks` on the fresh listing; a subtitle is 422 `old_subtitle_present`), then `run_planned` opens the op with `_keep_scope` |
| `Write` of the folder | `_start`: for a fill (`_fill_of`), `_fill_check` before `ensure_folder`, on `planned` and on a `running` fill the owner retried before its folder was made. A wait leaves the op as it is; a stop takes it `needs_owner` with no folder. A refused `ensure_folder` leaves the op as it is |
| `Write` of V | `_step` for each hop, rename and move of V: `_check_name` before the place, then `_fill_held` (`children` listed in full, `fill_blocks`, then `folder_chain` and `out_of_scope` of `FillScope`). A read that cannot tell waits. Otherwise the step stops `fill_season_changed`, `name_taken`, `other_video_of_episode` or `old_subtitle_present`, then `_send` |
| `Land` | the read-back `stat`, `_verify` and `_bind_member` |
| `Retry` | `LedgerExecutor.retry` (`POST /ledger/ops/{id}/retry`); `recover_running_ops` after a wait or a restart runs the same `_step` |
| `World` | the owner in PikPak, an edit of the rule (`path_override`, year), or PikPak not answering |

With `SCOPE_KEPT` false and the fix, every `Write` stops `fill_scope_missing` (`_fill_check` on `NO_SCOPE`); a write already sent is still read back (`Land`). `Fill.cfg` treats the last check, the write and its landing as one step. `LastMoment.cfg` splits them.

Outside the model, by design and with no second model: how a fill is told from another PLACE (`_fill_of`: a PLACE the owner started that moves a video; `test_legacy_fill.py` and the subtitle-retry and tidy tests run the other PLACEs unchanged), and migration 0022's downgrade, which refuses while a fill is unfinished and otherwise only forgets finished fills' scopes (`test_0022_op_season_scope.py` runs both on SQLite). Rolling back is restoring the pre-upgrade binary with its cold database backup, never a downgrade of a live database. The rest is outside the model and covered by `test_legacy_fill.py`: write-once and read-back (`LedgerPlace`), a crash mid-op, the stored audit, fingerprint and slot version the page showed, and the API codes. Player behavior and subtitle pairing are not modelled.
