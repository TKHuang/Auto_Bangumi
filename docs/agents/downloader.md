# Downloader protocol and PikPak

Paths are under `backend/src/module/`. The contracts are in the docstrings: `services/downloader/interface.py`, `services/downloader/cloud_drive.py` and `services/downloader/pikpak/drive.py` (by ID), `services/downloader/pikpak/cloud_fs.py` (by path), `services/download_submit.py` (rows first, send, confirm).

- `DownloaderProtocol` is what both adapters do. Adding, renaming, moving and removing by hash or path is `PathDownloaderProtocol`, qBittorrent only: a caller gets it from `factory.path_downloader`, which refuses PikPak. Give `PikPakDownloader` none of its methods (#1, #2, #4, #7; the class docstring).

- A timeout says nothing about whether qBittorrent took the request. Read the torrent and its files back (`held`, `list_folder`) and write what they show, never what was asked for.
- Read an episode from the torrent's own file names (`original_names`), never from the names on the disk: those may carry an older title or offset. It reads a name that is not UTF-8 with the bad bytes replaced (`domain/torrent_manifest.py` `original_paths`); PikPak's `parse_manifest` stays strict, because the ledger matches files by name.

- Trash a library folder only when it reads strictly below the library (`folder_below`) and a full walk finds no file in it (`services/relocate.py` `_empty`).
