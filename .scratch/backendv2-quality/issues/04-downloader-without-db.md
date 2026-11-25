# 讓下載器不碰資料庫

Status: ready-for-agent
Blocked by: 03

來源：`spec.md` 發現 1、`review/01_downloader_pikpak.md` 發現 1。

改由呼叫端傳入 `TrackedTorrent(hash, save_path)`，`torrents_rename_file` 直接收 `TorrentInfo`。刪掉 `PikPakDownloader.session`、`_get_cloud_paths`（連同它的 `hasattr`/`isinstance` 檢查）、`get_torrent_path` 的資料庫分支、`create_downloader` 的 `session` 參數，以及三份 `cloud_paths` 對照表。

## Comments
