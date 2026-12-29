# Downloader protocol and PikPak

Paths are under `backend/src/module/`. The contracts are in the docstrings: `services/downloader/interface.py`, `services/downloader/cloud_drive.py` and `services/downloader/pikpak/drive.py` (by ID), `services/downloader/pikpak/cloud_fs.py` (by path), `services/download_submit.py` (submit and rollback).

- Trash a library folder only when it reads strictly below the library (`folder_below`) and a full walk finds no file in it (`services/relocate.py` `_empty`).
