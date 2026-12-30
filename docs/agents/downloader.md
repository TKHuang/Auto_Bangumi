# Downloader protocol and PikPak

Paths are under `backend/src/module/`. The contracts are in the docstrings: `services/downloader/interface.py`, `services/downloader/cloud_drive.py` and `services/downloader/pikpak/drive.py` (by ID), `services/downloader/pikpak/cloud_fs.py` (by path), `services/download_submit.py` (submit and rollback).

- `DownloaderProtocol` is what both adapters do. Adding, renaming, moving and removing by hash or path is `PathDownloaderProtocol`, qBittorrent only: a caller gets it from `factory.path_downloader`, which refuses PikPak. Give `PikPakDownloader` none of its methods (#1, #2, #4, #7; the class docstring).

- Trash a library folder only when it reads strictly below the library (`folder_below`) and a full walk finds no file in it (`services/relocate.py` `_empty`).
