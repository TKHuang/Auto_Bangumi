---
name: file-ledger
description: "Model-check (TLA+) the file ledger: PikPak download attempts, PLACE/REPLACE/SWITCH/REJECT/RELOCATE ops, legacy-fill and answers to a collection (pack). Use before and after changing a file its covers.txt files name: services inbox, inbox_*, tidy, ledger_*, legacy_*, relocate, name_holder, pack_*, torrent_manifest, bangumi_download, download_removal, PikPakDrive; repositories/ledger.py."
---

# File ledger (TLA+)

Each model directory holds one `.tla`. Its header names the code behind each action; its rules, `.cfg` and `.expected` files say what each run proves. `covers.txt` lists the files whose change must rerun the model.

| Directory | Checks |
|---|---|
| `model/` | one download attempt, from its submit to a complete inventory and the cleanup of its folder, also when the owner takes its torrent away with its files |
| `model-place/` | one PLACE or `shelve`, the owner's discard, and the file kept under the name after it |
| `model-swap/` | one REPLACE, SWITCH or REJECT, a stopped REJECT the owner ends, and the take-back of a rejected release with the inbox cleanup |
| `model-fill/` | one `legacy-fill` and its retries |
| `model-orphan/` | an episode whose torrent is deleted, with or without its files (a PURGE that stops and is given up, too), and its next release |
| `model-relocate/` | one RELOCATE and the cleanup of the old Season folder |
| `model-done/` | when the torrent of a download with several episodes is marked renamed |
| `model-pack/` | the owner's drop, replace and download again of a collection, and what a given-up download left in the inbox: the tick's look and the owner's trash |

## Run

```sh
scripts/formal/check.sh --changed                                    # the models whose covers.txt matches the diff
scripts/formal/check.sh file-ledger                                  # all eight, about 18 minutes (model-pack about 8)
scripts/formal/check.sh .claude/skills/file-ledger/model-place       # one
```

## When a result differs

- A `Never*` line is a witness. If one expected to `fail` passes, the model no longer reaches that case, and the rules may pass only because nothing happens.
- A rule that newly fails is a bug until shown otherwise. Replay the trace against the real code with `FakeDrive` (`backend/src/tests/fake_drive.py`: `crash_after`, `omit`, `stale_tasks`, `move_lag`). If the replay does not fail, fix the action, not the rule.
- `StartInventory` and `Recover`'s failure may run at any time in the model, a superset of the code, which waits first.
- Never weaken a rule to get a pass. Change an `.expected` line only when the code changed on purpose and you replayed the new result.
- If your change adds or drops a choice the code makes, or something the environment may do, add a constant and a config for it, then rerun.

## Accepted findings

- `OwnerTasks.cfg`, `OneAttemptOneTask`: a send began, then the owner adds a download into the attempt's own `a/<id>/` before recovery runs. The task list cannot tell the two apart, so recovery records the owner's task. Nothing outside the manifest is recorded.
- An owner's file put inside the task's root with the right name and size is taken for the download while the ledger never recorded a file of that entry and no look saw another that fits.
- `LastMoment.cfg`: Season folder A may change between a fill's last check and the landing of its move. PikPak has no atomic move. Nothing is overwritten or deleted.
- `LateUnseen.cfg` of `model-relocate/`, `CleanOnlyEmpty`: a file the owner drops into a folder after the first look at it, and that the second listing leaves out, goes to the trash with the folder. So does one dropped between that listing and the trash, or while a trash without an answer is on its way. This holds for an inbox folder and for a moved show's old folders (`services/empty_folder.py`). No read can show such a file, and PikPak has no conditional trash; the trash is reversible.
- `LedgerSwap` assumes that, before the op stops, nobody moves a file to exactly where its open write goes. The code cannot check this and takes such a move for the landing.

## Not covered

What a `.tla` header already says it leaves out is not repeated here. Test files are in `backend/src/tests/test_ledger/` unless a path is given.

`model/`:

- `Inventory` is one atomic step: the window between the walk and its commit is not modelled.
- A `duplicate` refusal that forgets a task and sends once more, and which tasks may be forgotten (`test_u3_review_round3.py`, `test_u3_review_round4.py`).
- The drive sending one submit twice (`backend/src/tests/test_services/test_pikpak_drive_guards.py`).
- The owner's `confirm_seen_files` (`test_u3_review_round2.py`, `test_u3_review_round4.py`, `test_u5b_fix1.py`), also of an unwanted attempt's folder, and giving such an attempt up (`test_ledger_ends.py`).
- A required file lost from a complete task's live root: the model keeps the attempt waiting, the code fails it (`test_u3_review_round3.py`).
- A task in `error` while downloading, whose root reads `not_visible`: the code waits; the model reads the task only in the inventory.
- Each file's own gone clock, and a failure taken back when the file reads live (`test_u3_review_round4.py`, `test_u3_review_round5.py`).
- Task size, weak MIME types, a folder moved out or a task error while downloading (`test_u3_review_round1.py`, `test_u3_review_round2.py`).
- What starts and clears the gone-task clock, and Abandon of a `downloading` attempt (`test_downloading_deadend.py`, `test_ledger_ends.py`).
- `unmatched_files` that stops checking by itself; the cleanup's timing, limits, database checks and trash read-back (`test_hash_named_root_and_cleanup.py`, `test_empty_subfolder_cleanup.py`).
- Which rows reach `submit`, and the boundary where a send is decided: `model-inbox/` of the `torrent-download-locks` skill.

`model-place/`:

- It is a safety subset: it proves that no `(1)` or foreign file is taken as placed and that only videos stop the op, not that every op ends. It places the shelf video before the official one (the code does the reverse), and its cloud never refuses a call.
- A Season folder whose path cannot be read, the retry once the owner put the folder back, and a torrent moved to another card while the tidy reads (`test_moves_and_places.py`).
- The hop through `prepared/`, partial listings, a file read trashed or gone, the tidy's choice of episodes, the database's guards (`test_rc01_rc13_u4.py`).
- Refused and unanswered subtitle writes, an inbox folder the owner moved, plan B subtitles (`test_u4_fix1.py`, `test_u4_fix2.py`).
- Reads of a kept file that cannot tell, and the tick's limit (`test_item31_kept_file.py`).

`model-swap/`:

- The step into `prepared/` is only its last move; its hop and rename follow the same write rule in the code.
- Subtitles, the plan B shelf copy, PURGE, and an official video with no file ID (`test_rc01_rc14_u5a.py`, `test_u5a_fix1.py`, `test_u5a_fix3.py`).
- A take-back of several files, and the purpose an op is shown with (`test_take_back.py`).
- What the answer to a given-up REJECT says of each file, its reject of a shelved version, its subtitles and a crash on the way (`test_one_ownership.py`).
- Swaps from before the ledger (`test_u5a_legacy_swaps.py`, `test_item25_needs_you.py`).
- The writes the header leaves out (`test_u5a_fix5.py`, `test_lost_ledger_writes.py`).
- No model holds an `owner_confirmed` video, so none checks the season-scope guard (`test_u6_fix1_season_scope.py`, `test_u6_fix2_resume_scope.py`, `test_u6_fix3_rollback_scope.py`).

`model-fill/`:

- No action touches S or R, so `OnlyThePickedVideoMoves` cannot fail; `test_legacy_fill.py` proves it on the code.
- A crash mid-op, and the audit, fingerprint and slot version the page showed (`test_legacy_fill.py`).
- Player behaviour and subtitle pairing.
- The legacy audit and `confirm`, which write nothing to the cloud (`test_u6_legacy_binding.py`).
- Rolling back a release means restoring the pre-upgrade binary with its cold database backup, never a downgrade of a live database.

`model-orphan/`:

- An official video that an op still holds is left to that op (`test_item27_version_center.py`).
- The PURGE's own steps, where it may trash, what stops it, and a card disabled with its files, whose torrent and version stay (`test_removal.py`, `test_u5a_purge_wiring.py`).
- What the answer to a given-up PURGE says of each file, and a crash on the way (`test_ledger_ends.py`).

`model-relocate/`:

- A crash after every drive call, a feed delete while the move runs, and the refusal codes (`test_relocate.py`, `backend/src/tests/test_domain/test_relocate_plan.py`).
- The old show folder's own cleanup, which goes the Season folder's way; cours; a series with a Mikan id, which has no such identity; and an op opened before its identity was held (`test_moves_and_places.py`).

`model-done/`:

- A video the owner moves out of the inbox by hand ends without an op, so nothing marks the torrent then.
- Lost writes (`test_pack_torrent_done.py`), and what the later attempt itself writes on the torrent (`test_download_identity.py`).

`model-pack/`:

- A file held for an episode whose old video is not found: no answer to the pack trashes it, even one that counted it (`Pack.trashes` in `services/pack_view.py`, `test_pack_actions.py`); the owner may trash it from the list of leftovers (`test_pack_decision.py`). The model counts and trashes every file alike.
- Which entry a file is of, by hash, name and size (`own_files` in `domain/file_classify.py`, `test_one_ownership.py`, `test_attempt_note.py`): the model has one file of the download and tells it from the owner's.
- An op that does not take a file away and holds a file or an episode of the pack, which refuses the whole answer too (`test_pack_decision.py`, `test_pack_and_inbox_answers.py`).
- That a look at a folder the owner took is the last one, a root read outside the folder, which never proves anything, and what an answer counts (`test_pack_and_inbox_answers.py`).
