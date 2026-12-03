# Downloader protocol and PikPak

Read this before you change `services/downloader/`, or code that gives the downloader save paths and folder ownership. Paths are under `backend/src/module/`. The `pikpak-session` skill models the PikPak login.

## Protocol

`services/downloader/interface.py` defines `DownloaderProtocol`, with `QBittorrentDownloader` and `PikPakDownloader`. `factory.py` creates a new instance per call. PikPak instances share one login through the module-level `_AccountAuth` in `pikpak/session.py` and the token file, so a new instance reuses the saved session.

`services/downloader/pikpak/` has one job per file:

- `session.py`: the login, the token file and `pikpak_retry_async`.
- `cloud_fs.py` (`CloudFs`): path lookup, listing and folder cleanup.
- `tasks.py`: the offline task cache (`OfflineTasks`), `task_hash`, task states and the files each task resolves to.
- `adapter.py` (`PikPakDownloader`): the protocol, built from the three above.
- `drive.py` (`PikPakDrive`): the file ledger's `CloudDrive` (`services/downloader/cloud_drive.py`), by ID only. Nothing calls it yet; the paths above are unchanged. Its contract (writes return None and only `stat` of the same ID is believed, `not_visible` versus `confirmed_gone`, `exhaustive` listings, `forget_task` never deletes files) is in `cloud_drive.py`; tests run against `tests/fake_drive.py`.

## PikPak paths

pikpakapi's `path_to_id` strips every part of a path and, for a missing folder, returns its nearest existing parent. So `CloudFs` turns a path into a folder only through `folder_id` (it checks that the whole path resolved), reads listings through `_children` (every page), and walks subfolders by ID.

- `folder_key` (`domain/value_objects.py`) is that naming rule: parts stripped, blank parts dropped. `TorrentRepository.path_shared_with_others` compares saved paths with it. Two paths that PikPak reads as one folder share it, and so does a folder that holds another torrent's saved folder.
- pikpakapi's `file_list` lists complete entries only. A listing that decides a folder is empty uses `_children(..., every_phase=True)`, so a file or batch folder still downloading keeps the folder.
- Only a folder strictly below the base path (`folder_below`) is ever trashed.

## Save paths and ownership

Downloaders never read or write the database. Callers pass each torrent's save path as `TrackedTorrent(hash, save_path)` (`domain/value_objects.py`), built by `TorrentRepository`:

- `TorrentRepository.tracked(rows)`: from rows the caller already holds (renamer, torrent-status endpoints).
- `tracked_by_hashes(hashes)`: when the caller only has hashes. It reads the row `get_by_hash` picks.
- `tracked_with_ownership(hashes)`: for `torrents_delete` and `move_torrent`. It returns `OwnedTorrents(torrents, owns_folder)`. `await owns_folder(torrent)` is True only when the torrent belongs to a bangumi and no torrent outside `hashes` can have files in its folder, so PikPak may trash or move the whole folder. It queries when awaited, and PikPak awaits it right before it acts on a folder, so a torrent that another subscription saves into the same Season folder meanwhile keeps the folder. Do not compute ownership before the downloader call.
- `deleted_with_ownership(hashes, tracked, series_id)`: when the rows are already deleted (the recreate in `collector.subscribe`). Take `TorrentRepository.tracked(rows)` and the bangumi's `series_id` before the delete. Without them PikPak cannot trash the files of a task that expired. The recreate deletes the old cards' tasks in the downloader lane before it deletes their rows, and keeps both when the downloader does not confirm (`RecreateRefused`, 502).

qBittorrent ignores `tracked`, because it knows its own paths.

## Submit and rollback

`held_hashes(hashes)` says which of the given hashes the downloader already holds, in any state or category, and raises when it cannot tell. `submit(..., rollback=True)` asks it before it adds, so `SubmitResult.added` lists only the hashes this call added. Callers that never roll back skip the extra call and get `added=[]`.

A rollback (`undo_submitted`, `tracked_for_rollback`) removes only those hashes, never a task that the user or an earlier run already had. In the same queue turn as the delete it asks which of them another bangumi recorded and keeps those tasks; a season collect that fails rolls back the same way. It tracks them in the folder this call submitted them to (`{hash: save_path}`), not the folder a stored row names.

## Move

`move_torrent` returns the hashes it moved, or None on failure. The caller records the new folder with `TorrentRepository.record_moved`. On None the bangumi update writes nothing and returns 502, so saving the same new folder again retries the move.

`move_torrent` cleans only a source folder it moved files out of, and only when `owns_folder` allows it for each torrent moved from it, asked after the move. A move only logs cleanup errors, because its files already moved and the caller must record that.

## Delete

PikPak `torrents_delete` matches tasks by hash across the whole account. So it skips a task whose file still exists outside the tracked folder of that hash (`_task_location`): the user, or another AutoBangumi on the same account, may hold the same torrent. A task it cannot locate is kept with its folder.

- `_plan_delete` is the only part that is retried. A throttled or revoked-session lookup raises, so the whole delete retries before anything is deleted.
- After that, `_carry_out_delete` never raises a PikPak error into a rerun: a rerun would find the tasks gone and take their folders for expired ones. Each later call is retried a few times where it failed (`retry_briefly`). Then the folder is kept and logged.
- When the batch task delete itself fails (PikPak may or may not have deleted the tasks), the rest of the cleanup still runs and `torrents_delete` answers False. The caller then keeps its rows (`DownloaderRefused`, `docs/agents/locks.md`), so the owner sees what is left.
- When none of a torrent's files is found to trash one by one (its task expired, or PikPak removed the files with the task), its whole save path is trashed with its contents. This happens only when `owns_folder` allows it and the path is below the base path: the user asked to delete this bangumi's files, and only its torrents can have files in a folder it owns.

## Empty folders

After a delete with files (only for a folder that `owns_folder` allows), and after a move or a file move out of a folder, PikPak trashes the folder it emptied and then each parent left empty, through `CloudFs.remove_empty_folders`. It lists each folder right before it trashes it, and stops below `settings.downloader.path` (by `folder_key`). So the base path, the root and everything outside the base path stay.

## Other calls

`torrents_rename_file` takes the `TorrentInfo` from `torrents_info`.
