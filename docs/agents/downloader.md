# Downloader protocol and PikPak

Paths are under `backend/src/module/`. The contracts are in the docstrings: `services/downloader/interface.py`, `services/downloader/cloud_drive.py` and `services/downloader/pikpak/drive.py` (by ID), `services/downloader/pikpak/cloud_fs.py` (by path), `services/download_submit.py` (rows first, send, confirm).

- `DownloaderProtocol` is what both adapters do. Adding, renaming, moving and removing by hash or path is `PathDownloaderProtocol`, qBittorrent only: a caller gets it from `factory.path_downloader`, which refuses PikPak. Give `PikPakDownloader` none of its methods (#1, #2, #4, #7; the class docstring).

- A timeout says nothing about whether qBittorrent took the request. Read the torrent and its files back (`held`, `list_folder`) and write what they show, never what was asked for.
- Whether a file is there is what the disk shows, not what its torrent says: qBittorrent goes on listing a file it lost as complete. The adapter decides it in one place (`_presence`) and both reads carry it (`Presence`); never delete a file, or call one in use, for another that is not `THERE`. qBittorrent before 5.0 cannot show its disk (`UNSEEN`): there nothing is deleted for it, and the owner is told.
- Delete with qBittorrent only through the adapter's `torrents_delete`, with the files the caller read before. qBittorrent deletes a file another torrent names too, and it can let a torrent go and leave its files; the adapter spares the first and tells of the second (`Deleted`). Never take "the torrent is gone" for "its files are gone".
- Compare two folders with `same_folder` (`domain/show_layout.py`) and nothing else. qBittorrent on Windows answers with backslashes, and it takes a relative folder for an add, reports it as an absolute one and refuses to list it (400 on 5.1 and 5.3).
- Only the rows say where a torrent is: it waits, it was sent, or the downloader was seen holding it. An answer to the owner reads them after the send (`Stand` in `services/download_submit.py`) and never calls sent or saved "completed".
- A row is sent to qBittorrent only when its info-hash is known: a link that spells out none is looked up first (`identify`). Without it nothing could ever tell whether the torrent arrived.
- Accepted limit: a link that gives another torrent the second time it is read is not noticed. qBittorrent then downloads a torrent no row knows, while the row waits and is sent again.
- One add per torrent (`add_torrent`): for several links qBittorrent does not say which it refused. A send stops at the first call without an answer (`Stand.silent`), so an outage costs one time limit and not one per torrent.
- Every new download of a row begins in `TorrentRepository._begin` or with the same `_NO_FILE` columns: nothing the row said of an older file outlives it. Do not set `downloaded` or `state` for a new download anywhere else.
- One torrent has one row per card, and none without a card once a card has it (`take_collected`). A row that goes for another of the same torrent hands over its download (`take_over`), or the torrent arrives with no card to name or remove it.
- After a switch from qBittorrent to PikPak the rows still on their way to qBittorrent wait again (`confirm_sent`). The refresh runs that before it lists what waits, and never in the lane: waiting there for a send in flight would list a row right after its refusal and send it again.
- A collect of a show that is not saved has no card, so its rows name the folder they go to. PikPak's inbox needs a card: there it is refused before anything is stored.
- Read an episode from the torrent's own file names (`original_names`), never from the names on the disk: those may carry an older title or offset. It reads a name that is not UTF-8 with the bad bytes replaced (`domain/torrent_manifest.py` `original_paths`); PikPak's `parse_manifest` stays strict, because the ledger matches files by name.

- Trash a library folder only when it reads strictly below the library (`folder_below`) and a full walk finds no file in it (`services/relocate.py` `_empty`).
