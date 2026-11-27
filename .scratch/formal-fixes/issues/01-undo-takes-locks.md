# Merge undo races a refresh submit and a delete with files

Status: resolved
Blocked by: none

Rule: `NoTaskAfterDeleteWithFiles` (`.claude/skills/torrent-download-locks/model/TorrentDownload_undo.cfg`).

Path (replayed): the refresh holds the winner's lock and has read the row. `BangumiMergeService.undo` takes no lock and moves the row back to the loser. `disable_rule(loser, delete_files=True)` takes the loser's free lock, finds no task, commits `deleted=True`. The refresh's `add_torrents` then adds the task. The bangumi is deleted with files, and its torrent downloads.

Cause: `undo` moves torrent rows between bangumi without the locks that `merge_and_commit` takes for the same move (`services/bangumi_merge.py:87`).

## Change

- [x] Add `undo_and_commit(session, history_id, undone_by)` next to `merge_and_commit`: when the history has moved or dropped torrents, hold `bangumi_locks([winner_id, loser_id])` from the reads through the commit; otherwise take no lock.
- [x] Inside the lock, read the rows again with `fresh=True` (the session may hold rows loaded before the wait).
- [x] `api/v1/merge.py` `undo_merge` calls it and keeps its ValueError mapping.
- [x] Add undo to the lock list in `CLAUDE.md` ("Every path that ... move its torrent rows ...").

## Observable result

An undo that starts while a refresh submits for the winner waits for that submit to be recorded, then moves the recorded row. A delete with files on the loser afterwards removes the task.

## Verify

- [x] Regression test (fails before): refresh paused in `add_torrents` for the winner; undo; `disable_rule(loser, delete_files=True)`; release. Assert the fake downloader holds no task for the hash.
- [x] Model: give the `Undo` action the lock (`TorrentDownload_undo.cfg`). `NoTaskAfterDeleteWithFiles` -> `pass`. `TaskRecordedWhereItIs` stays `fail` (ticket 07).
- [x] `scripts/formal/check.sh` exit 0; full backend suite green.
- [x] Live: not needed (no visible change; race only).

## Answer

`services/bangumi_merge.py` `undo_and_commit` holds both bangumi's locks from its reads through the commit when the merge moved or dropped torrent rows, and `undo` rereads with `fresh=True`. `api/v1/merge.py` calls it. Regression test `test_undo_waits_for_a_refresh_submit_of_a_moved_row` failed before (`(False, (2, False, None)) != (True, (2, True, '/p/X/Season 1'))`) and passes. Model: `UndoTakesLocks = TRUE`, `NoTaskAfterDeleteWithFiles` pass.
