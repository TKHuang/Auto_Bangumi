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
- `tracked_with_ownership(hashes)`: for `torrents_delete` and `move_torrent`. It returns `OwnedTorrents(torrents, owns_folder)`. `await owns_folder(torrent)` is True only when the torrent belongs to a bangumi and no torrent outside `hashes` can have files in its folder, It queries when awaited. No downloader acts on a whole folder any more (PikPak's folder delete and cleanup are gone, see Delete); callers still pass it, and a downloader that ever needs it must await it right before it acts, never before the downloader call.
- `deleted_with_ownership(hashes, tracked, series_id)`: when the rows are already deleted (the recreate in `collector.subscribe`). Take `TorrentRepository.tracked(rows)` and the bangumi's `series_id` before the delete. Without them PikPak cannot trash the files of a task that expired. The recreate deletes the old cards' tasks in the downloader lane before it deletes their rows, and keeps both when the downloader does not confirm (`RecreateRefused`, 502).

qBittorrent ignores `tracked`, because it knows its own paths.

## Submit and rollback

`held_hashes(hashes)` says which of the given hashes the downloader already holds, in any state or category, and raises when it cannot tell. `submit(..., rollback=True)` asks it before it adds, so `SubmitResult.added` lists only the hashes this call added. Callers that never roll back skip the extra call and get `added=[]`.

A rollback (`undo_submitted`, `tracked_for_rollback`) removes only those hashes, never a task that the user or an earlier run already had. In the same queue turn as the delete it asks which of them another bangumi recorded and keeps those tasks; a season collect that fails rolls back the same way. It tracks them in the folder this call submitted them to (`{hash: save_path}`), not the folder a stored row names.

## Move

`move_torrent` returns the hashes it moved, or None on failure. The caller records the new folder with `TorrentRepository.record_moved`. On None the bangumi update writes nothing and returns 502, so saving the same new folder again retries the move. With PikPak it moves nothing and returns `[]`: files are the ledger's and are never found by a folder or a name (a rule's new folder applies to the next placement; moving files already placed is left to U6).

## Delete

qBittorrent's `torrents_delete` removes its tasks by hash. Every caller that deletes torrents with their files goes through `services/download_removal.py` `remove_downloads` (in the downloader lane and the change queue, nothing pending to write). With PikPak (the file ledger) it never asks the drive for a task's or a folder's files: the ledger files of those torrents go to the trash by one PURGE op (`LedgerOps.purge`, by file ID, its steps frozen; `PURGE_TIMEOUT`), a file the owner moved away is skipped, and a file the ledger does not hold (the owner's, a legacy one with no ID) stays. The adapter's `torrents_delete` answers True and touches nothing; the inbox forgets the tasks. A purge that is still running when the request gives up is finished by the next rename tick.

## Empty folders

Nothing trashes a folder by itself any more: PikPak's old folder cleanup (`remove_empty_folders`, `owns_folder`) is gone with the delete by hash.

## Other calls

`torrents_rename_file` takes the `TorrentInfo` from `torrents_info`.
