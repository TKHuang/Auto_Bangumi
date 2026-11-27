# Undo during a submit records the task in the wrong folder

Status: resolved
Type: research -> task
Blocked by: 01, 02

Rule: `TaskRecordedWhereItIs` (torrent-download-locks, `_undo` cfg). PikPak only, and only when winner and loser save paths differ (different series or a `path_override`).

Path (replayed without the lock): the refresh submits a winner row into the winner's folder; undo moves the row back; `mark_downloaded_if_downloadable` matches on `bangumi_id` and writes nothing. The row stays `downloaded=False`, `pikpak_cloud_path=NULL`, under the loser, while the task sits in the winner's folder. With 01's lock the checker still finds it: the record write fails (`database is locked`), then undo moves the unrecorded row.

The open question is where the truth about a task's folder should come from when the row does not record it.

## Options to settle on the model first

- A: undo writes the winner's save path into `pikpak_cloud_path` of each moved-back row that has none.
- B: undo leaves a moved row with the winner when it is not settled (`downloaded=False` and its hash is held). Needs a downloader call before the commit, so it must read, commit, ask, then write.
- C: the submit records where the downloader really holds a hash it already held, instead of the folder it asked for.

A alone may not hold: the loser's next submit of a held hash could record the loser's folder over it. The note must check that case.

## Deliverable before code

- [x] Add the failed record write and the loser's next submit to the model; show which option makes `TaskRecordedWhereItIs` hold; write the result here under `## Answer`.
- [x] Owner picks; then the usual steps: failing test (GateDownloader + a forced `database is locked` on the record write), fix, `_undo` cfg -> `pass`, `scripts/formal/check.sh`, full suite. No live PikPak test (it would need submits on the shared account).

## Answer

Modeled the options with the failed record write and the loser's next submit. Each alone fails; the combination holds: the undo names the winner's folder on a moved row that is not downloaded and has no `pikpak_cloud_path` (`UndoRecordsWinnerFolder`), and the refresh, for a row naming another folder than its bangumi's, asks `held_hashes`: held -> record that folder, no submit; not held -> clear the folder in its own commit, then submit; cannot tell -> skip (`RefreshChecksHeld`, `rss_refresh._settle_other_folder`, `TorrentRepository.clear_location_if_downloadable`). The clear step was added after the checker showed a never-submitted row keeping the winner's folder when the loser's record write failed. Matrix: (F,F) (T,F) (F,T) fail, (T,T) pass. Tests `test_refresh_after_undo_*` (held case failed before: recorded the loser's folder and resubmitted). No live PikPak test, as planned.
