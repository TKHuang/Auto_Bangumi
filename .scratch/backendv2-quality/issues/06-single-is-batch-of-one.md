# 單筆就是只有一筆的批次

Status: resolved
Blocked by: 03

來源：`spec.md` 發現 3、`review/02_download_paths_and_filters.md` 發現 5、`review/05_webui.md`。

- 後端：`subscribe_season` 和 `subscribe_batch` 合併成單一的 `subscribe(items)`。
- renamer：抽出 `_rename(torrents, infos)`，讓 `rename_all` 和 `rename_bangumi` 只負責挑出要改名的種子。
- 前端：`ab-rss-recreate.vue` 只保留 `bangumiList`，並抽出 `ab-rss-recreate-item.vue`，和 `ab-ar-manage.vue` 共用。

## Comments

## Answer

後端在 `ad03c85b`（subscribe）和 `6a927c87`（renamer）完成。前端那一項由同時進行的 webui 步驟處理，這裡沒有動 `webui/`。

**subscribe。** `SeasonCollectorService.subscribe(session, downloader, rss_id, items: list[SubscribeItem], *, delete_files, partial) -> list[SubscribeOutcome]` 是唯一的實作。它依序做這些事：把 RSS 標成 Recreating，刪掉這個 RSS 底下的番劇，用 `_insert` 逐筆寫入（批次內同一個 identity 只寫一次），commit，接著在不持有交易的情況下刪除舊的下載任務，再對每一部新番劇呼叫 `download_bangumi`，最後標成 Success。`SubscribeOutcome.kind` 是 `subscribed`、`duplicate` 或 `failed` 其中之一。`partial=True` 時，某一筆寫入或下載失敗會被記錄下來，其他筆照常進行；`partial=False` 時，第一個錯誤就中止整個呼叫，走 `_undo_submitted`、把 RSS 標成 Error，然後 raise。

- `subscribe_season` 是一筆、`partial=False` 的呼叫。它先用 `_resolve_rss_id` 找出或建立 RSS，並檢查 Mikan 衝突，有衝突就丟 `ValueError`，路由轉成 409。回傳的 `ResponseModel` 和原本一樣，是 `status=result.ok`、200 或 406、`msg=result.message`。原本非 Mikan 的衝突分支是死碼（`get_by_series_and_rss` 已經用 `rss_id` 篩選，所以 `existing_active.rss_id != data.rss_id` 永遠是假），這次刪掉了。
- `subscribe_batch` 是 `partial=True` 的呼叫。空清單回 400；全部成功、部分成功、全部失敗三種訊息都和原本一樣。重複的 identity 不計入成功，也不列入失敗，和原本相同。
- `api/v1/rss.py` 的兩條路由和它們的 request/response 都沒有改。

**renamer。** 抽出 `_rename(downloader, db_torrents, all_torrent_info, bangumi_by_id, *, retry_subtitles)`，負責第 2、3 階段：對每個還沒改名的已完成種子改名，然後把成功和衝突一次 commit。`rename_all` 只負責挑出未改名的種子和它們的番劇。`rename_bangumi` 先挑出這部番劇的種子，必要時搬到新的 Season 資料夾，再呼叫 `_rename`。`get_unrenamed` 已經只回傳 `renamed_at` 為空、而且有番劇的列，所以共用的檢查不會改變 `rename_all` 的結果。review 01 提到 `rename_bangumi` 少傳 `cloud_paths`，在 04 之後已經不存在了。

行為改變只有一項：批次中某部番劇的種子全部被過濾、因此進入 pending review 時，現在也會把 `data.filter` 寫進 `global_filter_matches`，和單筆一致，WebUI 會把這些規則顯示成「符合的規則」。批次原本傳的是 `bangumi.filter`，但那個 `bangumi` 是刪除迴圈留下的舊變數；`5c9ba644` 把它改成 `None`，是在修那個 bug，不是刻意不寫。另外，原本批次會用標題比對 `failed_titles` 來決定要不要下載；如果某部失敗的番劇和某部成功的同名，成功的那部也不會下載。現在改成每一部成功寫入的番劇都會下載。

證據：

- 等價 pin：新增的 `TestSubscribeInsertFailure` 兩個測試（批次某一筆寫入失敗時，回 `Subscribed 1/2 bangumi. Failed: Anime Bad`，並且只下載成功的那部；單筆寫入失敗時，整個 rollback、保留舊番劇、RSS 標成 Error、不碰下載器）在合併前（`3ee2cfd3`）和合併後都是 `19 passed`。
- renamer pin：`rename_bangumi` 跳過已改名種子的測試，以及衝突測試改成同時跑 `rename_all` 和 `rename_bangumi`。這些在抽出前就通過，抽出後仍然通過（`50 passed`）。
- 全套：`uv run python -m pytest src/tests -q -p no:cacheprovider` → `1709 passed, 2 skipped, 4 xfailed`（基準是 1701，多出的 8 個都是新測試：issue 10 三個、insert failure 兩個、pending review 一個、renamer 兩個）。
- `uvx ruff check --select F401,F841,F811,F821 src/module` → `Found 49 errors.`（和基準相同）。
- `wc -l`：`collector.py` 754 → 640，`renamer.py` 829 → 776。
