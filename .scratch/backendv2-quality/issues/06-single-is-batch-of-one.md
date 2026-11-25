# 單筆就是只有一筆的批次

Status: ready-for-agent
Blocked by: 03

來源：`spec.md` 發現 3、`review/02_download_paths_and_filters.md` 發現 5、`review/05_webui.md`。

- 後端：`subscribe_season` 和 `subscribe_batch` 合併成單一的 `subscribe(items)`。
- renamer：抽出 `_rename(torrents, infos)`，讓 `rename_all` 和 `rename_bangumi` 只負責挑出要改名的種子。
- 前端：`ab-rss-recreate.vue` 只保留 `bangumiList`，並抽出 `ab-rss-recreate-item.vue`，和 `ab-ar-manage.vue` 共用。

## Comments
