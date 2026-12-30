# Downloader protocol and PikPak

Paths are under `backend/src/module/`. The contracts are in the docstrings: `services/downloader/interface.py`, `services/downloader/cloud_drive.py` and `services/downloader/pikpak/drive.py` (by ID), `services/downloader/pikpak/cloud_fs.py` (by path), `services/download_submit.py` (rows first, send, confirm).

- `DownloaderProtocol` is what both adapters do. Adding, renaming, moving and removing by hash or path is `PathDownloaderProtocol`, qBittorrent only: a caller gets it from `factory.path_downloader`, which refuses PikPak. Give `PikPakDownloader` none of its methods (#1, #2, #4, #7; the class docstring).

- A timeout says nothing about whether qBittorrent took the request. Read the torrent and its files back (`held`, `list_folder`) and write what they show, never what was asked for.
- Delete with qBittorrent only through the adapter's `torrents_delete`, with the files the caller read before. qBittorrent deletes a file another torrent names too, and it can let a torrent go and leave its files; the adapter spares the first and tells of the second (`Deleted`). Never take "the torrent is gone" for "its files are gone".
- Compare two folders with `same_folder` (`domain/show_layout.py`) and nothing else. qBittorrent on Windows answers with backslashes, and it takes a relative folder for an add, reports it as an absolute one and refuses to list it (400 on 5.1 and 5.3).
- Read an episode from the torrent's own file names (`original_names`), never from the names on the disk: those may carry an older title or offset. It reads a name that is not UTF-8 with the bad bytes replaced (`domain/torrent_manifest.py` `original_paths`); PikPak's `parse_manifest` stays strict, because the ledger matches files by name.

- Trash a library folder only when it reads strictly below the library (`folder_below`) and a full walk finds no file in it (`services/relocate.py` `_empty`).
